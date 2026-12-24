#!/usr/bin/env python3
"""
Test script for PostgreSQL Loader

This script provides basic tests for the PostgreSQL loader functionality.
"""

import asyncio
import os
import re
import unittest
from unittest.mock import Mock, patch

from api.config import Config
from api.loaders.postgres_loader import PostgresLoader


async def _consume_loader(loader_gen):
    """Consume an async generator loader and return the final result."""
    last_success, last_message = False, ""
    async for success, message in loader_gen:
        last_success, last_message = success, message
    return last_success, last_message


def _without_timeout(options: str) -> str:
    """*options* less the statement timeout the connect builder appends."""
    return re.sub(r"\s*-c statement_timeout=\d+$", "", options)


class TestPostgreSQLLoader(unittest.TestCase):
    """Test cases for PostgreSQL Loader"""

    def setUp(self):
        """Set up test fixtures"""
        self.test_connection_url = "postgresql://test:test@localhost:5432/testdb"
        self.test_graph_id = "test_graph"

    @patch("api.loaders.postgres_loader.psycopg2.connect")
    @patch("api.loaders.postgres_loader.load_to_graph")
    @unittest.skip("Skipping this test with unittest")
    def test_successful_load(self, mock_load_to_graph, mock_connect):
        """Test successful schema loading"""
        # Mock database connection and cursor
        mock_conn = Mock()
        mock_cursor = Mock()
        mock_connect.return_value = mock_conn
        mock_conn.cursor.return_value = mock_cursor

        # Mock table data
        mock_cursor.fetchall.return_value = [
            ("users", "User information table"),
            ("orders", "Order tracking table"),
        ]

        # Mock successful load_to_graph
        mock_load_to_graph.return_value = None

        # Test the loader
        success, message = asyncio.run(
            _consume_loader(PostgresLoader.load(self.test_graph_id, self.test_connection_url))
        )

        # Assertions
        self.assertTrue(success)
        self.assertIn("PostgreSQL schema loaded successfully", message)
        mock_connect.assert_called_once_with(self.test_connection_url)
        mock_load_to_graph.assert_called_once()

    @patch("api.loaders.postgres_loader.psycopg2.connect")
    def test_connection_error(self, mock_connect):
        """Test handling of connection errors"""
        # Mock connection error
        mock_connect.side_effect = Exception("Connection failed")

        # Test the loader
        success, message = asyncio.run(
            _consume_loader(PostgresLoader.load(self.test_graph_id, self.test_connection_url))
        )

        # Assertions
        self.assertFalse(success)
        self.assertIn("Failed to load PostgreSQL database schema", message)

    def test_extract_columns_info(self):
        """Test column information extraction"""
        # Mock cursor with column data
        mock_cursor = Mock()
        mock_cursor.fetchall.side_effect = [
            # First call: column metadata
            [
                ("id", "integer", "NO", None, "PRIMARY KEY", "User ID"),
                ("name", "varchar", "NO", None, "NONE", "User name"),
                ("email", "varchar", "YES", None, "NONE", "User email address"),
            ],
            # Second call: row count for 'id' column
            [(100, 100)],
            # Third call: row count for 'name' column
            [(100, 50)],
            # Fourth call: row count for 'email' column
            [(100, 80)]
        ]

        # Test the method
        columns_info = PostgresLoader.extract_columns_info(mock_cursor, "users")

        # Assertions
        self.assertEqual(len(columns_info), 3)
        self.assertIn("id", columns_info)
        self.assertIn("name", columns_info)
        self.assertIn("email", columns_info)

        # Check column details
        self.assertEqual(columns_info["id"]["type"], "integer")
        self.assertEqual(columns_info["id"]["key"], "PRIMARY KEY")
        self.assertIn("User ID", columns_info["id"]["description"])

    def test_extract_foreign_keys(self):
        """Test foreign key extraction"""
        # Mock cursor with foreign key data
        mock_cursor = Mock()
        mock_cursor.fetchall.return_value = [
            ("fk_user_id", "user_id", "users", "id"),
            ("fk_product_id", "product_id", "products", "id"),
        ]

        # Test the method
        foreign_keys = PostgresLoader.extract_foreign_keys(mock_cursor, "orders")

        # Assertions
        self.assertEqual(len(foreign_keys), 2)
        self.assertEqual(foreign_keys[0]["column"], "user_id")
        self.assertEqual(foreign_keys[0]["referenced_table"], "users")
        self.assertEqual(foreign_keys[0]["referenced_column"], "id")

    def test_extract_relationships(self):
        """Test relationship extraction"""
        # Mock cursor with relationship data
        mock_cursor = Mock()
        mock_cursor.fetchall.return_value = [
            ("orders", "fk_user_id", "user_id", "users", "id"),
            ("orders", "fk_product_id", "product_id", "products", "id"),
        ]

        # Test the method
        relationships = PostgresLoader.extract_relationships(mock_cursor)

        # Assertions
        self.assertEqual(len(relationships), 2)
        self.assertIn("fk_user_id", relationships)
        self.assertIn("fk_product_id", relationships)

        # Check relationship details
        user_rel = relationships["fk_user_id"][0]
        self.assertEqual(user_rel["from"], "orders")
        self.assertEqual(user_rel["to"], "users")
        self.assertEqual(user_rel["source_column"], "user_id")
        self.assertEqual(user_rel["target_column"], "id")


