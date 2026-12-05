"""Saved connection URLs are encrypted at rest.

Connecting a database saves its URL -- password included -- on the graph's
``Database`` node. These tests pin down that the URL is sealed with
``CONNECTION_ENCRYPTION_KEY`` before it is written, opened when it is read,
that old plaintext URLs keep working and get re-encrypted, and that a
deployment that cannot store the URL safely refuses before doing any work.
"""

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api.core.pipeline import MESSAGE_DELIMITER
from api.core.schema_loader import load_database, load_database_sync
from api.core.text2sql import (
    ChatRequest,
    _emit_schema_refresh,
    _Final,
    refresh_database_schema,
    refresh_schema_for_sdk,
    run_query,
)
from api.graph import get_db_description
from api.helpers.stored_connection import (
    KEY_ENV_VAR,
    SEALED_PREFIX,
    StoredConnectionError,
    is_sealed,
    open_connection_url,
    resealed_if_legacy,
    seal_connection_url,
    storage_problem,
)
from api.loaders.graph_loader import load_to_graph

URL = "postgresql://alice:s3cr3t-pa55@db.example.com:5432/sales"
KEY = "k" * 44
OTHER_KEY = "z" * 44


@pytest.fixture(name="with_key")
def _with_key(monkeypatch):
    monkeypatch.setenv(KEY_ENV_VAR, KEY)
    monkeypatch.delenv("APP_ENV", raising=False)


@pytest.fixture(name="no_key_prod")
def _no_key_prod(monkeypatch):
    monkeypatch.delenv(KEY_ENV_VAR, raising=False)
    monkeypatch.setenv("APP_ENV", "production")


@pytest.fixture(name="no_key_dev")
def _no_key_dev(monkeypatch):
    monkeypatch.delenv(KEY_ENV_VAR, raising=False)
    monkeypatch.setenv("APP_ENV", "development")


class FakeGraph:
    """Records queries; answers the ``Database`` read with *rows*."""

    def __init__(self, rows=None, fail_writes=False):
        self.rows = rows or []
        self.fail_writes = fail_writes
        self.calls = []

    async def query(self, cypher, params=None):
        """Record the call and answer reads with the configured rows."""
        self.calls.append((cypher, params or {}))
        if "SET d.url" in cypher and self.fail_writes:
            raise ConnectionError("graph went away")
        if "RETURN d.description, d.url" in cypher:
            return SimpleNamespace(result_set=self.rows)
        return SimpleNamespace(result_set=[])

    def writes(self):
        """The url re-encryption writes issued so far."""
        return [c for c in self.calls if "SET d.url" in c[0]]


def fake_db(graph):
    """A FalkorDB stand-in whose every graph is *graph*."""
    return SimpleNamespace(select_graph=lambda _name: graph)


def _stream_messages(chunks):
    return [json.loads(chunk.split(MESSAGE_DELIMITER)[0]) for chunk in chunks]


# ---------------------------------------------------------------------------
# The helper
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("with_key")
def test_seal_round_trip_hides_the_password():
    sealed = seal_connection_url(URL)

    assert sealed.startswith(SEALED_PREFIX)
    assert "s3cr3t-pa55" not in sealed
    assert "alice" not in sealed
    assert is_sealed(sealed)
    assert open_connection_url(sealed) == URL


@pytest.mark.usefixtures("with_key")
def test_each_seal_is_different_but_opens_the_same():
    assert seal_connection_url(URL) != seal_connection_url(URL)


@pytest.mark.usefixtures("with_key")
def test_plaintext_values_open_unchanged_with_a_key():
    assert open_connection_url(URL) == URL


@pytest.mark.usefixtures("no_key_prod")
def test_plaintext_values_open_unchanged_without_a_key():
    # Connections saved before the upgrade keep answering questions.
    assert open_connection_url(URL) == URL


@pytest.mark.usefixtures("no_key_dev")
def test_no_key_in_development_stores_plaintext_and_warns(caplog):
    assert storage_problem() is None
    with caplog.at_level(logging.WARNING):
        assert seal_connection_url(URL) == URL
    assert KEY_ENV_VAR in caplog.text
    assert "s3cr3t-pa55" not in caplog.text


@pytest.mark.usefixtures("no_key_prod")
def test_no_key_outside_development_refuses():
    problem = storage_problem()
    assert problem is not None and KEY_ENV_VAR in problem
    with pytest.raises(StoredConnectionError, match=KEY_ENV_VAR):
        seal_connection_url(URL)


