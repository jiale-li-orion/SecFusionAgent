from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from packages.intelligence.storage.artifacts import ArtifactStore
from packages.intelligence.storage.evidence_models import EvidenceArtifactModel, ObservationModel
from packages.sources.contracts import IngestEnvelope, SourceDefinition


class ObservationAck(BaseModel):
    observation_id: str
    artifact_id: str | None
    accepted_at: datetime
    replay: bool


class EvidenceIngress:
    def __init__(
        self,
        artifact_store: ArtifactStore,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._artifact_store = artifact_store
        self._now = now or (lambda: datetime.now(UTC))

    async def accept(
        self,
        session: AsyncSession,
        source: SourceDefinition,
        envelope: IngestEnvelope,
    ) -> ObservationAck:
        if envelope.source_id != source.source_id:
            raise ValueError("envelope source_id does not match source definition")

        observation_id = str(uuid4())
        artifact_write = None
        insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        for key in (envelope.idempotency_key, _revision_collision_key(envelope)):
            lookup = select(ObservationModel).where(ObservationModel.idempotency_key == key)
            existing = await session.scalar(lookup)
            if existing is None:
                if artifact_write is None:
                    artifact_write = await self._artifact_store.put(
                        content_hash=envelope.content_hash,
                        body=envelope.content_bytes(),
                        media_type=envelope.media_type,
                    )
                accepted_at = self._now()
                statement = (
                    insert(ObservationModel)
                    .values(
                        observation_id=observation_id,
                        source_id=source.source_id,
                        acquisition_run_id=envelope.acquisition_run_id,
                        acquisition_trigger=envelope.trigger.value,
                        external_object_id=envelope.external_object_id,
                        external_revision=envelope.external_revision,
                        canonical_url=envelope.canonical_url,
                        published_at=envelope.published_at,
                        updated_at=envelope.updated_at,
                        observed_at=envelope.observed_at,
                        content_hash=envelope.content_hash,
                        request_metadata=dict(envelope.request_metadata),
                        request_metadata_captured=True,
                        idempotency_key=key,
                        created_at=accepted_at,
                    )
                    .on_conflict_do_nothing(index_elements=[ObservationModel.idempotency_key])
                    .returning(ObservationModel.observation_id)
                )
                if await session.scalar(statement) is not None:
                    artifact = EvidenceArtifactModel(
                        artifact_id=str(uuid4()),
                        observation_id=observation_id,
                        media_type=envelope.media_type,
                        storage_uri=artifact_write.storage_uri,
                        content_hash=envelope.content_hash,
                        access_rights=source.access_rights,
                        trust_class="external_untrusted",
                        created_at=accepted_at,
                    )
                    session.add(artifact)
                    await session.flush()
                    return ObservationAck(
                        observation_id=observation_id,
                        artifact_id=artifact.artifact_id,
                        accepted_at=accepted_at,
                        replay=False,
                    )
                # Another transaction committed the parent and artifact together.
                existing = (await session.scalars(lookup)).one()
            if existing.content_hash == envelope.content_hash:
                return await self._replay_ack(session, existing, envelope)
        raise RuntimeError("revision collision key resolved to unexpected content hash")

    async def _replay_ack(
        self,
        session: AsyncSession,
        observation: ObservationModel,
        envelope: IngestEnvelope,
    ) -> ObservationAck:
        artifact = await session.scalar(
            select(EvidenceArtifactModel).where(
                EvidenceArtifactModel.observation_id == observation.observation_id
            )
        )
        if artifact is None:
            raise RuntimeError("observation exists without evidence artifact")
        if artifact.content_hash != envelope.content_hash:
            raise RuntimeError("replayed artifact content hash does not match observation")
        if not await self._artifact_store.exists(artifact.storage_uri):
            restored = await self._artifact_store.put(
                content_hash=artifact.content_hash,
                body=envelope.content_bytes(),
                media_type=artifact.media_type,
            )
            # A durable backend migration may preserve the persisted Evidence URI
            # as a compatibility locator while returning a different canonical URI
            # for new writes (for example legacy s3:// metadata resolved by the
            # filesystem store as artifact://). Evidence identity must not be
            # rewritten during replay. Accept the recovery only when the exact
            # persisted locator becomes readable again after the content-addressed
            # write; otherwise fail closed.
            if (
                restored.storage_uri != artifact.storage_uri
                and not await self._artifact_store.exists(artifact.storage_uri)
            ):
                raise RuntimeError("artifact replay recovery changed persisted storage URI")
            recovered_body = await self._artifact_store.get(artifact.storage_uri)
            if sha256(recovered_body).hexdigest() != artifact.content_hash:
                raise RuntimeError("artifact replay recovery restored mismatched bytes")
        return ObservationAck(
            observation_id=observation.observation_id,
            artifact_id=artifact.artifact_id,
            accepted_at=observation.created_at,
            replay=True,
        )


def _revision_collision_key(envelope: IngestEnvelope) -> str:
    material = f"{envelope.idempotency_key}:{envelope.content_hash}"
    return sha256(material.encode()).hexdigest()
