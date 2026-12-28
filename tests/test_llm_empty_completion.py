"""A model reply with nothing usable in it fails as itself.

Claude can answer HTTP 200 with a refusal and no text, or spend all of
``max_tokens`` thinking and write nothing. ``run_completion`` used to hand the
``None`` or ``""`` on, where it broke as a ``TypeError`` in ``parse_response`` or
a ``KeyError`` on ``answer_rel["status"]``, and the query stream could only say
"Internal error while processing query". Now ``run_completion`` raises
``EmptyCompletionError``, and the stream tells the user what happened.

Provider replies are canned at the HTTP layer, so the real LiteLLM parses them
and decides the ``finish_reason`` the code under test sees.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import litellm
import pytest
from litellm.llms.custom_httpx.http_handler import HTTPHandler

from api import utils as api_utils
from api.agents import utils as agent_utils
from api.agents.errors import EMPTY_COMPLETION_MESSAGES, EmptyCompletionError
from api.core import text2sql as t2s
from api.core.pipeline import MESSAGE_DELIMITER

pytestmark = pytest.mark.unit

MODEL = "anthropic/claude-sonnet-5-5"
MESSAGES = [{"role": "user", "content": "hi"}]


def _reply(content, stop_reason):
    """An Anthropic Messages API response body."""
    return {
        "id": "msg_test", "type": "message", "role": "assistant",
        "model": "claude-sonnet-5-5", "content": content,
        "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 1},
    }


def _text(text, stop_reason="end_turn"):
    return _reply([{"type": "text", "text": text}], stop_reason)


REFUSAL = _reply([], "refusal")
# Thinking counts against max_tokens: the budget can run out before any text.
THINKING_ONLY = _reply(
    [{"type": "thinking", "thinking": "Let me consider", "signature": "sig"}],
    "max_tokens",
)


class _Anthropic:
    """Stands in for the Anthropic API: canned replies, recorded requests."""

    def __init__(self):
        self.requests = []
        self.reply = _text("ok")

    def answer(self, url, payload):
        self.requests.append(payload)
        body = self.reply(payload) if callable(self.reply) else self.reply
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))


@pytest.fixture(name="anthropic")
def _anthropic_fixture(monkeypatch):
    fake = _Anthropic()

    def post(_self, url=None, *_args, **kwargs):
        data = kwargs.get("data") or kwargs.get("json")
        payload = json.loads(data) if isinstance(data, (str, bytes)) else data
        return fake.answer(url, payload)

    monkeypatch.setattr(HTTPHandler, "post", post)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(agent_utils.Config, "COMPLETION_MODEL", MODEL)
    # Retries are available, so "one request" below means "not retried".
    monkeypatch.setattr(agent_utils.Config, "LLM_MAX_RETRIES", 2)
    monkeypatch.setattr(agent_utils, "_RETRY_BACKOFF_SECONDS", 0.001)
    return fake


class TestRunCompletion:
    """The verdict on a single reply."""

    @pytest.mark.parametrize("reply,reason,finish_reason", [
        (REFUSAL, "refused", "content_filter"),
        # Text that came with a refusal is not an answer.
        (_text("SELECT", "refusal"), "refused", "content_filter"),
        (THINKING_ONLY, "truncated", "length"),
        (_text("  "), "empty", "stop"),
        (_reply([], "end_turn"), "empty", "stop"),
    ])
    def test_unusable_reply_raises_once(self, anthropic, reply, reason, finish_reason):
        anthropic.reply = reply

        with pytest.raises(EmptyCompletionError) as caught:
            agent_utils.run_completion(MESSAGES, label="relevancy", max_tokens=50)

        assert caught.value.reason == reason
        assert caught.value.finish_reason == finish_reason
        assert caught.value.model == MODEL
        assert caught.value.label == "relevancy"
        assert str(caught.value) == EMPTY_COMPLETION_MESSAGES[reason]
        assert len(anthropic.requests) == 1, "a meant answer must not be retried"

    def test_text_cut_short_by_max_tokens_is_still_an_answer(self, anthropic):
        anthropic.reply = _text("Customer accounts and", "max_tokens")

        assert agent_utils.run_completion(MESSAGES, max_tokens=5) == "Customer accounts and"

    def test_openai_style_refusal_is_a_refusal(self, monkeypatch):
        """Structured outputs report a refusal on the message, with no text."""
        monkeypatch.setattr(agent_utils, "completion", lambda **_: litellm.ModelResponse(
            choices=[{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": None, "refusal": "I can't help with that.",
            }}],
        ))

        with pytest.raises(EmptyCompletionError) as caught:
            agent_utils.run_completion(MESSAGES, custom_model="openai/gpt-4.1")

        assert caught.value.reason == "refused"

    def test_a_reply_without_choices_is_empty(self, monkeypatch):
        """Not an ``IndexError``, which in a batch would sink every slot."""
        monkeypatch.setattr(agent_utils, "batch_completion",
                            lambda **_: [SimpleNamespace(choices=[])])

        [slot] = agent_utils.run_batch_completion([MESSAGES], model="openai/gpt-4.1")

        assert isinstance(slot, EmptyCompletionError)
        assert slot.reason == "empty"


class TestSchemaLoad:
    """Descriptions written while loading a schema fall back, never fail."""

    def test_table_description_falls_back_to_the_table_name(self, anthropic):
        def by_table(payload):
            sent = json.dumps(payload)
            if "Table Name: orders" in sent:
                return REFUSAL
            if "Table Name: payments" in sent:
                return THINKING_ONLY
            return _text("Customer accounts.")

        anthropic.reply = by_table
        tables = {
            name: {"description": "", "columns": {}, "foreign_keys": [],
                   "col_descriptions": []}
            for name in ("customers", "orders", "payments")
        }

        described = api_utils.create_combined_description(tables)

        assert described["customers"]["description"] == "Customer accounts."
        assert described["orders"]["description"] == "orders"
        assert described["payments"]["description"] == "payments"
        assert len(anthropic.requests) == 3, "a meant answer must not be retried"

    def test_batch_slot_holds_the_error(self, anthropic):
        anthropic.reply = REFUSAL

        [slot] = agent_utils.run_batch_completion([MESSAGES], model=MODEL, max_tokens=50)

        assert isinstance(slot, EmptyCompletionError)
        assert slot.reason == "refused"

    def test_database_description_falls_back(self, anthropic):
        anthropic.reply = REFUSAL

        description = api_utils.generate_db_description(
            "shop", ["customers", "orders"])

        assert description == "shop is a database with the tables customers and orders."


class _Chat:
    """Minimal stand-in for ChatRequest."""

    def __init__(self):
        self.chat = ["Show me five customers"]
        self.result = None
        self.instructions = None
        self.use_user_rules = False
        self.use_memory = False
        self.custom_api_key = "test-key"
        self.custom_model = MODEL


class _Loader:
    @staticmethod
    def execute_sql_query(_sql, _db_url):
        return [{"name": "Stark Industries"}]


@pytest.fixture(name="pipeline")
def _pipeline(monkeypatch, anthropic):
    """The real pipeline with its database seams stubbed; the LLM is ``anthropic``."""
    async def db_description(_namespaced, db=None):  # pylint: disable=unused-argument
        return ("CRM demo.", "postgresql://u:p@localhost:5432/demo")

    async def find(*_args, **_kwargs):
        return [["accounts", "Customer accounts.", {}, []]]

    monkeypatch.setattr(t2s, "get_db_description", db_description)
    monkeypatch.setattr(t2s, "find", find)
    monkeypatch.setattr(t2s, "get_user_rules", AsyncMock(return_value=None))
    monkeypatch.setattr(t2s, "get_database_type_and_loader",
                        lambda _url: ("postgresql", _Loader))
    monkeypatch.setattr(t2s, "check_schema_modification", lambda *_a: (False, None))
    monkeypatch.setattr(t2s, "is_general_graph", lambda *_a, **_k: False)
    monkeypatch.setattr(t2s, "save_memory_background", lambda *_a, **_k: None)
    return anthropic


def _answered_stubs(monkeypatch):
    """Relevancy and analysis succeed, so the next LLM call is the summary."""
    class _Relevancy:
        def __init__(self, *_a, **_k):
            pass

        async def get_answer(self, *_a, **_k):
            return {"status": "On-topic", "reason": "about accounts"}

    class _Analysis:
        def __init__(self, *_a, **_k):
            pass

        def get_analysis(self, *_a, **_k):
            return {
                "sql_query": "SELECT name FROM accounts LIMIT 5", "confidence": 0.9,
                "missing_information": "", "ambiguities": "",
                "explanation": "Lists customers.", "is_sql_translatable": True,
            }

    monkeypatch.setattr(t2s, "RelevancyAgent", _Relevancy)
    monkeypatch.setattr(t2s, "AnalysisAgent", _Analysis)


async def _run(gen):
    """Split a pipeline run into its wire events and its final result."""
    events = []
    async for event in gen:
        if isinstance(event, t2s._Final):  # pylint: disable=protected-access
            return events, event.value
        events.append(event)
    raise AssertionError("the pipeline ended without a final result")


class TestQueryPipeline:
    """``run_query`` reports an unusable answer instead of crashing."""

    async def test_refused_relevancy_check_ends_with_a_readable_error(self, pipeline):
        pipeline.reply = REFUSAL

        events, final = await _run(t2s.run_query("u", "g", _Chat()))

        message = EMPTY_COMPLETION_MESSAGES["refused"]
        assert events[-1] == {"type": "error", "final_response": True, "message": message}
        assert final.error_message == message
        assert final.ai_response == message
        assert final.is_valid is False

    async def test_sdk_gets_the_same_result(self, pipeline):
        pipeline.reply = THINKING_ONLY

        final = await t2s.collect_result(t2s.run_query("u", "g", _Chat()))

        assert final.error_message == EMPTY_COMPLETION_MESSAGES["truncated"]

    async def test_refused_summary_is_not_called_an_sql_error(self, pipeline, monkeypatch):
        _answered_stubs(monkeypatch)
        pipeline.reply = REFUSAL

        events, final = await _run(t2s.run_query("u", "g", _Chat()))

        message = EMPTY_COMPLETION_MESSAGES["refused"]
        assert {"type": "query_result", "data": [{"name": "Stark Industries"}],
                "final_response": False} in events, "the SQL itself ran"
        assert events[-1] == {"type": "error", "final_response": True, "message": message}
        assert final.error_message == message


@pytest.fixture(name="client")
def _client():
    """The assembled app; importing it needs FalkorDB, like test_api_routes."""
    from fastapi.testclient import TestClient  # pylint: disable=import-outside-toplevel
    from api.index import app  # pylint: disable=import-outside-toplevel
    return TestClient(app)


class TestQueryRoute:
    """What the browser receives on ``POST /graphs/{id}``."""

    @pytest.mark.usefixtures("pipeline")
    def test_stream_names_the_refusal(self, client, pipeline):
        pipeline.reply = REFUSAL
        with patch("api.auth.user_management.validate_user",
                   new=AsyncMock(return_value=({"email": "tester@example.com"}, True))), \
             patch("api.routes.graphs.record_query_usage_background") as usage:
            response = client.post(
                "/graphs/testdb", headers={"Authorization": "Bearer test-token"},
                json={"chat": ["Show me five customers"], "custom_model": MODEL,
                      "custom_api_key": "test-key"},
            )

        events = [json.loads(chunk) for chunk in response.text.split(MESSAGE_DELIMITER)
                  if chunk.strip()]
        message = EMPTY_COMPLETION_MESSAGES["refused"]
        assert response.status_code == 200
        assert events[-1] == {"type": "error", "final_response": True, "message": message}
        assert "Internal error while processing query" not in response.text
        usage.assert_called_once()
        assert usage.call_args.kwargs["success"] is False
        assert usage.call_args.kwargs["error"] == message


def test_unknown_reason_reads_as_empty():
    """``str()`` is always one of the fixed sentences, whatever it is given."""
    error = EmptyCompletionError("something new", finish_reason="weird")

    assert error.reason == "empty"
    assert str(error) == EMPTY_COMPLETION_MESSAGES["empty"]
    assert error.finish_reason == "weird"
