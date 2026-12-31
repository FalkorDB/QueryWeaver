"""Module to handle the graph data loading into the database."""

import asyncio
import json
import logging
from itertools import combinations
from typing import Any, Dict, List

from pydantic import BaseModel

from api.agents.utils import run_completion
from api.config import Config
from api.core.db_resolver import resolve_db

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
# pylint: disable=broad-exception-caught

_GRAPH_QUERY_BATCH_SIZE = 16

class TableDescription(BaseModel):
    """Table Description"""

    name: str
    description: str


class ColumnDescription(BaseModel):
    """Column Description"""

    name: str
    description: str


class Descriptions(BaseModel):
    """List of tables"""

    tables_descriptions: list[TableDescription]
    columns_descriptions: list[ColumnDescription]


def _descriptions_format() -> Dict[str, Any]:
    """Return ``Descriptions`` as a response format with nothing left as a ``$ref``.

    For a Claude model missing from its data, LiteLLM sends the schema as a tool
    and rewrites the references so that they no longer resolve.
    """
    schema = Descriptions.model_json_schema()
    definitions = schema.pop("$defs")
    schema["additionalProperties"] = False
    for field in schema["properties"].values():
        name = field["items"]["$ref"].rsplit("/", 1)[-1]
        field["items"] = {**definitions[name], "additionalProperties": False}
    return {"type": "json_schema", "json_schema": {"name": "Descriptions", "schema": schema, "strict": True}}


async def get_db_description(graph_id: str, db=None) -> tuple[str, str]:
    """Get the database description from the graph."""
    graph = resolve_db(db).select_graph(graph_id)
    query_result = await graph.query(
        """
        MATCH (d:Database)
        RETURN d.description, d.url
        """
    )

    if not query_result.result_set:
        return ("No description available for this database.",
                "No URL available for this database.")

    return (query_result.result_set[0][0],
            query_result.result_set[0][1])  # Return the first result's description


async def get_user_rules(graph_id: str, db=None) -> str:
    """Get the user rules from the graph."""
    graph = resolve_db(db).select_graph(graph_id)
    query_result = await graph.query(
        """
        MATCH (d:Database)
        RETURN d.user_rules
        """
    )

    if not query_result.result_set or not query_result.result_set[0][0]:
        return ""

    return query_result.result_set[0][0]


async def set_user_rules(graph_id: str, user_rules: str, db=None) -> None:
    """Set the user rules in the graph."""
    graph = resolve_db(db).select_graph(graph_id)
    await graph.query(
        """
        MERGE (d:Database)
        SET d.user_rules = $user_rules
        """,
        {"user_rules": user_rules}
    )

async def _query_graph(
    graph,
    query: str,
    params: Dict[str, Any] = None,
    timeout: int = 300
) -> List[Any]:
    """
    Run a graph query asynchronously and return the result set.

    Args:
        graph: The graph database instance.
        query: The query string to execute.
        params: Optional parameters for the query.
        timeout: Query timeout in seconds.

    Returns:
        The result set from the query.
    """
    result = await graph.query(query, params or {}, timeout=timeout)
    return result.result_set

async def _query_graph_batches(
    graph,
    query: str,
    parameters: List[Dict[str, Any]],
) -> List[Any]:
    """Run at most 16 queries per batch and preserve parameter order."""
    rows = []
    for start in range(0, len(parameters), _GRAPH_QUERY_BATCH_SIZE):
        results = await asyncio.gather(*[
            _query_graph(graph, query, params)
            for params in parameters[start:start + _GRAPH_QUERY_BATCH_SIZE]
        ])
        rows.extend(row for result in results for row in result)
    return rows


