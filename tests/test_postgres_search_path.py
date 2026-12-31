"""Schema loading indexes the tables that queries on the same connection reach.

Run against a real PostgreSQL, because the point is to agree with how the server
resolves a search path -- something no mock can stand in for. Each case loads
the schema the way QueryWeaver does, then runs ``SELECT *`` on every indexed
table through the query-execution path and checks that the query hit the very
table that was described: same columns. The tables that share a name across
schemas have different columns, so a query that resolves elsewhere shows up.

Needs ``TEST_POSTGRES_URL``, a superuser URL (CI's Postgres service, or
``postgresql://postgres:postgres@localhost:5432/testdb`` locally); skipped when
it is unset. It creates and drops its own database and role.
"""

import os
from urllib.parse import quote, urlparse, urlunparse

import psycopg2
import pytest
from psycopg2 import sql

# Imported via api.core.pipeline: importing api.loaders.postgres_loader first
# hits a circular import (see tests/test_db_execution_timeouts.py).
from api.core.pipeline import PostgresLoader

ADMIN_URL = os.getenv("TEST_POSTGRES_URL")
DATABASE = "qw_search_path"
ROLE = "qw_sp_reader"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not ADMIN_URL, reason="TEST_POSTGRES_URL is not set"),
]

# The role's own schema (what "$user" resolves to), a tenant schema, one whose
# name needs quoting and escaping, one whose view shadows a public table, a
# decoy that only ever appears inside another option's value, and a schema of
# lookalikes of the catalog relations, functions and types schema loading uses:
# tables without the catalog's columns, functions that fail when called.
# Same-named tables carry a column naming their schema, so it is visible which
# one a query reached. The role owns all of it: information_schema shows a
# table's foreign keys only to its owner.
FIXTURE = f"""
    CREATE SCHEMA {ROLE} AUTHORIZATION {ROLE};
    CREATE SCHEMA tenant AUTHORIZATION {ROLE};
    CREATE SCHEMA "my tenant" AUTHORIZATION {ROLE};
    CREATE SCHEMA viewer AUTHORIZATION {ROLE};
    CREATE SCHEMA decoy AUTHORIZATION {ROLE};
    CREATE SCHEMA lookalike AUTHORIZATION {ROLE};
    GRANT CREATE ON SCHEMA public TO {ROLE};
    SET ROLE {ROLE};

    CREATE TABLE public.orders (id int PRIMARY KEY, in_public text);
    CREATE TABLE public.products (id int PRIMARY KEY, name text);
    CREATE TABLE public.line_items (id int PRIMARY KEY, order_id int REFERENCES public.orders(id));
    CREATE TABLE public.reviews (id int PRIMARY KEY, product_id int REFERENCES public.products(id));
    CREATE TABLE {ROLE}.orders (id int PRIMARY KEY, in_user_schema text);
    CREATE TABLE tenant.orders (id int PRIMARY KEY, in_tenant text);
    CREATE TABLE "my tenant".accounts (id int PRIMARY KEY, in_my_tenant text);
    CREATE TABLE decoy.orders (id int PRIMARY KEY, in_decoy text);
    CREATE VIEW viewer.products AS SELECT 1 AS id, 'view'::text AS in_viewer;

    INSERT INTO public.orders VALUES (1, 'public');
    INSERT INTO public.products VALUES (1, 'widget');
    INSERT INTO public.line_items VALUES (1, 1);
    INSERT INTO public.reviews VALUES (1, 1);
    INSERT INTO {ROLE}.orders VALUES (1, 'user');
    INSERT INTO tenant.orders VALUES (1, 'tenant');
    INSERT INTO "my tenant".accounts VALUES (1, 'my tenant');
    INSERT INTO decoy.orders VALUES (1, 'decoy');

    CREATE TABLE lookalike.pg_class (id int PRIMARY KEY, relname text);
    CREATE TABLE lookalike.pg_namespace (id int PRIMARY KEY, nspname text);
    CREATE TABLE lookalike.pg_attribute (id int PRIMARY KEY, attname text);
    CREATE TABLE lookalike.pg_description (id int PRIMARY KEY, description text);
    CREATE TABLE lookalike.pg_tables (id int PRIMARY KEY, tablename text);
    INSERT INTO lookalike.pg_class VALUES (1, 'lookalike');
    INSERT INTO lookalike.pg_namespace VALUES (1, 'lookalike');
    INSERT INTO lookalike.pg_attribute VALUES (1, 'lookalike');
    INSERT INTO lookalike.pg_description VALUES (1, 'lookalike');
    INSERT INTO lookalike.pg_tables VALUES (1, 'lookalike');
    CREATE FUNCTION lookalike.unnest(anyarray) RETURNS SETOF anyelement
        LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'lookalike.unnest called'; END $$;
    CREATE FUNCTION lookalike.current_schemas(boolean) RETURNS name[]
        LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'lookalike.current_schemas called'; END $$;
    CREATE FUNCTION lookalike."left"(text, integer) RETURNS text
        LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'lookalike.left called'; END $$;
    CREATE FUNCTION lookalike.quote_ident(text) RETURNS text
        LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'lookalike.quote_ident called'; END $$;
    CREATE FUNCTION lookalike.to_regclass(text) RETURNS regclass
        LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'lookalike.to_regclass called'; END $$;
    CREATE FUNCTION lookalike.concat(text, text, text) RETURNS text
        LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'lookalike.concat called'; END $$;
    CREATE FUNCTION lookalike.random() RETURNS double precision
        LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'lookalike.random called'; END $$;
    CREATE DOMAIN lookalike.text AS integer;
    RESET ROLE;
"""

