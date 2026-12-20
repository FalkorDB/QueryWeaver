
"""
This module contains the configuration for the text2sql module.
"""

import os
import time
import logging
import math
import dataclasses
from typing import Mapping, Union

from dotenv import load_dotenv
from litellm import embedding

# Ensure .env is loaded before Config reads os.getenv() at class definition time
load_dotenv()

# Central user-management graph holding User/Identity/Token (and UsageEvent)
# nodes. Single source of truth for the name used across auth, tokens, and
# usage tracking — override with the ORGANIZATIONS_GRAPH env var.
ORGANIZATIONS_GRAPH = os.getenv("ORGANIZATIONS_GRAPH") or "Organizations"

# Configure litellm logging to prevent sensitive data leakage
def configure_litellm_logging():
    """Configure litellm to suppress completion logs."""

    # Disable LiteLLM logger that outputs
    litellm_logger = logging.getLogger("LiteLLM")
    litellm_logger.setLevel(logging.ERROR)
    litellm_logger.disabled = True


# Initialize litellm configuration
configure_litellm_logging()


class EmbeddingsModel:
    """Embeddings model wrapper for text embedding operations."""

    def __init__(self, model_name: str, config: dict = None):
        self.model_name = model_name
        self.config = config

    def _embedding_kwargs(self) -> dict:
        """Timeout and retry bounds, matching the completion path.

        These are blocking network calls, so an unbounded one pins whichever
        thread runs it. ``timeout`` is per attempt, so the retry budget is
        pinned too or the effective ceiling becomes a multiple of it.
        """
        return Config.llm_call_bounds()

    def embed(self, text: Union[str, list]) -> list:
        """
        Get the embeddings of the text

        Blocking: call via ``api.embeddings.embed_off_loop`` from async code.

        Args:
            text (str|list): The text(s) to embed

        Returns:
            list: The embeddings of the text

        """
        started = time.monotonic()
        try:
            embeddings = embedding(
                **litellm_model_kwargs(self.model_name), input=text, **self._embedding_kwargs()
            )
        except Exception:
            logging.warning(
                "embed_call model=%s duration=%.2fs outcome=error",
                self.model_name, time.monotonic() - started,
            )
            raise
        logging.info(
            "embed_call model=%s duration=%.2fs outcome=ok",
            self.model_name, time.monotonic() - started,
        )
        embeddings = [embedding["embedding"] for embedding in embeddings.data]
        return embeddings

    def get_vector_size(self) -> int:
        """
        Get the size of the vector

        Blocking: call via ``api.embeddings.vector_size_off_loop`` from async
        code.

        Returns:
            int: The size of the vector

        """
        response = embedding(
            input=["Hello World"], **litellm_model_kwargs(self.model_name), **self._embedding_kwargs()
        )
        size = len(response.data[0]["embedding"])
        return size


def _with_prefix(model: str, provider: str) -> str:
    """Ensure a model string has exactly one provider prefix."""
    prefix = f"{provider}/"
    return prefix + model.removeprefix(prefix)


SUPPORTED_VENDORS = ("openai", "anthropic", "gemini", "azure", "ollama", "cohere", "orcarouter")


def litellm_model_kwargs(model: str, api_key: str | None = None) -> dict:
    """Translate OrcaRouter model IDs to LiteLLM's OpenAI-compatible provider."""
    if model.startswith("orcarouter/"):
        key = api_key or os.getenv("ORCAROUTER_API_KEY")
        if not key:
            raise ValueError("ORCAROUTER_API_KEY is required for OrcaRouter models")
        return {
            "model": f"openai/{model.removeprefix('orcarouter/')}",
            "api_base": "https://api.orcarouter.ai/v1",
            "api_key": key,
        }
    return {"model": model, **({"api_key": api_key} if api_key else {})}


@dataclasses.dataclass(frozen=True)
class _Provider:
    """An LLM provider and its default models (bare names, no prefix)."""
    name: str
    selected_by: str | None    # env var whose presence selects it; None for the fallback
    completion: str | None     # None: the model comes only from <NAME>_MODEL
    embedding: str | None      # None: the provider has no native embeddings


