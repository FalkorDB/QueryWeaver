"""Every loader must accept the explicit graph handle.

``schema_loader`` calls ``loader.load(user_id, url, db=db)`` and
``_emit_schema_refresh`` calls ``loader.refresh_graph_schema(..., db=db)``, so a
loader missing the parameter raises ``TypeError`` at runtime rather than at
import — Snowflake did, which broke connecting and refreshing a Snowflake
database outright. A signature check catches that without needing a live
warehouse.
"""

import inspect
from unittest.mock import AsyncMock, patch

import pytest

# Imported via api.core.pipeline: importing a loader module first hits a
# circular import (pipeline imports the loaders, the loaders import api.core).
# Going through pipeline initialises the package in the right order, which also
# makes the snowflake import below work.
from api.core.pipeline import MySQLLoader, PostgresLoader
from api.loaders.snowflake_loader import SnowflakeLoader

LOADERS = [PostgresLoader, MySQLLoader, SnowflakeLoader]


@pytest.mark.unit
@pytest.mark.parametrize("loader", LOADERS, ids=lambda l: l.__name__)
@pytest.mark.parametrize("method", ["load", "refresh_graph_schema"])
def test_loader_accepts_explicit_db_handle(loader, method):
    params = inspect.signature(getattr(loader, method)).parameters
    assert "db" in params, (
        f"{loader.__name__}.{method} must accept db= — callers pass it, so a "
        "missing parameter is a runtime TypeError"
    )
    assert params["db"].default is None, (
        f"{loader.__name__}.{method} db= must be optional"
    )


URLS = {
    PostgresLoader: "postgresql://u:p@h:5432/user_db",
    MySQLLoader: "mysql://u:p@h:3306/user_db",
    SnowflakeLoader: "snowflake://u:p@acct/user_db/PUBLIC?warehouse=wh",
}


@pytest.mark.unit
@pytest.mark.parametrize("loader", LOADERS, ids=lambda l: l.__name__)
async def test_loader_refresh_hands_on_the_handle_and_graph(loader):
    """Refresh loads into the graph it was given, through the caller's handle.

    Using the module-level ``api.extensions.db`` ignores the caller's handle,
    which is what the parameter exists to provide. And the graph is the one
    named, not one rebuilt from it: cutting ``user_1_user_db`` at its last
    underscore gave ``user_1_user`` as the prefix, so the reload went to
    ``user_1_user_user_db``.
    """
    module = inspect.getmodule(loader)
    handle = object()

    async def introspect(*_args, **_kwargs):
        return {}, {}

    with patch.object(module, "run_introspection", introspect), \
         patch.object(module, "load_to_graph", AsyncMock()) as load_to_graph:
        success, _message = await loader.refresh_graph_schema(
            "user_1_user_db", URLS[loader], db=handle
        )

    assert success
    load_to_graph.assert_awaited_once()
    assert load_to_graph.await_args.args[0] == "user_1_user_db"
    assert load_to_graph.await_args.kwargs["db"] is handle
