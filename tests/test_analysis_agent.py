"""Tests for selecting the corrected SQL from an analysis response."""

import json

import pytest

from api.agents import analysis_agent

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("literal", ["plain", "{", "}", 'quote " followed by {', "backslash \\", "line\nbreak"])
def test_analysis_uses_last_valid_sql(monkeypatch, literal):
    """Braces and escape sequences in a SQL literal are part of the JSON string."""
    corrected_sql = f"SELECT '{literal}'"
    first = {
        "is_sql_translatable": True,
        "sql_query": "SELECT 1",
        "ambiguities": [],
        "missing_information": [],
    }
    corrected = {**first, "sql_query": corrected_sql}
    response = "\n".join(map(json.dumps, (first, corrected)))
    monkeypatch.setattr(analysis_agent, "run_completion", lambda *args, **kwargs: response)

    agent = analysis_agent.AnalysisAgent([], None)
    analysis = agent.get_analysis("Return a literal", [], "")

    assert analysis["sql_query"] == corrected_sql


@pytest.mark.parametrize("separator", ["\n", "\r", " "])
@pytest.mark.parametrize("ending", ["", "\\"])
def test_analysis_recovers_after_unterminated_string(monkeypatch, separator, ending):
    """An unfinished draft must not swallow the next valid analysis object."""
    corrected = {
        "is_sql_translatable": True,
        "sql_query": "SELECT 2",
        "ambiguities": [],
        "missing_information": [],
    }
    response = '{"draft": "unfinished}' + ending + separator + json.dumps(corrected)
    monkeypatch.setattr(analysis_agent, "run_completion", lambda *args, **kwargs: response)

    agent = analysis_agent.AnalysisAgent([], None)
    analysis = agent.get_analysis("Return a literal", [], "")

    assert analysis["sql_query"] == "SELECT 2"


@pytest.mark.parametrize("suffix", ["", "\n"])
def test_analysis_prefers_recovered_correction_over_earlier_analysis(monkeypatch, suffix):
    """A malformed draft between valid objects must not hide the correction."""
    first = {
        "is_sql_translatable": True,
        "sql_query": "SELECT 1",
        "ambiguities": [],
        "missing_information": [],
    }
    corrected = {**first, "sql_query": "SELECT 2"}
    response = " ".join((json.dumps(first), '{"draft": "unfinished}', json.dumps(corrected))) + suffix
    monkeypatch.setattr(analysis_agent, "run_completion", lambda *args, **kwargs: response)

    agent = analysis_agent.AnalysisAgent([], None)
    analysis = agent.get_analysis("Return a literal", [], "")

    assert analysis["sql_query"] == "SELECT 2"


def test_analysis_ignores_incomplete_nested_draft(monkeypatch):
    """A nested partial analysis must not replace a complete analysis."""
    first = {
        "is_sql_translatable": True,
        "sql_query": "SELECT 1",
        "ambiguities": [],
        "missing_information": [],
    }
    response = (
        json.dumps(first)
        + '\n{"draft": {"is_sql_translatable": true, "sql_query": "SELECT 2"}'
    )
    monkeypatch.setattr(analysis_agent, "run_completion", lambda *args, **kwargs: response)

    agent = analysis_agent.AnalysisAgent([], None)
    analysis = agent.get_analysis("Return a literal", [], "")

    assert analysis["sql_query"] == "SELECT 1"