async def _find_tables(
    graph,
    embeddings: List[List[float]]
) -> List[Dict[str, Any]]:
    """
    Find tables based on pre-computed embeddings.

    Args:
        graph: The graph database instance.
        embeddings: Pre-computed embeddings for the table descriptions.

    Returns:
        List of matching table information.
    """
    query = """
        CALL db.idx.vector.queryNodes('Table','embedding',3,vecf32($embedding))
        YIELD node, score
        MATCH (node)-[:BELONGS_TO]-(columns)
        RETURN node.name, node.description, node.foreign_keys, collect({
            columnName: columns.name,
            description: columns.description,
            dataType: columns.type,
            keyType: columns.key,
            nullable: columns.nullable
        })
    """

    return await _query_graph_batches(
        graph, query, [{"embedding": embedding} for embedding in embeddings]
    )


async def _find_tables_by_columns(
    graph,
    embeddings: List[List[float]]
) -> List[Dict[str, Any]]:
    """
    Find tables based on pre-computed embeddings for column descriptions.

    Args:
        graph: The graph database instance.
        embeddings: Pre-computed embeddings for the column descriptions.

    Returns:
        List of matching table information.
    """
    query = """
        CALL db.idx.vector.queryNodes('Column','embedding',3,vecf32($embedding))
        YIELD node, score
        MATCH (node)-[:BELONGS_TO]-(table)-[:BELONGS_TO]-(columns)
        RETURN
            table.name,
            table.description,
            table.foreign_keys,
            collect({
                columnName: columns.name,
                description: columns.description,
                dataType: columns.type,
                keyType: columns.key,
                nullable: columns.nullable
            })
    """

    return await _query_graph_batches(
        graph, query, [{"embedding": embedding} for embedding in embeddings]
    )


async def _find_tables_sphere(
    graph,
    tables: List[str]
) -> List[Dict[str, Any]]:
    """
    Find tables in the sphere of influence of given tables.

    Args:
        graph: The graph database instance.
        tables: List of table names to find connections for.

    Returns:
        List of connected table information.
    """
    query = """
        MATCH (node:Table {name: $name})
        MATCH (node)-[:BELONGS_TO]-(column)-[:REFERENCES]-()-[:BELONGS_TO]-(table_ref)
        WITH table_ref
        MATCH (table_ref)-[:BELONGS_TO]-(columns)
        RETURN table_ref.name, table_ref.description, table_ref.foreign_keys,
               collect({
                   columnName: columns.name,
                   description: columns.description,
                   dataType: columns.type,
                   keyType: columns.key,
                   nullable: columns.nullable
               })
    """
    try:
        return await _query_graph_batches(
            graph, query, [{"name": name} for name in tables]
        )
    except Exception as e:
        logging.error("Error finding tables in sphere: %s", e)
        return []


async def _find_connecting_tables(
    graph,
    table_names: List[str]
) -> List[Dict[str, Any]]:
    """
    Find all tables that form connections between pairs of tables.

    Args:
        graph: The graph database instance.
        table_names: List of table names to find connections between.

    Returns:
        List of connecting table information.
    """
    pairs = [list(pair) for pair in combinations(table_names, 2)]
    if not pairs:
        return []

    query = """
    UNWIND $pairs AS pair
    MATCH (a:Table {name: pair[0]})
    MATCH (b:Table {name: pair[1]})
    WITH a, b
    MATCH p = allShortestPaths((a)-[*..6]-(b))
    UNWIND nodes(p) AS path_node
    WITH DISTINCT path_node
    WHERE 'Table' IN labels(path_node) OR
          ('Column' IN labels(path_node) AND path_node.key_type = 'PRI')
    WITH path_node,
         'Table' IN labels(path_node) AS is_table,
         'Column' IN labels(path_node) AND path_node.key_type = 'PRI' AS is_pri_column
    OPTIONAL MATCH (path_node)-[:BELONGS_TO]->(parent_table:Table)
    WHERE is_pri_column
    WITH CASE
           WHEN is_table THEN path_node
           WHEN is_pri_column THEN parent_table
           ELSE null
         END AS target_table
    WHERE target_table IS NOT NULL
    WITH DISTINCT target_table
    MATCH (col:Column)-[:BELONGS_TO]->(target_table)
    WITH target_table,
         collect({
            columnName: col.name,
            description: col.description,
            dataType: col.type,
            keyType: col.key,
            nullable: col.nullable
         }) AS columns
    RETURN target_table.name, target_table.description, target_table.foreign_keys, columns
    """
    try:
        result = await _query_graph(graph, query, {"pairs": pairs}, timeout=500)
    except Exception as e:
        logging.error("Error finding connecting tables: %s", e)
        result = []

    return result