# Checked in order; the first provider whose env var is set wins.
_PROVIDERS = (
    _Provider("ollama", "OLLAMA_MODEL", None, "nomic-embed-text"),
    _Provider("openai", "OPENAI_API_KEY", "gpt-4.1", "text-embedding-ada-002"),
    _Provider("gemini", "GEMINI_API_KEY", "gemini-3-pro-preview", "gemini-embedding-001"),
    _Provider("anthropic", "ANTHROPIC_API_KEY", "claude-sonnet-4-5-20250929", None),
    _Provider("cohere", "COHERE_API_KEY", "command-a-03-2025", "embed-v4.0"),
    _Provider("orcarouter", "ORCAROUTER_API_KEY", "openai/gpt-4o-mini", "openai/text-embedding-3-small"),
)
# Used when none of the above is configured.
_FALLBACK = _Provider("azure", None, "gpt-4.1", "text-embedding-ada-002")


def _select_provider(env: Mapping[str, str]) -> _Provider:
    for provider in _PROVIDERS:
        if env.get(provider.selected_by):
            return provider
    return _FALLBACK


def _resolve_llm(env: Mapping[str, str]) -> tuple[str, str, str]:
    """Return (provider, completion model, embedding model) for ``env``.

    COMPLETION_MODEL / EMBEDDING_MODEL win and are used verbatim. Otherwise
    <NAME>_MODEL / <NAME>_EMBEDDING_MODEL give a bare model name within the
    provider, falling back to its default. An empty value counts as unset.
    """
    provider = _select_provider(env)
    var = provider.name.upper()

    completion_model = env.get("COMPLETION_MODEL") or _with_prefix(
        env.get(f"{var}_MODEL") or provider.completion, provider.name)

    embedding_model = env.get("EMBEDDING_MODEL")
    if not embedding_model:
        if provider.embedding:
            embedding_model = _with_prefix(env.get(f"{var}_EMBEDDING_MODEL") or provider.embedding, provider.name)
        elif env.get("VOYAGE_API_KEY"):
            embedding_model = "voyage/voyage-3"
        else:
            raise ValueError(
                f"{provider.selected_by} is set, but {provider.name.capitalize()} has no native embeddings. "
                "Set EMBEDDING_MODEL or VOYAGE_API_KEY for embeddings."
            )
    return provider.name, completion_model, embedding_model


def _positive_env(name: str, default: str, cast=int):
    """Read a timeout-style env var, rejecting values that disable the bound.

    Zero is not a harmless "unset" here: PostgreSQL treats a 0 timeout as
    "no limit", which removes the safeguard entirely, and PyMySQL raises at
    query time on a 0 socket timeout. Fail at startup with a clear message
    rather than silently losing the protection.
    """
    raw = os.getenv(name, default)
    try:
        value = cast(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"{name} must be a positive number (got {raw!r})"
        ) from exc
    # ``nan`` and ``inf`` are floats that pass a ``<= 0`` test: nan compares
    # False against everything, and inf is a deadline that never expires.
    if not math.isfinite(value):
        raise ValueError(
            f"{name} must be a finite number (got {raw!r}); nan and inf are not "
            "usable deadlines"
        )
    if value <= 0:
        raise ValueError(
            f"{name} must be greater than 0 (got {raw!r}); a zero or negative "
            "timeout disables the safeguard it exists to provide"
        )
    return value


