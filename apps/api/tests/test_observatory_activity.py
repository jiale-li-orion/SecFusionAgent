from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from apps.api.dependencies import database_session
from apps.api.main import create_app
from apps.api.routes import observatory
from apps.api.tests.account_fixtures import account_headers, seed_test_accounts
from apps.application.queries.observatory import model_usage_by_purpose
from packages.intelligence.storage.evidence_models import EvidenceArtifactModel, ObservationModel
from packages.monitoring.storage.models import AcquisitionRunModel
from packages.runtime.model.storage import ModelAttemptModel, ModelRequestModel
from packages.shared.db import Base
from packages.shared.storage.models import OutboxEventModel
from packages.sources.storage.models import SourceModel
from packages.task_runtime.storage.models import (
    ContextManifestVersionModel,
    TaskContractVersionModel,
    TaskRunModel,
)

END = datetime(2026, 12, 4, 18, tzinfo=UTC)
INSIDE = END - timedelta(minutes=10)


def _add_task(session, name, principal, *, delegate=None):
    session.add(
        TaskContractVersionModel(
            task_contract_version_id=name,
            task_contract_id=name,
            contract_revision=1,
            principal=principal,
            on_behalf_of=delegate,
            task_kind="investigate",
            effect_ceiling="read_only",
            policy_revision="v1",
            contract_json={},
            content_hash="c" * 64,
            created_at=INSIDE,
        )
    )
    session.add(
        ContextManifestVersionModel(
            context_manifest_version_id=name,
            context_id=name,
            context_revision=1,
            task_contract_version_id=name,
            role_ref="InvestigationRole@1",
            manifest_json={},
            content_hash="d" * 64,
            created_at=INSIDE,
        )
    )
    session.add(
        TaskRunModel(
            run_id=name,
            task_contract_version_id=name,
            task_contract_id=name,
            task_contract_revision=1,
            context_manifest_version_id=name,
            context_id=name,
            context_revision=1,
            role_id="InvestigationRole",
            role_version="1",
            status="completed",
            base_context_revision=1,
            execution_envelope_ref=name,
            stop_reason="budget_exhausted",
            created_at=INSIDE,
            updated_at=INSIDE,
            finished_at=INSIDE,
        )
    )


def _request(session, name, task_id):
    session.add(
        ModelRequestModel(
            model_request_id=name,
            purpose=name,
            request_owner_ref=name,
            task_run_id=task_id,
            prompt_revision="1",
            request_schema_digest="a" * 64,
            request_digest="b" * 64,
            requested_model="test",
            metadata_json={},
            created_at=INSIDE,
        )
    )


def _attempt(session, name, ordinal, when, usage, *, latency=None):
    session.add(
        ModelAttemptModel(
            model_attempt_id=f"{name}-{ordinal}",
            model_request_id=name,
            ordinal=ordinal,
            provider="test",
            adapter_revision="v1",
            actual_model="test",
            started_at=when,
            status="failed" if ordinal == 1 else "succeeded",
            response_schema_digest="d" * 64,
            usage_json=usage,
            cost_json={},
            cache_usage_json={},
            response_metadata_json={},
            latency_ms=latency,
        )
    )


def _material(session, name, source_rights, artifact_rights):
    session.add(
        SourceModel(
            source_id=name,
            adapter_type="test",
            source_class="test",
            source_role="primary",
            source_family=name,
            access_mode="public",
            update_semantics="versioned",
            access_rights={"classification": source_rights},
            retention_mode="persistent",
            schema_version="v1",
            definition_hash="a" * 64,
            updated_at=INSIDE,
        )
    )
    session.add(
        AcquisitionRunModel(
            run_id=name,
            source_id=name,
            trigger="scheduled",
            status="success",
            created_at=INSIDE,
            started_at=INSIDE,
        )
    )
    session.add(
        ObservationModel(
            observation_id=name,
            source_id=name,
            acquisition_run_id=name,
            external_object_id=name,
            observed_at=INSIDE,
            created_at=INSIDE,
            content_hash="a" * 64,
            idempotency_key=name,
        )
    )
    session.add(
        EvidenceArtifactModel(
            artifact_id=name,
            observation_id=name,
            media_type="text/plain",
            storage_uri=name,
            content_hash="b" * 64,
            access_rights={"classification": artifact_rights},
            created_at=INSIDE,
        )
    )


