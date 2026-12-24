"""The refresh that follows a schema-changing query, against a real FalkorDB.

When a chat query changes the schema (``CREATE``, ``ALTER``, ``DROP`` ...),
``text2sql`` calls ``loader.refresh_graph_schema`` to rebuild the database's
graph. Up to 0.4.0 the Postgres and MySQL loaders deleted the graph, then
``await``-ed their ``load`` -- an async generator, so that raised ``TypeError``
and the database vanished from QueryWeaver until it was connected again. The
reload also re-derived the graph's name by cutting ``graph_id`` at its last
underscore, so a database called ``user_db`` would have been reloaded into
``<user>_user_user_db``.

These tests refresh through every loader and through the confirmed-query path,
and look at the graph that is left. Introspection and the provider calls are
stubbed; the graph writes are real.
"""

import os
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import psycopg2
import pymysql
import pytest
from falkordb.asyncio import FalkorDB

# Through api.core.pipeline first, for the import order test_loader_contract
# describes.
from api.core.pipeline import MySQLLoader, PostgresLoader
from api.core import text2sql
from api.graph import get_user_rules, set_user_rules
from api.loaders import graph_loader
from api.loaders.snowflake_loader import SnowflakeLoader

pytestmark = [pytest.mark.integration]

VECTOR_SIZE = 4

LOADERS = [
    pytest.param(PostgresLoader, "api.loaders.postgres_loader", "postgresql://u:p@h:5432/{db}",
                 psycopg2.OperationalError("connection refused"), id="postgres"),
    pytest.param(MySQLLoader, "api.loaders.mysql_loader", "mysql://u:p@h:3306/{db}",
                 pymysql.err.OperationalError(2003, "connection refused"), id="mysql"),
    pytest.param(SnowflakeLoader, "api.loaders.snowflake_loader",
                 "snowflake://u:p@acct/{db}/PUBLIC?warehouse=wh",
                 RuntimeError("connection refused"), id="snowflake"),
]


async def _vector_size():
    return VECTOR_SIZE


async def _embed(texts):
    count = len(texts) if isinstance(texts, list) else 1
    return [[0.1] * VECTOR_SIZE] * count


def _table(*columns):
    return {
        "description": "A table",
        "columns": {
            name: {"type": "text", "null": "YES", "key": "NONE", "description": f"Column {name}"}
            for name in columns
        },
        "foreign_keys": [],
        "col_descriptions": [f"Column {name}" for name in columns],
    }


class _Schema:
    """What introspection finds: set ``tables``, or ``error`` to make it fail."""

    def __init__(self):
        self.tables: dict = {}
        self.error: Exception | None = None

    async def introspect(self, *_args, **_kwargs):
        if self.error is not None:
            raise self.error
        return dict(self.tables), {}


@pytest.fixture(name="client")
async def _client():
    """Its own client, for the reason given in test_email_verification_graph."""
    url = os.getenv("FALKORDB_URL")
    client = FalkorDB.from_url(url) if url else FalkorDB(host="localhost", port=6379)
    try:
        yield client
    finally:
        await client.connection.aclose()


@pytest.fixture(name="user_id")
async def _user_id(client):
    """A user of its own; every graph it ends up with is removed afterwards."""
    user_id = f"refresh{uuid.uuid4().hex}"
    yield user_id
    for name in await client.list_graphs():
        if name.startswith(f"{user_id}_"):
            await client.select_graph(name).delete()


@pytest.fixture(autouse=True)
def _no_providers():
    with patch.object(graph_loader, "vector_size_off_loop", _vector_size), \
         patch.object(graph_loader, "embed_off_loop", _embed), \
         patch.object(graph_loader, "create_combined_description", lambda _entities: None), \
         patch.object(graph_loader, "generate_db_description", lambda **_kw: "A database"):
        yield


@pytest.fixture(name="schema")
def _schema():
    """Introspection, as every loader reaches it, answered by a ``_Schema``."""
    schema = _Schema()
    with patch("api.loaders.postgres_loader.run_introspection", schema.introspect), \
         patch("api.loaders.mysql_loader.run_introspection", schema.introspect), \
         patch("api.loaders.snowflake_loader.run_introspection", schema.introspect):
        yield schema


async def _connect(loader, user_id, url, client):
    """Connect as ``schema_loader`` does, failing the test if the load does."""
    progress = [step async for step in loader.load(user_id, url, db=client)]
    assert progress[-1][0], progress


async def _graphs_of(client, user_id):
    return sorted(name for name in await client.list_graphs() if name.startswith(f"{user_id}_"))


async def _tables(client, graph_id):
    result = await client.select_graph(graph_id).query("MATCH (t:Table) RETURN t.name")
    return sorted(row[0] for row in result.result_set)


async def _columns(client, graph_id, table):
    result = await client.select_graph(graph_id).query(
        "MATCH (c:Column)-[:BELONGS_TO]->(:Table {name: $table}) RETURN c.name", {"table": table}
    )
    return sorted(row[0] for row in result.result_set)


