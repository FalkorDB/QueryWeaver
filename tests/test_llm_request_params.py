"""The request each default model actually receives, as LiteLLM builds it.

The provider call is captured and handed to LiteLLM's own request builder, so
these fail if a default model would reject what the agents send.
"""

from unittest.mock import MagicMock, patch

import litellm
import pytest
from litellm.types.utils import CallTypes
from litellm.utils import return_raw_request

from api.agents.analysis_agent import AnalysisAgent
from api.agents.utils import run_completion
from api.config import _FALLBACK, _PROVIDERS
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
    reply.choices[0].message.content = '{"sql_query": "", "ambiguities": "", "missing_information": ""}'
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


@pytest.mark.unit
def test_writing_sql_gets_more_effort_than_other_steps():
    analysis = _captured(lambda: AnalysisAgent([], [], None, "openai/m").get_analysis("q", [], "db"))
    # Pinned: this one reads the configured default, which may be an Ollama model.
    with patch("api.utils.Config.COMPLETION_MODEL", DEFAULTS["openai"]):
        description = _captured(lambda: generate_db_description("db", ["t"]))
    assert (analysis["reasoning_effort"], description["reasoning_effort"]) == ("medium", "low")


@pytest.mark.unit
@pytest.mark.parametrize("model", DEFAULTS.values())
def test_descriptions_leave_room_for_text_after_thinking(model):
    """Thinking counts against the limit, so it must never be able to use it all."""
    with patch("api.utils.Config.COMPLETION_MODEL", model):
        kwargs = _captured(
            lambda: create_combined_description({"t": {"description": "", "columns": {}}}), "batch_completion")
    kwargs["messages"] = kwargs["messages"][0]
    thinking = _wire_body(kwargs).get("thinking", {}).get("token_budget", 0)
    assert kwargs["max_tokens"] - thinking >= 1000


@pytest.mark.unit
def test_litellm_is_not_reconfigured_for_the_host_application():
    assert not litellm.drop_params