def test_no_key_and_no_app_env_refuses(monkeypatch):
    monkeypatch.delenv(KEY_ENV_VAR, raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    assert storage_problem() is not None


def test_short_key_is_refused(monkeypatch):
    monkeypatch.setenv(KEY_ENV_VAR, "too-short")
    monkeypatch.setenv("APP_ENV", "development")
    problem = storage_problem()
    assert problem is not None and "32" in problem
    with pytest.raises(StoredConnectionError, match="shorter than"):
        seal_connection_url(URL)


def test_wrong_key_gives_a_clear_error(monkeypatch):
    monkeypatch.setenv(KEY_ENV_VAR, KEY)
    sealed = seal_connection_url(URL)
    monkeypatch.setenv(KEY_ENV_VAR, OTHER_KEY)

    with pytest.raises(StoredConnectionError, match="could not be decrypted") as info:
        open_connection_url(sealed)
    assert "s3cr3t-pa55" not in str(info.value)


def test_encrypted_value_without_a_key_gives_a_clear_error(monkeypatch):
    monkeypatch.setenv(KEY_ENV_VAR, KEY)
    sealed = seal_connection_url(URL)
    monkeypatch.delenv(KEY_ENV_VAR)
    monkeypatch.setenv("APP_ENV", "development")

    with pytest.raises(StoredConnectionError, match="is not set"):
        open_connection_url(sealed)


@pytest.mark.usefixtures("with_key")
def test_tampered_value_gives_a_clear_error():
    sealed = seal_connection_url(URL)
    tampered = sealed[:-6] + ("A" if sealed[-6] != "A" else "B") + sealed[-5:]
    with pytest.raises(StoredConnectionError, match="could not be decrypted"):
        open_connection_url(tampered)


@pytest.mark.usefixtures("with_key")
def test_resealed_if_legacy_only_touches_plaintext():
    sealed = resealed_if_legacy(URL)
    assert sealed is not None and open_connection_url(sealed) == URL
    assert resealed_if_legacy(sealed) is None
    assert resealed_if_legacy("") is None
    assert resealed_if_legacy(None) is None


@pytest.mark.usefixtures("no_key_dev")
def test_resealed_if_legacy_needs_a_key():
    assert resealed_if_legacy(URL) is None


# ---------------------------------------------------------------------------
# Reading: get_db_description
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("with_key")
async def test_read_decrypts_and_does_not_rewrite_a_sealed_url():
    graph = FakeGraph(rows=[["Sales data", seal_connection_url(URL)]])

    description, db_url = await get_db_description("g", db=fake_db(graph))

    assert (description, db_url) == ("Sales data", URL)
    assert not graph.writes()


@pytest.mark.usefixtures("with_key")
async def test_read_reencrypts_a_legacy_plaintext_url():
    graph = FakeGraph(rows=[["Sales data", URL]])

    _, db_url = await get_db_description("g", db=fake_db(graph))

    assert db_url == URL
    (cypher, params), = graph.writes()
    assert "WHERE d.url = $old" in cypher
    assert params["old"] == URL
    assert is_sealed(params["sealed"])
    assert open_connection_url(params["sealed"]) == URL


@pytest.mark.usefixtures("no_key_prod")
async def test_read_leaves_plaintext_alone_without_a_key():
    graph = FakeGraph(rows=[["Sales data", URL]])

    _, db_url = await get_db_description("g", db=fake_db(graph))

    assert db_url == URL
    assert not graph.writes()


@pytest.mark.usefixtures("with_key")
async def test_failed_migration_does_not_fail_the_read(caplog):
    graph = FakeGraph(rows=[["Sales data", URL]], fail_writes=True)

    with caplog.at_level(logging.WARNING):
        _, db_url = await get_db_description("g", db=fake_db(graph))

    assert db_url == URL
    assert "Could not encrypt" in caplog.text
    assert "s3cr3t-pa55" not in caplog.text


async def test_read_of_sealed_url_with_wrong_key_raises(monkeypatch):
    monkeypatch.setenv(KEY_ENV_VAR, KEY)
    graph = FakeGraph(rows=[["Sales data", seal_connection_url(URL)]])
    monkeypatch.setenv(KEY_ENV_VAR, OTHER_KEY)

    with pytest.raises(StoredConnectionError):
        await get_db_description("g", db=fake_db(graph))


@pytest.mark.usefixtures("with_key")
async def test_read_without_a_database_node_keeps_the_old_defaults():
    graph = FakeGraph(rows=[])

    _, db_url = await get_db_description("g", db=fake_db(graph))

    assert db_url == "No URL available for this database."


# ---------------------------------------------------------------------------
# Writing: load_to_graph
# ---------------------------------------------------------------------------


def _loader_patches():
    return (
        patch("api.loaders.graph_loader.vector_size_off_loop", AsyncMock(return_value=3)),
        patch("api.loaders.graph_loader.create_combined_description", MagicMock()),
        patch("api.loaders.graph_loader.generate_db_description",
              MagicMock(return_value="A sales database")),
        patch("api.loaders.graph_loader.embed_off_loop", AsyncMock(return_value=[[0.0]])),
    )


@pytest.mark.usefixtures("with_key")
async def test_load_to_graph_stores_the_url_sealed():
    graph = FakeGraph()
    p1, p2, p3, p4 = _loader_patches()
    with p1, p2, p3, p4:
        await load_to_graph("g", {}, {}, db_name="sales", db_url=URL, db=fake_db(graph))

    (_, params), = [c for c in graph.calls if "CREATE (d:Database" in c[0]]
    assert is_sealed(params["url"])
    assert open_connection_url(params["url"]) == URL
    assert all("s3cr3t-pa55" not in json.dumps(p) for _, p in graph.calls)


@pytest.mark.usefixtures("no_key_prod")
async def test_load_to_graph_refuses_before_any_work():
    graph = FakeGraph()
    p1, p2, p3, p4 = _loader_patches()
    with p1 as size, p2 as describe, p3, p4:
        with pytest.raises(StoredConnectionError):
            await load_to_graph("g", {}, {}, db_name="sales", db_url=URL, db=fake_db(graph))

    assert not graph.calls
    size.assert_not_called()
    describe.assert_not_called()


# ---------------------------------------------------------------------------
# Prechecks: connect (stream and SDK) and refresh after DDL
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("no_key_prod")
async def test_connect_stream_refuses_before_loading():
    with patch("api.core.schema_loader._step_attempt_load") as attempt:
        chunks = [chunk async for chunk in await load_database(URL, "user1")]

    messages = _stream_messages(chunks)
    assert messages[-1]["type"] == "error"
    assert KEY_ENV_VAR in messages[-1]["message"]
    attempt.assert_not_called()


@pytest.mark.usefixtures("no_key_prod")
async def test_connect_sync_refuses_before_loading():
    with patch("api.core.pipeline.PostgresLoader.load") as load:
        result = await load_database_sync(URL, "user1")

    assert result.success is False
    assert KEY_ENV_VAR in result.message
    load.assert_not_called()


@pytest.mark.usefixtures("no_key_prod")
async def test_ddl_refresh_keeps_the_graph_when_the_url_cannot_be_saved():
    loader = MagicMock()
    loader.refresh_graph_schema = AsyncMock(return_value=(True, "ok"))

    events = [e async for e in _emit_schema_refresh(loader, "g", URL, "ALTER")]

    loader.refresh_graph_schema.assert_not_called()
    assert events[-1]["type"] == "schema_refresh"
    assert events[-1]["refresh_status"] == "failed"
    assert KEY_ENV_VAR in events[-1]["message"]


@pytest.mark.usefixtures("with_key")
async def test_ddl_refresh_runs_when_the_url_can_be_saved():
    loader = MagicMock()
    loader.refresh_graph_schema = AsyncMock(return_value=(True, "ok"))

    events = [e async for e in _emit_schema_refresh(loader, "g", URL, "ALTER")]

    loader.refresh_graph_schema.assert_awaited_once()
    assert events[-1]["refresh_status"] == "success"


# ---------------------------------------------------------------------------
# An unreadable saved connection is reported, not a generic internal error
# ---------------------------------------------------------------------------

_UNREADABLE = StoredConnectionError("saved connection could not be decrypted")


async def test_query_reports_an_unreadable_connection():
    with patch("api.core.text2sql.get_db_description",
               AsyncMock(side_effect=_UNREADABLE)):
        events = [e async for e in run_query("user1", "sales", ChatRequest(chat=["hi"]))]

    error = next(e for e in events if isinstance(e, dict) and e.get("type") == "error")
    assert error["message"] == str(_UNREADABLE)
    assert error["final_response"] is True
    final = events[-1]
    assert isinstance(final, _Final)
    assert final.value.error_message == str(_UNREADABLE)


async def test_sdk_refresh_reports_an_unreadable_connection():
    with patch("api.core.text2sql.get_db_description",
               AsyncMock(side_effect=_UNREADABLE)):
        result = await refresh_schema_for_sdk("user1", "sales")

    assert result.success is False
    assert result.message == str(_UNREADABLE)


async def test_manual_refresh_propagates_an_unreadable_connection():
    with patch("api.core.text2sql.get_db_description",
               AsyncMock(side_effect=_UNREADABLE)):
        with pytest.raises(StoredConnectionError):
            await refresh_database_schema("user1", "sales")
