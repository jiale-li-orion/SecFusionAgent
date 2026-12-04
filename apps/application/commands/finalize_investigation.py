import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from apps.application.queries.decision_sources import decision_citation_sources
from apps.application.question_sessions import QuestionSessionStore
from apps.decision_runtime import (
    DecisionExecutionCoordinate,
    DecisionRuntime,
    finish_case_decision_execution,
    open_case_decision_execution,
)
from packages.investigation.cases.service import CaseService
from packages.investigation.state.continuation import ContinuationRequest
from packages.investigation.state.contracts import (
    EvidenceNeed,
    EvidenceNeedStatus,
    InvestigationState,
)
from packages.investigation.state.service import InvestigationStateService
from packages.reasoning.decision import (
    ConclusionType,
    DecisionConclusion,
    DecisionDraft,
    DecisionReportParagraph,
)
from packages.reasoning.model import ModelDecisionPlanner
from packages.runtime.execution.service import ExecutionRunService
from packages.shared.config import Settings
from packages.shared.model_provider import ModelProvider
from packages.task_runtime.contracts.models import TERMINAL_TASK_RUN_STATUSES, TaskRunStatus
from packages.task_runtime.storage.service import (
    get_task_contract_for_run,
    get_task_run,
)


class FinalizationBusyError(RuntimeError):
    """The existing finalization lease must expire before crash redelivery can resume."""


