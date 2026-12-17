"""LLM provider and model selection from the environment."""

from types import SimpleNamespace

import pytest

from api.config import _resolve_llm

AZURE_DEFAULTS = ("azure", "azure/gpt-4.1", "azure/text-embedding-ada-002")


@pytest.mark.unit
@pytest.mark.parametrize("env, provider", [
    ({}, "azure"),
    ({"AZURE_API_KEY": "k"}, "azure"),
    ({"OPENAI_API_KEY": ""}, "azure"),
    ({"COHERE_API_KEY": "k"}, "cohere"),
    ({"ORCAROUTER_API_KEY": "k"}, "orcarouter"),
    ({"ORCAROUTER_API_KEY": "k", "COHERE_API_KEY": "k"}, "cohere"),
    ({"ORCAROUTER_API_KEY": "", "AZURE_API_KEY": "k"}, "azure"),
    ({"COHERE_API_KEY": "k", "ANTHROPIC_API_KEY": "k", "VOYAGE_API_KEY": "k"}, "anthropic"),
    ({"ANTHROPIC_API_KEY": "k", "GEMINI_API_KEY": "k"}, "gemini"),
    ({"GEMINI_API_KEY": "k", "OPENAI_API_KEY": "k"}, "openai"),
    ({"OPENAI_API_KEY": "k", "OLLAMA_MODEL": "llama3.1"}, "ollama"),
])
def test_provider_priority(env, provider):
    assert _resolve_llm(env)[0] == provider


@pytest.mark.unit
@pytest.mark.parametrize("env, expected", [
    ({}, AZURE_DEFAULTS),
    ({"AZURE_MODEL": "m", "AZURE_EMBEDDING_MODEL": "e"}, ("azure", "azure/m", "azure/e")),
    ({"OPENAI_API_KEY": "k"}, ("openai", "openai/gpt-4.1", "openai/text-embedding-ada-002")),
    ({"OPENAI_API_KEY": "k", "OPENAI_MODEL": "m", "OPENAI_EMBEDDING_MODEL": "e"}, ("openai", "openai/m", "openai/e")),
    ({"GEMINI_API_KEY": "k"}, ("gemini", "gemini/gemini-3-pro-preview", "gemini/gemini-embedding-001")),
    ({"GEMINI_API_KEY": "k", "GEMINI_MODEL": "m", "GEMINI_EMBEDDING_MODEL": "e"}, ("gemini", "gemini/m", "gemini/e")),
    ({"ANTHROPIC_API_KEY": "k", "VOYAGE_API_KEY": "k"},
     ("anthropic", "anthropic/claude-sonnet-4-5-20250929", "voyage/voyage-3")),
    ({"ANTHROPIC_API_KEY": "k", "VOYAGE_API_KEY": "k", "ANTHROPIC_MODEL": "m"},
     ("anthropic", "anthropic/m", "voyage/voyage-3")),
    ({"COHERE_API_KEY": "k"}, ("cohere", "cohere/command-a-03-2025", "cohere/embed-v4.0")),
    ({"COHERE_API_KEY": "k", "COHERE_MODEL": "m", "COHERE_EMBEDDING_MODEL": "e"}, ("cohere", "cohere/m", "cohere/e")),
    ({"ORCAROUTER_API_KEY": "k"},
     ("orcarouter", "orcarouter/openai/gpt-4o-mini", "orcarouter/openai/text-embedding-3-small")),
    ({"ORCAROUTER_API_KEY": "k", "ORCAROUTER_MODEL": "anthropic/model",
      "ORCAROUTER_EMBEDDING_MODEL": "openai/embed"},
     ("orcarouter", "orcarouter/anthropic/model", "orcarouter/openai/embed")),
    ({"OLLAMA_MODEL": "llama3.1"}, ("ollama", "ollama/llama3.1", "ollama/nomic-embed-text")),
    ({"OLLAMA_MODEL": "llama3.1", "OLLAMA_EMBEDDING_MODEL": "e"}, ("ollama", "ollama/llama3.1", "ollama/e")),
])
def test_defaults_and_provider_overrides(env, expected):
    assert _resolve_llm(env) == expected


