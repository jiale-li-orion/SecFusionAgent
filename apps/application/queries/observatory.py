"""Same-window aggregates from the owning ledgers. Public reads contain no model data."""

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.application.queries.ownership import visible_task_run_ids
from apps.application.question_sessions import QuestionSessionModel, QuestionSessionTurnModel
from apps.application.views.observatory import (
    AccountTaskActivityView,
    ModelPurposeUsageView,
    ObservationWindow,
    ObservatoryActivityView,
)
from packages.intelligence.storage.evidence_models import EvidenceArtifactModel, ObservationModel
from packages.monitoring.storage.models import AcquisitionRunModel
from packages.reasoning.storage import DecisionResultModel
from packages.runtime.model.contracts import ModelUsageSource
from packages.runtime.model.storage import ModelAttemptModel, ModelRequestModel
from packages.runtime.storage.models import CapabilityInvocationModel
from packages.shared.storage.models import OutboxEventModel
from packages.sources.storage.models import SourceModel
from packages.task_runtime.storage.models import TaskEventDeliveryModel, TaskRunModel

WINDOW_HOURS: dict[ObservationWindow, int] = {"1h": 1, "6h": 6, "24h": 24, "168h": 168}


def window_start(window: ObservationWindow, end: datetime) -> datetime:
    return end - timedelta(hours=WINDOW_HOURS[window])


def _within(column: Any, start: datetime, end: datetime) -> Any:
    return and_(column >= start, column < end)


async def model_usage_by_purpose(
    session: AsyncSession, *, start: datetime, end: datetime, principal: str | None
) -> list[ModelPurposeUsageView]:
    """The private operator CLI uses principal=None. HTTP callers must have a principal."""
    attempt, request = ModelAttemptModel, ModelRequestModel
    usage = attempt.usage_json
    purpose = request.purpose
    latency = attempt.latency_ms
    exact = usage["measurement_source"].as_string() == ModelUsageSource.PROVIDER_EXACT.value

    def exact_tokens(field: str) -> Any:
        return case((exact, usage[field].as_integer()))

    samples = (
        select(
            purpose,
            attempt.ordinal,
            latency,
            exact_tokens("input_tokens").label("input_tokens"),
            exact_tokens("output_tokens").label("output_tokens"),
            exact_tokens("cached_input_tokens").label("cache_tokens"),
            case((exact, func.nullif(usage["provider_cost"].as_string(), ""))).label("cost"),
            func.row_number()
            .over(partition_by=purpose, order_by=latency.asc().nulls_last())
            .label("latency_rank"),
            func.count(latency).over(partition_by=purpose).label("latency_count"),
        )
        .select_from(attempt)
        .join(request, request.model_request_id == attempt.model_request_id)
        .where(_within(attempt.started_at, start, end))
    )
    if principal is not None:
        samples = samples.where(request.task_run_id.in_(visible_task_run_ids(principal)))
    s = samples.subquery().c
    # Nearest rank, excluding unmeasured attempts. Works on both PostgreSQL and SQLite.
    p95_rank = and_(
        s.latency_rank * 20 >= s.latency_count * 19,
        (s.latency_rank - 1) * 20 < s.latency_count * 19,
    )
    result = await session.execute(
        select(
            s.purpose,
            func.count().label("attempts"),
            func.count().filter(s.ordinal > 1).label("retries"),
            func.count()
            .filter(s.input_tokens.is_not(None), s.output_tokens.is_not(None))
            .label("metered_attempts"),
            func.count(s.cache_tokens).label("cache_metered_attempts"),
            func.sum(s.input_tokens).label("input_tokens"),
            func.sum(s.output_tokens).label("output_tokens"),
            func.sum(s.cache_tokens).label("cached_input_tokens"),
            func.max(case((p95_rank, s.latency_ms))).label("p95_latency_ms"),
            func.count(s.latency_ms).label("latency_samples"),
            func.count(s.cost).label("cost_receipts"),
        )
        .group_by(s.purpose)
        .order_by(s.purpose)
    )
    rows = [ModelPurposeUsageView(**row) for row in result.mappings()]
    # Rank measured workload first without turning unmeasured output into a displayed zero.
    return sorted(
        rows,
        key=lambda r: (
            r.input_tokens is None and r.output_tokens is None,
            -((r.input_tokens or 0) + (r.output_tokens or 0)),
            -r.attempts,
            r.purpose,
        ),
    )