class FinalizeInvestigationUseCase:
    """Complete Product M5 -> M6 through the existing M4 DecisionCommit gate."""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        provider: ModelProvider,
        *,
        lease: Callable[[str], AbstractAsyncContextManager[bool]] | None = None,
    ) -> None:
        self._factory, self._settings, self._provider = factory, settings, provider
        self._lease = lease or (lambda run: _decision_lease(settings, run))

    async def execute(self, parent_run_id: str) -> str | None:
        async with self._lease(parent_run_id) as acquired:
            if not acquired:
                raise FinalizationBusyError(parent_run_id)
            return await self._execute_exclusively(parent_run_id)

    async def _execute_exclusively(self, parent_run_id: str) -> str | None:
        service = InvestigationStateService()
        decision_run_id = str(uuid5(NAMESPACE_URL, f"secfusion:case-decision:{parent_run_id}"))
        async with self._factory() as session, session.begin():
            parent = await get_task_run(session, parent_run_id)
            # All controlled stops end this bounded episode. A planner's STOP
            # reason must not decide whether the user receives a report.
            insufficient = parent.status is TaskRunStatus.BLOCKED
            if (
                (parent.status is not TaskRunStatus.COMPLETED and not insufficient)
                or parent.case_id is None
            ):
                return None
            contract = await get_task_contract_for_run(session, parent_run_id)
            if not contract.principal.startswith("user:"):
                return None
            state = await service.get_state(session, parent.case_id)
            incomplete = insufficient or bool(state.unknowns or state.evidence_need_ids)
            try:
                previous = await get_task_run(session, decision_run_id)
            except LookupError:
                previous = None
            if previous is not None and previous.status in TERMINAL_TASK_RUN_STATUSES:
                return previous.result_ref
            if previous is None:
                coordinate = await open_case_decision_execution(
                    session,
                    settings=self._settings,
                    state=state,
                    principal=contract.principal,
                    request_id=parent_run_id,
                    surface="product-investigation-finalize",
                    run_id=decision_run_id,
                    predecessor_run_id=parent.run_id,
                )
            else:
                coordinate = DecisionExecutionCoordinate(
                    task_run_id=decision_run_id,
                    execution_id=previous.execution_envelope_ref,
                    budget_ref=f"budget:{decision_run_id}",
                )
            citations = await decision_citation_sources(session, state)
            envelope = await ExecutionRunService().get(session, coordinate.execution_id)
            parent_envelope = await ExecutionRunService().get(
                session, parent.execution_envelope_ref
            )
            request_id = parent_envelope.trace_context.get("request_id")

        # Provider recording uses its own short transactions; no DB lock spans the model call.
        try:
            remaining = (envelope.deadline_at - datetime.now(UTC)).total_seconds()
            if remaining <= 0:
                raise TimeoutError("Decision execution deadline exhausted")
            proposal: DecisionDraft | ContinuationRequest
            if incomplete and not state.confirmed:
                proposal = _insufficient_evidence_report(state)
            else:
                proposal = await ModelDecisionPlanner(self._provider).plan(
                    state,
                    citation_sources=citations,
                    include_report=True,
                    # Every finished episode owes its chat turn a report. Coverage gaps
                    # belong in that report and keep the Case open, even if M5 stopped
                    # with all of its original EvidenceNeeds marked resolved.
                    prefer_partial_final=True,
                    runtime_metadata={
                        "execution_id": coordinate.execution_id,
                        "task_run_id": coordinate.task_run_id,
                        "budget_ref": coordinate.budget_ref,
                        "model_wall_seconds": remaining,
                        "model_token_reservation": (
                            self._settings.model_token_reservation_per_attempt
                        ),
                    },
                )
            async with self._factory() as session, session.begin():
                current_run = await get_task_run(session, decision_run_id)
                if current_run.status in TERMINAL_TASK_RUN_STATUSES:
                    return current_run.result_ref
                try:
                    if isinstance(proposal, ContinuationRequest):
                        # The bounded episode is over. Preserve the newly discovered gap
                        # through M4, but also give this chat turn a readable partial answer.
                        gap = proposal.proposition_or_question
                        await DecisionRuntime().commit_proposal(
                            session, state=state, proposal=proposal, citation_sources=citations,
                        )
                        state = await service.get_state(session, state.case_id)
                        proposal = _partial_evidence_report(state, gap=gap)
                        incomplete = True
                    outstanding = await service.list_evidence_needs(
                        session,
                        state.case_id,
                        statuses={EvidenceNeedStatus.OPEN, EvidenceNeedStatus.BLOCKED},
                    )
                    if outstanding:
                        proposal = _reflect_open_evidence_needs(state, proposal, outstanding)
                        incomplete = True
                    outcome = await DecisionRuntime().commit_proposal(
                        session,
                        state=state,
                        proposal=proposal,
                        citation_sources=citations,
                    )
                except ValueError:
                    logging.getLogger(__name__).warning(
                        "Investigation decision proposal rejected by the evidence gate",
                        extra={"case_id": state.case_id, "task_run_id": decision_run_id},
                        exc_info=True,
                    )
                    proposal = _insufficient_evidence_report(state)
                    incomplete = True
                    outcome = await DecisionRuntime().commit_proposal(
                        session,
                        state=state,
                        proposal=proposal,
                        citation_sources=citations,
                    )
                if outcome.decision is not None:
                    incomplete = incomplete or bool(outcome.decision.unknowns)
                    result_ref = outcome.decision.decision_id
                    stop_reason = outcome.decision.stop_reason
                    if isinstance(request_id, str):
                        await QuestionSessionStore().bind_investigation_decision(
                            session,
                            principal=contract.principal,
                            request_id=request_id,
                            case_id=state.case_id,
                            decision_id=result_ref,
                        )
                    if incomplete:
                        await CaseService().wait(session, state.case_id)
                    else:
                        await CaseService().resolve(session, state.case_id)
                else:
                    assert outcome.continuation is not None
                    result_ref = f"evidence-need:{outcome.continuation.need.need_id}"
                    stop_reason = "decision_requires_continuation"
                    await CaseService().wait(session, state.case_id)
                await finish_case_decision_execution(
                    session,
                    settings=self._settings,
                    coordinate=coordinate,
                    result_ref=result_ref,
                    stop_reason=stop_reason,
                    surface="product-investigation-finalize",
                )
                return result_ref
        except Exception as exc:
            async with self._factory() as session, session.begin():
                current_run = await get_task_run(session, decision_run_id)
                if current_run.status not in TERMINAL_TASK_RUN_STATUSES:
                    await finish_case_decision_execution(
                        session,
                        settings=self._settings,
                        coordinate=coordinate,
                        result_ref=f"decision-error:{type(exc).__name__}",
                        stop_reason=f"decision_runtime_error:{type(exc).__name__}",
                        status=TaskRunStatus.FAILED,
                        surface="product-investigation-finalize",
                    )
            raise


def _insufficient_evidence_report(state: InvestigationState) -> DecisionDraft:
    chinese = any("\u4e00" <= char <= "\u9fff" for char in state.goal)
    if chinese:
        paragraph = (
            "目前还不能可靠回答这个问题。现有材料尚未形成足以支持结论的已核验证据。"
            "继续描述具体事件经过、攻击入口或应对措施会超出证据范围。"
            "补充原始通报或可信的分析材料后可沿用这段会话继续调查。"
        )
    else:
        paragraph = (
            "The available material does not yet support a reliable answer. "
            "No verified evidence has been established for the requested conclusion, "
            "so describing specific events, entry points, or responses would go beyond "
            "the evidence. Add an original incident notice or a credible analysis "
            "to continue this investigation."
        )
    return DecisionDraft(
        case_id=state.case_id,
        case_revision=state.case_revision,
        unknowns=[state.goal],
        answer_payload={"status": "insufficient_evidence"},
        report_paragraphs=[DecisionReportParagraph(text=paragraph)],
        stop_reason="evidence_insufficient",
        model_prompt_revision="decision-insufficient-v1",
    )