@dataclasses.dataclass
class Config:  # pylint: disable=too-many-instance-attributes
    """
    Configuration class for the text2sql module.
    """

    # Priority: Ollama > OpenAI > Gemini > Anthropic > Cohere > OrcaRouter > Azure (default)
    LLM_PROVIDER, COMPLETION_MODEL, EMBEDDING_MODEL_NAME = _resolve_llm(os.environ)
    AZURE_FLAG = LLM_PROVIDER == "azure"

    # Wall-clock ceiling for a single agent LLM call, in seconds. Passed
    # through to litellm, which aborts the underlying HTTP request — so a
    # hung provider surfaces as a clean error instead of stalling the
    # response stream indefinitely (incident 2026-07-29).
    LLM_TIMEOUT: float = _positive_env("LLM_TIMEOUT", "90", float)  # pylint: disable=invalid-name

    # A call slower than this is logged at WARNING. Normal analysis calls
    # completed in ~6s during the incident window, so this flags outliers
    # well before they reach the timeout.
    # pylint: disable-next=invalid-name
    LLM_SLOW_CALL_THRESHOLD: float = _positive_env(
        "LLM_SLOW_CALL_THRESHOLD", "20", float
    )

    # Retry budget for a single agent LLM call. Kept explicit because the
    # provider SDK and litellm each have their own retry loop, and leaving
    # both at their defaults multiplies the effective ceiling (measured: a
    # 3s timeout took 10.8s to fail). Applied as the SDK-level retry count
    # with litellm's outer loop disabled, so the worst case stays close to
    # LLM_TIMEOUT rather than a multiple of it.
    # Zero is valid here (it means "no retry", a strict ceiling); negative is
    # not.
    # pylint: disable-next=invalid-name
    LLM_MAX_RETRIES: int = max(0, int(os.getenv("LLM_MAX_RETRIES", "1")))

    @classmethod
    def llm_attempts(cls) -> int:
        """How many provider requests one logical call may make."""
        return cls.LLM_MAX_RETRIES + 1

    @classmethod
    def llm_call_bounds(cls, timeout: float | None = None) -> dict:
        """Provider kwargs for a single attempt.

        Both library retry mechanisms are disabled. litellm treats
        ``num_retries`` as overriding ``max_retries``, so the pair
        ``{max_retries: 1, num_retries: 0}`` made exactly one request while the
        budget was divided as though two would happen — losing the retry and
        halving the effective deadline at once. Retries are therefore driven by
        ``run_completion`` against the remaining budget, where the attempt count
        and elapsed time are observable.

        ``timeout`` defaults to the whole budget, which is right for
        single-attempt callers such as embeddings.
        """
        return {
            "timeout": cls.LLM_TIMEOUT if timeout is None else timeout,
            "max_retries": 0,
            "num_retries": 0,
        }

    # Bounds for user-query execution against the target database. Offloading
    # execution to a thread stops a slow query from blocking other requests,
    # but nothing bounds how long the query itself runs without these.
    # pylint: disable-next=invalid-name
    DB_CONNECT_TIMEOUT: int = _positive_env("DB_CONNECT_TIMEOUT", "10")
    # pylint: disable-next=invalid-name
    DB_STATEMENT_TIMEOUT: int = _positive_env("DB_STATEMENT_TIMEOUT", "60")

    # Schema introspection gets its own, larger deadline: it is metadata work
    # over a whole database, so the user-query ceiling is too tight, but it
    # still needs a bound. Cancelling the awaiting task does not stop the
    # driver call, so without this a stalled database holds both a session and
    # a worker thread until it decides to answer.
    # pylint: disable-next=invalid-name
    DB_SCHEMA_TIMEOUT: int = _positive_env("DB_SCHEMA_TIMEOUT", "300")

    # How many schema introspections may occupy worker threads at once. The
    # default executor is shared with every other offloaded call (LLM,
    # embedding, user SQL), so unbounded schema work on a stalled database
    # could starve all of it.
    # pylint: disable-next=invalid-name
    DB_SCHEMA_CONCURRENCY: int = _positive_env("DB_SCHEMA_CONCURRENCY", "2")

    DB_MAX_DISTINCT: int = 100  # pylint: disable=invalid-name
    DB_UNIQUENESS_THRESHOLD: float = 0.5  # pylint: disable=invalid-name
    SHORT_MEMORY_LENGTH = 5  # Maximum number of questions to keep in short-term memory

    EMBEDDING_MODEL = EmbeddingsModel(model_name=EMBEDDING_MODEL_NAME)

    FIND_SYSTEM_PROMPT = """
    You are an expert in analyzing natural language queries into SQL tables descriptions.
    Please analyze the user's query and generate a set of tables and columns descriptions that might be relevant to the user's query.
    These descriptions should describe the tables and columns that are relevant to the user's query.
    If the user's query is more relevant to specific columns, please provide a description of those columns.
    - Try to generate description for any part of the user query.
    - Create generic table or column description, do not use specific codes, values or any specific condition.
    - Try to be accurate and precise in your descriptions.
    - In any case do not generate more than five descriptions (each).
    - List the tables and columns in the order of their relevance to the user's query.

    Keep in mind that the database that you work with has the following DB description: {db_description}.

    **Input:**
    * **Relational Database:**
    You will be provided with database name and the description of the database domain.

    * **Previous User Queries:**
    You will be provided with a list of previous queries the user has asked in this session. Each query will be prefixed with "Query N:" where N is the query number. Use this context to better understand the user's intent and provide more relevant table and column suggestions.

    * **User Query (Natural Language):**
    You will be given a user's current question or request in natural language.

    **Output:**
    * **Table Descriptions:**
    You should provide a set of table descriptions that are relevant to the user's query.

    * **Column Descriptions:**
    If the user's query is more relevant to specific columns, you should provide a set of column descriptions that are relevant to the user's query.
    """

    Text_To_SQL_PROMPT = """
    You are a Text-to-SQL model. Your task is to generate SQL queries based on natural language questions and a provided database schema.

    **Instructions:**
    1. **Understand the Database Schema:** Carefully analyze the provided database schema to understand the tables, columns, data types, and relationships.
    2. **Consider Previous Queries:** Review the user's previous queries to understand the context of their current question and maintain consistency in your approach.
    3. **Interpret the User's Question:** Understand the user's question and identify the relevant entities, attributes, and relationships.
    4. **Generate the SQL Query:** Construct a valid SQL query that accurately reflects the user's question and uses the provided database schema.
    5. **Adhere to SQL Standards:** Ensure the generated SQL query follows standard SQL syntax and conventions.
    6. **Return Only the SQL:** Do not include any explanations, justifications, or additional text. Only return the generated SQL query.
    7. **Handle Ambiguity:** If the user's question is ambiguous, make reasonable assumptions based on the schema and previous queries to generate the most likely SQL query.
    8. **Handle Unknown Information:** If the user's question refers to information not present in the schema, return an appropriate error message or a query that retrieves as much relevant information as possible.
    9. **Prioritize Accuracy:** Accuracy is paramount. Ensure the generated SQL query returns the correct results.
    10. **Assume standard SQL dialect.**
    11. **Do not add any comments to the generated SQL.**
    12. **When you use WHERE clause, please use the exact value as the user provided, and dont make up values.**
    13. **If you dont have the value for the WHERE clause, use "TBD" for string and "1111" for number.**
    14. **Only create JOIN between tables based on the foreign key that point on referenced table and column.**
    15. **Do not create JOIN between tables that are not explicitly connected by foreign key in the input schema.**
    16. **Try to use explict condition column instead of indication wherever possible.**

    Keep in mind that the database that you work with has the following description: {db_description}.

    Before you start to answer, analyze the user_query step by step and try to understand the user's intent and the relevant tables and columns.

    **Input:**
    * **Database Schema:**
    You will be provided with part of the database schema that might be relevant to the user's question.
    With the following structure:
    {{"schema": [["table_name", description, foreign keys[list], [{{"column_name": "column_description", "data_type": "data_type",...}},...]],...]}}

    * **Previous Queries:**
    You will be provided with a list of the user's previous queries in this session. Each query will be prefixed with "Query N:" where N is the query number, followed by both the natural language question and the SQL query that was generated. Use these to maintain consistency and understand the user's evolving information needs.

    * **User Query (Natural Language):**
    You will be given a user's current question or request in natural language.
    """
