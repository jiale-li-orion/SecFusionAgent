from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from packages.sources.adapters.html_index import HTMLIndexAdapter
from packages.sources.contracts import (
    AcquisitionTrigger,
    QuerySpec,
    RetentionMode,
    SourceDefinition,
    SourceRole,
    SourceState,
)
from packages.sources.errors import SourceAccessBlocked

SOURCE = SourceDefinition(
    source_id="vendor-security-html",
    adapter_type="html_index",
    source_class="vendor_security_research",
    authority_scope=["security_advisory", "technical_analysis"],
    source_role=SourceRole.FORENSIC,
    source_family="example-security",
    access_mode="html_index",
    update_semantics="mutable_article",
    discovery_method={
        "index_url": "https://security.example.test/research",
        "item_selector": "article.card",
        "link_selector": "a.title",
        "title_selector": "h2",
        "allowed_hosts": ["security.example.test"],
        "max_items": 10,
    },
    retention_mode=RetentionMode.DURABLE_MANAGED,
)

INDEX = """
<html><body><main>
  <article class="card"><h2>Incident A</h2><a class="title" href="/research/a">read</a></article>
  <article class="card"><h2>Incident B</h2><a class="title" href="https://security.example.test/research/b">read</a></article>
  <article class="card"><h2>External</h2><a class="title" href="https://evil.example/x">read</a></article>
</main></body></html>
"""
ARTICLE = (
    b"<html><body><article><h1>Incident A</h1><p>Root cause details.</p></article></body></html>"
)


def _transport(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/research":
        return httpx.Response(200, text=INDEX, headers={"content-type": "text/html"})
    if request.url.path == "/research/a":
        return httpx.Response(
            200,
            content=ARTICLE,
            headers={
                "content-type": "text/html; charset=utf-8",
                "etag": '"article-a-v2"',
                "last-modified": "Fri, 26 Sep 2026 03:00:00 GMT",
            },
        )
    if request.url.path == "/research/b":
        return httpx.Response(200, content=ARTICLE, headers={"content-type": "text/html"})
    return httpx.Response(404)


@pytest.mark.asyncio
async def test_html_index_discovery_cursor_and_fetch() -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(_transport)) as client:
        adapter = HTMLIndexAdapter(client)
        first = await adapter.discover(SOURCE, SourceState())
        assert len(first.items) == 2
        assert [item.locator["title"] for item in first.items] == ["Incident A", "Incident B"]
        assert all("evil.example" not in (item.canonical_url or "") for item in first.items)

        replay = await adapter.discover(SOURCE, SourceState(cursor=first.next_cursor))
        assert replay.items == []

        envelope = await adapter.fetch(
            SOURCE,
            first.items[0],
            acquisition_run_id=str(uuid4()),
            trigger=AcquisitionTrigger.SCHEDULED,
        )
        assert envelope.media_type == "text/html"
        assert envelope.body == ARTICLE
        assert envelope.external_revision == '"article-a-v2"'
        assert envelope.updated_at == datetime(2026, 9, 26, 3, 0, tzinfo=UTC)
        assert envelope.request_metadata["title"] == "Incident A"


@pytest.mark.asyncio
async def test_html_index_revalidates_unchanged_window_after_bounded_interval() -> None:
    current = [datetime(2026, 9, 26, 0, 0, tzinfo=UTC)]
    source = SOURCE.model_copy(
        update={"schedule_policy": {"enabled": True, "interval_seconds": 21600}}
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_transport)) as client:
        adapter = HTMLIndexAdapter(client, now=lambda: current[0])
        first = await adapter.discover(source, SourceState())
        assert len(first.items) == 2
        assert first.next_cursor["last_revalidated_at"] == current[0].isoformat()

        current[0] += timedelta(hours=6)
        replay = await adapter.discover(source, SourceState(cursor=first.next_cursor))
        assert replay.items == []
        assert replay.next_cursor["last_revalidated_at"] == first.next_cursor["last_revalidated_at"]

        current[0] += timedelta(hours=18)
        revalidated = await adapter.discover(source, SourceState(cursor=replay.next_cursor))
        assert len(revalidated.items) == 2
        assert revalidated.next_cursor["last_revalidated_at"] == current[0].isoformat()


@pytest.mark.asyncio
async def test_html_index_query_enforces_allowed_host() -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(_transport)) as client:
        adapter = HTMLIndexAdapter(client)
        result = await adapter.query(
            SOURCE,
            QuerySpec(filters={"url": "https://security.example.test/research/a"}),
            acquisition_run_id=str(uuid4()),
            trigger=AcquisitionTrigger.INVESTIGATION,
        )
        assert len(result) == 1
        assert result[0].request_metadata["title"] == "Incident A"
        with pytest.raises(ValueError, match="allowed_hosts"):
            await adapter.query(
                SOURCE,
                QuerySpec(filters={"url": "https://evil.example/x"}),
                acquisition_run_id=str(uuid4()),
                trigger=AcquisitionTrigger.INVESTIGATION,
            )


