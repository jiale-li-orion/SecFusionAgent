from datetime import UTC, datetime
from email.utils import format_datetime
from unittest.mock import patch

import httpx
import pytest

from packages.monitoring.run_service import classify_source_failure
from packages.sources.adapters.github_http import check_github_access
from packages.sources.errors import SourceAccessBlocked, SourceAuthFailed, SourceRateLimited


@pytest.mark.parametrize(
    "code,headers,message,error",
    [
        (401, {}, "Bad credentials", SourceAuthFailed),
        (403, {}, "Resource not accessible by integration", SourceAccessBlocked),
        (403, {"X-RateLimit-Remaining": "0"}, "quota exhausted", SourceRateLimited),
        (403, {}, "You have exceeded a secondary rate limit", SourceRateLimited),
        (429, {"Retry-After": "1800"}, "slow down", SourceRateLimited),
    ],
)
def test_github_access_obeys_provider_signals(code, headers, message, error):
    with pytest.raises(error) as caught:
        check_github_access(
            httpx.Response(code, headers=headers, json={"message": message}), "test"
        )
    if "Retry-After" in headers:
        assert classify_source_failure(caught.value).backoff_seconds == 1800


def test_retry_after_http_date_and_invalid_values():
    now = datetime(2026, 12, 4, tzinfo=UTC)
    later = now.replace(hour=1)
    headers = httpx.Headers({"Retry-After": format_datetime(later, usegmt=True)})
    with patch("packages.sources.errors.datetime") as clock:
        clock.now.return_value = now
        assert SourceRateLimited.from_headers("slow", headers).retry_after_seconds == 3600
        assert (
            SourceRateLimited.from_headers("slow", {"retry-after": "inf"}).retry_after_seconds
            is None
        )


@pytest.mark.parametrize("headers", [{"retry-after": "1e300"}, {"retry-after": "bad"}])
def test_invalid_provider_delay_keeps_source_schedulable(headers):
    failure = SourceRateLimited.from_headers("busy", headers, reset_epoch="1e300")
    assert classify_source_failure(failure).backoff_seconds == 900


def test_provider_fractional_delay_rounds_up():
    delay = SourceRateLimited.from_headers("busy", {"retry-after": "900.1"})
    assert classify_source_failure(delay).backoff_seconds == 901
