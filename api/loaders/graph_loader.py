"""Graph loader module for loading data into graph databases."""

import asyncio
import json
from array import array

import tqdm
from redis.exceptions import ResponseError

from api.core.db_resolver import resolve_db
from api.embeddings import embed_off_loop, vector_size_off_loop
from api.utils import generate_db_description, create_combined_description


async def _replace_previous_load(
    graph, *, db_name: str, description: str, url: str
) -> None:
    """Swap whatever an earlier load left in *graph* for a new ``Database`` node.

    A refresh -- from the UI or the SDK -- and a second connect of the same
    database both load into the graph that is already there. Every write in
    ``load_to_graph`` is a ``CREATE``, and a column is attached with ``MATCH
    (t:Table {name: ...})``, so loading on top of an old graph doubled every
    table and attached each new column to every table node of that name, old
    ones included: a refresh that now finds ``orders`` in another schema would
    hang its columns on the old ``orders`` too. So the contents are replaced,
    not added to.

    The user's rules are kept: they live on the ``Database`` node and are the
    one thing in it that cannot be read again from the database. That is why
    this is a single query rather than a read, a delete and a write. A query is
    atomic, so the rules are never missing from the graph: if it fails, the old
    contents stay, and rules saved while a refresh runs land either before it,
    and are carried over, or after it, on the new node.
    """
    # An earlier, doubled load may have left several Database nodes; take the
    # rules from whichever has them.
    await graph.query(
        """
        OPTIONAL MATCH (d:Database)
        WITH [rules IN collect(d.user_rules) WHERE rules <> ''] AS saved_rules
        OPTIONAL MATCH (n)
        DELETE n
        WITH DISTINCT saved_rules
        CREATE (:Database {
            name: $db_name,
            description: $description,
            url: $url,
            user_rules: coalesce(saved_rules[0], '')
        })
        """,
        {"db_name": db_name, "description": description, "url": url},
    )
    # Indexes outlive the nodes, and a vector index is fixed to the size it was
    # created with, which changes when the embedding model does.
    for label in ("Table", "Column"):
        try:
            await graph.query(f"DROP VECTOR INDEX FOR (n:{label}) ON (n.embedding)")
        except ResponseError:
            pass  # a first load has none to drop


async def _embed_columns(table_name: str, table_info: dict, batch_size: int) -> list:
    """One vector per column of *table_info*, in column order.

    Batched from ``col_descriptions`` when the loader gave them; otherwise, or
    if a batch fails, one call per column on its own description.
    """
    columns = table_info["columns"]
    # TODO: Check if the embedding model and description are correct  # pylint: disable=fixme
    # (without 2 sources of truth)
    col_descriptions = table_info.get("col_descriptions")
    if col_descriptions is not None:
        try:
            vectors = []
            for batch in tqdm.tqdm(
                [
                    col_descriptions[i : i + batch_size]
                    for i in range(0, len(col_descriptions), batch_size)
                ],
                desc=f"Creating embeddings for {table_name} columns",
            ):
                vectors.extend(await embed_off_loop(batch))
            if len(vectors) == len(columns):
                return vectors
            print(f"Error creating embeddings: {len(vectors)} for {len(columns)} columns")
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(f"Error creating embeddings: {str(e)}")
    return [(await embed_off_loop(col_info["description"]))[0] for col_info in columns.values()]


async def _embed_schema(entities: dict, batch_size: int) -> dict:
    """Every vector the load will write: ``{table: (table_vector, column_vectors)}``.

    Computed in full before the old graph is cleared, so a provider failure
    here -- a rate limit, a timeout -- leaves a refreshed database's graph as it
    was rather than half rebuilt. All of a schema's vectors are therefore held
    at once; they are kept as float32 arrays, which is what ``vecf32`` stores,
    at an eighth of the memory of lists of Python floats.
    """
    vectors = {}
    for table_name, table_info in tqdm.tqdm(entities.items(), desc="Creating Table Embeddings"):
        table_vector = (await embed_off_loop(table_info["description"]))[0]
        column_vectors = await _embed_columns(table_name, table_info, batch_size)
        vectors[table_name] = (
            array("f", table_vector),
            [array("f", vector) for vector in column_vectors],
        )
    return vectors