class TestSessionSchemaIntrospection(unittest.TestCase):
    """Introspection indexes the schemas the session resolves, not parsed ones.

    Query execution lets the server resolve unqualified names through the
    connection's search path. Introspection used to parse that path out of the
    options text and ``SET`` it, which disagreed with the server for ``$user``,
    escaped values and directive forms the parser missed -- and the AI then
    wrote SQL for one schema's tables that ran against another's.
    """

    URL = "postgresql://user:pass@localhost:5432/mydb"

    def setUp(self):
        # A URL without options falls back to PGOPTIONS, as libpq does; keep a
        # value in the developer's shell out of these expectations.
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PGOPTIONS", None)

    @staticmethod
    def _connection(schemas):
        """A mock connection whose session resolves *schemas*, in order."""
        conn = Mock()
        cursor = Mock()
        conn.cursor.return_value = cursor
        cursor.fetchall.return_value = [(schema,) for schema in schemas]
        return conn, cursor

    def _introspect(self, schemas, tables=None, relationships=None, url=URL):
        """Run introspection against a session resolving *schemas*.

        *tables* and *relationships* map a schema to what extraction finds in
        it. Returns the result, the cursor and the extraction calls.
        """
        tables = tables or {}
        relationships = relationships or {}
        conn, cursor = self._connection(schemas)
        calls = []

        def tables_info(cur, schema):
            self.assertIs(cur, cursor)
            calls.append(("tables", schema))
            return dict(tables.get(schema, {}))

        def relationships_info(cur, schema):
            self.assertIs(cur, cursor)
            calls.append(("relationships", schema))
            return {k: list(v) for k, v in relationships.get(schema, {}).items()}

        with patch("api.loaders.postgres_loader.psycopg2.connect", return_value=conn) as connect, \
             patch.object(PostgresLoader, "extract_tables_info", side_effect=tables_info), \
             patch.object(PostgresLoader, "extract_relationships", side_effect=relationships_info):
            result = PostgresLoader._introspect_schema(url)  # pylint: disable=protected-access
        return result, cursor, calls, connect

    def test_session_schemas_asks_the_server(self):
        """The schemas come from the session, in search-path order."""
        _conn, cursor = self._connection(["tenant", "public"])

        self.assertEqual(PostgresLoader.session_schemas(cursor), ["tenant", "public"])

        query = cursor.execute.call_args.args[0]
        self.assertIn("current_schemas(false)", query)
        self.assertIn("ORDER BY path.position", query)

    def test_introspection_never_sets_the_search_path(self):
        """The session keeps the search path it connected with.

        ``SET search_path`` to a parsed schema is what made introspection and
        execution disagree: execution never sets it.
        """
        (_result, cursor, calls, _connect) = self._introspect(["tenant"])

        statements = [c.args[0] for c in cursor.execute.call_args_list]
        self.assertFalse(
            [s for s in statements if "search_path" in str(s).lower() and "set" in str(s).lower()],
            f"introspection changed the session's search path: {statements}",
        )
        self.assertEqual(calls, [("tables", "tenant"), ("relationships", "tenant")])

    def test_the_schema_comes_from_the_session_not_the_options(self):
        """Whatever the options say, the session's answer is what is indexed.

        ``$user`` here resolves to the role's schema, which no parsing of the
        text can know; the parser skipped it and indexed ``public``.
        """
        url = f"{self.URL}?options=-c%20search_path%3D%24user,public"

        (_result, _cursor, calls, _connect) = self._introspect(["app_owner", "public"], url=url)

        self.assertEqual(
            [schema for kind, schema in calls if kind == "tables"], ["app_owner", "public"]
        )

    def test_every_resolved_schema_is_indexed_in_order(self):
        """A later schema's tables are reachable unqualified, so they are indexed.

        Extraction keeps only the tables a name reaches, so the schemas' tables
        are disjoint and merge without overwriting each other. Relationships
        with the same constraint name in two schemas are both kept.
        """
        rel_app = {"from": "orders", "to": "users", "source_column": "user_id",
                   "target_column": "id", "note": "Foreign key constraint: fk_user"}
        rel_public = {"from": "invoices", "to": "accounts", "source_column": "account_id",
                      "target_column": "id", "note": "Foreign key constraint: fk_user"}

        ((entities, relationships), _cursor, calls, _connect) = self._introspect(
            ["app", "public"],
            tables={"app": {"orders": {"from": "app"}, "users": {"from": "app"}},
                    "public": {"invoices": {"from": "public"}, "accounts": {"from": "public"}}},
            relationships={"app": {"fk_user": [rel_app]}, "public": {"fk_user": [rel_public]}},
        )

        self.assertEqual(
            calls,
            [("tables", "app"), ("relationships", "app"),
             ("tables", "public"), ("relationships", "public")],
        )
        self.assertEqual(
            entities,
            {"orders": {"from": "app"}, "users": {"from": "app"},
             "invoices": {"from": "public"}, "accounts": {"from": "public"}},
        )
        self.assertEqual(relationships, {"fk_user": [rel_app, rel_public]})

    def test_nothing_is_indexed_when_no_schema_resolves(self):
        """No fallback to ``public`` when the search path resolves nothing.

        A typo in the schema name, a schema the role may not use, or an empty
        search path: no unqualified name reaches a table in ``public`` then,
        so indexing it would describe tables every generated query fails on.
        """
        with self.assertLogs(level="WARNING") as logs:
            ((entities, relationships), _cursor, calls, _connect) = self._introspect([])

        self.assertEqual((entities, relationships), ({}, {}))
        self.assertEqual(calls, [])
        self.assertIn("no tables to index", "\n".join(logs.output))

    def test_introspection_connects_with_the_execution_options(self):
        """Both paths hand the server the same search path to resolve.

        Only the statement timeout differs (introspection has its own, larger
        budget). With the same options on both connections, the server resolves
        the same schemas for both -- however the search path is written.
        """
        cases = [
            ("?options=-c%20search_path%3Dsales", None),
            ("", "-c role=app_reader -c search_path=$user,public"),
            ("", '-c search_path="my\\ tenant"'),
            ("?options=-c%20search_path%3D%22my%5C%20tenant%22", "-c search_path=ignored"),
            ("?options=--search-path%3Dsales%20-c%20search_path%3Dtenant", None),
            # A search_path inside another option's value is not one.
            ("", "-c search_path=tenant -c application_name=--search_path=decoy"),
            ("?options=-c%20search_path%3Dtenant%20-c%20application_name%3D--search_path%3Ddecoy", None),
        ]
        for query, pgoptions in cases:
            with self.subTest(query=query, pgoptions=pgoptions):
                if pgoptions is None:
                    os.environ.pop("PGOPTIONS", None)
                else:
                    os.environ["PGOPTIONS"] = pgoptions
                url = self.URL + query

                (_result, _cursor, _calls, connect) = self._introspect(["public"], url=url)

                introspection = connect.call_args.kwargs["options"]
                execution = PostgresLoader._execution_connect_kwargs(url)["options"]  # pylint: disable=protected-access
                self.assertEqual(_without_timeout(introspection), _without_timeout(execution))
                self.assertTrue(introspection.endswith(
                    f"-c statement_timeout={Config.DB_SCHEMA_TIMEOUT * 1000}"
                ))

    @patch("api.loaders.postgres_loader.load_to_graph")
    def test_load_hands_introspection_only_the_url(self, mock_load_to_graph):
        """Nothing upstream of the session decides the schema any more."""
        async def noop(*_args, **_kwargs):
            return None

        mock_load_to_graph.side_effect = noop
        url = f"{self.URL}?options=-c%20search_path%3Dtenant"

        with patch.object(PostgresLoader, "_introspect_schema", return_value=({}, {})) as introspect:
            success, _message = asyncio.run(_consume_loader(PostgresLoader.load("pfx", url)))

        self.assertTrue(success)
        introspect.assert_called_once_with(url)


def run_tests():
    """Run all tests"""
    print("Running PostgreSQL Loader Tests")
    print("=" * 40)

    unittest.main(verbosity=2, exit=False)


if __name__ == "__main__":
    run_tests()
