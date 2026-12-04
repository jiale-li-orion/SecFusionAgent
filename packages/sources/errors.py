from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

_LAST_HTTP_DATE = datetime.max.replace(tzinfo=UTC)


class SourceError(RuntimeError):
    """Base class for provider-boundary failures."""


class SourceRateLimited(SourceError):
    def __init__(self, message: str, *, retry_after_seconds: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds

    @classmethod
    def from_headers(
        cls, message: str, headers: Mapping[str, str], *, reset_epoch: str | None = None
    ) -> SourceRateLimited:
        """Preserve the provider's minimum delay, expressed in seconds or as an HTTP date."""
        raw = headers.get("retry-after")
        now = datetime.now(UTC)
        max_delay = (_LAST_HTTP_DATE - now).total_seconds() - 1
        if raw is not None:
            try:
                seconds = float(raw)
            except ValueError:
                try:
                    instant = parsedate_to_datetime(raw)
                    seconds = (instant - now).total_seconds()
                except (ValueError, TypeError, OverflowError):
                    seconds = math.nan
            if math.isfinite(seconds) and 0 <= seconds <= max_delay:
                return cls(message, retry_after_seconds=seconds)
        if reset_epoch is not None:
            try:
                delay = float(reset_epoch) - now.timestamp()
            except ValueError:
                delay = math.nan
            if math.isfinite(delay) and delay <= max_delay:
                return cls(message, retry_after_seconds=max(0.0, delay))
        return cls(message)


class SourceAuthFailed(SourceError):
    pass


class SourceAccessBlocked(SourceError):
    """A public/provider endpoint rejected automated access (for example HTTP 403)."""

    pass


class SourceSchemaChanged(SourceError):
    pass


class SourceFetchFailed(SourceError):
    pass


class SourceConfigurationError(SourceError):
    """Configured source cannot be executed by the active runtime composition."""
