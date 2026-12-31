"""Loading a schema replaces the graph it is loaded into, against a real FalkorDB.

A refresh -- from the UI or the SDK -- loads into the graph that is already
there. ``load_to_graph`` writes with ``CREATE`` and attaches columns with
``MATCH (t:Table {name: ...})``, so loading on top of an old graph doubled every
table and hung each new column on every table node of that name. Once schema
loading follows the session's search path, a refresh can find ``orders`` in a
different schema than the first load did; its columns then landed on the old
``orders`` node as well. These tests load twice and look at what is left.

The provider calls (embeddings, descriptions) are stubbed: what is checked is
the Cypher, which has to run against a real graph to mean anything.
"""

import os
import uuid
from unittest.mock import patch

import pytest
from falkordb.asyncio import FalkorDB
from redis.exceptions import ResponseError

from api.graph import get_user_rules, set_user_rules
from api.loaders import graph_loader

pytestmark = [pytest.mark.integration]

VECTOR_SIZE = 4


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


@pytest.fixture(name="client")
async def _client():
    """Its own client, for the reason given in test_email_verification_graph."""
    url = os.getenv("FALKORDB_URL")
    client = FalkorDB.from_url(url) if url else FalkorDB(host="localhost", port=6379)
    try:
        yield client
    finally:
        await client.connection.aclose()


@pytest.fixture(name="graph_id")
async def _graph_id(client):
    graph_id = f"test_reload_{uuid.uuid4().hex}"
    yield graph_id
    if graph_id in await client.list_graphs():
        await client.select_graph(graph_id).delete()


@pytest.fixture(autouse=True)
def _no_providers():
    with patch.object(graph_loader, "vector_size_off_loop", _vector_size), \
         patch.object(graph_loader, "embed_off_loop", _embed), \
         patch.object(graph_loader, "create_combined_description", lambda _entities: None), \
         patch.object(graph_loader, "generate_db_description", lambda **_kw: "A database"):
        yield


async def _load(client, graph_id, entities):
    await graph_loader.load_to_graph(
        graph_id, entities, {}, db_name="db", db_url="postgresql://h/db", db=client
    )


async def _rows(client, graph_id, query):
    result = await client.select_graph(graph_id).query(query)
    return [tuple(row) for row in result.result_set]


async def test_a_reload_replaces_the_tables_and_columns(client, graph_id):
    """One node per table afterwards, carrying only the columns just loaded."""
    await _load(client, graph_id, {"orders": _table("id", "in_public"), "products": _table("id")})
    await _load(client, graph_id, {"orders": _table("id", "in_user_schema")})

    assert await _rows(client, graph_id, "MATCH (t:Table) RETURN t.name") == [("orders",)]
    assert sorted(await _rows(
        client, graph_id, "MATCH (c:Column)-[:BELONGS_TO]->(:Table {name: 'orders'}) RETURN c.name"
    )) == [("id",), ("in_user_schema",)]
    assert await _rows(client, graph_id, "MATCH (d:Database) RETURN count(d)") == [(1,)]


async def test_a_reload_keeps_the_user_rules(client, graph_id):
    """The rules are the user's, not the database's, so they survive a refresh."""
    await _load(client, graph_id, {"orders": _table("id")})
    await set_user_rules(graph_id, "Always filter by tenant_id.", db=client)

    await _load(client, graph_id, {"orders": _table("id")})

    assert await get_user_rules(graph_id, db=client) == "Always filter by tenant_id."


async def test_a_reload_whose_first_write_fails_keeps_the_rules_and_the_graph(client, graph_id):
    """Clearing and writing the new Database node succeed or fail together."""
    await _load(client, graph_id, {"orders": _table("id")})
    await set_user_rules(graph_id, "Always filter by tenant_id.", db=client)

    # A map cannot be stored as a property, so the node's CREATE is rejected.
    with pytest.raises(ResponseError):
        await graph_loader.load_to_graph(
            graph_id, {"orders": _table("id")}, {}, db_name={"not": "storable"}, db=client
        )

    assert await get_user_rules(graph_id, db=client) == "Always filter by tenant_id."
    assert await _rows(client, graph_id, "MATCH (t:Table) RETURN t.name") == [("orders",)]