def _reflect_open_evidence_needs(
    state: InvestigationState, draft: DecisionDraft, needs: list[EvidenceNeed],
) -> DecisionDraft:
    chinese = any(chr(0x4e00) <= char <= chr(0x9fff) for char in state.goal)
    role_names = {
        "primary": "发布方或维护者的一手材料",
        "authority": "权威来源",
        "secondary": "二手来源",
    }
    gaps = []
    for need in needs:
        roles = need.evidence_contract.required_source_roles
        if roles and chinese:
            labels = "、".join(role_names.get(role, role) for role in roles)
            gap = f"{need.proposition_or_question} 仍需{labels}。"
        elif roles:
            gap = f"{need.proposition_or_question} Required source role: {', '.join(roles)}."
        else:
            gap = need.proposition_or_question
        gaps.append(gap)
    if state.confirmed and (draft.stop_reason != "partial_evidence" or not draft.unknowns):
        # Keep verified facts while the source requirement remains open.
        draft = _partial_evidence_report(state, gap=gaps[0])
    elif not state.confirmed:
        draft = _insufficient_evidence_report(state)
    unknowns = list(dict.fromkeys([*draft.unknowns, *gaps]))
    paragraphs = list(draft.report_paragraphs)
    if gaps[0] not in " ".join(item.text for item in paragraphs):
        prefix = "仍待核实：" if chinese else "Still to verify: "  # noqa: RUF001
        paragraphs.append(DecisionReportParagraph(text=(prefix + gaps[0])[:2399]))
    return draft.model_copy(
        update={
            "unknowns": unknowns,
            "report_paragraphs": paragraphs,
            "report_layout": draft.report_layout
            if len(paragraphs) == len(draft.report_paragraphs)
            else None,
        }
    )


def _partial_evidence_report(
    state: InvestigationState, *, gap: str | None = None,
) -> DecisionDraft:
    """Bounded fallback if a model still requests continuation for a partial final."""
    confirmed = sorted(state.confirmed, key=lambda item: item.updated_revision, reverse=True)[:3]
    conclusions = [
        DecisionConclusion(
            statement=item.proposition,
            type=ConclusionType.FACT,
            evidence_refs=item.evidence_refs,
        )
        for item in confirmed
    ]
    chinese = any("\u4e00" <= char <= "\u9fff" for char in state.goal)
    unknowns = list(dict.fromkeys([
        *[item.proposition for item in state.unknowns],
        *([gap] if gap else []),
    ])) or [state.goal]
    if chinese:
        known = "现有证据能够确认以下事实:\u0020" + "\uff1b".join(
            item.proposition.rstrip("\u3002\uff1b") for item in confirmed
        ) + "\u3002"
        boundary = (
            "这次调查尚未完整回答你的问题。以下内容仍需核实："  # noqa: RUF001
            + "；".join(item.rstrip("。；？") for item in unknowns)  # noqa: RUF001
            + "。下面仅说明已有证据支持的部分，不能据此认定其他风险或冲突不存在。"  # noqa: RUF001
        )
    else:
        known = "The available evidence confirms the following: " + "; ".join(
            item.proposition.rstrip(". ;") for item in confirmed
        ) + "."
        boundary = (
            "This investigation has not yet fully answered your question. "
            "The following remains unverified: " + "; ".join(unknowns) + ". "
            "The available findings below do not establish the absence of other risks or conflicts."
        )
    return DecisionDraft(
        case_id=state.case_id,
        case_revision=state.case_revision,
        conclusions=conclusions,
        unknowns=unknowns,
        answer_payload={"status": "partial_evidence"},
        report_paragraphs=[
            DecisionReportParagraph(text=boundary[:2399]),
            DecisionReportParagraph(
                text=known[:2399],
                evidence_refs=list(dict.fromkeys(
                    ref for item in confirmed for ref in item.evidence_refs
                )),
            ),
        ],
        stop_reason="partial_evidence",
        model_prompt_revision="decision-partial-fallback-v2",
    )


@asynccontextmanager
async def _decision_lease(settings: Settings, parent_run_id: str) -> AsyncIterator[bool]:
    # Redis coordinates duplicate deliveries; M4/PostgreSQL still owns the durable outcome.
    redis = Redis.from_url(settings.redis_broker_url)
    lock = redis.lock(
        f"secfusion:decision-finalize:{parent_run_id}",
        timeout=settings.model_timeout_seconds + 30,
    )
    acquired = False
    try:
        acquired = await lock.acquire(blocking=False)
        yield acquired
    finally:
        try:
            if acquired:
                await lock.release()
        finally:
            await redis.aclose()
