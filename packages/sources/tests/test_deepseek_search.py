import json

import httpx
import pytest

from packages.sources.adapters.deepseek_search import (
    SEARCH_URL,
    DeepSeekSearchAdapter,
    DeepSeekSearchError,
)


def result(url, **extra):
    return {
        "title": "<b>Bulletin</b>",
        "url": url,
        "snippet": "A <mark>patch</mark><script>bad()</script>",
        "site_name": "<em>Vendor</em>",
        "date": "2026-11-02T00:00:00+00:00",
        **extra,
    }


@pytest.mark.asyncio
async def test_search_returns_plain_public_candidates_and_sends_only_explicit_query():
    dangerous = [
        "http://localhost",
        "http://intra",
        "http://10.2.0.1/a",
        "http://127.1",
        "http://0x7f000001",
        "https://corp.internal/a",
        "http://[::1]/x",
        "https://x:y@public.org",
        "javascript:alert(1)",
        "https://ex.org\\@127.0.0.1/",
    ]
    calls = []

    def handle(req):
        calls.append(str(req.url))
        assert req.method == "POST" and str(req.url) == SEARCH_URL
        assert req.headers["Authorization"] == "Bearer fixture"
        assert json.loads(req.content) == {"query": "文档", "count": 2, "need_content": False}
        return httpx.Response(
            200,
            json={
                "results": [
                    *(result(x) for x in dangerous),
                    result("https://Docs.Example.org:443/release#one"),
                    result("https://docs.example.org/release#two"),
                    result("http://help.example.org/notes", site_name=None, date=None),
                    result("https://more.example.org"),
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        rows = await DeepSeekSearchAdapter(client, api_key="fixture").search(" 文档 ", count=2)
    assert calls == [SEARCH_URL]
    assert [(r.title, r.snippet, r.source, r.date, r.url) for r in rows] == [
        (
            "Bulletin",
            "A patch",
            "Vendor",
            "2026-11-02T00:00:00+00:00",
            "https://docs.example.org/release",
        ),
        ("Bulletin", "A patch", None, None, "http://help.example.org/notes"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "search_auth_failed"),
        (402, "search_billing_required"),
        (429, "search_rate_limited"),
        (503, "search_unavailable"),
        (504, "search_timeout"),
        (302, "search_provider_rejected"),
        (400, "search_invalid_query"),
    ],
)
async def test_search_errors_do_not_retry_or_follow_a_redirect(status, code):
    calls = []

    def handle(req):
        calls.append(str(req.url))
        return httpx.Response(
            status,
            headers={"location": "https://elsewhere.example.org/"},
            content=b"provider-private-body",
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), follow_redirects=True
    ) as client:
        with pytest.raises(DeepSeekSearchError) as info:
            await DeepSeekSearchAdapter(client, api_key="fixture-key").search("example")
    assert calls == [SEARCH_URL]
    assert info.value.code == code and info.value.status_code == status
    assert "provider-private-body" not in str(info.value) and "fixture-key" not in str(info.value)


@pytest.mark.asyncio
async def test_search_empty_unavailable_and_bounded_request_inputs():
    seen = []

    def handle(req):
        seen.append(True)
        return httpx.Response(200, json={"results": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = DeepSeekSearchAdapter(client, api_key="fixture")
        for query, count in [("", 1), ("  ", 1), ("安" * 129, 1), ("x", 0), ("x", 6), ("x", True)]:
            with pytest.raises(DeepSeekSearchError):
                await adapter.search(query, count=count)
        with pytest.raises(DeepSeekSearchError, match="search_not_configured"):
            await DeepSeekSearchAdapter(client, api_key="").search("合法")
        assert not seen
        assert await adapter.search("安" * 128) == []
        assert len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"{}", b"{", b"x" * 262145])
async def test_search_rejects_wrong_body_and_oversized_result(body):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=body))
    ) as client:
        with pytest.raises(DeepSeekSearchError, match="search_invalid_response"):
            await DeepSeekSearchAdapter(client, api_key="fixture").search("ok")
