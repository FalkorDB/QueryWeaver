"""Errors raised by the LLM call helpers in ``api.agents.utils``.

These live here rather than in ``api.core.errors``: importing anything under
``api.core`` runs its package ``__init__``, which loads the schema loader,
which imports ``api.agents`` — a cycle when ``api.agents`` is the module being
loaded.
"""

# What a user is told for each kind of unusable completion. Fixed sentences, so
# they can be shown as they are: nothing the provider sent ends up in them.
EMPTY_COMPLETION_MESSAGES = {
    "refused": (
        "The AI model declined to answer this request. "
        "Try rephrasing the question."
    ),
    "truncated": (
        "The AI model ran out of room before it wrote an answer. "
        "Try a simpler question, or a different model."
    ),
    "empty": "The AI model returned an empty answer. Please try again.",
}


class EmptyCompletionError(Exception):
    """The model answered (HTTP 200) with nothing a caller can use.

    A provider can refuse with a 200, or spend all of ``max_tokens`` (thinking
    counts against it) before writing any text. Neither is a transport
    failure, so nothing raised, and the ``None`` or ``""`` failed later as an
    unrelated ``TypeError`` or ``KeyError`` that could only be reported as an
    internal error. ``run_completion`` raises this where the answer arrives
    instead.

    ``reason`` is ``REFUSED``, ``TRUNCATED`` or ``EMPTY``. ``str()`` of the
    error is the matching sentence from ``EMPTY_COMPLETION_MESSAGES``; what the
    provider said stays on the attributes and in the log.
    """

    REFUSED = "refused"
    TRUNCATED = "truncated"
    EMPTY = "empty"

    def __init__(self, reason: str, *, finish_reason: str | None = None,
                 model: str = "", label: str = ""):
        self.reason = reason if reason in EMPTY_COMPLETION_MESSAGES else self.EMPTY
        self.finish_reason = finish_reason
        self.model = model
        self.label = label
        super().__init__(EMPTY_COMPLETION_MESSAGES[self.reason])
