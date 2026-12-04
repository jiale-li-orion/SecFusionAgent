import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from packages.sources.adapters.nvd import NVDAdapter
from packages.sources.contracts import AcquisitionTrigger, SourceState
from packages.sources.errors import SourceFetchFailed
from packages.sources.registry.loader import load_source_definitions

FIXTURE = Path("tests/fixtures/nvd_cve_page.json")
PAYLOAD = json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_discover_and_fetch_reuse_inline_nvd_payload() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=PAYLOAD)

    transport = httpx.MockTransport(handler)
    source = next(
        item
        for item in load_source_definitions(Path("config/sources"))
        if item.source_id == "nvd-cves-2"
    )
    now = datetime(2026, 9, 25, 2, 0, tzinfo=UTC)
    async with httpx.AsyncClient(transport=transport) as client:
        adapter = NVDAdapter(client, now=lambda: now)
        batch = await adapter.discover(source, SourceState())
        assert len(batch.items) == 1
        ref = batch.items[0]
        assert ref.external_object_id == "CVE-2026-42424"
        envelope = await adapter.fetch(
            source,
            ref,
            acquisition_run_id="run-1",
            trigger=AcquisitionTrigger.SCHEDULED,
        )

    assert len(requests) == 1
    assert envelope.source_id == source.source_id
    assert envelope.external_object_id == "CVE-2026-42424"
    assert envelope.external_revision == "2026-09-25T01:45:00+00:00"
    assert envelope.idempotency_key
    assert batch.next_cursor == {"last_modified": now.isoformat()}


def test_source_registry_loads_nvd_contract() -> None:
    definitions = load_source_definitions(Path("config/sources"))
    by_id = {item.source_id: item for item in definitions}
    assert {
        "nvd-cves-2",
        "osv-vulnerabilities",
        "github-global-advisories",
        "cisa-kev",
    }.issubset(by_id)
    assert by_id["nvd-cves-2"].retention_mode.value == "hot_window"


@pytest.mark.asyncio
async def test_discover_reads_all_nvd_pages_before_returning_cursor() -> None:
    pages = [
        {
            "totalResults": 2,
            "vulnerabilities": [
                {
                    "cve": {
                        "id": "CVE-2026-40001",
                        "published": "2026-09-25T00:00:00.000",
                        "lastModified": "2026-09-25T01:00:00.000",
                    }
                }
            ],
        },
        {
            "totalResults": 2,
            "vulnerabilities": [
                {
                    "cve": {
                        "id": "CVE-2026-40002",
                        "published": "2026-09-25T00:30:00.000",
                        "lastModified": "2026-09-25T01:30:00.000",
                    }
                }
            ],
        },
    ]
    seen_start_indices: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        start_index = request.url.params.get("startIndex", "0")
        seen_start_indices.append(start_index)
        return httpx.Response(200, json=pages[int(start_index)])

    source = next(
        item
        for item in load_source_definitions(Path("config/sources"))
        if item.source_id == "nvd-cves-2"
    )
    source = source.model_copy(
        update={"discovery_method": {**source.discovery_method, "results_per_page": 1}}
    )
    now = datetime(2026, 9, 25, 2, 0, tzinfo=UTC)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = await NVDAdapter(client, now=lambda: now).discover(source, SourceState())

    assert [item.external_object_id for item in batch.items] == [
        "CVE-2026-40001",
        "CVE-2026-40002",
    ]
    assert seen_start_indices == ["0", "1"]
    assert batch.next_cursor == {"last_modified": now.isoformat()}


@pytest.mark.asyncio
async def test_nvd_catchup_limits_window_and_restarts_failed_batch() -> None:
    now = datetime(2026, 12, 2, 8, tzinfo=UTC)
    start = now - timedelta(days=121)
    end = start + timedelta(days=1)
    requests: list[httpx.Request] = []
    fail = True

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        index = int(request.url.params["startIndex"])
        if index == 1 and fail:
            return httpx.Response(503)
        first_window = request.url.params["lastModStartDate"] == start.isoformat(
            timespec="milliseconds"
        )
        boundary_record = not first_window or index == 1
        page = {
            "cve": {
                "id": "CVE-2026-42424" if boundary_record else "CVE-2026-42425",
                "lastModified": (
                    end if boundary_record else start + timedelta(hours=1)
                ).isoformat(),
            }
        }
        return httpx.Response(
            200, json={"totalResults": 2 if first_window else 1, "vulnerabilities": [page]}
        )

    source = next(
        s for s in load_source_definitions(Path("config/sources")) if s.adapter_type == "nvd"
    )
    source = source.model_copy(
        update={"discovery_method": {**source.discovery_method, "results_per_page": 1}}
    )
    state = SourceState(cursor={"last_modified": start.isoformat()})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = NVDAdapter(client, now=lambda: now)
        with pytest.raises(SourceFetchFailed, match="503"):
            await adapter.discover(source, state)
        assert state.cursor == {"last_modified": start.isoformat()}
        fail = False
        first = await adapter.discover(source, state)
        assert first.next_cursor == {"last_modified": end.isoformat(), "backfill_pending": True}
        second = await adapter.discover(source, SourceState(cursor=first.next_cursor))
        assert second.next_cursor == {
            "last_modified": (end + timedelta(days=1)).isoformat(),
            "backfill_pending": True,
        }
        first_ref, second_ref = first.items[-1], second.items[0]
        assert first_ref.external_revision == second_ref.external_revision
        assert first_ref.external_object_id == second_ref.external_object_id

    assert [r.url.params["startIndex"] for r in requests] == ["0", "1", "0", "1", "0"]
    for request in requests[:4]:
        assert request.url.params["lastModStartDate"] == start.isoformat(timespec="milliseconds")
        assert request.url.params["lastModEndDate"] == end.isoformat(timespec="milliseconds")
    assert requests[-1].url.params["lastModStartDate"] == end.isoformat(timespec="milliseconds")
