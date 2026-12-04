from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from math import ceil, isfinite
from typing import Any
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.intelligence.storage.artifacts import ArtifactStoreUnavailable
from packages.monitoring.hot_window import HotWindowCollectionResult
from packages.monitoring.storage.mapper import source_state_from_model
from packages.monitoring.storage.models import AcquisitionRunModel, SourceStateModel
from packages.shared.storage.models import OutboxEventModel
from packages.sources.contracts import AcquisitionTrigger, SourceDefinition, SourceState
from packages.sources.errors import (
    SourceAccessBlocked,
    SourceAuthFailed,
    SourceFetchFailed,
    SourceRateLimited,
    SourceSchemaChanged,
)
from packages.sources.storage.mapper import source_definition_from_model
from packages.sources.storage.models import SourceModel

TERMINAL_STATUSES = frozenset(
    {
        "success",
        "no_change",
        "rate_limited",
        "auth_failed",
        "provider_blocked",
        "schema_changed",
        "fetch_failed",
        "internal_error",
        "dependency_unavailable",
    }
)


class AcquisitionContext(BaseModel):
    run_id: str
    trigger: AcquisitionTrigger
    source: SourceDefinition
    state: SourceState


class AcquisitionFailure(BaseModel):
    status: str
    error_code: str
    error_detail: str
    backoff_seconds: int


async def start_acquisition_run(
    session: AsyncSession,
    run_id: str,
    *,
    now: datetime | None = None,
) -> AcquisitionContext | None:
    instant = now or datetime.now(UTC)
    run = await session.scalar(
        select(AcquisitionRunModel).where(AcquisitionRunModel.run_id == run_id).with_for_update()
    )
    if run is None:
        raise LookupError(f"unknown acquisition run: {run_id}")
    if run.status in TERMINAL_STATUSES or run.status == "running":
        return None
    if run.status != "queued":
        raise RuntimeError(f"acquisition run {run_id} has invalid status {run.status!r}")

    source = await session.get(SourceModel, run.source_id)
    state = await session.scalar(
        select(SourceStateModel)
        .where(SourceStateModel.source_id == run.source_id)
        .with_for_update()
    )
    if source is None or state is None:
        raise RuntimeError(f"source runtime state is incomplete for {run.source_id}")
    if not source.enabled:
        run.status = "internal_error"
        run.finished_at = instant
        run.error_code = "source_disabled"
        run.error_detail = "source was disabled before the queued run started"
        return None

    run.status = "running"
    run.started_at = instant
    run.attempt += 1
    run.error_code = None
    run.error_detail = None
    state.last_attempt_at = instant

    state_contract = source_state_from_model(state)
    state_contract.cursor = _json_dict(run.cursor_in)
    return AcquisitionContext(
        run_id=run.run_id,
        trigger=AcquisitionTrigger(run.trigger),
        source=source_definition_from_model(source),
        state=state_contract,
    )


async def complete_hot_window_run(
    session: AsyncSession,
    run_id: str,
    result: HotWindowCollectionResult,
    *,
    now: datetime | None = None,
) -> None:
    await complete_collection_run(
        session,
        run_id,
        next_cursor=_object_dict(result.next_cursor),
        rate_limit_state=_object_dict(result.rate_limit_state),
        accepted_count=len(result.accepted),
        changed=any(item.changed_fields for item in result.accepted),
        now=now,
    )


async def complete_collection_run(
    session: AsyncSession,
    run_id: str,
    *,
    next_cursor: dict[str, object],
    rate_limit_state: dict[str, object] | None = None,
    accepted_count: int,
    changed: bool,
    now: datetime | None = None,
) -> None:
    instant = now or datetime.now(UTC)
    run, state = await _locked_run_and_state(session, run_id)
    if run.status in TERMINAL_STATUSES:
        return
    if run.status != "running":
        raise RuntimeError(f"cannot complete acquisition run in status {run.status!r}")

    run.status = "success" if accepted_count else "no_change"
    run.cursor_out = dict(next_cursor)
    run.finished_at = instant
    state.cursor = dict(next_cursor)
    state.last_success_at = instant
    if changed:
        state.last_change_at = instant
    state.consecutive_failures = 0
    state.backoff_until = None
    if rate_limit_state is not None:
        state.rate_limit_state = dict(rate_limit_state)
    source = await session.get(SourceModel, run.source_id)
    if source is None:
        return

    adaptive_due_at = _adaptive_rate_limit_due_at(
        source.rate_limit_policy,
        rate_limit_state or {},
        instant,
    )
    if adaptive_due_at is not None:
        state.next_due_at = adaptive_due_at

    if next_cursor.get("backfill_pending") is True:
        catchup_seconds = _backfill_catchup_seconds(source.schedule_policy)
        if catchup_seconds is not None:
            catchup_due_at = instant + timedelta(seconds=catchup_seconds)
            current_due_at = _as_utc_datetime(state.next_due_at)
            if adaptive_due_at is not None:
                state.next_due_at = max(adaptive_due_at, catchup_due_at)
            elif current_due_at is None or catchup_due_at < current_due_at:
                state.next_due_at = catchup_due_at


