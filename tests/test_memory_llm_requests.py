"""The requests conversation memory makes through Graphiti's own LLM client.

Skipped without the ``memory`` or ``server`` extra, which install Graphiti.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import litellm
import pytest
from pydantic import BaseModel

from api.config import _FALLBACK

pytest.importorskip("graphiti_core")
# pylint: disable=wrong-import-position
from graphiti_core.driver.falkordb_driver import FalkorDriver
from graphiti_core.llm_client.config import ModelSize
from graphiti_core.prompts.models import Message
from graphiti_core.search.search_config import SearchResults

from api.memory import graphiti_tool


@pytest.mark.unit
@pytest.mark.parametrize("size", ModelSize)
@pytest.mark.parametrize("model, effort", [
    (_FALLBACK.completion, {"effort": "low"}),
    (f"{_FALLBACK.completion}-prod", {"effort": "low"}),
    ("gpt-5.4", {"effort": "none"}),  # Graphiti's own choice
    ("gpt-4.1", None),
])
def test_memory_asks_azure_for_an_effort_the_model_accepts(model, effort, size):
    """Graphiti has its own client, so ``compatible_args`` does not reach it.

    The main and small deployments differ, and each gets its own effort.
    """
    class Reply(BaseModel):
        """Minimal structured reply."""
        text: str

    azure = MagicMock()
    azure.responses.parse = AsyncMock(return_value=MagicMock(output_text='{"text": "ok"}'))
    other = "gpt-5.4" if model.startswith("gpt-6.2") else "gpt-6.2-sol"
    main, small = (other, model) if size is ModelSize.small else (model, other)
    config = MagicMock(llm_deployment=main, small_model_deployment=small, embedding_deployment="e")
    with patch.object(graphiti_tool, "get_azure_openai_clients", return_value=(azure, MagicMock(), config)), \
            patch.object(graphiti_tool.Config, "AZURE_FLAG", True), \
            patch.object(graphiti_tool, "Graphiti") as graphiti:
        graphiti_tool.create_graphiti_client(MagicMock())
    client = graphiti.call_args.kwargs["llm_client"]

    asyncio.run(client.generate_response(
        [Message(role="user", content="hi")], response_model=Reply, model_size=size))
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
