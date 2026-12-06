"""Errors raised by the OpenCode Go client.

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