async def find( # pylint: disable=too-many-locals
    graph_id: str,
    queries_history: List[str],
    db_description: str = None,
    db=None,
) -> List[List[Any]]:
    """
    Find the tables and columns relevant to the user's query.

    Args:
        graph_id: The identifier for the graph database.
        queries_history: List of previous queries, with the last one being current.
        db_description: Optional description of the database.
        db: Optional FalkorDB handle; falls back to the server singleton.

    Returns:
        Combined list of relevant tables.
    """
    graph = resolve_db(db).select_graph(graph_id)
    user_query = queries_history[-1]
    previous_queries = queries_history[:-1]

    logging.info("Calling LLM to find relevant tables/columns for query")

    # Both this LLM call and the embedding call below are synchronous network
    # calls, and this coroutine is launched with ``asyncio.create_task``. Run
    # directly they would block the event loop before the first await, which
    # makes that "concurrency" illusory and prevents any stream from flushing
    # keepalives — the exact point where the 2026-07-29 demo queries stalled.
    completion_content = await asyncio.to_thread(
        run_completion,
        [
            {
                "role": "system",
                "content": Config.FIND_SYSTEM_PROMPT.format(
                    db_description=db_description
                )
            },
            {
                "role": "user",
                "content": json.dumps({
                    "previous_user_queries": previous_queries,
                    "user_query": user_query
                })
            },
        ],
        label="find.tables",
        response_format=_descriptions_format(),
        validate=Descriptions.model_validate_json,
        temperature=0,
    )

    descriptions = Descriptions.model_validate_json(completion_content)
    descriptions_text = ([desc.description for desc in descriptions.tables_descriptions] +
                         [desc.description for desc in descriptions.columns_descriptions])
    if not descriptions_text:
        return []

    embedding_results = await asyncio.to_thread(
        Config.EMBEDDING_MODEL.embed, descriptions_text,
    )

    # Split embeddings back into table and column embeddings
    table_embeddings = embedding_results[:len(descriptions.tables_descriptions)]
    column_embeddings = embedding_results[len(descriptions.tables_descriptions):]

    main_tasks = []

    if table_embeddings:
        main_tasks.append(_find_tables(graph, table_embeddings))
    if column_embeddings:
        main_tasks.append(_find_tables_by_columns(graph, column_embeddings))

    # Execute the main embedding-based searches in parallel
    results = await asyncio.gather(*main_tasks)

    # Unpack results based on what tasks we ran
    tables_des = results[0] if table_embeddings else []
    tables_by_columns_des = results[1] if (table_embeddings and column_embeddings) else []

    # Extract table names once for reuse
    found_table_names = [t[0] for t in tables_des] if tables_des else []

    # Only run sphere and connecting searches if we found tables
    if found_table_names:
        secondary_tasks = [
            _find_tables_sphere(graph, found_table_names),
            _find_connecting_tables(graph, found_table_names)
        ]
        tables_by_sphere, tables_by_route = await asyncio.gather(*secondary_tasks)
    else:
        tables_by_sphere, tables_by_route = [], []

    combined_tables = _get_unique_tables(
        tables_des + tables_by_columns_des + tables_by_route + tables_by_sphere
    )

    return combined_tables

def _get_unique_tables(tables_list):
    # Dictionary to store unique tables with the table name as the key
    unique_tables = {}

    for table_info in tables_list:
        table_name = table_info[0]  # The first element is the table name

        # Only add if this table name hasn't been seen before
        try:
            if table_name not in unique_tables:
                table_info[3] = [dict(od) for od in table_info[3]]
                table_info[2] = "Foreign keys: " + table_info[2]
                unique_tables[table_name] = table_info
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(f"Error: {table_info}, Exception: {e}")

    # Return the values (the unique table info lists)
    return list(unique_tables.values())
