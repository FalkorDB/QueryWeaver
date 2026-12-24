"""Base loader module providing abstract base class for data loaders."""

import logging
from abc import ABC, abstractmethod
from typing import AsyncGenerator, List, Any, Optional, TYPE_CHECKING


class BaseLoader(ABC):
    """Abstract base class for data loaders."""

    @staticmethod
    @abstractmethod
    async def load(
        prefix: str,
        connection_url: str,
        db=None,
        *,
        graph_id: Optional[str] = None,
    ) -> AsyncGenerator[tuple[bool, str], None]:
        """
        Load the schema at *connection_url* into a graph, yielding progress.

        Each step yields ``(True, message)``; a failure yields ``(False,
        message)`` last. The graph is ``{prefix}_{database name}``, or
        *graph_id* when given, and whatever an earlier load left there is
        replaced (see ``load_to_graph``). *db* is an optional FalkorDB handle;
        it falls back to the server singleton.

        This method must be implemented by any subclass.
        """
        # This method is intended to be implemented by subclasses as an
        # async generator (using `yield`). Including a `yield` inside a
        # `if TYPE_CHECKING` block makes the function an async generator
        # for static type checkers (mypy) while having no runtime effect.
        if TYPE_CHECKING:  # pragma: no cover - only for type checking
            yield True, ""

    @classmethod
    async def refresh_graph_schema(cls, graph_id: str, db_url: str, db=None) -> tuple[bool, str]:
        """
        Reload *graph_id* from the database at *db_url* after a schema change.

        The reload is the same ``load`` that connecting runs, so it replaces
        the graph the way any load does: the old graph stays until the new
        schema has been read and embedded, and the user's rules are carried
        over. It loads into *graph_id* itself rather than a name rebuilt from
        it, which cut at the last underscore and so reloaded a database called
        ``user_db`` into ``<user>_user_user_db``.

        Args:
            graph_id: The graph to refresh, as stored (already namespaced).
            db_url: Database connection URL
            db: Optional FalkorDB handle; falls back to the server singleton.

        Returns:
            Tuple of (success, message). A failure's message is generic: the
            loader's own is logged, since it can carry driver error text.
        """
        logging.info("Schema modification detected. Refreshing graph schema.")
        success, message = False, ""
        try:
            # The prefix only names a new graph; a refresh already has its graph.
            # A loader yields its failure last, so the final step is the outcome.
            async for success, message in cls.load("", db_url, db=db, graph_id=graph_id):
                pass
        except Exception as e:  # pylint: disable=broad-exception-caught
            # ``load`` reports its own failures; this is for anything it lets out.
            logging.error("Error refreshing graph schema: %s", e)
            return False, "Error refreshing graph schema"

        if success:
            logging.info("Graph schema refreshed successfully.")
            return True, message

        logging.error("Schema refresh failed: %s", message)
        return False, "Failed to reload schema"

    @staticmethod
    @abstractmethod
    def _execute_sample_query(
        cursor, table_name: str, col_name: str, sample_size: int = 3
    ) -> List[Any]:
        """
        Execute query to get random sample values for a column.

        Args:
            cursor: Database cursor
            table_name: Name of the table
            col_name: Name of the column
            sample_size: Number of random samples to retrieve (default: 3)

        Returns:
            List of sample values
        """

    @classmethod
    def extract_sample_values_for_column(
        cls, cursor, table_name: str, col_name: str, sample_size: int = 3
    ) -> List[Any]:
        """
        Extract random sample values for a column to provide balanced descriptions.

        Args:
            cursor: Database cursor
            table_name: Name of the table
            col_name: Name of the column
            sample_size: Number of random samples to retrieve (default: 3)

        Returns:
            List of sample values (converted to strings), or empty list
        """
        # Get sample values using database-specific implementation
        sample_values = cls._execute_sample_query(cursor, table_name, col_name, sample_size)

        if sample_values:
            # Check first value type to avoid objects like dict/bytes
            first_val = sample_values[0]
            if isinstance(first_val, (str, int, float)):
                return [str(v) for v in sample_values]

        return []
