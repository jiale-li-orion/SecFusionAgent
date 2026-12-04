"""PostgreSQL replay arbitration and unbounded source headings through actual ingestion."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from packages.intelligence.documents.parsers import HTMLDocumentParser
from packages.intelligence.documents.service import ManagedDocumentService
from packages.intelligence.ingestion.evidence import EvidenceIngress
from packages.intelligence.storage.artifacts import ArtifactWriteResult, MemoryArtifactStore
from packages.intelligence.storage.document_models import DocumentChunkModel
from packages.intelligence.storage.evidence_models import EvidenceArtifactModel, ObservationModel
from packages.monitoring.storage.models import AcquisitionRunModel
from packages.shared.config import get_settings
from packages.shared.db import create_engine, create_session_factory
from packages.sources.contracts import AcquisitionTrigger, IngestEnvelope
from packages.sources.registry.loader import load_source_definitions
from packages.sources.registry.service import sync_source_definitions
from packages.sources.storage.models import SourceModel

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.getenv("SECFUSION_RUN_INTEGRATION") != "1", reason="requires PostgreSQL"),
]


@pytest_asyncio.fixture
async def collection_source():
    engine = create_engine(get_settings().database_url)
    factory = create_session_factory(engine)
    original = next(
        source
        for source in load_source_definitions(Path("config/sources"))
        if source.source_id == "arxiv-ai-security"
    )
    source = original.model_copy(update={"source_id": f"integration-evidence-{uuid4().hex}"})
    run_id = str(uuid4())
    now = datetime.now(UTC)
    try:
        async with factory.begin() as session:
            await sync_source_definitions(session, [source])
            session.add(
                AcquisitionRunModel(
                    run_id=run_id,
                    source_id=source.source_id,
                    trigger="scheduled",
                    status="success",
                    created_at=now,
                )
            )
        yield factory, source, run_id, now
    finally:
        async with factory.begin() as session:
            await session.execute(
                delete(ObservationModel).where(ObservationModel.source_id == source.source_id)
            )
            await session.execute(
                delete(AcquisitionRunModel).where(AcquisitionRunModel.run_id == run_id)
            )
            await session.execute(
                delete(SourceModel).where(SourceModel.source_id == source.source_id)
            )
        await engine.dispose()


def envelope_for(
    source_id: str, run_id: str, now: datetime, body: bytes, *, media_type="text/plain"
):
    return IngestEnvelope.for_binary_payload(
        acquisition_run_id=run_id,
        trigger=AcquisitionTrigger.SCHEDULED,
        source_id=source_id,
        external_object_id="edition",
        external_revision="v1",
        canonical_url="https://example.invalid/edition",
        published_at=now,
        updated_at=now,
        observed_at=now,
        request_metadata={"title": "Fixture"},
        media_type=media_type,
        body=body,
    )


@pytest.mark.parametrize("other", [b"same", b"corrected"])
@pytest.mark.asyncio
async def test_two_collectors_racing_on_one_revision_keep_readable_evidence(
    collection_source, other
):
    factory, source, run_id, now = collection_source
    gate = asyncio.Barrier(2)

    class SimultaneousWrites(MemoryArtifactStore):
        async def put(
            self, *, content_hash: str, body: bytes, media_type: str
        ) -> ArtifactWriteResult:
            await asyncio.wait_for(gate.wait(), timeout=10)
            return await super().put(content_hash=content_hash, body=body, media_type=media_type)

    store = SimultaneousWrites()
    ingress = EvidenceIngress(store)
    inputs = [envelope_for(source.source_id, run_id, now, body) for body in (b"same", other)]

    async def write(item):
        async with factory.begin() as session:
            return await ingress.accept(session, source, item)

    acknowledgements = await asyncio.gather(*(write(item) for item in inputs))
    expected = len({item.content_hash for item in inputs})
    assert sum(not ack.replay for ack in acknowledgements) == expected
    assert len({ack.artifact_id for ack in acknowledgements}) == expected
    async with factory() as session:
        rows = (
            await session.execute(
                select(ObservationModel, EvidenceArtifactModel)
                .join(EvidenceArtifactModel)
                .where(ObservationModel.source_id == source.source_id)
            )
        ).all()
        assert len(rows) == expected
        assert {await store.get(artifact.storage_uri) for _, artifact in rows} == {b"same", other}
    for item, first in zip(inputs, acknowledgements, strict=True):
        replay = await write(item)
        assert replay.replay and replay.artifact_id == first.artifact_id


@pytest.mark.asyncio
async def test_html_document_preserves_full_source_heading(collection_source):
    factory, source, run_id, now = collection_source
    heading = ("Part one of the public record " * 14).strip()
    body = f"<html><main><h2>{heading}</h2><p>The public record for this edition.</p></main></html>"
    item = envelope_for(source.source_id, run_id, now, body.encode(), media_type="text/html")
    service = ManagedDocumentService(
        EvidenceIngress(MemoryArtifactStore()), {"text/html": HTMLDocumentParser()}
    )
    async with factory() as session:
        result = await service.ingest(session, source, item)
        headings = list(
            await session.scalars(
                select(DocumentChunkModel.section).where(
                    DocumentChunkModel.document_revision_id == result.document_revision_id
                )
            )
        )
        assert heading in headings
        await session.rollback()