PUBLIC = {
    "products": {"id", "name"},
    "line_items": {"id", "order_id"},
    "reviews": {"id", "product_id"},
}


def _admin(database=None):
    parsed = urlparse(ADMIN_URL)
    if database:
        parsed = parsed._replace(path=f"/{database}")
    conn = psycopg2.connect(urlunparse(parsed))
    conn.autocommit = True
    return conn


def _drop(cursor):
    cursor.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(DATABASE)))
    cursor.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(ROLE)))


@pytest.fixture(scope="module")
def reader_url():
    """A database laid out as above, and a URL for the role that reads it.

    The admin connections must not pick up a PGOPTIONS from the developer's
    shell: a ``-c role=...`` there would run this setup as a role that cannot
    create roles or databases. The function-scoped fixture below clears it too
    late for them, so it is cleared here for the module; each case still sets
    its own on the reader's connections.
    """
    with pytest.MonkeyPatch.context() as env:
        env.delenv("PGOPTIONS", raising=False)
        conn = _admin()
        try:
            cursor = conn.cursor()
            _drop(cursor)
            cursor.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD %s").format(sql.Identifier(ROLE)), (ROLE,)
            )
            cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(DATABASE)))
            setup = _admin(DATABASE)
            try:
                setup.cursor().execute(FIXTURE)
            finally:
                setup.close()

            # Only the credentials change. Host and port are kept as written,
            # so an IPv6 host keeps its brackets ("[::1]:5432").
            parsed = urlparse(ADMIN_URL)
            host_and_port = parsed.netloc.rpartition("@")[2]
            yield urlunparse(parsed._replace(
                netloc=f"{ROLE}:{ROLE}@{host_and_port}",
                path=f"/{DATABASE}",
                query="",
            ))
            _drop(cursor)
        finally:
            conn.close()


@pytest.fixture(autouse=True)
def _no_pgoptions(monkeypatch):
    """Keep a PGOPTIONS in the developer's shell out of every case."""
    monkeypatch.delenv("PGOPTIONS", raising=False)


def _load(url):
    """Introspect *url*, then check every indexed table is the one queries hit.

    Returns the indexed tables' columns and the (from, to) foreign keys.
    """
    entities, relationships = PostgresLoader._introspect_schema(url)  # pylint: disable=protected-access

    for table, info in entities.items():
        # Unqualified, as generated SQL is: the server picks the schema.
        rows = PostgresLoader.execute_sql_query(f'SELECT * FROM "{table}" LIMIT 1', url)
        assert set(rows[0]) == set(info["columns"]), (
            f"{table}: indexed {sorted(info['columns'])}, but a query on this "
            f"connection reached a table with {sorted(rows[0])}"
        )

    tables = {table: set(info["columns"]) for table, info in entities.items()}
    keys = {(rel["from"], rel["to"]) for rels in relationships.values() for rel in rels}
    for table, info in entities.items():
        for key in info["foreign_keys"]:
            assert (table, key["referenced_table"]) in keys
    return tables, keys


@pytest.mark.parametrize("pgoptions", [None, "-c search_path=$user,public"])
def test_dollar_user_resolves_to_the_roles_schema(reader_url, monkeypatch, pgoptions):
    """``$user`` is the role's own schema, ahead of ``public``.

    That is the server's default search path, so this is every connection
    whose role has a schema of its name. Parsing skipped ``$user`` and indexed
    ``public.orders`` while queries ran against the role's ``orders``.
    """
    if pgoptions:
        monkeypatch.setenv("PGOPTIONS", pgoptions)

    tables, keys = _load(reader_url)

    assert tables == {"orders": {"id", "in_user_schema"}, **PUBLIC}
    # public.line_items references public.orders, which the role's orders
    # shadows: linking it to the indexed orders would be wrong.
    assert keys == {("reviews", "products")}


