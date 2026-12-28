"""Claude gets Claude's request settings whatever the model string looks like.

``COMPLETION_MODEL`` is used verbatim, so a Claude model can arrive bare
(``claude-sonnet-5-5``, which LiteLLM routes to Anthropic) or through
``bedrock/``, ``vertex_ai/`` or ``azure_ai/``. Each used to get ``top_p=1`` next
to its temperature: LiteLLM refused the newest models outright
(``UnsupportedParamsError``), and Anthropic answers the others with a 400
("temperature and top_p cannot both be specified").

These go through the real LiteLLM and stop at the HTTP layer, so they assert on
the payload that would be sent rather than on the arguments handed to LiteLLM.
"""

import json

import pytest
from litellm.llms.custom_httpx.http_handler import HTTPHandler
from litellm.llms.vertex_ai.vertex_llm_base import VertexBase

from api.agents import utils as agent_utils

pytestmark = pytest.mark.unit

MESSAGES = [{"role": "user", "content": "hi"}]

# Models that only accept default sampling settings: temperature is dropped.
NO_SAMPLING_PARAMS = [
    "claude-sonnet-5-5",
    "anthropic/claude-sonnet-5-5",
    "bedrock/us.anthropic.claude-sonnet-5-5",
    "vertex_ai/claude-sonnet-5-5",
    "azure_ai/claude-sonnet-5-5",
]
# Models that take a temperature, as long as top_p is not sent with it.
TEMPERATURE_ONLY = [
    "claude-haiku-4-5",
    "bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "vertex_ai/claude-sonnet-4-5@20250929",
    "azure_ai/claude-sonnet-4-5",
]


@pytest.fixture(name="sent")
def _sent(monkeypatch):
    """Capture outgoing payloads without touching the network."""
    payloads = []

    def capture(_self, *_args, **kwargs):
        data = kwargs.get("data") or kwargs.get("json")
        payloads.append(json.loads(data) if isinstance(data, (str, bytes)) else data)
        raise RuntimeError("stopped before the network")

    monkeypatch.setattr(HTTPHandler, "post", capture)
    monkeypatch.setattr(agent_utils.Config, "LLM_MAX_RETRIES", 0)
    # Enough of each cloud's credentials for LiteLLM to build the request.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIATEST")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("AWS_REGION_NAME", "us-east-1")
    monkeypatch.setenv("VERTEXAI_PROJECT", "test-project")
    monkeypatch.setenv("VERTEXAI_LOCATION", "us-east5")
    monkeypatch.setattr(VertexBase, "get_access_token",
                        lambda _self, credentials, project_id: ("token", "test-project"))
    monkeypatch.setenv("AZURE_AI_API_BASE", "https://test.services.ai.azure.com")
    return payloads


def _single(model):
    with pytest.raises(Exception):
        agent_utils.run_completion(MESSAGES, custom_model=model,
                                   custom_api_key="key", temperature=0, max_tokens=50)


def _batch(model):
    agent_utils.run_batch_completion([MESSAGES], model=model, api_key="key",
                                     temperature=0, max_tokens=50)


def _sampling(payload):
    """The sampling settings in a payload, Anthropic- or Bedrock-shaped."""
    settings = payload.get("inferenceConfig", payload)
    return {
        "temperature": settings.get("temperature"),
        "top_p": settings.get("top_p", settings.get("topP")),
    }


@pytest.mark.parametrize("call", [_single, _batch])
@pytest.mark.parametrize("model", NO_SAMPLING_PARAMS)
def test_models_without_sampling_params_get_none(call, model, sent):
    call(model)

    assert len(sent) == 1, "the request never left LiteLLM"
    assert _sampling(sent[0]) == {"temperature": None, "top_p": None}


@pytest.mark.parametrize("call", [_single, _batch])
@pytest.mark.parametrize("model", TEMPERATURE_ONLY)
def test_earlier_models_keep_temperature_without_top_p(call, model, sent):
    call(model)

    assert len(sent) == 1, "the request never left LiteLLM"
    assert _sampling(sent[0]) == {"temperature": 0, "top_p": None}


@pytest.mark.parametrize("model,expected", [
    ("claude-sonnet-5-5", "claude-sonnet-5-5"),
    ("anthropic/claude-sonnet-5-5", "claude-sonnet-5-5"),
    ("bedrock/us.anthropic.claude-sonnet-5-5", "us.anthropic.claude-sonnet-5-5"),
    ("vertex_ai/claude-sonnet-4-5@20250929", "claude-sonnet-4-5@20250929"),
    ("azure_ai/claude-sonnet-5-5", "claude-sonnet-5-5"),
    ("openrouter/anthropic/claude-sonnet-4.5", "anthropic/claude-sonnet-4.5"),
    ("openai/gpt-4.1", None),
    ("gpt-4.1", None),
    ("azure/gpt-4.1", None),
    ("gemini/gemini-3-pro-preview", None),
    ("ollama/llama3", None),
    ("cohere/command-a-03-2025", None),
    # LiteLLM cannot route it either; the call itself reports that.
    ("not-a-known-model", None),
])
def test_claude_is_recognised_by_where_litellm_routes_it(model, expected):
    assert agent_utils._claude_model(model) == expected  # pylint: disable=protected-access


def test_other_providers_are_unchanged(monkeypatch):
    calls = []

    def fake_completion(**kwargs):
        calls.append(kwargs)
        raise ValueError("stop")

    def fake_batch_completion(**kwargs):
        calls.append(kwargs)
        return [ValueError("stop")]

    monkeypatch.setattr(agent_utils, "completion", fake_completion)
    monkeypatch.setattr(agent_utils, "batch_completion", fake_batch_completion)
    monkeypatch.setattr(agent_utils.Config, "LLM_MAX_RETRIES", 0)
    with pytest.raises(ValueError):
        agent_utils.run_completion(MESSAGES, custom_model="openai/gpt-4.1",
                                   temperature=0)
    agent_utils.run_batch_completion([MESSAGES], model="openai/gpt-4.1",
                                     temperature=0)

    single, batch = calls
    assert single["top_p"] == 1
    assert "drop_params" not in single
    assert "top_p" not in batch
    assert "drop_params" not in batch