@pytest.mark.parametrize("loader, module, url_template, driver_error", LOADERS)
async def test_a_refresh_rebuilds_the_graph(
    loader, module, url_template, driver_error, client, user_id, schema,
):  # pylint: disable=unused-argument,too-many-arguments,too-many-positional-arguments
    """The refreshed graph has the new structure and still the user's rules."""
    url = url_template.format(db="sales")
    graph_id = f"{user_id}_sales"
    schema.tables = {"orders": _table("id")}
    await _connect(loader, user_id, url, client)
    await set_user_rules(graph_id, "Always filter by tenant_id.", db=client)

    schema.tables = {"orders": _table("id", "total"), "customers": _table("id", "name")}
    success, _message = await loader.refresh_graph_schema(graph_id, url, db=client)

    assert success
    assert await _tables(client, graph_id) == ["customers", "orders"]
    assert await _columns(client, graph_id, "orders") == ["id", "total"]
    assert await get_user_rules(graph_id, db=client) == "Always filter by tenant_id."
    assert await _graphs_of(client, user_id) == [graph_id]


@pytest.mark.parametrize("loader, module, url_template, driver_error", LOADERS)
async def test_a_refresh_keeps_a_database_name_with_underscores(
    loader, module, url_template, driver_error, client, user_id, schema,
):  # pylint: disable=unused-argument,too-many-arguments,too-many-positional-arguments
    """``user_db`` is refreshed in place, not reloaded as ``<user>_user_user_db``."""
    url = url_template.format(db="user_db")
    graph_id = f"{user_id}_user_db"
    schema.tables = {"orders": _table("id")}
    await _connect(loader, user_id, url, client)

    schema.tables = {"orders": _table("id"), "customers": _table("id")}
    success, _message = await loader.refresh_graph_schema(graph_id, url, db=client)

    assert success
    assert await _graphs_of(client, user_id) == [graph_id]
    assert await _tables(client, graph_id) == ["customers", "orders"]


@pytest.mark.parametrize("loader, module, url_template, driver_error", LOADERS)
async def test_a_failed_refresh_keeps_the_old_graph(
    loader, module, url_template, driver_error, client, user_id, schema,
):  # pylint: disable=unused-argument,too-many-arguments,too-many-positional-arguments
    """A reload that cannot reach the database leaves the graph it would replace."""
    url = url_template.format(db="sales")
    graph_id = f"{user_id}_sales"
    schema.tables = {"orders": _table("id", "total")}
    await _connect(loader, user_id, url, client)

    schema.error = driver_error
    success, message = await loader.refresh_graph_schema(graph_id, url, db=client)

    assert not success
    assert "connection refused" not in message, "driver errors are logged, not shown"
    assert await _graphs_of(client, user_id) == [graph_id]
    assert await _tables(client, graph_id) == ["orders"]
    assert await _columns(client, graph_id, "orders") == ["id", "total"]


async def test_a_refresh_whose_embeddings_fail_keeps_the_old_graph(client, user_id, schema):
    """The provider can fail after introspection; the old graph is still there."""
    url = "postgresql://u:p@h:5432/sales"
    graph_id = f"{user_id}_sales"
    schema.tables = {"orders": _table("id", "total")}
    await _connect(PostgresLoader, user_id, url, client)

    async def rate_limited(_texts):
        raise RuntimeError("rate limited")

    schema.tables = {"orders": _table("id"), "customers": _table("id")}
    with patch.object(graph_loader, "embed_off_loop", rate_limited):
        success, _message = await PostgresLoader.refresh_graph_schema(graph_id, url, db=client)

    assert not success
    assert await _tables(client, graph_id) == ["orders"]
    assert await _columns(client, graph_id, "orders") == ["id", "total"]


def _confirmed(sql):
    return SimpleNamespace(confirmation="CONFIRM", sql_query=sql, chat=["add a customers table"])


async def _run_confirmed(user_id, database, sql, client):
    events = []
    with patch.object(PostgresLoader, "execute_sql_query", lambda _sql, _url: []), \
         patch.object(text2sql, "format_ai_response", lambda **_kw: "Done."):
        async for event in text2sql.run_confirmed(user_id, database, _confirmed(sql), db=client):
            if isinstance(event, dict):
                events.append(event)
    return [event for event in events if event.get("type") == "schema_refresh"]


async def test_a_confirmed_ddl_query_refreshes_the_graph(client, user_id, schema):
    """Through ``text2sql``: a confirmed CREATE TABLE ends with the table in the graph."""
    url = "postgresql://u:p@h:5432/user_db"
    graph_id = f"{user_id}_user_db"
    schema.tables = {"orders": _table("id")}
    await _connect(PostgresLoader, user_id, url, client)

    schema.tables = {"orders": _table("id"), "customers": _table("id", "name")}
    refreshes = await _run_confirmed(
        user_id, "user_db", "CREATE TABLE customers (id int, name text)", client
    )

    assert [event["refresh_status"] for event in refreshes] == ["success"]
    assert await _graphs_of(client, user_id) == [graph_id]
    assert await _tables(client, graph_id) == ["customers", "orders"]


async def test_a_confirmed_ddl_query_whose_refresh_fails_keeps_the_graph(client, user_id, schema):
    """Through ``text2sql``: the failure is reported and the old graph stays usable."""
    url = "postgresql://u:p@h:5432/user_db"
    graph_id = f"{user_id}_user_db"
    schema.tables = {"orders": _table("id")}
    await _connect(PostgresLoader, user_id, url, client)

    schema.error = psycopg2.OperationalError("connection refused")
    refreshes = await _run_confirmed(
        user_id, "user_db", "CREATE TABLE customers (id int, name text)", client
    )

    assert [event["refresh_status"] for event in refreshes] == ["failed"]
    assert await _graphs_of(client, user_id) == [graph_id]
    assert await _tables(client, graph_id) == ["orders"]
