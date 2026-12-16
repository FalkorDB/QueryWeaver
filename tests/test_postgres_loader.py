#!/usr/bin/env python3
"""
Test script for PostgreSQL Loader

This script provides basic tests for the PostgreSQL loader functionality.
"""

import asyncio
import os
import unittest
from unittest.mock import Mock, patch

from api.loaders.postgres_loader import PostgresLoader


async def _consume_loader(loader_gen):
    """Consume an async generator loader and return the final result."""
    last_success, last_message = False, ""
    async for success, message in loader_gen:
        last_success, last_message = success, message
    return last_success, last_message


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


class TestParseSchemaFromUrl(unittest.TestCase):
    """Test cases for parse_schema_from_url helper method"""

    def setUp(self):
        # A URL without options falls back to PGOPTIONS, as libpq does; keep a
        # value in the developer's shell out of these expectations.
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PGOPTIONS", None)

    def test_pgoptions_search_path_applies_when_the_url_names_no_options(self):
        """Index the schema queries will resolve in, not 'public' regardless.

        Connections start from PGOPTIONS when the URL names no options, so an
        unqualified table name in a query resolves in its search_path. Indexing
        'public' instead would describe other tables than the ones queried.
        """
        os.environ["PGOPTIONS"] = "-c role=app_reader -c search_path=tenant,public"
        url = "postgresql://user:pass@localhost:5432/mydb"
        self.assertEqual(PostgresLoader.parse_schema_from_url(url), 'tenant')

    def test_url_options_replace_pgoptions(self):
        """URL options win over PGOPTIONS, as they do for the connection."""
        os.environ["PGOPTIONS"] = "-c search_path=tenant"
        url = "postgresql://user:pass@localhost:5432/mydb?options=-csearch_path%3Dsales"
        self.assertEqual(PostgresLoader.parse_schema_from_url(url), 'sales')

    def test_a_percent_in_a_pgoptions_schema_name_is_kept(self):
        """PGOPTIONS is a raw libpq string, never URL-encoded.

        Decoding it would index "tenantA" while the connection uses "tenant%41".
        """
        os.environ["PGOPTIONS"] = '-c search_path="tenant%41"'
        url = "postgresql://user:pass@localhost:5432/mydb"
        self.assertEqual(PostgresLoader.parse_schema_from_url(url), 'tenant%41')

    def test_a_percent_in_a_url_schema_name_is_decoded_once(self):
        """A URL encodes "%" as "%25"; one decode gives the name back.

        Decoding twice turned "tenant%2541" into "tenantA" rather than the
        "tenant%41" the connection gets from libpq.
        """
        url = "postgresql://user:pass@localhost:5432/mydb?options=-csearch_path%3Dtenant%2541"
        self.assertEqual(PostgresLoader.parse_schema_from_url(url), 'tenant%41')

    def test_the_long_form_search_path_is_understood(self):
        """PostgreSQL also takes --search_path=x and --search-path=x.

        Missing it indexed 'public' while the connection resolved names in the
        schema the long form named.
        """
        for pgoptions in ("--search_path=tenant", "--search-path=tenant", "-c search-path=tenant"):
            with self.subTest(pgoptions=pgoptions):
                os.environ["PGOPTIONS"] = pgoptions
                url = "postgresql://user:pass@localhost:5432/mydb"
                self.assertEqual(PostgresLoader.parse_schema_from_url(url), 'tenant')
        os.environ.pop("PGOPTIONS")
        url = "postgresql://user:pass@localhost:5432/mydb?options=--search_path%3Dsales"
        self.assertEqual(PostgresLoader.parse_schema_from_url(url), 'sales')

    def test_the_last_search_path_directive_wins(self):
        """The server applies the last of repeated directives, so index that."""
        os.environ["PGOPTIONS"] = "-c search_path=public -c search_path=tenant"
        url = "postgresql://user:pass@localhost:5432/mydb"
        self.assertEqual(PostgresLoader.parse_schema_from_url(url), 'tenant')

    def test_a_repeated_options_parameter_uses_the_last(self):
        """libpq keeps the last ``options`` in a URL, and so does the schema."""
        url = (
            "postgresql://user:pass@localhost:5432/mydb"
            "?options=-csearch_path%3Dpublic&options=-csearch_path%3Dsales"
        )
        self.assertEqual(PostgresLoader.parse_schema_from_url(url), 'sales')

    def test_an_empty_options_value_clears_pgoptions(self):
        """An explicit empty ?options= opts out of PGOPTIONS, as in libpq."""
        os.environ["PGOPTIONS"] = "-c search_path=tenant"
        url = "postgresql://user:pass@localhost:5432/mydb?options="
        self.assertEqual(PostgresLoader.parse_schema_from_url(url), 'public')

    def test_no_options_returns_public(self):
        """Test that URL without options parameter returns 'public'"""
        url = "postgresql://user:pass@localhost:5432/mydb"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'public')

    def test_empty_options_returns_public(self):
        """Test that URL with empty options returns 'public'"""
        url = "postgresql://user:pass@localhost:5432/mydb?"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'public')

    def test_options_without_search_path_returns_public(self):
        """Test that options without search_path returns 'public'"""
        url = "postgresql://user:pass@localhost:5432/mydb?options=-csynchronous_commit%3Dlocal"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'public')

    def test_search_path_simple_schema(self):
        """Test parsing a simple single schema from search_path"""
        url = "postgresql://user:pass@localhost:5432/mydb?options=-csearch_path%3Dmy_schema"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'my_schema')

    def test_search_path_with_space(self):
        """Test parsing search_path with space after -c"""
        url = "postgresql://user:pass@localhost:5432/mydb?options=-c%20search_path%3Dmy_schema"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'my_schema')

    def test_search_path_multiple_schemas_returns_first(self):
        """Test that multiple schemas returns the first one"""
        url = "postgresql://user:pass@localhost:5432/mydb?options=-csearch_path%3Dschema1,schema2,schema3"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'schema1')

    def test_search_path_dollar_user_first_returns_second(self):
        """Test that $user as first schema returns the second schema"""
        url = "postgresql://user:pass@localhost:5432/mydb?options=-csearch_path%3D%24user,my_schema"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'my_schema')

    def test_search_path_dollar_user_space_after_comma(self):
        """Test that $user, my_schema (space after comma) returns my_schema"""
        url = "postgresql://user:pass@localhost:5432/mydb?options=-csearch_path%3D%24user,%20my_schema"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'my_schema')

    def test_search_path_dollar_user_only_returns_public(self):
        """Test that $user alone returns 'public'"""
        url = "postgresql://user:pass@localhost:5432/mydb?options=-csearch_path%3D%24user"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'public')

    def test_search_path_quoted_schema(self):
        """Test parsing quoted schema name"""
        url = "postgresql://user:pass@localhost:5432/mydb?options=-csearch_path%3D%22my_schema%22"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'my_schema')

    def test_search_path_case_insensitive(self):
        """Test that search_path matching is case insensitive"""
        url = "postgresql://user:pass@localhost:5432/mydb?options=-cSEARCH_PATH%3Dmy_schema"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'my_schema')

    def test_invalid_url_returns_public(self):
        """Test that invalid URL returns 'public'"""
        url = "not-a-valid-url"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'public')

    def test_empty_url_returns_public(self):
        """Test that empty URL returns 'public'"""
        url = ""
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'public')

    def test_multiple_options_with_search_path(self):
        """Test parsing search_path when multiple options are present"""
        url = ("postgresql://user:pass@localhost:5432/mydb"
               "?options=-csynchronous_commit%3Dlocal%20-csearch_path%3Dmy_schema")
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'my_schema')

    def test_search_path_with_equals_sign(self):
        """Test parsing search_path with = sign format"""
        url = "postgresql://user:pass@localhost:5432/mydb?options=-c%20search_path=custom_schema"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'custom_schema')

    def test_search_path_empty_tokens_returns_public(self):
        """Test that empty schema tokens (e.g. search_path=,) fallback to public"""
        url = "postgresql://user:pass@localhost:5432/mydb?options=-csearch_path%3D,"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'public')

    def test_search_path_blank_quoted_tokens_returns_public(self):
        """Test that blank quoted tokens fallback to public"""
        url = "postgresql://user:pass@localhost:5432/mydb?options=-csearch_path%3D%22%22,%22%22"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'public')

    def test_search_path_repeated_dollar_user_returns_public(self):
        """Test that repeated $user entries with no real schema returns public"""
        url = "postgresql://user:pass@localhost:5432/mydb?options=-csearch_path%3D%24user,%24user"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'public')

    def test_search_path_repeated_dollar_user_with_schema(self):
        """Test that repeated $user entries followed by a real schema returns that schema"""
        url = "postgresql://user:pass@localhost:5432/mydb?options=-csearch_path%3D%24user,%24user,my_schema"
        result = PostgresLoader.parse_schema_from_url(url)
        self.assertEqual(result, 'my_schema')


def run_tests():
    """Run all tests"""
    print("Running PostgreSQL Loader Tests")
    print("=" * 40)

    unittest.main(verbosity=2, exit=False)


if __name__ == "__main__":
    run_tests()
