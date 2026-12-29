"""The request each default model actually receives, as LiteLLM builds it.

The provider call is captured and handed to LiteLLM's own request builder, so
these fail if a default model would reject what the agents send.
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import litellm
import pytest
from litellm.types.utils import CallTypes
from litellm.utils import return_raw_request
from graphiti_core.driver.falkordb_driver import FalkorDriver
from graphiti_core.llm_client.config import ModelSize
from graphiti_core.prompts.models import Message
from graphiti_core.search.search_config import SearchResults
from pydantic import BaseModel

from api.agents.analysis_agent import AnalysisAgent
from api.agents.healer_agent import HealerAgent
from api.agents.utils import run_completion
from api.config import _FALLBACK, _PROVIDERS
from api.graph import find
from api.memory import graphiti_tool
from api.utils import create_combined_description, generate_db_description

DEFAULTS = {p.name: f"{p.name}/{p.completion}" for p in (*_PROVIDERS, _FALLBACK) if p.completion}
MESSAGES = [{"role": "user", "content": "hi"}]


def _wire_body(kwargs: dict) -> dict:
    """Return the JSON body LiteLLM would send for *kwargs*."""
    kwargs = {k: v for k, v in kwargs.items() if k != "api_key"}
    if kwargs["model"].startswith("azure/"):
        kwargs |= {"api_base": "https://unit.test", "api_version": "2025-03-01-preview"}
    raw = return_raw_request(endpoint=CallTypes.completion, kwargs=kwargs)
    assert not raw.get("error"), raw["error"]
    return raw["raw_request_body"]


def _captured(call, target: str = "completion") -> dict:
    """Run *call* with the provider stubbed and return the kwargs it was given."""
    reply = MagicMock()
    reply.choices[0].message.content = json.dumps({
        "sql_query": "", "ambiguities": "", "missing_information": "",
        "tables_descriptions": [], "columns_descriptions": [],
    })
    with patch(f"api.agents.utils.{target}") as provider:
        provider.return_value = [reply] if target == "batch_completion" else reply
        call()
    return provider.call_args.kwargs


@pytest.mark.unit
@pytest.mark.parametrize("name", ["openai", "azure", "anthropic"])
def test_sampling_settings_are_left_out_where_rejected(name):
    body = _wire_body(_captured(lambda: run_completion(MESSAGES, DEFAULTS[name], temperature=0)))
    assert not {"temperature", "top_p"} & body.keys()


@pytest.mark.unit
@pytest.mark.parametrize("effort", ["low", "medium"])
def test_effort_reaches_every_default_model(effort):
    bodies = {
        name: _wire_body(_captured(lambda m=model: run_completion(MESSAGES, m, effort=effort)))
        for name, model in DEFAULTS.items()
    }
    assert bodies["openai"]["reasoning_effort"] == effort
    assert bodies["azure"]["reasoning_effort"] == effort
    assert bodies["anthropic"]["output_config"] == {"effort": effort}
    assert bodies["gemini"]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == effort
    assert bodies["cohere"]["thinking"]["type"] == "enabled"


@pytest.mark.unit
def test_ollama_models_are_not_asked_to_think():
    body = _wire_body(_captured(lambda: run_completion(MESSAGES, "ollama/llama3.1", temperature=0)))
    assert "think" not in body
    assert body["options"]["temperature"] == 0


def _single_and_batch(model: str) -> tuple[dict, dict]:
    """Return what a single and a batch call hand to LiteLLM for *model*."""
    with patch("api.utils.Config.COMPLETION_MODEL", model):
        batch = _captured(
            lambda: create_combined_description({"t": {"description": "", "columns": {}}}), "batch_completion")
    return _captured(lambda: run_completion(MESSAGES, model, temperature=0)), batch


@pytest.mark.unit
@pytest.mark.parametrize("model", [
    "anthropic/claude-haiku-4-5",
    "anthropic/claude-sonnet-4-5-20250929",
    "anthropic/claude-sonnet-4-6",
    "anthropic/claude-3-7-sonnet-20250219",
    "vertex_ai/claude-haiku-4-5@20251001",
    "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0",
])
def test_older_claude_models_get_only_a_temperature(model):
    """Anthropic rejects thinking or ``top_p`` alongside the temperature callers send."""
    for kwargs in _single_and_batch(model):
        assert kwargs["temperature"] == 0
        assert not {"reasoning_effort", "top_p"} & kwargs.keys()


@pytest.mark.unit
@pytest.mark.parametrize("model", [
    "anthropic/claude-sonnet-5-6",
    "anthropic/claude-opus-5-6",
    "anthropic/claude-opus-4-7",
    "vertex_ai/claude-sonnet-5-6",
    "azure_ai/claude-sonnet-5-6",
    "bedrock/converse/us.anthropic.claude-opus-4-7-v1:0",
    "claude-sonnet-5-6",
    "anthropic/claude-not-released-yet",
])
def test_newer_claude_models_get_no_sampling_settings(model):
    """Removed here, because LiteLLM only does it for models its data covers."""
    for kwargs in _single_and_batch(model):
        assert not {"temperature", "top_p"} & kwargs.keys()


@pytest.mark.unit
@pytest.mark.parametrize("model", [
    "ollama/warehouse-claude-alias",
    "ollama/claude-alias",
    "openai/my-claude-proxy",
])
def test_a_name_containing_claude_keeps_its_sampling_settings(model):
    single, batch = _single_and_batch(model)
    assert (single["temperature"], single["top_p"], batch["temperature"]) == (0, 1, 0)


@pytest.mark.unit
@pytest.mark.parametrize("model", DEFAULTS.values())
def test_table_search_sends_a_schema_without_references(model):
    """LiteLLM breaks them when it sends the schema to Claude as a tool."""
    with patch("api.graph.resolve_db"), patch("api.agents.utils.Config.COMPLETION_MODEL", model):
        body = json.dumps(_wire_body(_captured(lambda: asyncio.run(find("db", ["q"], "")))))
    assert "tables_descriptions" in body and "Column Description" in body
    assert "$ref" not in body and "$defs" not in body


@pytest.mark.unit
@pytest.mark.parametrize("model", [
    "openai/ft:gpt-4o-mini-2024-07-18:org::abc",
    "openai/my-proxy-model",
    "azure/my-deployment",
    "openai/gpt-5.2-pro",
    "ollama/llama3.1",
    "ollama/gpt-6.2-sol",  # a local model that shares a default's name
])
def test_effort_is_not_sent_to_models_we_have_not_checked(model):
    """Some reject any effort, and GPT-5.2 Pro rejects ``low``."""
    for kwargs in _single_and_batch(model):
        assert "reasoning_effort" not in kwargs


@pytest.mark.unit
def test_the_request_an_older_claude_model_receives():
    body = _wire_body(_captured(lambda: run_completion(MESSAGES, "anthropic/claude-haiku-4-5", temperature=0)))
    assert body["temperature"] == 0
    assert not {"thinking", "output_config", "top_p"} & body.keys()


@pytest.mark.unit
def test_writing_sql_gets_more_effort_than_other_steps():
    analysis = _captured(lambda: AnalysisAgent([], [], None, DEFAULTS["openai"]).get_analysis("q", [], "db"))
    # Pinned: this one reads the configured default, which may be an Ollama model.
    with patch("api.utils.Config.COMPLETION_MODEL", DEFAULTS["openai"]):
        description = _captured(lambda: generate_db_description("db", ["t"]))
    assert (analysis["reasoning_effort"], description["reasoning_effort"]) == ("medium", "low")


@pytest.mark.unit
@pytest.mark.parametrize("model", DEFAULTS.values())
def test_descriptions_set_a_limit_above_any_thinking_budget(model):
    """Thinking counts against the limit.

    Only Cohere's default is sent a budget. The others choose how much to think,
    so for them this checks the limit alone. A table whose description still
    comes back empty is described by its name.
    """
    with patch("api.utils.Config.COMPLETION_MODEL", model):
        kwargs = _captured(
            lambda: create_combined_description({"t": {"description": "", "columns": {}}}), "batch_completion")
    kwargs["messages"] = kwargs["messages"][0]
    budget = _wire_body(kwargs).get("thinking", {}).get("token_budget", 0)
    assert (budget > 0) == model.startswith("cohere/")
    assert kwargs["max_tokens"] - budget >= 1000
    assert kwargs["max_tokens"] <= 4096, "older models reject more than this"


@pytest.mark.unit
def test_healing_sets_no_output_limit():
    """No fixed limit suits both a thinking model and one that stops at 4096."""
    with patch("api.agents.utils.Config.COMPLETION_MODEL", DEFAULTS["openai"]):
        kwargs = _captured(lambda: HealerAgent().heal_and_execute("SELECT 1", "error", lambda sql: []))
    assert "max_tokens" not in kwargs
    assert kwargs["reasoning_effort"] == "medium"


@pytest.mark.unit
def test_litellm_is_not_reconfigured_for_the_host_application():
    assert not litellm.drop_params


@pytest.mark.unit
@pytest.mark.parametrize("model, effort", [
    (_FALLBACK.completion, {"effort": "low"}),
    (f"{_FALLBACK.completion}-prod", {"effort": "low"}),
    ("gpt-5.4", {"effort": "none"}),  # Graphiti's own choice
    ("gpt-4.1", None),
])
def test_memory_asks_azure_for_an_effort_the_model_accepts(model, effort):
    """Graphiti has its own client, so ``compatible_args`` does not reach it."""
    class Reply(BaseModel):
        """Minimal structured reply."""
        text: str

    azure = MagicMock()
    azure.responses.parse = AsyncMock(return_value=MagicMock(output_text='{"text": "ok"}'))
    config = MagicMock(llm_deployment=model, small_model_deployment="gpt-6-luna", embedding_deployment="e")
    with patch.object(graphiti_tool, "get_azure_openai_clients", return_value=(azure, MagicMock(), config)), \
            patch.object(graphiti_tool.Config, "AZURE_FLAG", True), \
            patch.object(graphiti_tool, "Graphiti") as graphiti:
        graphiti_tool.create_graphiti_client(MagicMock())
    client = graphiti.call_args.kwargs["llm_client"]

    asyncio.run(client.generate_response([Message(role="user", content="hi")], response_model=Reply))
    sent = azure.responses.parse.call_args.kwargs
    assert sent["model"] == model
    assert sent.get("reasoning") == effort


@pytest.mark.unit
@pytest.mark.parametrize("size", ModelSize)
def test_memory_on_openai_uses_an_effort_its_model_accepts(size, monkeypatch):
    """Graphiti picks both the model and the effort here, so an upgrade could change them."""
    class Reply(BaseModel):
        """Minimal structured reply."""
        text: str

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(graphiti_tool.Config, "AZURE_FLAG", False)
    monkeypatch.setattr(graphiti_tool.Config, "LLM_PROVIDER", "openai")
    client = graphiti_tool.create_graphiti_client(MagicMock(spec=FalkorDriver)).llm_client
    client.client = MagicMock()
    client.client.responses.parse = AsyncMock(return_value=MagicMock(output_text='{"text": "ok"}'))

    asyncio.run(client.generate_response(
        [Message(role="user", content="hi")], response_model=Reply, model_size=size))
    sent = client.client.responses.parse.call_args.kwargs
    accepted = litellm.model_cost[sent["model"]][f"supports_{sent['reasoning']['effort']}_reasoning_effort"]
    assert accepted, f"{sent['model']} rejects effort {sent['reasoning']['effort']}"
    assert "temperature" not in sent


@pytest.mark.unit
def test_memory_searches_do_not_use_the_model_reranker():
    """That reranker sends logprobs, which GPT-6 models may not accept.

    Graphiti picks the ranking method for one of these searches itself, so an
    upgrade could change it.
    """
    config = MagicMock(llm_deployment="gpt-6.2-sol", small_model_deployment="gpt-6-luna", embedding_deployment="e")
    driver = MagicMock(spec=FalkorDriver)
    driver.execute_query = AsyncMock(return_value=([{"uuid": "u"}], None, None))
    with patch.object(graphiti_tool, "get_azure_openai_clients", return_value=(MagicMock(), MagicMock(), config)), \
            patch.object(graphiti_tool.Config, "AZURE_FLAG", True):
        tool = graphiti_tool.MemoryTool.__new__(graphiti_tool.MemoryTool)
        tool.graphiti_client = graphiti_tool.create_graphiti_client(driver)
    tool.memory_enabled, tool.graph_id = True, "db"

    with patch("graphiti_core.graphiti.search", AsyncMock(return_value=SearchResults())) as search:
        asyncio.run(tool.retrieve_similar_queries("q"))
        asyncio.run(tool.search_database_facts("q"))

    configs = [call.args[3] for call in search.call_args_list]
    assert len(configs) == 2
    rankers = [part.reranker.value for c in configs
               for part in (c.edge_config, c.node_config, c.episode_config, c.community_config) if part]
    assert rankers == ["reciprocal_rank_fusion", "node_distance"]