@pytest.mark.unit
@pytest.mark.parametrize("env, expected", [
    ({"AZURE_MODEL": "", "AZURE_EMBEDDING_MODEL": ""}, AZURE_DEFAULTS),
    ({"COMPLETION_MODEL": "", "EMBEDDING_MODEL": ""}, AZURE_DEFAULTS),
    ({"COHERE_API_KEY": "k", "COHERE_MODEL": "", "COHERE_EMBEDDING_MODEL": ""},
     ("cohere", "cohere/command-a-03-2025", "cohere/embed-v4.0")),
])
def test_empty_values_fall_back_to_defaults(env, expected):
    assert _resolve_llm(env) == expected


@pytest.mark.unit
def test_completion_and_embedding_model_win():
    env = {
        "AZURE_MODEL": "ignored", "AZURE_EMBEDDING_MODEL": "ignored",
        "COMPLETION_MODEL": "azure/chosen", "EMBEDDING_MODEL": "azure/chosen-embedder",
    }
    assert _resolve_llm(env) == ("azure", "azure/chosen", "azure/chosen-embedder")


@pytest.mark.unit
def test_prefixed_name_is_not_prefixed_again():
    env = {"AZURE_MODEL": "azure/m", "AZURE_EMBEDDING_MODEL": "azure/e"}
    assert _resolve_llm(env) == ("azure", "azure/m", "azure/e")


