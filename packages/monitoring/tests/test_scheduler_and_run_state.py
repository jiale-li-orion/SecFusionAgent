from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from packages.intelligence.hot_cache.contracts import HotNormalizationResult
from packages.intelligence.storage.artifacts import ArtifactStoreUnavailable
from packages.monitoring.hot_window import HotWindowCollectionResult
from packages.monitoring.run_service import (
    _adaptive_rate_limit_due_at,
    classify_source_failure,
    complete_collection_run,
    complete_hot_window_run,
    fail_acquisition_run,
    recover_stale_acquisition_runs,
    start_acquisition_run,
)
from packages.monitoring.runtime import _collection_proxy, execute_collection_run
from packages.monitoring.scheduler.service import schedule_due_sources
from packages.monitoring.storage.models import AcquisitionRunModel, SourceStateModel
from packages.monitoring.storage.service import ensure_source_states
from packages.shared.config import Settings
from packages.shared.db import Base
from packages.shared.outbox.service import dispatch_pending_events
from packages.shared.storage.models import OutboxEventModel
from packages.sources.errors import SourceAccessBlocked, SourceFetchFailed, SourceRateLimited
from packages.sources.registry.loader import load_source_definitions
from packages.sources.registry.service import sync_source_definitions
from packages.sources.storage.models import SourceModel


def test_collection_proxy_ignores_empty_configured_proxy() -> None:
    settings = Settings(
        upstream_http_proxy="",
        source_proxy_ids=["github-target-repos"],
    )
    assert _collection_proxy(settings, "github-target-repos") is None
    assert _collection_proxy(settings, "nvd-cves-2") is None
    configured = settings.model_copy(update={"upstream_http_proxy": "http://proxy:7890"})
    assert _collection_proxy(configured, "github-target-repos") == "http://proxy:7890"
    assert _collection_proxy(configured, "nvd-cves-2") is None


