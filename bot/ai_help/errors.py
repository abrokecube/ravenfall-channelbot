"""Errors raised by the OpenCode client.

They live apart from `client.py` so modules that `client.py` imports (like
`compaction.py`) can catch them without a circular import. `client.py`
re-exports them, so `from bot.ai_help.client import AiClientError` keeps working.
"""

from __future__ import annotations


class AiClientError(Exception):
    """The model couldn't be reached or gave a reply that can't be used."""


class QuotaExceededError(AiClientError):
    """The provider refused for quota or rate limits. The circuit breaker is open."""


class AiUnavailableError(AiClientError):
    """The circuit breaker is open, so no request was made."""


class ProviderError(AiClientError):
    """One provider failed a request in a way another model in the chain might not.

    Attributes:
        kind: What went wrong: `first_token_timeout`, `stall`, `total_timeout`,
            `slow_tps`, `connection`, `http_5xx`, `overloaded`, `rate_limited`,
            `broken_stream`, `bad_response` or `refused`.
        tps: The measured tokens per second when the stream was cut off, if any.
        wasted_tokens: Estimated output tokens thrown away by the cut-off.
    """

    # Kinds that say the provider is slow or unhealthy, so it's skipped for a while.
    DEGRADING = frozenset({
        "first_token_timeout", "stall", "total_timeout", "slow_tps", "connection",
        "http_5xx", "overloaded", "broken_stream",
    })

    def __init__(self, message: str, kind: str, *, tps: float | None = None, wasted_tokens: int = 0):
        super().__init__(message)
        self.kind = kind
        self.tps = tps
        self.wasted_tokens = wasted_tokens

    @property
    def degrades(self) -> bool:
        """Whether this failure marks the model as degraded."""
        return self.kind in self.DEGRADING
