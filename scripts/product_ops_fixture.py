"""Seed and re-read one synthetic retained document inside a Product drill."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select

from apps.application.queries.evidence import get_evidence_by_ref
from apps.runtime_models import register_runtime_models
from packages.intelligence.documents.parsers import PlainTextDocumentParser
from packages.intelligence.documents.service import ManagedDocumentService
from packages.intelligence.ingestion.evidence import EvidenceIngress
from packages.intelligence.storage.evidence_models import EvidenceArtifactModel
from packages.intelligence.storage.factory import create_artifact_store
from packages.intelligence.storage.knowledge_models import EvidenceLinkModel
from packages.monitoring.storage.models import AcquisitionRunModel
from packages.shared.config import get_settings
from packages.shared.db import create_engine, create_session_factory
from packages.sources.contracts import AcquisitionTrigger, IngestEnvelope, SourceDefinition
from packages.sources.registry.service import sync_source_definitions

SOURCE_ID = "secfusion-ops-drill"
BODY = (
    b"SecFusionAgent operations drill. This synthetic document verifies that the stored "
    b"evidence bytes and database references survive backup and restore together."
)
CONTENT_HASH = sha256(BODY).hexdigest()


async def run(*, seed: bool) -> dict[str, str]:
    if os.environ.get("SECFUSION_OPS_DRILL") != "1":
        raise RuntimeError("fixture is available only inside the isolated Product drill")
    register_runtime_models()
    settings = get_settings()
    engine = create_engine(settings.database_url)
    factory = create_session_factory(engine)
    store = create_artifact_store(settings)
    try:
        async with factory() as session, session.begin():
            if seed:
                source = SourceDefinition.model_validate_json(
                    await asyncio.to_thread(Path("config/sources/arxiv-ai-security.json").read_text)
                ).model_copy(
                    update={
                        "source_id": SOURCE_ID,
                        "schedule_policy": {"enabled": False},
                        "access_rights": {"classification": "public"},
                    }
                )
                await sync_source_definitions(session, [source])
                run_id = str(uuid5(NAMESPACE_URL, "secfusion:ops-drill:restore-v1"))
                observed_at = datetime.now(UTC)
                if await session.get(AcquisitionRunModel, run_id) is None:
                    session.add(
                        AcquisitionRunModel(
                            run_id=run_id,
                            source_id=source.source_id,
                            trigger="replay",
                            query_spec={},
                            status="success",
                            cursor_in={},
                            cursor_out={},
                            attempt=1,
                            created_at=observed_at,
                            started_at=observed_at,
                            finished_at=observed_at,
                        )
                    )
                    await session.flush()
                envelope = IngestEnvelope.for_binary_payload(
                    acquisition_run_id=run_id,
                    trigger=AcquisitionTrigger.REPLAY,
                    source_id=SOURCE_ID,
                    external_object_id="ops-drill-restore-v1",
                    body=BODY,
                    media_type="text/plain",
                    canonical_url="https://example.invalid/secfusion/ops-drill",
                    published_at=None,
                    updated_at=None,
                    external_revision="1",
                    observed_at=observed_at,
                )
                await ManagedDocumentService(
                    EvidenceIngress(store), {"text/plain": PlainTextDocumentParser()}
                ).ingest(session, source, envelope)
            row = (
                await session.execute(
                    select(EvidenceLinkModel.evidence_link_id, EvidenceArtifactModel.storage_uri)
                    .join(
                        EvidenceArtifactModel,
                        EvidenceLinkModel.artifact_id == EvidenceArtifactModel.artifact_id,
                    )
                    .where(EvidenceArtifactModel.content_hash == CONTENT_HASH)
                    .order_by(EvidenceLinkModel.evidence_link_id)
                    .limit(1)
                )
            ).one()
            evidence_ref = f"evidence:{row.evidence_link_id}"
            view = await get_evidence_by_ref(session, evidence_ref)
            blob = await store.get(row.storage_uri)
            if view is None or view.source.source_id != SOURCE_ID or blob != BODY:
                raise RuntimeError("fixture database reference or artifact bytes did not survive")
            return {"evidence_ref": evidence_ref, "sha256": CONTENT_HASH}
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["seed", "verify"])
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(seed=args.operation == "seed")), sort_keys=True))


if __name__ == "__main__":
    main()