async def load_to_graph(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    graph_id: str,
    entities: dict,
    relationships: dict,
    batch_size: int = 100,
    db_name: str = "TBD",
    db_url: str = "",
    db=None,
) -> None:
    """
    Load the graph data into the database.
    It gets the Graph name as an argument and expects

    Input:
    - entities: A dictionary containing the entities and their attributes.
    - relationships: A dictionary containing the relationships between entities.
    - batch_size: The size of the batch for embedding.
    - db_name: The name of the database.
    - db: Optional FalkorDB handle; falls back to the server singleton.

    Replaces what is already stored under *graph_id*, keeping only its user
    rules (see ``_replace_previous_load``).
    """
    # Off-loop: these are blocking network calls, and this coroutine runs
    # inside the connect/refresh streaming responses. Running them directly
    # blocks the event loop, so those streams cannot emit keepalives while a
    # large schema is loading.
    vec_len = await vector_size_off_loop()

    # Both of these make blocking provider calls (a batch completion over every
    # table, then a description completion). This coroutine backs the connect
    # and refresh streams, so running them inline blocks the event loop and no
    # stream can emit keepalives while a schema loads.
    await asyncio.to_thread(create_combined_description, entities)
    db_des = await asyncio.to_thread(
        generate_db_description, db_name=db_name, table_names=list(entities.keys())
    )

    vectors = await _embed_schema(entities, batch_size)

    # Only now, with the provider calls that can fail behind us, is the old
    # schema removed: a failure before this point leaves it as it was.
    graph = resolve_db(db).select_graph(graph_id)
    await _replace_previous_load(graph, db_name=db_name, description=db_des, url=db_url)

    try:
        # Create vector indices
        await graph.query(
            """
            CREATE VECTOR INDEX FOR (t:Table) ON (t.embedding)
            OPTIONS {dimension:$size, similarityFunction:'euclidean'}
        """,
            {"size": vec_len},
        )

        await graph.query(
            """
            CREATE VECTOR INDEX FOR (c:Column) ON (c.embedding)
            OPTIONS {dimension:$size, similarityFunction:'euclidean'}
        """,
            {"size": vec_len},
        )
        await graph.query("CREATE INDEX FOR (p:Table) ON (p.name)")
    except Exception as e:  # pylint: disable=broad-exception-caught
        print(f"Error creating vector indices: {str(e)}")

    for table_name, table_info in tqdm.tqdm(entities.items(), desc="Creating Graph Table Nodes"):
        table_vector, column_vectors = vectors[table_name]
        fk = json.dumps(table_info.get("foreign_keys", []))

        # Create table node
        await graph.query(
            """
            CREATE (t:Table {
                name: $table_name,
                description: $description,
                embedding: vecf32($embedding),
                foreign_keys: $foreign_keys
            })
            """,
            {
                "table_name": table_name,
                "description": table_info["description"],
                "embedding": table_vector.tolist(),
                "foreign_keys": fk,
            },
        )

        # Create column nodes
        for idx, (col_name, col_info) in tqdm.tqdm(
            enumerate(table_info["columns"].items()),
            desc=f"Creating Graph Columns for {table_name}",
            total=len(table_info["columns"]),
        ):
            # Combine description with sample values after embedding is created
            final_description = col_info["description"]
            sample_values = col_info.get("sample_values", [])
            if sample_values:
                sample_values_str = f"(Sample values: {', '.join(f'({v})' for v in sample_values)})"
                final_description = f"{final_description} {sample_values_str}"

            await graph.query(
                """
                MATCH (t:Table {name: $table_name})
                CREATE (c:Column {
                    name: $col_name,
                    type: $type,
                    nullable: $nullable,
                    key_type: $key,
                    description: $description,
                    embedding: vecf32($embedding)
                })-[:BELONGS_TO]->(t)
                """,
                {
                    "table_name": table_name,
                    "col_name": col_name,
                    "type": col_info.get("type", "unknown"),
                    "nullable": col_info.get("null", "unknown"),
                    "key": col_info.get("key", "unknown"),
                    "description": final_description,
                    "embedding": column_vectors[idx].tolist(),
                },
            )

    # Create relationships
    for rel_name, table_info in tqdm.tqdm(
        relationships.items(), desc="Creating Graph Table Relationships"
    ):
        for rel in table_info:
            source_table = rel["from"]
            source_field = rel["source_column"]
            target_table = rel["to"]
            target_field = rel["target_column"]
            note = rel.get("note", "")

            # Create relationship if both tables and columns exist
            try:
                await graph.query(
                    """
                    MATCH (src:Column {name: $source_col})
                        -[:BELONGS_TO]->(source:Table {name: $source_table})
                    MATCH (tgt:Column {name: $target_col})
                        -[:BELONGS_TO]->(target:Table {name: $target_table})
                    CREATE (src)-[:REFERENCES {
                        rel_name: $rel_name,
                        note: $note
                    }]->(tgt)
                    """,
                    {
                        "source_col": source_field,
                        "target_col": target_field,
                        "source_table": source_table,
                        "target_table": target_table,
                        "rel_name": rel_name,
                        "note": note,
                    },
                )
            except Exception as e:  # pylint: disable=broad-exception-caught
                print(f"Warning: Could not create relationship: {str(e)}")
                continue