async def fail_acquisition_run(
    session: AsyncSession,
    run_id: str,
    failure: AcquisitionFailure,
    *,
    now: datetime | None = None,
) -> None:
    instant = now or datetime.now(UTC)
    run, state = await _locked_run_and_state(session, run_id)
    if run.status in TERMINAL_STATUSES:
        return
    if run.status != "running":
        raise RuntimeError(f"cannot fail acquisition run in status {run.status!r}")
    state.consecutive_failures += 1
    backoff_until = instant + timedelta(seconds=failure.backoff_seconds)
    state.backoff_until = backoff_until
    # Backoff is a lower bound, never an accelerated retry schedule. The scheduler
    # already advanced next_due_at when it queued this run; preserving the later
    # of that normal cadence and the failure backoff prevents a daily/6-hour source
    # from turning into an accidental 5-minute hammer after one transport failure.
    scheduled_due_at = _as_utc_datetime(state.next_due_at)
    state.next_due_at = (
        max(scheduled_due_at, backoff_until) if scheduled_due_at is not None else backoff_until
    )
    run.status = failure.status
    run.finished_at = instant
    run.error_code = failure.error_code
    run.error_detail = failure.error_detail[:4000]


def classify_source_failure(exc: Exception, *, consecutive_failures: int = 0) -> AcquisitionFailure:
    if isinstance(exc, ArtifactStoreUnavailable):
        return AcquisitionFailure(
            status="dependency_unavailable",
            error_code="artifact_store_unavailable",
            error_detail=str(exc),
            backoff_seconds=60,
        )
    if isinstance(exc, SourceRateLimited):
        retry_after = exc.retry_after_seconds
        backoff_seconds = 15 * 60
        if (
            isinstance(retry_after, (int, float))
            and not isinstance(retry_after, bool)
            and isfinite(retry_after)
        ):
            backoff_seconds = max(backoff_seconds, ceil(retry_after))
        return AcquisitionFailure(
            status="rate_limited",
            error_code="source_rate_limited",
            error_detail=str(exc),
            backoff_seconds=backoff_seconds,
        )
    if isinstance(exc, SourceAuthFailed):
        return AcquisitionFailure(
            status="auth_failed",
            error_code="source_auth_failed",
            error_detail=str(exc),
            backoff_seconds=6 * 60 * 60,
        )
    if isinstance(exc, SourceAccessBlocked):
        return AcquisitionFailure(
            status="provider_blocked",
            error_code="source_access_blocked",
            error_detail=str(exc),
            backoff_seconds=24 * 60 * 60,
        )
    if isinstance(exc, SourceSchemaChanged):
        return AcquisitionFailure(
            status="schema_changed",
            error_code="source_schema_changed",
            error_detail=str(exc),
            backoff_seconds=6 * 60 * 60,
        )
    if isinstance(exc, SourceFetchFailed):
        exponent = min(max(consecutive_failures, 0), 4)
        return AcquisitionFailure(
            status="fetch_failed",
            error_code="source_fetch_failed",
            error_detail=str(exc),
            backoff_seconds=min(5 * 60 * (2**exponent), 60 * 60),
        )
    return AcquisitionFailure(
        status="internal_error",
        error_code=type(exc).__name__,
        error_detail=str(exc) or repr(exc),
        backoff_seconds=15 * 60,
    )


