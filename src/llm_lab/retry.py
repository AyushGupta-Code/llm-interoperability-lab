"""Shared bounded retry configuration for the gateway and SDK."""

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from pydantic import Field

from .models import Contract

TRANSIENT = frozenset({408, 429, 500, 502, 503, 504})


class RetryPolicy(Contract):
    attempts: int = Field(default=1, ge=1, le=5)
    backoff: float = Field(default=0.1, ge=0, le=10)
    max_delay: float = Field(default=2, ge=0, le=30)

    def delay(self, attempt: int, retry_after: str | None = None) -> float:
        """Return a capped exponential or server-specified delay."""
        delay: float = self.backoff * 2**attempt
        if retry_after:
            try:
                delay = float(retry_after)
            except ValueError:
                try:
                    when = parsedate_to_datetime(retry_after)
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=UTC)
                    delay = (when - datetime.now(UTC)).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    pass
        return min(self.max_delay, max(0.0, delay))
