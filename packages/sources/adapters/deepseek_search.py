"""One explicit DeepSeek web search. Results are display candidates without evidence authority."""

import asyncio
import json
import re
from datetime import datetime
from ipaddress import ip_address
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import BaseModel
from selectolax.parser import HTMLParser

SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
MAX_RESULTS = 5
_MAX_RESPONSE = 256 * 1024
_DNS_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")
_LOCAL_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".intranet",
    ".lan",
    ".home",
    ".home.arpa",
    ".localdomain",
    ".test",
    ".invalid",
    ".example",
    ".onion",
)


class SearchCandidate(BaseModel):
    title: str
    url: str
    snippet: str
    date: str | None
    source: str | None


class DeepSeekSearchError(Exception):
    def __init__(self, code: str, *, status_code: int | None = None):
        super().__init__(code)
        self.code = code
        self.status_code = status_code


class DeepSeekSearchAdapter:
    def __init__(self, client: httpx.AsyncClient, *, api_key: str) -> None:
        self._client = client
        self._key = api_key

    async def search(self, query: str, *, count: int = MAX_RESULTS) -> list[SearchCandidate]:
        if not isinstance(query, str) or not query.strip() or len(query) > 128:
            raise DeepSeekSearchError("search_invalid_query")
        if type(count) is not int or not 1 <= count <= MAX_RESULTS:
            raise DeepSeekSearchError("search_invalid_count")
        if not self._key:
            raise DeepSeekSearchError("search_not_configured")
        try:
            async with (
                asyncio.timeout(12),
                self._client.stream(
                    "POST",
                    SEARCH_URL,
                    headers={"Authorization": f"Bearer {self._key}"},
                    json={"query": query.strip(), "count": count, "need_content": False},
                    follow_redirects=False,
                    timeout=10.0,
                ) as response,
            ):
                if response.status_code != 200:
                    code = {
                        400: "search_invalid_query",
                        401: "search_auth_failed",
                        402: "search_billing_required",
                        408: "search_timeout",
                        429: "search_rate_limited",
                        504: "search_timeout",
                    }.get(
                        response.status_code,
                        "search_unavailable"
                        if response.status_code >= 500
                        else "search_provider_rejected",
                    )
                    raise DeepSeekSearchError(code, status_code=response.status_code)
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > _MAX_RESPONSE:
                        raise DeepSeekSearchError("search_invalid_response")
                    body.extend(chunk)
        except (TimeoutError, httpx.TimeoutException):
            raise DeepSeekSearchError("search_timeout") from None
        except httpx.RequestError:
            raise DeepSeekSearchError("search_unavailable") from None
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError, RecursionError):
            raise DeepSeekSearchError("search_invalid_response") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            raise DeepSeekSearchError("search_invalid_response")
        seen: set[str] = set()
        candidates = []
        for item in payload["results"]:
            if not isinstance(item, dict):
                continue
            url = _public_link(item.get("url"))
            title = _plain(item.get("title"), 300)
            if not url or url in seen or not title:
                continue
            seen.add(url)
            date = item.get("date")
            if isinstance(date, str):
                try:
                    if datetime.fromisoformat(date).tzinfo is None:
                        date = None
                except ValueError:
                    date = None
            candidates.append(
                SearchCandidate(
                    title=title,
                    url=url,
                    snippet=_plain(item.get("snippet"), 700),
                    date=date if isinstance(date, str) else None,
                    source=_plain(item.get("site_name"), 160) or None,
                )
            )
            if len(candidates) == count:
                break
        return candidates


def _plain(raw: object, maximum: int) -> str:
    if not isinstance(raw, str):
        return ""
    tree = HTMLParser(raw)
    tree.strip_tags(["script", "style", "template", "iframe", "noscript"], recursive=True)
    return " ".join(tree.text(separator=" ", strip=True).split())[:maximum]


def _public_link(raw: object) -> str | None:
    if (
        not isinstance(raw, str)
        or len(raw) > 4096
        or any(c.isspace() or ord(c) < 32 or c == "\\" for c in raw)
    ):
        return None
    try:
        u = urlsplit(raw)
        if u.scheme not in {"http", "https"} or not u.hostname or u.username is not None:
            return None
        host = u.hostname.rstrip(".").encode("idna").decode("ascii").lower()
        port = u.port
        try:
            addr = ip_address(host)
        except ValueError:
            labels = host.split(".")
            if (
                len(labels) < 2
                or host.endswith(_LOCAL_SUFFIXES)
                or not all(_DNS_LABEL.fullmatch(label) for label in labels)
                or not re.search("[a-z]", labels[-1])
                or labels[-1].startswith("0x")
            ):
                return None
        else:
            if not addr.is_global or addr.is_multicast or "%" in host:
                return None
            host = f"[{addr}]" if addr.version == 6 else str(addr)
    except (ValueError, UnicodeError):
        return None
    if port is not None and port != (443 if u.scheme == "https" else 80):
        host += f":{port}"
    return urlunsplit((u.scheme, host, u.path or "/", u.query, ""))
