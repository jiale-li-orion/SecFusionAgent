"""GitHub rate-limit and access semantics shared by public API adapters."""

from __future__ import annotations

import httpx

from packages.sources.errors import SourceAccessBlocked, SourceAuthFailed, SourceRateLimited


def check_github_access(response: httpx.Response, name: str) -> None:
    if response.status_code == 401:
        raise SourceAuthFailed(f"{name} rejected credentials")
    if response.status_code not in {403, 429}:
        return
    headers = response.headers
    exhausted = headers.get("x-ratelimit-remaining") == "0"
    limited = response.status_code == 429 or exhausted or "retry-after" in headers
    if not limited:
        try:
            detail = response.json()
        except ValueError:
            detail = {}
        message = str(detail.get("message", "")).casefold() if isinstance(detail, dict) else ""
        limited = "rate limit" in message or "abuse detection" in message
    if limited:
        raise SourceRateLimited.from_headers(
            f"{name} rate limit reached",
            headers,
            reset_epoch=headers.get("x-ratelimit-reset") if exhausted else None,
        )
    raise SourceAccessBlocked(f"{name} refused access with HTTP 403")