@pytest.mark.asyncio
async def test_html_index_rejects_cross_host_redirect_before_request() -> None:
    requested: list[str] = []

    def transport(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://evil.example/private"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        with pytest.raises(SourceAccessBlocked, match="allowed_hosts"):
            await HTMLIndexAdapter(client).query(
                SOURCE,
                QuerySpec(filters={"url": "https://security.example.test/research/a"}),
                acquisition_run_id=str(uuid4()),
                trigger=AcquisitionTrigger.INVESTIGATION,
            )
    assert requested == ["https://security.example.test/research/a"]


@pytest.mark.asyncio
async def test_html_index_can_fetch_configured_pdf_document() -> None:
    source = SOURCE.model_copy(
        update={
            "discovery_method": {
                **SOURCE.discovery_method,
                "allowed_media_types": ["text/html", "application/pdf"],
            }
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/research":
            return httpx.Response(
                200,
                text=(
                    '<article class="card"><h2>System card</h2>'
                    '<a class="title" href="/cards/model.pdf">read</a></article>'
                ),
                headers={"content-type": "text/html"},
                request=request,
            )
        if request.url.path == "/cards/model.pdf":
            return httpx.Response(
                200,
                content=b"%PDF-1.7 fixture",
                headers={"content-type": "application/pdf"},
                request=request,
            )
        return httpx.Response(404, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = HTMLIndexAdapter(client)
        batch = await adapter.discover(source, SourceState())
        envelope = await adapter.fetch(
            source,
            batch.items[0],
            acquisition_run_id="00000000-0000-0000-0000-000000000009",
            trigger=AcquisitionTrigger.SCHEDULED,
        )
    assert envelope.media_type == "application/pdf"
    assert envelope.body == b"%PDF-1.7 fixture"


@pytest.mark.asyncio
async def test_html_fetch_replaces_discovery_title_with_article_metadata() -> None:
    from packages.sources.contracts import DiscoveredRef

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                text=(
                    "<h1>Original research title</h1>"
                    '<meta property="article:published_time" content="2025-05-14T09:00:00Z">'
                ),
                headers={
                    "content-type": "text/html",
                    "last-modified": "Thu, 15 Oct 2026 00:00:00 GMT",
                },
            )
        )
    ) as client:
        result = await HTMLIndexAdapter(client).fetch(
            SOURCE,
            DiscoveredRef(
                external_object_id="old-article",
                canonical_url="https://security.example.test/research/2026-10-15",
                locator={"title": "Read more Marketing category"},
            ),
            acquisition_run_id=str(uuid4()),
            trigger=AcquisitionTrigger.SCHEDULED,
        )
    assert result.request_metadata["title"] == "Original research title"
    assert result.request_metadata["discovery_title"] == "Read more Marketing category"
    assert result.request_metadata["title_origin"] == "html:h1"
    assert result.published_at == datetime(2025, 5, 14, 9, tzinfo=UTC)


@pytest.mark.asyncio
async def test_registered_research_index_tracks_new_headlines_through_site_redesigns():
    from pathlib import Path

    from packages.sources.registry.loader import load_source_definitions

    source = next(
        item
        for item in load_source_definitions(Path("config/sources"))
        if item.source_id == "transluce-research"
    )
    index = (
        '<main><a href="/about">About</a><h3><a href="/another-paper">Paper A</a></h3>'
        '<a href="/later-paper"><h3>Paper B</h3></a>'
        '<h3><a href="https://unregistered.invalid/report">Other site</a></h3></main>'
    )

    def respond(request):
        assert str(request.url) == "https://transluce.org/research"
        return httpx.Response(200, text=index)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await HTMLIndexAdapter(client).discover(source, SourceState())
    assert [item.canonical_url for item in result.items] == [
        "https://transluce.org/another-paper",
        "https://transluce.org/later-paper",
    ]


@pytest.mark.asyncio
async def test_system_card_index_uses_the_official_model_column_instead_of_the_link_label():
    from pathlib import Path

    from packages.sources.registry.loader import load_source_definitions

    source = next(
        item
        for item in load_source_definitions(Path("config/sources"))
        if item.source_id == "anthropic-system-cards"
    )
    html = (
        '<div class="build_row"><div class="font build_cell">Example Model 4.6</div>'
        '<div class="font build_cell">February 2026</div><div class="font build_cell">'
        '<a href="https://assets.claude.com/example.pdf">Read system card</a></div></div>'
    )

    def serve(request):
        return httpx.Response(200, text=html)

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        result = await HTMLIndexAdapter(client).discover(source, SourceState())
    assert [(item.locator["title"], item.canonical_url) for item in result.items] == [
        ("Example Model 4.6", "https://assets.claude.com/example.pdf")
    ]