async def recover_stale_acquisition_runs(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    timeout_seconds: int = 15 * 60,
    limit: int = 100,
    run_ids: set[str] | None = None,
) -> list[str]:
    instant = now or datetime.now(UTC)
    threshold = instant - timedelta(seconds=timeout_seconds)
    # A queued run with a pending outbox event still has a delivery path. A
    # delivered event whose worker message was lost has none; re-publish only
    # after the last delivery attempt is stale. The consumer locks the run and
    # makes duplicate Celery messages idempotent.
    recent_or_pending_delivery = exists().where(
        OutboxEventModel.aggregate_id == AcquisitionRunModel.run_id,
        OutboxEventModel.topic == "collection.requested",
        or_(
            OutboxEventModel.status == "pending",
            OutboxEventModel.available_at > threshold,
            OutboxEventModel.delivered_at > threshold,
        ),
    )
    statement = (
        select(AcquisitionRunModel)
        .where(
            # Only scheduled collections have a discover worker and cursor contract.
            # Direct queries and operator backfills retain their own execution path.
            AcquisitionRunModel.trigger == AcquisitionTrigger.SCHEDULED.value,
            func.coalesce(AcquisitionRunModel.query_spec["execution_driver"].as_string(), "worker")
            != "operator",
            or_(
                (
                    (AcquisitionRunModel.status == "running")
                    & AcquisitionRunModel.started_at.is_not(None)
                    & (AcquisitionRunModel.started_at <= threshold)
                ),
                (
                    (AcquisitionRunModel.status == "queued")
                    & (AcquisitionRunModel.created_at <= threshold)
                    & ~recent_or_pending_delivery
                ),
            ),
        )
        .order_by(func.coalesce(AcquisitionRunModel.started_at, AcquisitionRunModel.created_at))
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    if run_ids is not None:
        if not run_ids:
            return []
        statement = statement.where(AcquisitionRunModel.run_id.in_(sorted(run_ids)))
    runs = list(await session.scalars(statement))
    recovered: list[str] = []
    for run in runs:
        run.status = "queued"
        run.started_at = None
        session.add(
            OutboxEventModel(
                event_id=str(uuid4()),
                topic="collection.requested",
                aggregate_id=run.run_id,
                payload={"run_id": run.run_id},
                status="pending",
                attempts=0,
                available_at=instant,
            )
        )
        recovered.append(run.run_id)
    return recovered


async def _locked_run_and_state(
    session: AsyncSession, run_id: str
) -> tuple[AcquisitionRunModel, SourceStateModel]:
    run = await session.scalar(
        select(AcquisitionRunModel).where(AcquisitionRunModel.run_id == run_id).with_for_update()
    )
    if run is None:
        raise LookupError(f"unknown acquisition run: {run_id}")
    state = await session.scalar(
        select(SourceStateModel)
        .where(SourceStateModel.source_id == run.source_id)
        .with_for_update()
    )
    if state is None:
        raise RuntimeError(f"source state missing for {run.source_id}")
    return run, state


def _json_dict(value: dict[str, object]) -> dict[str, Any]:
    return dict(value)


def _object_dict(value: dict[str, Any]) -> dict[str, object]:
    return dict(value)


def _backfill_catchup_seconds(policy: dict[str, object]) -> int | None:
    value = policy.get("catchup_interval_seconds")
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        interval = int(value)
    except ValueError:
        return None
    return interval if interval > 0 else None


def _adaptive_rate_limit_due_at(
    policy: Mapping[str, object],
    rate_state: Mapping[str, object],
    instant: datetime,
) -> datetime | None:
    if policy.get("adaptive_schedule") is not True:
        return None
    remaining = _nonnegative_int(rate_state.get("remaining"))
    reset_epoch = _nonnegative_int(rate_state.get("reset_epoch"))
    request_cost = _positive_int(rate_state.get("requests_made"))
    if remaining is None or reset_epoch is None or request_cost is None:
        return None

    reserve = _nonnegative_int(policy.get("reserve_requests")) or 0
    min_interval = _positive_int(policy.get("min_interval_seconds")) or 60
    reset_safety = _nonnegative_int(policy.get("reset_safety_seconds")) or 5
    seconds_to_reset = max(0, reset_epoch - int(instant.timestamp()))
    available = max(0, remaining - reserve)
    if available < request_cost:
        return instant + timedelta(seconds=max(min_interval, seconds_to_reset + reset_safety))

    runs_before_reset = max(1, available // request_cost)
    interval = max(
        min_interval,
        ceil(seconds_to_reset / runs_before_reset) if seconds_to_reset else min_interval,
    )
    return instant + timedelta(seconds=interval)


def _positive_int(value: object) -> int | None:
    parsed = _nonnegative_int(value)
    return parsed if parsed is not None and parsed > 0 else None


def _nonnegative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _as_utc_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