@pytest.mark.asyncio
async def test_activity_windows_scope_unknown_cost_and_operator_totals(monkeypatch):
    monkeypatch.setattr(observatory, "_utc_now", lambda: END)
    app = create_app()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        await seed_test_accounts(factory)
        async with factory() as session, session.begin():
            _add_task(session, "mine", "user:test")
            _add_task(session, "theirs", "system:agent", delegate="user:other")
            _request(session, "planner", "mine")
            _request(session, "other-private-purpose", "theirs")
            _request(session, "system-editorial", None)
            exact = {
                "measurement_source": "provider_exact",
                "input_tokens": 51,
                "output_tokens": 9,
                "cached_input_tokens": 0,
            }
            _attempt(session, "planner", 1, END - timedelta(hours=1), {}, latency=60)
            _attempt(session, "planner", 2, INSIDE, exact, latency=9)
            _attempt(session, "planner", 3, END - timedelta(hours=2), exact)
            _attempt(session, "planner", 4, END, exact)
            _attempt(
                session,
                "planner",
                5,
                INSIDE,
                {
                    "measurement_source": "tokenizer_estimate",
                    "input_tokens": 999,
                    "output_tokens": 888,
                    "provider_cost": "1",
                },
            )
            _attempt(session, "other-private-purpose", 1, INSIDE, exact)
            _attempt(session, "system-editorial", 1, INSIDE, {})
            _material(session, "public", "public", "public")
            _material(session, "source-private", "private", "public")
            _material(session, "attachment-private", "public", "private")
            session.add(
                OutboxEventModel(
                    event_id="delivered",
                    topic="fixture",
                    aggregate_id="test",
                    payload={},
                    status="delivered",
                    available_at=INSIDE,
                    delivered_at=INSIDE,
                )
            )

        async def override_session():
            async with factory() as session:
                yield session

        app.dependency_overrides[database_session] = override_session
        url = "/api/v1/observatory/activity"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            public = await client.get(
                url, params={"window": "1h"}, headers={"X-Principal": "user:test"}
            )
            assert public.status_code == 200, public.text
            assert public.json()["account"] is None
            assert public.json()["public_evidence_artifacts"] == 1
            assert public.json()["outbox_deliveries"] == 1
            assert public.json()["public_acquisitions_by_status"] == {"success": 2}
            assert "no-store" in public.headers["cache-control"]
            assert public.headers["vary"] == "Cookie"
            assert (await client.post(url)).status_code == 405
            assert (await client.get(url, params={"window": "48h"})).status_code == 422
            response = await client.get(url, headers=account_headers(), params={"window": "1h"})
            assert response.status_code == 200, response.text
            result = response.json()["account"]
            assert result["runs_by_status"] == {"completed": 1} and result["budget_stops"] == 1
            assert result["model_by_purpose"] == [
                {
                    "purpose": "planner",
                    "attempts": 3,
                    "retries": 2,
                    "metered_attempts": 1,
                    "cache_metered_attempts": 1,
                    "input_tokens": 51,
                    "output_tokens": 9,
                    "cached_input_tokens": 0,
                    "p95_latency_ms": 60,
                    "latency_samples": 2,
                    "cost_receipts": 0,
                }
            ]
            for window in ["6h", "24h", "168h"]:
                wider = await client.get(url, params={"window": window}, headers=account_headers())
                (row,) = wider.json()["account"]["model_by_purpose"]
                assert row["attempts"] == 4 and row["input_tokens"] == 102
            other = await client.get(url, params={"window": "1h"}, headers=account_headers("other"))
            assert [r["purpose"] for r in other.json()["account"]["model_by_purpose"]] == [
                "other-private-purpose"
            ]
        async with factory() as session:
            global_rows = await model_usage_by_purpose(
                session, start=END - timedelta(hours=1), end=END, principal=None
            )
            by_purpose = {r.purpose: r for r in global_rows}
            assert set(by_purpose) == {"planner", "other-private-purpose", "system-editorial"}
            assert by_purpose["system-editorial"].input_tokens is None
            assert by_purpose["system-editorial"].cached_input_tokens is None
            assert by_purpose["system-editorial"].p95_latency_ms is None
    finally:
        await engine.dispose()