@pytest.mark.asyncio
async def test_invalid_collection_proxy_finishes_durable_run(tmp_path: Path) -> None:
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'collection.db'}"
    engine = create_async_engine(database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    source_id = "github-target-repos"
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        definition = next(
            item
            for item in load_source_definitions(Path("config/sources"))
            if item.source_id == source_id
        )
        async with factory() as session, session.begin():
            await sync_source_definitions(session, [definition])
            await ensure_source_states(session, [source_id])
            state = await session.get(SourceStateModel, source_id)
            assert state is not None
            state.next_due_at = datetime.now(UTC) - timedelta(seconds=1)
        async with factory() as session, session.begin():
            run_ids = await schedule_due_sources(session, source_ids={source_id})
        assert len(run_ids) == 1

        result = await execute_collection_run(
            run_ids[0],
            Settings(database_url=database_url, upstream_http_proxy="invalid-proxy"),
        )

        async with factory() as session:
            run = await session.get(AcquisitionRunModel, run_ids[0])
            assert result == "internal_error"
            assert run is not None and run.status == "internal_error"
            assert run.finished_at is not None
    finally:
        await engine.dispose()


async def _database() -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@pytest.mark.asyncio
async def test_scheduler_outbox_and_cursor_commit_are_transactional() -> None:
    engine, factory = await _database()
    now = datetime(2026, 9, 25, 4, 0, tzinfo=UTC)
    definitions = load_source_definitions(Path("config/sources"))
    try:
        async with factory() as session, session.begin():
            source_ids = await sync_source_definitions(session, definitions)
            await ensure_source_states(session, source_ids)
        async with factory() as session, session.begin():
            state = await session.get(SourceStateModel, "nvd-cves-2")
            assert state is not None
            state.next_due_at = now - timedelta(seconds=1)

        async with factory() as session, session.begin():
            run_ids = await schedule_due_sources(session, now=now)
        assert len(run_ids) == 1
        run_id = run_ids[0]

        async with factory() as session:
            run = await session.get(AcquisitionRunModel, run_id)
            state = await session.get(SourceStateModel, "nvd-cves-2")
            outbox = await session.scalar(
                select(OutboxEventModel).where(OutboxEventModel.aggregate_id == run_id)
            )
            assert run is not None and run.status == "queued"
            assert run.started_at is None
            assert state is not None
            assert _as_utc(state.next_due_at) == now + timedelta(seconds=900)
            assert outbox is not None and outbox.status == "pending"

        published: list[tuple[str, dict[str, object]]] = []

        async def publisher(topic: str, payload: dict[str, object]) -> None:
            published.append((topic, payload))

        async with factory() as session, session.begin():
            delivered = await dispatch_pending_events(session, publisher, now=now)
        assert delivered == 1
        assert published == [("collection.requested", {"run_id": run_id})]

        async with factory() as session, session.begin():
            context = await start_acquisition_run(session, run_id, now=now + timedelta(seconds=1))
        assert context is not None
        assert context.state.cursor == {}

        result = HotWindowCollectionResult(
            source_id="nvd-cves-2",
            accepted=[
                HotNormalizationResult(
                    source_id="nvd-cves-2",
                    external_object_id="CVE-2026-42424",
                    external_revision="r1",
                    available_at=now + timedelta(seconds=2),
                    changed_fields=["cvss_score"],
                    current_projection_ref="bug:nvd-cves-2:CVE-2026-42424",
                    priority_signals=["material_update"],
                )
            ],
            next_cursor={"last_modified": "2026-09-25T04:00:00+00:00"},
        )
        async with factory() as session, session.begin():
            await complete_hot_window_run(
                session,
                run_id,
                result,
                now=now + timedelta(seconds=3),
            )

        async with factory() as session, session.begin():
            replay = await start_acquisition_run(session, run_id, now=now + timedelta(seconds=4))
            assert replay is None
        async with factory() as session:
            run = await session.get(AcquisitionRunModel, run_id)
            state = await session.get(SourceStateModel, "nvd-cves-2")
            assert run is not None and run.status == "success"
            assert run.cursor_out == {"last_modified": "2026-09-25T04:00:00+00:00"}
            assert state is not None
            assert state.cursor == {"last_modified": "2026-09-25T04:00:00+00:00"}
            assert _as_utc(state.last_change_at) == now + timedelta(seconds=3)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_adaptive_source_falls_back_to_fixed_due_when_current_quota_is_missing() -> None:
    engine, factory = await _database()
    now = datetime(2026, 9, 25, 4, 0, tzinfo=UTC)
    definitions = load_source_definitions(Path("config/sources"))
    github = next(item for item in definitions if item.source_id == "github-target-repos")
    try:
        async with factory() as session, session.begin():
            ids = await sync_source_definitions(session, [github])
            await ensure_source_states(session, ids, now=now)
            state = await session.get(SourceStateModel, github.source_id)
            assert state is not None
            state.next_due_at = now
            state.rate_limit_state = {
                "remaining": 45,
                "reset_epoch": int((now + timedelta(hours=1)).timestamp()),
                "requests_made": 15,
            }

        async with factory() as session, session.begin():
            run_ids = await schedule_due_sources(
                session,
                now=now,
                source_ids={github.source_id},
            )
        run_id = run_ids[0]
        async with factory() as session, session.begin():
            context = await start_acquisition_run(
                session,
                run_id,
                now=now + timedelta(seconds=1),
            )
            assert context is not None

        finished_at = now + timedelta(seconds=10)
        async with factory() as session, session.begin():
            await complete_collection_run(
                session,
                run_id,
                next_cursor={"repo_revisions": {}},
                rate_limit_state={},
                accepted_count=0,
                changed=False,
                now=finished_at,
            )

        async with factory() as session:
            state = await session.get(SourceStateModel, github.source_id)
            assert state is not None
            assert state.rate_limit_state == {}
            assert _as_utc(state.next_due_at) == now + timedelta(hours=1)
    finally:
        await engine.dispose()


def test_adaptive_rate_limit_due_at_preserves_provider_headroom() -> None:
    now = datetime(2026, 9, 25, 4, 0, tzinfo=UTC)
    policy = {
        "adaptive_schedule": True,
        "reserve_requests": 15,
        "min_interval_seconds": 300,
        "reset_safety_seconds": 5,
    }
    reset_epoch = int((now + timedelta(hours=1)).timestamp())

    assert _adaptive_rate_limit_due_at(
        policy,
        {
            "remaining": 45,
            "reset_epoch": reset_epoch,
            "requests_made": 15,
        },
        now,
    ) == now + timedelta(minutes=30)

    assert _adaptive_rate_limit_due_at(
        policy,
        {
            "remaining": 20,
            "reset_epoch": reset_epoch,
            "requests_made": 15,
        },
        now,
    ) == now + timedelta(seconds=3605)


@pytest.mark.asyncio
async def test_collection_completion_persists_rate_state_and_adapts_next_due() -> None:
    engine, factory = await _database()
    now = datetime(2026, 9, 25, 4, 0, tzinfo=UTC)
    definitions = load_source_definitions(Path("config/sources"))
    github = next(item for item in definitions if item.source_id == "github-target-repos")
    try:
        async with factory() as session, session.begin():
            ids = await sync_source_definitions(session, [github])
            await ensure_source_states(session, ids, now=now)
            state = await session.get(SourceStateModel, github.source_id)
            assert state is not None
            state.next_due_at = now

        async with factory() as session, session.begin():
            run_ids = await schedule_due_sources(
                session,
                now=now,
                source_ids={github.source_id},
            )
        assert len(run_ids) == 1
        run_id = run_ids[0]

        async with factory() as session, session.begin():
            context = await start_acquisition_run(
                session,
                run_id,
                now=now + timedelta(seconds=1),
            )
            assert context is not None

        finished_at = now + timedelta(seconds=10)
        rate_state = {
            "provider": "github",
            "limit": 60,
            "remaining": 45,
            "used": 15,
            "reset_epoch": int((finished_at + timedelta(hours=1)).timestamp()),
            "requests_made": 15,
        }
        async with factory() as session, session.begin():
            await complete_collection_run(
                session,
                run_id,
                next_cursor={"repo_revisions": {}},
                rate_limit_state=rate_state,
                accepted_count=0,
                changed=False,
                now=finished_at,
            )

        async with factory() as session:
            state = await session.get(SourceStateModel, github.source_id)
            assert state is not None
            assert state.rate_limit_state == rate_state
            assert _as_utc(state.next_due_at) == finished_at + timedelta(minutes=30)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_outbox_dispatch_can_be_scoped_to_explicit_event_ids() -> None:
    engine, factory = await _database()
    now = datetime(2026, 9, 25, 4, 0, tzinfo=UTC)
    try:
        async with factory() as session, session.begin():
            for event_id in ("target-event", "unrelated-event"):
                session.add(
                    OutboxEventModel(
                        event_id=event_id,
                        topic="benchmark.test",
                        aggregate_id=event_id,
                        payload={"event_id": event_id},
                        status="pending",
                        attempts=0,
                        available_at=now,
                    )
                )

        published: list[str] = []

        async def publisher(topic: str, payload: dict[str, object]) -> None:
            del topic
            published.append(str(payload["event_id"]))

        async with factory() as session, session.begin():
            delivered = await dispatch_pending_events(
                session,
                publisher,
                now=now,
                event_ids={"target-event"},
            )
        assert delivered == 1
        assert published == ["target-event"]
        async with factory() as session:
            target = await session.get(OutboxEventModel, "target-event")
            unrelated = await session.get(OutboxEventModel, "unrelated-event")
            assert target is not None and target.status == "delivered"
            assert unrelated is not None and unrelated.status == "pending"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_stale_recovery_can_be_scoped_to_explicit_run_ids() -> None:
    engine, factory = await _database()
    now = datetime(2026, 9, 25, 5, 0, tzinfo=UTC)
    definitions = load_source_definitions(Path("config/sources"))
    try:
        async with factory() as session, session.begin():
            source_ids = await sync_source_definitions(session, definitions)
            await ensure_source_states(session, source_ids)
            for run_id in ("stale-target", "stale-unrelated"):
                session.add(
                    AcquisitionRunModel(
                        run_id=run_id,
                        source_id="nvd-cves-2",
                        trigger="scheduled",
                        parent_run_id=None,
                        query_spec={},
                        status="running",
                        cursor_in={},
                        cursor_out={},
                        attempt=1,
                        created_at=now - timedelta(minutes=30),
                        started_at=now - timedelta(minutes=20),
                    )
                )

        async with factory() as session, session.begin():
            recovered = await recover_stale_acquisition_runs(
                session,
                now=now,
                timeout_seconds=15 * 60,
                run_ids={"stale-target"},
            )
        assert recovered == ["stale-target"]
        async with factory() as session:
            target = await session.get(AcquisitionRunModel, "stale-target")
            unrelated = await session.get(AcquisitionRunModel, "stale-unrelated")
            assert target is not None and target.status == "queued"
            assert unrelated is not None and unrelated.status == "running"
    finally:
        await engine.dispose()


def test_artifact_store_outage_gets_short_dependency_backoff() -> None:
    failure = classify_source_failure(
        ArtifactStoreUnavailable("artifact store write failed: EndpointConnectionError"),
        consecutive_failures=4,
    )
    assert failure.status == "dependency_unavailable"
    assert failure.error_code == "artifact_store_unavailable"
    assert failure.backoff_seconds == 60


def test_access_blocked_gets_long_provider_backoff() -> None:
    failure = classify_source_failure(SourceAccessBlocked("HTTP 403"))
    assert failure.status == "provider_blocked"
    assert failure.error_code == "source_access_blocked"
    assert failure.backoff_seconds == 24 * 60 * 60


def test_rate_limit_honors_provider_retry_after_when_longer_than_default() -> None:
    failure = classify_source_failure(
        SourceRateLimited("quota exhausted", retry_after_seconds=3_600)
    )
    assert failure.status == "rate_limited"
    assert failure.backoff_seconds == 3_600


@pytest.mark.asyncio
async def test_failure_backoff_never_accelerates_normal_schedule() -> None:
    engine, factory = await _database()
    now = datetime(2026, 9, 25, 4, 0, tzinfo=UTC)
    definitions = load_source_definitions(Path("config/sources"))
    source = next(item for item in definitions if item.source_id == "cac-ai-regulations")
    try:
        async with factory() as session, session.begin():
            ids = await sync_source_definitions(session, [source])
            await ensure_source_states(session, ids, now=now)
            state = await session.get(SourceStateModel, source.source_id)
            assert state is not None
            state.next_due_at = now

        async with factory() as session, session.begin():
            run_ids = await schedule_due_sources(
                session,
                now=now,
                source_ids={source.source_id},
            )
        run_id = run_ids[0]

        async with factory() as session, session.begin():
            context = await start_acquisition_run(
                session,
                run_id,
                now=now + timedelta(seconds=1),
            )
            assert context is not None
            failure = classify_source_failure(SourceFetchFailed("temporary network failure"))
            await fail_acquisition_run(
                session,
                run_id,
                failure,
                now=now + timedelta(seconds=2),
            )

        async with factory() as session:
            state = await session.get(SourceStateModel, source.source_id)
            assert state is not None
            assert _as_utc(state.next_due_at) == now + timedelta(days=1)
            assert _as_utc(state.backoff_until) == now + timedelta(minutes=5, seconds=2)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_backfill_completion_shortens_next_due_at_when_source_opts_in() -> None:
    engine, factory = await _database()
    now = datetime(2026, 9, 25, 4, 45, tzinfo=UTC)
    definitions = load_source_definitions(Path("config/sources"))
    oss_security = next(item for item in definitions if item.source_id == "oss-security")
    try:
        async with factory() as session, session.begin():
            ids = await sync_source_definitions(session, [oss_security])
            await ensure_source_states(session, ids, now=now)
            state = await session.get(SourceStateModel, oss_security.source_id)
            assert state is not None
            state.next_due_at = now

        async with factory() as session, session.begin():
            run_ids = await schedule_due_sources(
                session,
                now=now,
                source_ids={oss_security.source_id},
            )
        assert len(run_ids) == 1
        run_id = run_ids[0]

        async with factory() as session, session.begin():
            context = await start_acquisition_run(
                session,
                run_id,
                now=now + timedelta(seconds=1),
            )
            assert context is not None

        finished_at = now + timedelta(seconds=10)
        async with factory() as session, session.begin():
            await complete_collection_run(
                session,
                run_id,
                next_cursor={
                    "item_revisions": {"2026/09/25/1": "r1"},
                    "bootstrap_complete": True,
                    "backfill_pending": True,
                },
                accepted_count=1,
                changed=True,
                now=finished_at,
            )

        async with factory() as session:
            state = await session.get(SourceStateModel, oss_security.source_id)
            assert state is not None
            assert _as_utc(state.next_due_at) == finished_at + timedelta(seconds=60)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_scheduler_can_select_explicit_due_source_subset() -> None:
    engine, factory = await _database()
    now = datetime(2026, 9, 25, 4, 30, tzinfo=UTC)
    definitions = load_source_definitions(Path("config/sources"))
    try:
        async with factory() as session, session.begin():
            source_ids = await sync_source_definitions(session, definitions)
            await ensure_source_states(session, source_ids)
        async with factory() as session, session.begin():
            for source_id in ("nvd-cves-2", "github-target-repos"):
                state = await session.get(SourceStateModel, source_id)
                assert state is not None
                state.next_due_at = now - timedelta(seconds=1)

        async with factory() as session, session.begin():
            run_ids = await schedule_due_sources(
                session,
                now=now,
                source_ids={"github-target-repos"},
            )
        assert len(run_ids) == 1
        async with factory() as session:
            run = await session.get(AcquisitionRunModel, run_ids[0])
            nvd_state = await session.get(SourceStateModel, "nvd-cves-2")
            github_state = await session.get(SourceStateModel, "github-target-repos")
            assert run is not None and run.source_id == "github-target-repos"
            assert nvd_state is not None
            assert _as_utc(nvd_state.next_due_at) == now - timedelta(seconds=1)
            assert github_state is not None
            assert _as_utc(github_state.next_due_at) == now + timedelta(seconds=3600)

        async with factory() as session, session.begin():
            assert (
                await schedule_due_sources(
                    session,
                    now=now,
                    source_ids=set(),
                )
                == []
            )
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("trigger", "operator_owned", "should_requeue"),
    [
        ("scheduled", False, True),
        ("scheduled", True, False),
        ("on_demand", False, False),
        ("investigation", False, False),
    ],
)
@pytest.mark.asyncio
async def test_stale_running_run_is_requeued_with_new_outbox_event(
    trigger: str, operator_owned: bool, should_requeue: bool
) -> None:
    engine, factory = await _database()
    now = datetime(2026, 9, 25, 5, 0, tzinfo=UTC)
    definitions = load_source_definitions(Path("config/sources"))
    try:
        async with factory() as session, session.begin():
            source_ids = await sync_source_definitions(session, definitions)
            await ensure_source_states(session, source_ids)
            source = await session.get(SourceModel, "nvd-cves-2")
            assert source is not None
            session.add(
                AcquisitionRunModel(
                    run_id="stale-run",
                    source_id=source.source_id,
                    trigger=trigger,
                    parent_run_id=None,
                    query_spec={"execution_driver": "operator"} if operator_owned else {},
                    status="running",
                    cursor_in={},
                    cursor_out={},
                    attempt=1,
                    created_at=now - timedelta(minutes=30),
                    started_at=now - timedelta(minutes=20),
                )
            )

        async with factory() as session, session.begin():
            recovered = await recover_stale_acquisition_runs(
                session,
                now=now,
                timeout_seconds=15 * 60,
                run_ids={"stale-run"},
            )
        assert recovered == (["stale-run"] if should_requeue else [])
        async with factory() as session:
            run = await session.get(AcquisitionRunModel, "stale-run")
            events = list(
                await session.scalars(
                    select(OutboxEventModel).where(OutboxEventModel.aggregate_id == "stale-run")
                )
            )
            assert run is not None
            assert run.status == ("queued" if should_requeue else "running")
            assert (run.started_at is not None) == (not should_requeue)
            assert len(events) == (1 if should_requeue else 0)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_stale_queued_run_is_redelivered_once_without_duplicate_pending_event() -> None:
    engine, factory = await _database()
    now = datetime(2026, 9, 25, 5, 0, tzinfo=UTC)
    try:
        async with factory() as session, session.begin():
            session.add(
                AcquisitionRunModel(
                    run_id="stale-queued",
                    source_id="nvd-cves-2",
                    trigger="scheduled",
                    parent_run_id=None,
                    query_spec={},
                    status="queued",
                    cursor_in={},
                    cursor_out={},
                    attempt=0,
                    created_at=now - timedelta(minutes=30),
                )
            )
            session.add(
                OutboxEventModel(
                    event_id="first-delivery",
                    topic="collection.requested",
                    aggregate_id="stale-queued",
                    payload={"run_id": "stale-queued"},
                    status="delivered",
                    attempts=1,
                    available_at=now - timedelta(minutes=30),
                    delivered_at=now - timedelta(minutes=29),
                )
            )
        async with factory() as session, session.begin():
            recovered = await recover_stale_acquisition_runs(
                session, now=now, timeout_seconds=15 * 60
            )
        assert recovered == ["stale-queued"]
        async with factory() as session, session.begin():
            assert (
                await recover_stale_acquisition_runs(
                    session, now=now + timedelta(minutes=1), timeout_seconds=15 * 60
                )
                == []
            )
        async with factory() as session:
            events = list(
                await session.scalars(
                    select(OutboxEventModel).where(OutboxEventModel.aggregate_id == "stale-queued")
                )
            )
        assert len(events) == 2
        assert sorted(event.status for event in events) == ["delivered", "pending"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_queued_recovery_waits_for_existing_pending_delivery() -> None:
    engine, factory = await _database()
    now = datetime(2026, 9, 25, 5, 0, tzinfo=UTC)
    try:
        async with factory() as session, session.begin():
            session.add(
                AcquisitionRunModel(
                    run_id="pending-queued",
                    source_id="nvd-cves-2",
                    trigger="scheduled",
                    parent_run_id=None,
                    query_spec={},
                    status="queued",
                    cursor_in={},
                    cursor_out={},
                    attempt=0,
                    created_at=now - timedelta(minutes=30),
                )
            )
            session.add(
                OutboxEventModel(
                    event_id="pending-delivery",
                    topic="collection.requested",
                    aggregate_id="pending-queued",
                    payload={"run_id": "pending-queued"},
                    status="pending",
                    attempts=0,
                    available_at=now - timedelta(minutes=30),
                )
            )
            session.add(
                AcquisitionRunModel(
                    run_id="recently-redelivered",
                    source_id="nvd-cves-2",
                    trigger="scheduled",
                    parent_run_id=None,
                    query_spec={},
                    status="queued",
                    cursor_in={},
                    cursor_out={},
                    attempt=0,
                    created_at=now - timedelta(minutes=30),
                )
            )
            session.add(
                OutboxEventModel(
                    event_id="recent-delivery",
                    topic="collection.requested",
                    aggregate_id="recently-redelivered",
                    payload={"run_id": "recently-redelivered"},
                    status="delivered",
                    attempts=1,
                    available_at=now - timedelta(minutes=2),
                    delivered_at=now - timedelta(minutes=1),
                )
            )
        async with factory() as session, session.begin():
            assert (
                await recover_stale_acquisition_runs(session, now=now, timeout_seconds=15 * 60)
                == []
            )
    finally:
        await engine.dispose()


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@pytest.mark.asyncio
async def test_schedule_policy_toggle_reconciles_runtime_enabled_and_due_state() -> None:
    engine, factory = await _database()
    now = datetime(2026, 9, 26, 6, 0, tzinfo=UTC)
    definitions = load_source_definitions(Path("config/sources"))
    nvd = next(item for item in definitions if item.source_id == "nvd-cves-2")
    disabled = nvd.model_copy(update={"schedule_policy": {"enabled": False}})
    enabled = nvd.model_copy(update={"schedule_policy": {"enabled": True, "interval_seconds": 900}})
    try:
        async with factory() as session, session.begin():
            ids = await sync_source_definitions(session, [enabled])
            await ensure_source_states(session, ids, now=now)
        async with factory() as session:
            source = await session.get(SourceModel, nvd.source_id)
            state = await session.get(SourceStateModel, nvd.source_id)
            assert source is not None and source.enabled is True
            assert state is not None and _as_utc(state.next_due_at) == now

        async with factory() as session, session.begin():
            ids = await sync_source_definitions(session, [disabled])
            await ensure_source_states(session, ids, now=now + timedelta(minutes=1))
        async with factory() as session:
            source = await session.get(SourceModel, nvd.source_id)
            state = await session.get(SourceStateModel, nvd.source_id)
            assert source is not None and source.enabled is True
            assert state is not None and state.next_due_at is None
        async with factory() as session, session.begin():
            assert await schedule_due_sources(session, now=now + timedelta(hours=1)) == []

        resumed_at = now + timedelta(hours=2)
        async with factory() as session, session.begin():
            ids = await sync_source_definitions(session, [enabled])
            await ensure_source_states(session, ids, now=resumed_at)
        async with factory() as session:
            source = await session.get(SourceModel, nvd.source_id)
            state = await session.get(SourceStateModel, nvd.source_id)
            assert source is not None and source.enabled is True
            assert state is not None and _as_utc(state.next_due_at) == resumed_at
    finally:
        await engine.dispose()