async def test_rules_saved_while_a_reload_runs_are_kept(client, graph_id):
    """A save that lands just before the swap, or just after it, is not undone."""
    await _load(client, graph_id, {"orders": _table("id")})
    replace = graph_loader._replace_previous_load  # pylint: disable=protected-access

    async def save_before(*args, **kwargs):
        await set_user_rules(graph_id, "before", db=client)
        await replace(*args, **kwargs)

    async def save_after(*args, **kwargs):
        await replace(*args, **kwargs)
        await set_user_rules(graph_id, "after", db=client)

    for rules, swap in (("before", save_before), ("after", save_after)):
        with patch.object(graph_loader, "_replace_previous_load", swap):
            await _load(client, graph_id, {"orders": _table("id")})
        assert await get_user_rules(graph_id, db=client) == rules


async def test_a_reload_takes_a_new_embedding_size(client, graph_id):
    """The vector indexes are rebuilt, so a changed embedding model still loads."""
    await _load(client, graph_id, {"orders": _table("id")})

    async def bigger_size():
        return VECTOR_SIZE * 2

    async def bigger(texts):
        return [vector * 2 for vector in await _embed(texts)]

    with patch.object(graph_loader, "vector_size_off_loop", bigger_size), \
         patch.object(graph_loader, "embed_off_loop", bigger):
        await _load(client, graph_id, {"orders": _table("id", "total")})

    for label, count in (("Table", 1), ("Column", 2)):
        assert await _rows(
            client, graph_id,
            f"CALL db.idx.vector.queryNodes('{label}', 'embedding', 5, "
            f"vecf32({[0.1] * VECTOR_SIZE * 2})) YIELD node RETURN count(node)",
        ) == [(count,)]


async def test_a_reload_that_fails_before_writing_leaves_the_graph(client, graph_id):
    """The old graph goes only once the provider calls that can fail are done."""
    await _load(client, graph_id, {"orders": _table("id", "in_public")})

    def unavailable(**_kwargs):
        raise RuntimeError("provider unavailable")

    with patch.object(graph_loader, "generate_db_description", unavailable), \
         pytest.raises(RuntimeError):
        await _load(client, graph_id, {"orders": _table("id", "in_user_schema")})

    assert sorted(await _rows(
        client, graph_id, "MATCH (c:Column)-[:BELONGS_TO]->(:Table {name: 'orders'}) RETURN c.name"
    )) == [("id",), ("in_public",)]


async def test_a_reload_whose_embeddings_fail_leaves_the_graph(client, graph_id):
    """Embedding is a provider call too, so it is done before the old graph goes."""
    await _load(client, graph_id, {"orders": _table("id", "in_public")})

    async def rate_limited(_texts):
        raise RuntimeError("rate limited")

    with patch.object(graph_loader, "embed_off_loop", rate_limited), \
         pytest.raises(RuntimeError):
        await _load(client, graph_id, {"orders": _table("id", "in_user_schema")})

    assert sorted(await _rows(
        client, graph_id, "MATCH (c:Column)-[:BELONGS_TO]->(:Table {name: 'orders'}) RETURN c.name"
    )) == [("id",), ("in_public",)]


async def test_a_column_batch_that_fails_is_embedded_one_by_one(client, graph_id):
    """A failed batch falls back to one call per column, and every column is written."""
    async def no_batches(texts):
        if isinstance(texts, list):
            raise RuntimeError("batch too large")
        return await _embed(texts)

    with patch.object(graph_loader, "embed_off_loop", no_batches):
        await _load(client, graph_id, {"orders": _table("id", "total", "placed_at")})

    assert sorted(await _rows(
        client, graph_id, "MATCH (c:Column)-[:BELONGS_TO]->(:Table {name: 'orders'}) RETURN c.name"
    )) == [("id",), ("placed_at",), ("total",)]