async def _account_activity(
    session: AsyncSession, *, start: datetime, end: datetime, principal: str
) -> AccountTaskActivityView:
    runs = visible_task_run_ids(principal)
    run = TaskRunModel
    statuses = await session.execute(
        select(run.status, func.count())
        .where(run.run_id.in_(runs), _within(run.created_at, start, end))
        .group_by(run.status)
    )
    budget, deadline = (
        await session.execute(
            select(
                func.count().filter(run.stop_reason.contains("budget")),
                func.count().filter(run.stop_reason.contains("deadline")),
            ).where(run.run_id.in_(runs), _within(run.finished_at, start, end))
        )
    ).one()
    answers = await session.scalar(
        select(func.count())
        .select_from(QuestionSessionTurnModel)
        .join(
            QuestionSessionModel,
            QuestionSessionModel.session_id == QuestionSessionTurnModel.session_id,
        )
        .join(
            DecisionResultModel,
            DecisionResultModel.decision_id == QuestionSessionTurnModel.decision_ref,
        )
        .where(
            QuestionSessionModel.principal == principal,
            _within(DecisionResultModel.created_at, start, end),
        )
    )
    capabilities = await session.scalar(
        select(func.count())
        .select_from(CapabilityInvocationModel)
        .where(
            CapabilityInvocationModel.task_run_id.in_(runs),
            _within(CapabilityInvocationModel.started_at, start, end),
        )
    )
    return AccountTaskActivityView(
        delivered_answers=answers,
        runs_by_status=dict(statuses.all()),
        budget_stops=budget,
        deadline_stops=deadline,
        capability_calls=capabilities,
        model_by_purpose=await model_usage_by_purpose(
            session, start=start, end=end, principal=principal
        ),
    )


async def observatory_activity(
    session: AsyncSession, *, window: ObservationWindow, end: datetime, principal: str | None
) -> ObservatoryActivityView:
    start = window_start(window, end)
    artifact, observation, source = EvidenceArtifactModel, ObservationModel, SourceModel
    public_source = source.access_rights["classification"].as_string() == "public"
    materials = await session.scalar(
        select(func.count())
        .select_from(artifact)
        .join(observation, observation.observation_id == artifact.observation_id)
        .join(source, source.source_id == observation.source_id)
        .where(
            _within(artifact.created_at, start, end),
            public_source,
            artifact.access_rights["classification"].as_string() == "public",
        )
    )
    queue_counts = (
        await session.execute(
            select(
                select(func.count())
                .select_from(OutboxEventModel)
                .where(_within(OutboxEventModel.delivered_at, start, end))
                .scalar_subquery(),
                select(func.count())
                .select_from(TaskEventDeliveryModel)
                .where(_within(TaskEventDeliveryModel.delivered_at, start, end))
                .scalar_subquery(),
            )
        )
    ).one()
    acquisitions = await session.execute(
        select(AcquisitionRunModel.status, func.count())
        .select_from(AcquisitionRunModel)
        .join(source, source.source_id == AcquisitionRunModel.source_id)
        .where(public_source, _within(AcquisitionRunModel.started_at, start, end))
        .group_by(AcquisitionRunModel.status)
    )
    return ObservatoryActivityView(
        window=window,
        starts_at=start,
        ends_at=end,
        public_evidence_artifacts=materials,
        outbox_deliveries=queue_counts[0],
        task_event_deliveries=queue_counts[1],
        public_acquisitions_by_status=dict(acquisitions.all()),
        account=await _account_activity(session, start=start, end=end, principal=principal)
        if principal is not None
        else None,
    )