@pytest.mark.unit
def test_orcarouter_completion_and_batch_routing(monkeypatch):
    import api.agents.utils as agent_utils
    from api.core.pipeline import validate_custom_model

    monkeypatch.setenv("ORCAROUTER_API_KEY", "orca-key")
    monkeypatch.setattr(agent_utils.Config, "COMPLETION_MODEL", "orcarouter/openai/gpt-4o-mini")
    calls = []

    def fake_completion(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    def fake_batch(**kwargs):
        calls.append(kwargs)
        return [SimpleNamespace()]

    monkeypatch.setattr(agent_utils, "completion", fake_completion)
    monkeypatch.setattr(agent_utils, "batch_completion", fake_batch)
    validate_custom_model("orcarouter/anthropic/model")
    assert agent_utils.run_completion([{"role": "user", "content": "hi"}]) == "ok"
    agent_utils.run_batch_completion([[{"role": "user", "content": "hi"}]],
                                     model="orcarouter/anthropic/model")
    for call, model in zip(calls, ("openai/openai/gpt-4o-mini", "openai/anthropic/model")):
        assert call["model"] == model
        assert call["api_base"] == "https://api.orcarouter.ai/v1"
        assert call["api_key"] == "orca-key"


@pytest.mark.unit
def test_orcarouter_embedding_routing(monkeypatch):
    import api.config as config

    monkeypatch.setenv("ORCAROUTER_API_KEY", "orca-key")
    calls = []

    def fake_embedding(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(data=[{"embedding": [0.1, 0.2]}])

    monkeypatch.setattr(config, "embedding", fake_embedding)
    model = config.EmbeddingsModel("orcarouter/openai/text-embedding-3-small")
    assert model.embed("hello") == [[0.1, 0.2]]
    assert model.get_vector_size() == 2
    for call in calls:
        assert call["model"] == "openai/openai/text-embedding-3-small"
        assert call["api_base"] == "https://api.orcarouter.ai/v1"
        assert call["api_key"] == "orca-key"


@pytest.mark.unit
def test_orcarouter_custom_key_and_other_provider_isolation(monkeypatch):
    import api.agents.utils as agent_utils

    monkeypatch.setenv("ORCAROUTER_API_KEY", "orca-key")
    calls = []

    def fake_completion(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    monkeypatch.setattr(agent_utils, "completion", fake_completion)
    agent_utils.run_completion([], custom_model="orcarouter/openai/model", custom_api_key="custom-key")
    agent_utils.run_completion([], custom_model="openai/model")
    assert calls[0]["api_key"] == "custom-key"
    assert "api_base" not in calls[1]
    assert "api_key" not in calls[1]


@pytest.mark.unit
def test_orcarouter_missing_key_fails_before_request(monkeypatch):
    import api.agents.utils as agent_utils

    monkeypatch.delenv("ORCAROUTER_API_KEY", raising=False)
    with pytest.raises(ValueError, match="ORCAROUTER_API_KEY"):
        agent_utils.run_completion([], custom_model="orcarouter/openai/model")


@pytest.mark.unit
def test_orcarouter_litellm_wire_request(monkeypatch):
    import json
    import httpx
    import api.agents.utils as agent_utils

    monkeypatch.setenv("ORCAROUTER_API_KEY", "orca-key")
    requests = []

    def fake_send(_client, request, **_kwargs):
        requests.append(request)
        return httpx.Response(200, request=request, json={
            "id": "test", "object": "chat.completion", "created": 0,
            "model": "openai/gpt-4o-mini",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
        })

    monkeypatch.setattr(httpx.Client, "send", fake_send)
    assert agent_utils.run_completion(
        [{"role": "user", "content": "hi"}], custom_model="orcarouter/openai/gpt-4o-mini"
    ) == "ok"
    assert str(requests[0].url) == "https://api.orcarouter.ai/v1/chat/completions"
    assert requests[0].headers["authorization"] == "Bearer " + "orca-key"
    assert json.loads(requests[0].content)["model"] == "openai/gpt-4o-mini"


@pytest.mark.unit
def test_orcarouter_litellm_embedding_wire_request(monkeypatch):
    import json
    import httpx
    from api.config import EmbeddingsModel

    monkeypatch.setenv("ORCAROUTER_API_KEY", "orca-key")
    requests = []

    def fake_send(_client, request, **_kwargs):
        requests.append(request)
        return httpx.Response(200, request=request, json={
            "object": "list", "model": "openai/text-embedding-3-small",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
            "usage": {"prompt_tokens": 1, "total_tokens": 1},
        })

    monkeypatch.setattr(httpx.Client, "send", fake_send)
    model = EmbeddingsModel("orcarouter/openai/text-embedding-3-small")
    assert model.embed("hello") == [[0.1, 0.2]]
    assert str(requests[0].url) == "https://api.orcarouter.ai/v1/embeddings"
    assert requests[0].headers["authorization"] == "Bearer " + "orca-key"
    assert json.loads(requests[0].content)["model"] == "openai/text-embedding-3-small"


@pytest.mark.unit
@pytest.mark.parametrize("env, embedding", [
    ({"VOYAGE_API_KEY": "k"}, "voyage/voyage-3"),
    ({"EMBEDDING_MODEL": "voyage/voyage-3-large"}, "voyage/voyage-3-large"),
    ({"VOYAGE_API_KEY": "k", "EMBEDDING_MODEL": "openai/x"}, "openai/x"),
])
def test_anthropic_embeddings(env, embedding):
    assert _resolve_llm({"ANTHROPIC_API_KEY": "k", **env})[2] == embedding


@pytest.mark.unit
def test_anthropic_without_embeddings_fails():
    with pytest.raises(ValueError, match="ANTHROPIC_API_KEY is set, but Anthropic has no native embeddings"):
        _resolve_llm({"ANTHROPIC_API_KEY": "k"})


@pytest.mark.unit
def test_graphiti_azure_uses_the_configured_deployment(monkeypatch):
    from api.memory import graphiti_tool
    monkeypatch.setattr(graphiti_tool.Config, "COMPLETION_MODEL", "azure/my-deploy")
    monkeypatch.setenv("MODEL_NAME", "unused")  # so teardown restores MODEL_NAME, which AzureOpenAIConfig overwrites
    assert graphiti_tool.AzureOpenAIConfig().llm_deployment == "my-deploy"