def test_pgoptions_search_path(reader_url, monkeypatch):
    """A server-wide PGOPTIONS search path applies when the URL names none."""
    monkeypatch.setenv("PGOPTIONS", "-c search_path=tenant")

    tables, keys = _load(reader_url)

    assert tables == {"orders": {"id", "in_tenant"}}
    assert keys == set()


def test_url_options_replace_pgoptions(reader_url, monkeypatch):
    monkeypatch.setenv("PGOPTIONS", "-c search_path=tenant")

    tables, _keys = _load(f"{reader_url}?options=-c%20search_path%3Dpublic")

    assert tables == {"orders": {"id", "in_public"}, **PUBLIC}


@pytest.mark.parametrize("source", ["url", "pgoptions"])
def test_a_search_path_inside_another_options_value_is_not_one(reader_url, monkeypatch, source):
    """``application_name=--search_path=decoy`` sets an application name.

    The server reads options one argument at a time, so ``search_path`` stays
    ``tenant``. The parser's pattern had no option boundary and took the last
    match, so it indexed ``decoy.orders`` while queries ran on ``tenant.orders``.
    """
    options = "-c search_path=tenant -c application_name=--search_path=decoy"
    if source == "url":
        url = f"{reader_url}?options={quote(options)}"
    else:
        monkeypatch.setenv("PGOPTIONS", options)
        url = reader_url

    tables, _keys = _load(url)

    assert tables == {"orders": {"id", "in_tenant"}}


@pytest.mark.parametrize("source", ["url", "pgoptions"])
def test_an_escaped_quoted_schema_name(reader_url, monkeypatch, source):
    """``search_path="my\\ tenant"``: the backslash keeps the space in one option.

    The parser stopped at the space and indexed a schema called ``my\\``, which
    does not exist, so nothing at all.
    """
    if source == "url":
        url = f"{reader_url}?options=-c%20search_path%3D%22my%5C%20tenant%22"
    else:
        monkeypatch.setenv("PGOPTIONS", '-c search_path="my\\ tenant"')
        url = reader_url

    tables, _keys = _load(url)

    assert tables == {"accounts": {"id", "in_my_tenant"}}


def test_a_later_schemas_tables_are_indexed_unless_shadowed(reader_url):
    """``tenant,public``: tenant's orders, then public's tables but its orders.

    Only the first schema used to be indexed, which left out tables queries
    can reach -- and, for the server's default ``"$user", public``, would have
    left out ``public`` entirely for a role with a schema of its own.
    """
    tables, keys = _load(f"{reader_url}?options=-c%20search_path%3Dtenant,public")

    assert tables == {"orders": {"id", "in_tenant"}, **PUBLIC}
    assert keys == {("reviews", "products")}


def test_a_view_shadows_a_later_table(reader_url):
    """Shadowing is by any relation, not just tables: a view hides products.

    The view itself is not indexed (only base tables are), and the foreign key
    to the hidden table goes with it.
    """
    tables, keys = _load(f"{reader_url}?options=-c%20search_path%3Dviewer,public")

    assert tables == {
        "orders": {"id", "in_public"},
        "line_items": {"id", "order_id"},
        "reviews": {"id", "product_id"},
    }
    assert keys == {("line_items", "orders")}


def test_lookalikes_ahead_of_pg_catalog_do_not_stand_in_for_it(reader_url):
    """``lookalike,pg_catalog,public``: the catalog is read, the lookalikes are indexed.

    Schema loading keeps the session's search path, so its own metadata SQL
    must not resolve through it: a user table called ``pg_class`` there broke
    loading, and a function called ``to_regclass`` could have answered for the
    server. With every catalog name qualified, the lookalike tables are just
    user tables an unqualified query on this connection reaches -- so they are
    indexed, as themselves -- and none of the lookalike functions is called.
    """
    tables, keys = _load(f"{reader_url}?options=-c%20search_path%3Dlookalike,pg_catalog,public")

    assert tables == {
        "pg_class": {"id", "relname"},
        "pg_namespace": {"id", "nspname"},
        "pg_attribute": {"id", "attname"},
        "pg_description": {"id", "description"},
        "pg_tables": {"id", "tablename"},
        "orders": {"id", "in_public"},
        **PUBLIC,
    }
    assert keys == {("line_items", "orders"), ("reviews", "products")}


@pytest.mark.parametrize("search_path", ["no_such_schema", ""])
def test_nothing_is_indexed_when_nothing_resolves(reader_url, search_path):
    """No fallback to ``public``: no query on this connection could reach it."""
    url = f"{reader_url}?options=-c%20search_path%3D{search_path}"

    tables, keys = _load(url)

    assert (tables, keys) == ({}, set())
    with pytest.raises(Exception, match="does not exist"):
        PostgresLoader.execute_sql_query("SELECT * FROM products", url)
