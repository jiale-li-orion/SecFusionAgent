from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal, cast
from uuid import uuid4

from pydantic import BaseModel, Field, JsonValue, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.application.command_idempotency import (
    ProductCommandRecordModel,
    claim_command,
    command_digest,
    complete_command,
)
from apps.application.commands.start_investigation import (
    ContinueInvestigationCommand,
    ContinueInvestigationUseCase,
    StartInvestigationCommand,
    StartInvestigationUseCase,
)
from apps.application.errors import (
    DeadlineExceededError,
    DecisionValidationError,
    DependencyUnavailableError,
    LifecycleConflictError,
    ResourceNotFoundError,
)
from apps.application.queries.decision_sources import decision_citation_sources
from apps.application.queries.evidence import get_evidence_by_ref
from apps.application.queries.investigations import decision_view
from apps.application.question_conversation import ConversationContext, choose_action
from apps.application.question_dialogue import (
    conversational_reply,
    dialog_language,
    dialogue_intent,
    previous_subject_turn,
    recalled_web_sources,
)
from apps.application.question_facts import (
    direct_field_answer,
    direct_score_order,
    render_claim_fact,
    render_relation_fact,
)
from apps.application.question_intent import (
    QueryIntent,
    asks_for_cvss_order,
    asks_to_explain_previous,
    comparison_cves,
    compile_semantic_queries,
    general_question_guidance,
    infer_question_route,
    is_field_comparison,
    is_general_methodology_question,
    lexical_queries,
    needs_semantic_query,
    plan_semantic_query,
    references_previous_turn,
    requested_direct_field,
    routing_subject,
    ordinary_followup,
    requests_investigation,
)
from apps.application.question_project_updates import (
    ProjectRequest,
    asks_for_project_fix,
    bound_repository_request,
    read_project_updates,
    recent_project_request,
)
from apps.application.question_pull_request import (
    asks_for_pull_request_brief,
    exact_public_prs,
    named_pr_title,
    pull_request_brief,
)
from apps.application.question_sessions import QuestionSessionContext, QuestionSessionStore
from apps.application.question_web_analysis import (
    prior_search_snapshot,
    review_sources,
    wants_source_review,
)
from apps.application.question_web_search import (
    SearchProgress,
    SearchProvider,
    SearchQuery,
    attach_search,
    collect_search,
    local_search_fallback,
    select_search_excerpts,
)
from apps.application.views.questions import QuestionResultView
from apps.task_admission import create_task_contract_service
from packages.intelligence.knowledge.read import (
    EvidenceRef,
    KnowledgeObjectView,
    get_object_by_id,
    get_vulnerability_by_cve,
)
from packages.intelligence.retrieval.contracts import RetrievedCandidate
from packages.intelligence.retrieval.operators import (
    DocumentRetrievalOperator,
    LexicalRetrievalOperator,
)
from packages.intelligence.storage.knowledge_models import KnowledgeRevisionModel
from packages.investigation.state.contracts import InvestigationState, InvestigationStateItem
from packages.investigation.state.service import InvestigationStateService
from packages.investigation.state.world_change import case_requires_knowledge_refresh
from packages.investigation.storage.models import InvestigationCaseModel
from packages.reasoning.citation import CitationSource
from packages.reasoning.decision import (
    ConclusionType,
    DecisionConclusion,
    DecisionResult,
    DecisionDraft,
    DecisionReportParagraph,
    DecisionService,
)
from packages.reasoning.model import ModelDecisionPlanner
from packages.reasoning.storage import DecisionResultStore
from packages.runtime.budget import BudgetGovernor, BudgetLimits
from packages.runtime.execution.service import ExecutionRunService
from packages.runtime.model.storage import ModelRequestModel
from packages.runtime.policy.loader import load_runtime_policy
from packages.runtime.retrieval import (
    RetrievalDisposition,
    RetrievalInvocationService,
    RetrievalRequestCoordinate,
)
from packages.shared.model_provider import ModelProvider, ModelProviderMalformedOutputError, ModelProviderResponseError
from packages.task_runtime.admission import TaskAdmissionRequest, TaskIntentParser
from packages.task_runtime.contracts.execution import ExecutionEnvelope
from packages.task_runtime.contracts.models import (
    ContextManifest,
    ExecutionProfile,
    TaskKind,
    TaskRunStatus,
)
from packages.task_runtime.contracts.roles import canonical_roles
from packages.task_runtime.storage.service import create_task_run, get_task_context, get_task_run, transition_task_run, update_task_context

_QUESTION_SECOND_HOP_RELATION_TYPES = frozenset(
    {
        "belongs-to-repo",
        "merged-as",
        "head-commit",
        "has-parent-commit",
        "release-contains-commit",
    }
)
_QUESTION_MAX_DEVELOPMENT_TARGETS = 4
_QUESTION_MAX_SECOND_HOP_RELATIONS = 16


class AskQuestionCommand(BaseModel):
    principal: str
    request_id: str
    trace_id: str | None = None
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    session_id: str | None = None
    question: str = Field(min_length=1)
    ui_locale: Literal["zh", "en"] | None = None
    web_search_query: SearchQuery | None = None
    cve_id: str | None = None
    object_id: str | None = None
    task_kind: TaskKind | None = None
    required_source_roles: list[str] = Field(default_factory=list)
    priority: int = Field(default=50, ge=0, le=100)
    interactive_timeout_seconds: int = Field(default=5, ge=1, le=120)
    retrieval_limit: int = Field(default=8, ge=1, le=20)
    allow_wait: bool = True
    investigation_timeout_seconds: int = Field(default=300, ge=30, le=3600)
    agent_turns: int = Field(default=8, ge=1, le=64)
    tool_calls: int = Field(default=12, ge=0, le=128)

    @model_validator(mode="after")
    def validate_target(self) -> AskQuestionCommand:
        if self.web_search_query and self.task_kind not in {
            None,
            TaskKind.RETRIEVE,
            TaskKind.LOOKUP,
        }:
            raise ValueError("a web search is an interactive question")
        if self.cve_id and self.object_id:
            raise ValueError("cve_id and object_id are mutually exclusive")
        if self.task_kind is TaskKind.LOOKUP and not (
            self.cve_id or self.object_id or self.session_id
        ):
            raise ValueError("lookup question requires cve_id, object_id, or session_id")
        if (
            self.task_kind is not None
            and self.task_kind not in {TaskKind.LOOKUP, TaskKind.RETRIEVE}
            and not (
            self.cve_id or self.object_id or self.session_id
            )
        ):
            raise ValueError("investigation question requires cve_id, object_id, or session_id")
        if self.task_kind is TaskKind.ENRICHMENT:
            raise ValueError("enrichment is not a Product QA route")
        return self


class _QuestionContext(BaseModel):
    state: InvestigationState
    direct_answer: DecisionDraft | None = None
    citation_sources: list[CitationSource] = Field(default_factory=list)
    case_ref: str | None = None
    investigation_state_ref: str | None = None
    object_refs: list[str] = Field(default_factory=list)
    relation_refs: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    retrieval_invocation_refs: list[str] = Field(default_factory=list)
    query_intent: QueryIntent | None = None
    query_intent_model_ref: str | None = None


class AskQuestionUseCase:
    def __init__(
        self,
        *,
        policy_path: Path,
        task_event_stream_name: str,
        model_provider: ModelProvider | None,
        query_planner_provider: ModelProvider | None = None,
        retrieval: LexicalRetrievalOperator | None = None,
        web_search: SearchProvider | None = None,
        on_search_progress: SearchProgress | None = None,
        budget_governor: BudgetGovernor | None = None,
        execution_service: ExecutionRunService | None = None,
        decision_store: DecisionResultStore | None = None,
        session_store: QuestionSessionStore | None = None,
        retrieval_invocations: RetrievalInvocationService | None = None,
        investigation_state_service: InvestigationStateService | None = None,
        model_payload_persistence: str | None = None,
        model_token_reservation_per_attempt: int = 32768,
        model_max_attempts: int = 3,
    ) -> None:
        self._policy_path = policy_path
        self._stream_name = task_event_stream_name
        self._provider = model_provider
        self._query_planner_provider = query_planner_provider or model_provider
        self._retrieval = retrieval or LexicalRetrievalOperator()
        self._web_search = web_search
        self._on_search_progress = on_search_progress
        self._budget = budget_governor or BudgetGovernor()
        self._execution = execution_service or ExecutionRunService()
        self._decisions = decision_store or DecisionResultStore()
        self._sessions = session_store or QuestionSessionStore()
        self._retrieval_invocations = retrieval_invocations or RetrievalInvocationService()
        self._investigation_state = investigation_state_service or InvestigationStateService()
        self._model_payload_persistence = model_payload_persistence
        self._model_token_reservation_per_attempt = model_token_reservation_per_attempt
        self._model_max_attempts = model_max_attempts

    async def execute(
        self,
        session: AsyncSession,
        command: AskQuestionCommand,
    ) -> QuestionResultView:
        deadline_at = datetime.now(UTC) + timedelta(seconds=command.interactive_timeout_seconds)
        digest_exclusions = {"principal", "request_id", "trace_id", "idempotency_key"}
        key = command.idempotency_key
        if command.ui_locale in {None, "zh"}:
            digest_exclusions.add("ui_locale")
        if command.web_search_query is None:
            digest_exclusions.add("web_search_query")  # Preserve hashes created before web search.
        elif key is None:
            key = "web-search:" + sha256(command.request_id.encode()).hexdigest()
        record, replay = await claim_command(
            session,
            principal=command.principal,
            operation="ask_question",
            key=key,
            digest=command_digest(command.model_dump(mode="json", exclude=digest_exclusions)),
        )
        if replay:
            assert record is not None and record.response_payload is not None
            stored_result = QuestionResultView.model_validate(record.response_payload)
            if self._on_search_progress and stored_result.decision:
                receipt = stored_result.decision.answer.get("web_search")
                if isinstance(receipt, dict):
                    await self._on_search_progress(receipt)
            return stored_result
        if command.task_kind is None:
            owner = await self._sessions.resolve(session, session_id=command.session_id,
                                                 principal=command.principal, for_new_turn=True)
            return await self._execute_conversation(session, command, owner, record, deadline_at)
        followup = ordinary_followup(command.question)
        if followup and command.web_search_query:
            command = command.model_copy(update={"web_search_query": None})
        session_context = await self._sessions.resolve(
            session,
            session_id=command.session_id,
            principal=command.principal,
            for_new_turn=True,
        )
        auto_route = command.task_kind is None
        subject = routing_subject(command.question)
        if auto_route and command.object_id and subject != command.question:
            _, changed_cve = infer_question_route(subject, cve_id=None, object_id=None)
            if changed_cve or recent_project_request(subject) or general_question_guidance(subject):
                command = command.model_copy(update={"object_id": None, "cve_id": changed_cve})
        exact_matches = []
        if auto_route and not (command.object_id or command.cve_id or command.web_search_query):
            title = named_pr_title(command.question)
            if title:
                exact_matches = await exact_public_prs(session, title)
                if len(exact_matches) == 1:
                    command = command.model_copy(update={"object_id": exact_matches[0][0]})
        explicit_target = command.cve_id is not None or command.object_id is not None
        guidance = (
            general_question_guidance(routing_subject(command.question))
            if auto_route and not explicit_target
            else None
        )
        act = (
            dialogue_intent(command.question)
            if auto_route and not command.web_search_query
            else None
        )
        if len(exact_matches) > 1:
            choices = " / ".join(key.removeprefix("github:").replace(":pull:", " #") for _, key in exact_matches)
            guidance = (
                f"Several public PRs have this exact title. Which one do you mean? {choices}"
                if command.ui_locale == "en" else f"这些公开 PR 的标题完全相同，请选择仓库和编号：{choices}"
            )
            act = "exact_title_clarification"
        historical = None
        if act is not None and act != "exact_title_clarification":
            language = dialog_language(command.ui_locale, command.question, session_context)
            guidance = conversational_reply(act, language, session_context)
            turn = session_context.latest_turn
            if act == "conversation_sources" and turn is not None and turn.decision_ref:
                prior = await self._decisions.get_optional(session, turn.decision_ref)
                if prior is not None:
                    historical = recalled_web_sources(prior, english=language == "en")
                    if historical:
                        guidance = historical[0]
        prior_receipt = None
        if (
            auto_route and not command.web_search_query and not explicit_target
            and act != "conversation_sources" and wants_source_review(command.question, prior=True)
        ):
            prior_receipt = await prior_search_snapshot(session, session_context, self._decisions)
        current_review = bool(command.web_search_query and wants_source_review(
            f"{command.question} {command.web_search_query}"
        ))
        if current_review or prior_receipt:
            guidance = None
            act = None
        focus_turn = previous_subject_turn(session_context)
        project = (
            await bound_repository_request(session, command.question, command.object_id)
            if auto_route and command.object_id and not command.web_search_query
            else None
        )
        if (
            auto_route
            and not explicit_target
            and not command.web_search_query
            and not prior_receipt
        ):
            project = recent_project_request(subject)
            if (
                project is None
                and asks_for_project_fix(command.question)
                and focus_turn
                and focus_turn.decision_ref
            ):
                preceding = await self._decisions.get_optional(session, focus_turn.decision_ref)
                details = preceding.answer_payload.get("project_updates") if preceding else None
                if isinstance(details, dict) and isinstance(details.get("name"), str):
                    project = ProjectRequest(
                        names=[details["name"]],
                        days=details.get("window_days", 30),
                        previous_ids=details.get("record_ids", [])[:8],
                        previous_labels=details.get("record_labels", {}),
                        fixes=True,
                    )
        same_subject = bool(followup) or references_previous_turn(command.question)
        comparison = comparison_cves(command.question) if auto_route and not explicit_target else []
        carried_objects = (
            focus_turn.target_object_ids if focus_turn and same_subject else []
        )
        if (
            auto_route and not explicit_target and same_subject and not comparison
            and is_field_comparison(command.question)
            and re.search(r"这两|那两|两者|二者|both|the two", command.question, re.I)
        ):
            carried_objects = []
            for previous in reversed(session_context.turns):
                if dialogue_intent(previous.question) is not None:
                    continue
                if not previous.target_object_ids:
                    break
                carried_objects = _stable_unique([*previous.target_object_ids, *carried_objects])
                if len(carried_objects) >= 2:
                    break
        compare_prior = bool(
            auto_route and is_field_comparison(command.question)
            and carried_objects and (comparison or len(carried_objects) > 1)
        )
        compare = (1 < len(comparison) <= 4) or compare_prior
        latest_investigation_turn = await self._sessions.latest_investigation_turn(
            session,
            session_id=command.session_id,
            principal=command.principal,
        )
        active_case_id = await _active_session_investigation_case_id(
            session,
            latest_investigation_turn.investigation_ref
            if latest_investigation_turn is not None
            else None,
        )
        if command.task_kind is None:
            task_kind, cve_id = infer_question_route(
                command.question, cve_id=command.cve_id, object_id=command.object_id,
                has_session_target=bool(
                    (focus_turn and (
                        len(focus_turn.target_object_ids) == 1 or focus_turn.investigation_ref
                    ))
                    or (focus_turn is None and same_subject and active_case_id)
                ),
            )
            if command.web_search_query or prior_receipt or project:
                task_kind, cve_id = TaskKind.RETRIEVE, command.cve_id
            elif followup and len(carried_objects) == 1:
                task_kind = TaskKind.LOOKUP
            elif compare:
                task_kind, cve_id = TaskKind.RETRIEVE, None
            elif (
                same_subject
                and len(carried_objects) == 1
                and task_kind is TaskKind.RETRIEVE
                and re.fullmatch(
                    r"(?:为什么|为何|依据呢|怎么判断的|能再解释一下吗|为什么这么说|why)[？?。]?",  # noqa: RUF001
                    subject.strip(),
                    re.I,
                )
            ):
                task_kind = TaskKind.LOOKUP
            command = command.model_copy(update={"task_kind": task_kind, "cve_id": cve_id})
        assert command.task_kind is not None
        if auto_route and command.session_id and (
            compare or (not same_subject and subject != command.question)
            or (command.task_kind in {TaskKind.LOOKUP, TaskKind.RETRIEVE}
                and not same_subject and command.cve_id is None and not explicit_target)
            or (focus_turn and latest_investigation_turn
                and focus_turn.turn_index > latest_investigation_turn.turn_index
                and not set(focus_turn.target_object_ids).intersection(
                    latest_investigation_turn.target_object_ids))
        ):
            active_case_id = None
        if command.task_kind not in {TaskKind.LOOKUP, TaskKind.RETRIEVE}:
            if active_case_id is not None:
                if not explicit_target and command.cve_id is not None:
                    mentioned_target = await get_vulnerability_by_cve(session, command.cve_id)
                    case_state = await self._investigation_state.get_state(session, active_case_id)
                    if mentioned_target and mentioned_target.object_id in case_state.targets:
                        command = command.model_copy(update={"cve_id": None})
                if command.cve_id is not None or command.object_id is not None:
                    raise LifecycleConflictError(
                        "active investigation follow-up cannot rebind the session target",
                        context={"case_id": active_case_id},
                    )
                return await self._accept_active_case_followup(
                    session, command, session_context, active_case_id, record,
                )
        case_read_id = (
            active_case_id
            if command.task_kind in {TaskKind.LOOKUP, TaskKind.RETRIEVE}
            and command.cve_id is None
            and command.object_id is None
            and guidance is None
            and command.web_search_query is None
            and prior_receipt is None
            and project is None
            else None
        )
        if case_read_id and (followup or (auto_route and not requests_investigation(command.question))):
            # Ordinary conversation reads the Case; only an investigation action may resume it.
            command = command.model_copy(update={"task_kind": TaskKind.LOOKUP})
        checked_case_read: tuple[int, int] | None = None
        if case_read_id is not None and command.task_kind is TaskKind.RETRIEVE:
            state = await self._investigation_state.get_state(session, case_read_id)
            revision = await _current_knowledge_revision(session)
            checked_case_read = (state.case_revision, revision)
            if await case_requires_knowledge_refresh(session, state, through_revision=revision):
                return await self._accept_active_case_followup(
                    session, command, session_context, case_read_id, record,
                )
        if (
            guidance is None
            and not (auto_route and case_read_id and not requests_investigation(command.question))
            and not (followup and case_read_id)
            and prior_receipt is None and project is None
            and not compare
            and (
                not auto_route
                or same_subject
                or command.task_kind not in {TaskKind.LOOKUP, TaskKind.RETRIEVE}
                or (requested_direct_field(subject) and subject == command.question)
            )
        ):
            command = _bind_session_target(command, session_context)
        assert command.task_kind is not None
        next_turn_index = (
            session_context.latest_turn.turn_index + 1 if session_context.latest_turn else 1
        )
        if command.task_kind not in {TaskKind.LOOKUP, TaskKind.RETRIEVE}:
            investigation = await self._start_investigation(session, command, command.question)
            turn = await self._sessions.append_turn(
                session,
                session_id=session_context.session_id,
                principal=command.principal,
                request_id=command.request_id,
                question=command.question,
                task_kind=command.task_kind.value,
                target_object_ids=investigation.target_object_ids,
                knowledge_revision=await _current_knowledge_revision(session),
                context_id=None,
                decision_ref=None,
                investigation_ref=f"case:{investigation.case_id}",
            )
            result = QuestionResultView(
                request_id=command.request_id,
                session_id=session_context.session_id,
                turn_index=turn.turn_index,
                mode="accepted",
                execution_profile=investigation.execution_profile or "INVESTIGATE",
                investigation=investigation,
            )
            complete_command(
                record, f"{session_context.session_id}:{turn.turn_index}",
                result.model_dump(mode="json"),
            )
            await session.commit()
            return result
        previous_guidance = False
        if (
            auto_route
            and asks_to_explain_previous(command.question)
            and not explicit_target
            and not command.cve_id
            and not carried_objects
        ):
            previous = focus_turn
            if previous and previous.decision_ref:
                prior = await self._decisions.get_optional(session, previous.decision_ref)
                previous_guidance = (
                    prior is not None and prior.stop_reason == "methodology_guidance"
                )
        methodology_mode = guidance is not None or previous_guidance or (
            auto_route and command.task_kind is TaskKind.RETRIEVE
            and not explicit_target and active_case_id is None
            and not (session_context.latest_turn and session_context.latest_turn.target_object_ids)
            and is_general_methodology_question(command.question)
        )

        if current_review or prior_receipt:
            methodology_mode = False

        query_intent: QueryIntent | None = None
        query_intent_model_ref: str | None = None
        if (
            auto_route
            and command.task_kind is TaskKind.RETRIEVE
            and not methodology_mode and not (compare and is_field_comparison(subject))
            and command.web_search_query is None and prior_receipt is None and project is None
            and self._query_planner_provider is not None
            and not followup and needs_semantic_query(command.question)
        ):
            try:
                query_intent = compile_semantic_queries(await plan_semantic_query(
                    self._query_planner_provider,
                    question=command.question,
                    request_id=command.request_id,
                    session_id=session_context.session_id,
                    timeout_seconds=max(0.001, (deadline_at - datetime.now(UTC)).total_seconds()),
                ))
                model_request_id = await session.scalar(
                    select(ModelRequestModel.model_request_id)
                    .where(
                        ModelRequestModel.request_owner_ref
                        == f"product-request:{command.request_id}",
                        ModelRequestModel.purpose == "product.query_intent",
                    )
                    .order_by(ModelRequestModel.created_at.desc())
                    .limit(1)
                )
                if model_request_id:
                    query_intent_model_ref = f"model-request:{model_request_id}"
            except Exception:
                logging.getLogger(__name__).exception(
                    "query intent planning failed; using bounded deterministic search",
                    extra={"request_id": command.request_id},
                )

        try:
            context = await self._load_context(
                session,
                command,
                session_context=session_context,
                turn_index=next_turn_index,
                active_case_id=case_read_id,
                query_intent=query_intent,
                query_intent_model_ref=query_intent_model_ref,
                skip_retrieval=bool(followup) or methodology_mode or prior_receipt is not None,
                project=project,
                bound_pr_brief=bool(
                    auto_route and command.task_kind is TaskKind.LOOKUP and command.object_id
                    and not command.required_source_roles and not command.web_search_query
                    and asks_for_pull_request_brief(command.question)
                ),
                comparison_cve_ids=comparison if compare else [],
                comparison_object_ids=carried_objects[:4] if compare_prior else [],
                direct_field=(
                    requested_direct_field(subject)
                    if auto_route and command.task_kind is TaskKind.LOOKUP
                    and not command.required_source_roles else None
                ),
                checked_case_read=checked_case_read,
            )
        except LifecycleConflictError as exc:
            if (
                case_read_id is None
                or command.task_kind is not TaskKind.RETRIEVE
                or exc.detail
                != "active investigation state must be refreshed before retrieval follow-up"
            ):
                raise
            return await self._accept_active_case_followup(
                session, command, session_context, case_read_id, record,
            )
        direct_answer = context.direct_answer
        if methodology_mode and guidance is not None:
            direct_answer = DecisionDraft(
                case_id=context.state.case_id,
                case_revision=context.state.case_revision,
                answer_payload=(
                    {"response_type": "conversation_sources", "conversation_sources": historical[1]}
                    if historical
                    else {"response_type": act or "methodology"}
                ),
                report_paragraphs=[DecisionReportParagraph(text=guidance[:2399])],
                stop_reason=(
                    "conversation_acknowledgement" if act in {"greeting", "social_checkin"}
                    else act or "methodology_guidance"
                ),
                model_prompt_revision="product-question-help-v1",
            )
        if (direct_answer is None and self._provider is None and command.web_search_query is None
            and prior_receipt is None):
            raise DependencyUnavailableError("model provider is not configured")
        history_payload = (
            await self._session_history_payload(session, session_context)
            if direct_answer is None
            and (not auto_route or same_subject or compare or previous_guidance)
            else []
        )
        search_id = None
        if command.web_search_query and self._web_search and command.tool_calls > 0:
            search_id = str(uuid4())
            context.retrieval_invocation_refs.append(f"retrieval-invocation:{search_id}")
        run_id, execution_id, profile = await self._open_sync_runtime(
            session,
            command=command,
            context=context,
            session_context=session_context,
            search_id=search_id,
            deadline_at=deadline_at,
        )
        await session.commit()

        search_receipt = None
        analysis_result = None
        selected_excerpts: dict[str, str] = {}
        selection_status = "not_requested"
        try:
            if command.web_search_query:
                search_receipt = await collect_search(
                    session,
                    query=command.web_search_query,
                    provider=self._web_search,
                    on_progress=self._on_search_progress,
                    invocation_id=search_id,
                    governor=self._budget,
                    invocations=self._retrieval_invocations,
                    revision=context.state.last_world_revision or 0,
                    session_id=session_context.session_id,
                    turn_index=next_turn_index,
                    run_id=run_id,
                    allowed=command.tool_calls > 0,
                    count=min(5, command.retrieval_limit),
                    deadline_at=deadline_at,
                )
                if direct_answer is None and (
                    self._provider is None
                    or (not context.state.confirmed and not context.state.tentative)
                ):
                    direct_answer = local_search_fallback(context.state, search_receipt)
            runtime_metadata: dict[str, JsonValue] = {
                "request_owner_ref": f"task-run:{run_id}",
                "task_run_id": run_id,
                "execution_id": execution_id,
                "budget_ref": f"budget:{run_id}",
                # Ordinary DIRECT/RETRIEVE questions remain lightweight. An
                # explicit session Case-read carries the real M4 Case FK.
                "case_id": context.state.case_id if context.case_ref else None,
                "product_request_id": command.request_id,
                "product_session_id": session_context.session_id,
                "product_turn_index": next_turn_index,
                "model_wall_seconds": command.interactive_timeout_seconds,
                "model_deadline_epoch": deadline_at.timestamp(),
                "model_token_reservation": self._model_token_reservation_per_attempt,
            }
            if self._model_payload_persistence is not None:
                runtime_metadata["model_payload_persistence"] = self._model_payload_persistence
            review_receipt = (
                prior_receipt[1] if prior_receipt else search_receipt if current_review else None
            )
            if review_receipt and review_receipt.sources:
                local = context.direct_answer or local_search_fallback(
                    context.state, review_receipt
                )
                analysis_result = await review_sources(
                    self._provider,
                    context.state,
                    review_receipt,
                    local,
                    context.citation_sources,
                    runtime_metadata,
                    source_decision=prior_receipt[0] if prior_receipt else None,
                    previous_result=prior_receipt[2] if prior_receipt else None,
                    chinese=dialog_language(command.ui_locale, command.question, session_context)
                    == "zh",
                )
                direct_answer = local
            if (
                search_receipt
                and search_receipt.sources and analysis_result is None
                and self._query_planner_provider
                and not methodology_mode
                and not context.state.confirmed
                and not context.state.tentative
            ):
                # Accept only source spans retrieved for this turn.
                try:
                    selected_excerpts, selection_status = await select_search_excerpts(
                        self._query_planner_provider,
                        command.question,
                        search_receipt,
                        runtime_metadata,
                    )
                except Exception:
                    selection_status = "model_failed"
            if direct_answer is not None:
                proposal = direct_answer
            else:
                assert self._provider is not None
                try:
                    proposal = await ModelDecisionPlanner(self._provider).plan(
                        context.state,
                        citation_sources=context.citation_sources,
                        session_context=history_payload,
                        runtime_metadata=runtime_metadata,
                        include_report=True,
                        methodology_mode=methodology_mode,
                        general_answer=(
                            not requests_investigation(command.question) or not (
                                command.cve_id or command.object_id or len(context.state.targets) == 1
                            )
                        ),
                        followup_intent=followup,

                    )
                except Exception:
                    if search_receipt is None:
                        raise
                    proposal = local_search_fallback(context.state, search_receipt)
            if search_receipt and not isinstance(proposal, DecisionDraft):
                proposal = local_search_fallback(context.state, search_receipt)
            if isinstance(proposal, DecisionDraft):
                try:
                    if methodology_mode and (
                        not proposal.report_paragraphs
                        or any(
                            item.type is not ConclusionType.RECOMMENDATION
                            or item.evidence_refs
                            for item in proposal.conclusions
                        )
                    ):
                        raise ValueError(
                            "general methodology answer must contain only uncited guidance"
                        )
                    decision = DecisionService().decide(
                        context.state,
                        proposal,
                        citation_sources=context.citation_sources,
                    )
                except ValueError as exc:
                    logging.getLogger(__name__).warning(
                        "generated answer rejected by evidence gate for run %s: %s",
                        run_id,
                        exc,
                    )
                    message = (
                        "目前还不能可靠回答这个问题。检索到的材料未能形成通过证据校验的结论。"
                        "因此这次生成的描述不会作为事实呈现。可以补充原始通报或可信分析后继续提问。"
                        if any("\u4e00" <= char <= "\u9fff" for char in command.question)
                        else "The retrieved material did not yield a conclusion that passed "
                        "evidence validation. The generated description will not be presented "
                        "as fact. Add an original notice or credible analysis and ask again."
                    )
                    proposal = DecisionDraft(
                        case_id=context.state.case_id,
                        case_revision=context.state.case_revision,
                        unknowns=[command.question],
                        answer_payload={"status": "evidence_validation_failed"},
                        report_paragraphs=[DecisionReportParagraph(text=message)],
                        stop_reason="evidence_validation_failed",
                        model_prompt_revision="decision-validation-fallback-v1",
                    )
                    if search_receipt is not None:
                        proposal = local_search_fallback(context.state, search_receipt)
                    decision = DecisionService().decide(
                        context.state, proposal, citation_sources=context.citation_sources,
                    )
                if analysis_result is not None:
                    decision = analysis_result
                elif search_receipt is not None:
                    decision = attach_search(
                        context.state, proposal, context.citation_sources, search_receipt,
                        selected_excerpts, selection_status,
                    )
            else:
                proposal = DecisionService().request_continuation(context.state, proposal)
                if not proposal.target_objects and len(context.state.targets) == 1:
                    proposal = proposal.model_copy(
                        update={"target_objects": list(context.state.targets)}
                    )
        except Exception as exc:
            if isinstance(exc, TimeoutError):
                stop_reason = "question_deadline_exceeded"
            elif isinstance(exc, ModelProviderResponseError) and exc.status_code == 402:
                stop_reason = "question_model_payment_required"
            elif isinstance(exc, DecisionValidationError):
                stop_reason = "question_decision_rejected"
            else:
                stop_reason = "question_reasoning_failed"
            async with session.begin():
                await self._execution.finish(
                    session,
                    execution_id,
                    status="failed",
                    stop_reason=stop_reason,
                )
                await transition_task_run(
                    session,
                    run_id=run_id,
                    target=TaskRunStatus.FAILED,
                    payload_ref=f"task-run:{run_id}",
                    idempotency_key=f"question-failed:{run_id}",
                    stream_name=self._stream_name,
                    producer="product-question",
                    stop_reason=stop_reason,
                )
                if record is not None:
                    record.status = "failed"
                    record.response_ref = f"task-run:{run_id}"
            if isinstance(exc, TimeoutError):
                raise DeadlineExceededError(
                    "question reasoning exceeded the interactive time limit",
                    context={
                        "run_id": run_id,
                        "timeout_seconds": command.interactive_timeout_seconds,
                    },
                ) from exc
            raise

        if isinstance(proposal, DecisionDraft):
            return await self._publish_question(session, command, session_context, context, run_id,
                                                execution_id, profile, record, decision)

        continuation_target = _continuation_investigation_target(command, proposal.target_objects)
        if (
            command.cve_id is None
            and command.object_id is None
            and continuation_target is None
            and not proposal.target_objects
        ):
            async with session.begin():
                await self._execution.finish(
                    session,
                    execution_id,
                    status="blocked",
                    stop_reason="continuation_requires_bound_target",
                )
                await transition_task_run(
                    session,
                    run_id=run_id,
                    target=TaskRunStatus.BLOCKED,
                    payload_ref=f"task-run:{run_id}",
                    idempotency_key=f"question-blocked:{run_id}",
                    stream_name=self._stream_name,
                    producer="product-question",
                    stop_reason="continuation_requires_bound_target",
                )
            raise LifecycleConflictError(
                "question continuation requires a bound target before investigation escalation"
            )
        verify_retrieved_question = (
            context.case_ref is None
            and command.task_kind is TaskKind.RETRIEVE
            and bool(context.state.tentative)
            and not context.state.confirmed
        )
        if command.session_id:
            await self._guard_session_publication(
                session, session_context, run_id, execution_id, record
            )
        evidence_question = (
            command.question if verify_retrieved_question else proposal.proposition_or_question
        )
        evidence_purpose = (
            "verify_retrieved_answer" if verify_retrieved_question else proposal.purpose
        )
        evidence_roles = (
            list(command.required_source_roles)
            if verify_retrieved_question
            else proposal.evidence_contract.required_source_roles
        )
        if context.case_ref is not None:
            investigation = await self._continue_investigation(
                session,
                command,
                case_id=context.case_ref,
                question=evidence_question,
                purpose=evidence_purpose,
                required_source_roles=evidence_roles,
                priority=proposal.priority,
            )
        else:
            investigation = await self._start_investigation(
                session,
                command,
                evidence_question,
                purpose=evidence_purpose,
                required_source_roles=evidence_roles,
                priority=proposal.priority,
                target_object_id=continuation_target,
                target_object_ids=(
                    proposal.target_objects if len(proposal.target_objects) > 1 else None
                ),
            )
        # The investigation launch, session turn and parent task terminal record
        # now commit together; only the earlier sync model attempt is durable.
        await self._execution.finish(
            session,
            execution_id,
            status="completed",
            stop_reason="escalated_to_investigation",
        )
        await transition_task_run(
            session,
            run_id=run_id,
            target=TaskRunStatus.COMPLETED,
            payload_ref=f"case:{investigation.case_id}",
            idempotency_key=f"question-escalated:{run_id}",
            stream_name=self._stream_name,
            producer="product-question",
            result_ref=f"case:{investigation.case_id}",
            stop_reason="escalated_to_investigation",
        )
        turn = await self._sessions.append_turn(
            session,
            session_id=session_context.session_id,
            principal=command.principal,
            request_id=command.request_id,
            question=command.question,
            task_kind=command.task_kind.value,
            target_object_ids=investigation.target_object_ids,
            knowledge_revision=context.state.last_world_revision,
            context_id=f"context:{run_id}",
            decision_ref=None,
            investigation_ref=f"case:{investigation.case_id}",
        )
        result = QuestionResultView(
            request_id=command.request_id,
            session_id=session_context.session_id,
            turn_index=turn.turn_index,
            mode="accepted",
            execution_profile=investigation.execution_profile or "INVESTIGATE",
            investigation=investigation,
        )
        complete_command(
            record, f"{session_context.session_id}:{turn.turn_index}",
            result.model_dump(mode="json"),
        )
        await session.commit()
        return result

    async def _publish_question(
        self, session, command, session_context, context, run_id, execution_id, profile, record, decision,
    ) -> QuestionResultView:
        async with session.begin():
            if command.session_id:
                await self._guard_session_publication(
                    session, session_context, run_id, execution_id, record
                )
            stored = await self._decisions.persist(session, decision)
            await self._execution.finish(
                session,
                execution_id,
                status="completed",
                stop_reason=decision.stop_reason,
            )
            await transition_task_run(
                session,
                run_id=run_id,
                target=TaskRunStatus.COMPLETED,
                payload_ref=decision.decision_id,
                idempotency_key=f"question-completed:{run_id}",
                stream_name=self._stream_name,
                producer="product-question",
                result_ref=decision.decision_id,
                stop_reason=decision.stop_reason,
            )
            turn = await self._sessions.append_turn(
                session,
                session_id=session_context.session_id,
                principal=command.principal,
                request_id=command.request_id,
                question=command.question,
                task_kind=command.task_kind.value,
                target_object_ids=list(context.state.targets),
                knowledge_revision=context.state.last_world_revision,
                context_id=f"context:{run_id}",
                decision_ref=decision.decision_id,
                investigation_ref=None,
            )
            result = QuestionResultView(
                request_id=command.request_id,
                session_id=session_context.session_id,
                turn_index=turn.turn_index,
                mode="completed",
                execution_profile=profile.value,
                decision=decision_view(decision.model_dump(mode="json"), stored.created_at),
            )
            complete_command(
                record, f"{session_context.session_id}:{turn.turn_index}",
                result.model_dump(mode="json"),
            )
        return result


    async def _execute_conversation(self, session, command, owner, record, deadline_at):
        """Automatic conversation has one state machine. Explicit API profiles keep their contract."""
        history = await self._session_history_payload(session, owner)
        prior = None
        # Traverse only previously authorized session windows, newest source receipt first.
        for end in range(len(owner.turns), 0, -1):
            prior = await prior_search_snapshot(session, owner.model_copy(update={"turns": owner.turns[:end]}), self._decisions)
            if prior:
                break
        previous = next((t for t in reversed(owner.turns) if t.decision_ref), None)
        last_decision = await self._decisions.get_optional(session, previous.decision_ref) if previous else None
        prior_project = None
        for turn in reversed(owner.turns):
            if not turn.decision_ref:
                continue
            decision = last_decision if previous and previous.turn_index == turn.turn_index else await self._decisions.get_optional(session, turn.decision_ref)
            if decision and isinstance(decision.answer_payload.get("project_updates"), dict):
                prior_project = decision.answer_payload["project_updates"]
                break
        case_turn = await self._sessions.latest_investigation_turn(session,session_id=command.session_id,principal=command.principal)
        case_id = await _active_session_investigation_case_id(session,case_turn.investigation_ref if case_turn else None)
        case = None
        if case_id:
            cs = await self._investigation_state.get_state(session,case_id)
            case = {"id":case_id,"revision":cs.case_revision,"goal":cs.goal[:320],"targets":cs.targets[:6],
                    "open_questions":cs.open_questions[:4],"open_needs":cs.evidence_need_ids[:6]}
        # IDs come from the user's selection or owned turns. Exact public IDs/titles can be
        # resolved by the local reader after selection, never by granting arbitrary model IDs.
        ids = list(dict.fromkeys([*([command.object_id] if command.object_id else []),
            *(oid for t in reversed(owner.turns) for oid in t.target_object_ids),*((case or {}).get("targets",[]))]))[:8]
        if command.cve_id:
            bound = await get_vulnerability_by_cve(session,command.cve_id)
            if bound and bound.object_id not in ids: ids.insert(0,bound.object_id)
        objects = []
        if ids:
            from packages.intelligence.storage.knowledge_models import ObjectModel
            rows = await session.execute(select(ObjectModel.object_id,ObjectModel.object_type,ObjectModel.canonical_key)
                                         .where(ObjectModel.object_id.in_(ids),ObjectModel.superseded_revision.is_(None)))
            objects = [{"id":i,"type":kind,"key":key,"selected":bool(i==command.object_id or (command.cve_id and key.casefold()=="cve:"+command.cve_id.casefold()))}
                       for i,kind,key in rows]
        revision=await _current_knowledge_revision(session)
        initial=InvestigationState(case_id="question:"+command.request_id,case_revision=0,goal=command.question,
                  targets=[o["id"] for o in objects if o["selected"]],last_world_revision=revision,updated_at=datetime.now(UTC))
        local_context=_QuestionContext(state=initial,object_refs=["object:"+i for i in initial.targets])
        command=command.model_copy(update={"task_kind":TaskKind.RETRIEVE})
        stage_limit=min(3,max(1,command.agent_turns))
        action_limit=min(2,command.tool_calls)
        permit_search=bool(command.web_search_query and self._web_search and action_limit)
        allowed=["answer"]
        if action_limit: allowed.extend(["read_local","investigate"])
        if action_limit and prior: allowed.append("review_sources")
        if permit_search: allowed.append("search")
        chat=ConversationContext(question=command.question,language=dialog_language(command.ui_locale,command.question,owner),
            history=history,sources=prior[1] if prior else None,prior_decision=prior[0] if prior else None,
            prior_result=prior[2] if prior else None,case=case,objects=objects,state=initial,
            search_query=command.web_search_query if permit_search else None,allowed_tools=allowed,model_limit=stage_limit)
        chat.used_targets=list(initial.targets);chat.object_refs=list(local_context.object_refs)
        run_id,execution_id,profile=await self._open_sync_runtime(session,command=command,context=local_context,
            session_context=owner,deadline_at=deadline_at,model_calls=stage_limit,tool_budget=action_limit,permit_search=permit_search)
        await session.commit()
        calls=0; actions=0; seen=set(); draft=None; admission=None
        turn_index=(owner.latest_turn.turn_index+1 if owner.latest_turn else 1)

        def time_left():
            remaining=(deadline_at-datetime.now(UTC)).total_seconds()
            if remaining <= 0: raise TimeoutError("interactive conversation deadline reached")
            return remaining

        async def model_coordinate():
            nonlocal calls
            time_left()
            if calls>=stage_limit: raise TimeoutError("conversation model allowance exhausted")
            calls+=1
            group=f"conversation-model:{run_id}:{calls}"
            await self._budget.reserve(session, account_id=f"budget:{run_id}",reservation_group_id=group,quantities={"agent_turns":Decimal(1)})
            await self._budget.commit(session, account_id=f"budget:{run_id}",reservation_group_id=group,consumed={"agent_turns":Decimal(1)})
            await session.commit()
            return {"request_owner_ref":"task-run:"+run_id,"task_run_id":run_id,"execution_id":execution_id,
                "budget_ref":"budget:"+run_id,"case_id":local_context.case_ref,"product_request_id":command.request_id,"product_session_id":owner.session_id,
                "product_turn_index":turn_index,"model_token_reservation":self._model_token_reservation_per_attempt,
                "model_wall_seconds":time_left(),**({"model_payload_persistence":self._model_payload_persistence} if self._model_payload_persistence else {})}

        try:
            if self._provider is None:
                raise DependencyUnavailableError("model provider is not configured")
            while calls<stage_limit:
                try:
                    choice=await choose_action(self._query_planner_provider or self._provider,chat,await model_coordinate(),
                        remaining=action_limit-actions)
                except (ValueError, ModelProviderMalformedOutputError):
                    chat.append("answer","unavailable","动作未通过结构校验，保留已有对话与材料。" if chat.language=="zh" else "The proposed action failed validation; the available observations are retained.")
                    break
                chat.append(choice.action,"selected", choice.notice or self._conversation_note(choice.action,chat.language))
                if choice.action=="answer":
                    draft=chat.immediate(choice)
                    if draft is None:
                        chat.append("answer","unavailable","答复尚缺有效引用。" if chat.language=="zh" else "The proposed reply did not bind its sources.")
                    break
                fingerprint=(choice.action,choice.local_read,choice.query.strip(),tuple(choice.target_ids),tuple(choice.cve_ids))
                if choice.action not in allowed or actions>=action_limit or fingerprint in seen or (choice.action=="search" and chat.current_receipt is not None):
                    chat.append(choice.action,"unavailable","此动作不在本轮授权或剩余额度内，已有材料保留。" if chat.language=="zh" else "This action is outside the turn's remaining permissions or budget.")
                    break
                time_left();actions+=1;seen.add(fingerprint)
                selectable={o["id"] for o in objects}|set(chat.used_targets)
                if not set(choice.target_ids)<=selectable:
                    chat.append(choice.action,"unavailable","所选对象不在本人的本轮上下文。" if chat.language=="zh" else "The selected object is outside this conversation's authorized context.")
                    break
                if choice.action=="investigate":
                    quote=choice.authorization_quote.strip()
                    if len(quote)<2 or quote not in command.question or not (choice.target_ids or case_id):
                        chat.append("investigate","unavailable","缺少本轮明确调查请求或已绑定对象。" if chat.language=="zh" else "A new investigation needs a current authorization and a bound target.")
                        break
                    admission=choice
                    break
                try:
                    new=await self._conversation_tool(session,command,owner,chat,choice,run_id,turn_index,deadline_at,actions,prior_project)
                except (ResourceNotFoundError,LifecycleConflictError,ValueError) as exc:
                    await session.rollback()
                    chat.append(choice.action,"unavailable",str(exc)[:180])
                    break
                await self._conversation_checkpoint(session,run_id,chat)
                if not new or not choice.another_observation_needed or actions>=action_limit or calls>=stage_limit-1:
                    break
            if admission is not None:
                return await self._conversation_admit(session,command,owner,record,chat,admission,run_id,execution_id,case_id)
            if draft is None:
                if calls<stage_limit and (deadline_at-datetime.now(UTC)).total_seconds()>0:
                    try:
                        draft=await ModelDecisionPlanner(self._provider).plan(chat.state,citation_sources=list(chat.citations.values()),
                            session_context=chat.history,runtime_metadata=await model_coordinate(),include_report=True,
                            general_answer=True,conversation_context=chat.data(remaining_actions=0))
                    except (TimeoutError,ModelProviderMalformedOutputError):
                        if not chat.paragraphs and not chat.observations: raise
                        draft=chat.retained("partial_evidence")
                else:
                    draft=chat.retained("partial_evidence")
            if not isinstance(draft,DecisionDraft):
                raise DecisionValidationError("a conversation requires a final answer")
            try:
                # Check before publishing a final step, so a rejected draft cannot appear as a fact.
                DecisionService().decide(chat.state,draft,citation_sources=list(chat.citations.values()))
            except ValueError:
                chat.append("answer","unavailable","引用校验保留了可核实的观察。" if chat.language=="zh" else "Only verified observations were retained after citation validation.")
                draft=chat.retained("partial_evidence")
            chat.append("answer","final",(draft.report_paragraphs[0].text if draft.report_paragraphs else
                         "已作答。" if chat.language=="zh" else "Answer delivered."),[ref for c in draft.conclusions for ref in c.evidence_refs])
            decision=DecisionService().decide(chat.state,chat.bind_answer(draft),citation_sources=list(chat.citations.values()))
            local_context.state=chat.state
            await self._conversation_checkpoint(session,run_id,chat)
            return await self._publish_question(session,command,owner,local_context,run_id,execution_id,profile,record,decision)
        except Exception as exc:
            if session.in_transaction(): await session.rollback()
            reason=("question_deadline_exceeded" if isinstance(exc,TimeoutError) else
                    "question_model_payment_required" if isinstance(exc,ModelProviderResponseError) and exc.status_code==402
                    else "question_decision_rejected" if isinstance(exc,DecisionValidationError) else "question_reasoning_failed")
            async with session.begin():
                run=await get_task_run(session,run_id)
                if run.status is TaskRunStatus.RUNNING:
                    await self._execution.finish(session,execution_id,status="failed",stop_reason=reason)
                    await transition_task_run(session,run_id=run_id,target=TaskRunStatus.FAILED,payload_ref=f"task-run:{run_id}",
                        idempotency_key=f"question-failed:{run_id}",stream_name=self._stream_name,producer="product-question",stop_reason=reason)
                    if record is not None: record.status,record.response_ref="failed","task-run:"+run_id
            if isinstance(exc,TimeoutError):
                raise DeadlineExceededError("question reasoning exceeded the interactive time limit",context={"run_id":run_id,"timeout_seconds":command.interactive_timeout_seconds}) from exc
            raise


    async def _conversation_admit(
        self, session, command, owner, record, chat, admission, run_id, execution_id, case_id,
    ):
        """Publish the owned investigation and the preceding visible work atomically."""
        if session.in_transaction():
            await session.commit()
        selected = list(dict.fromkeys(admission.target_ids))
        async with session.begin():
            if command.session_id:
                await self._guard_session_publication(
                    session, owner, run_id, execution_id, record,
                )
            if case_id:
                current = await self._investigation_state.get_state(session, case_id)
                if selected and not set(selected).issubset(current.targets):
                    raise LifecycleConflictError("the investigation selection differs from its case")
                investigation = await self._continue_investigation(
                    session, command, case_id=case_id,
                    purpose="interactive_conversation_investigation",
                )
            else:
                if not selected:
                    raise LifecycleConflictError("an investigation needs a selected target")
                investigation = await self._start_investigation(
                    session, command, command.question,
                    purpose="interactive_conversation_investigation",
                    target_object_ids=selected,
                )
            chat.append(
                "investigate", "observed",
                "调查已受理，已有发现与来源随本回合保留。"
                if chat.language == "zh" else "The investigation was accepted; preceding findings remain saved.",
            )
            proposal = chat.retained("investigation_accepted")
            proposal = proposal.model_copy(update={
                "answer_payload": {
                    **proposal.answer_payload, "investigation_ref": "case:" + investigation.case_id,
                },
            })
            decision = DecisionService().decide(
                chat.state, chat.bind_answer(proposal),
                citation_sources=list(chat.citations.values()),
            )
            saved = await self._decisions.persist(session, decision)
            await self._execution.finish(
                session, execution_id, status="completed",
                stop_reason="escalated_to_investigation",
            )
            await transition_task_run(
                session, run_id=run_id, target=TaskRunStatus.COMPLETED,
                payload_ref="case:" + investigation.case_id,
                idempotency_key="question-escalated:" + run_id,
                stream_name=self._stream_name, producer="product-question",
                result_ref=saved.decision_id, stop_reason="escalated_to_investigation",
            )
            turn = await self._sessions.append_turn(
                session, session_id=owner.session_id, principal=command.principal,
                request_id=command.request_id, question=command.question,
                task_kind=command.task_kind.value,
                target_object_ids=list(investigation.target_object_ids),
                knowledge_revision=chat.state.last_world_revision,
                context_id="context:" + run_id, decision_ref=saved.decision_id,
                investigation_ref="case:" + investigation.case_id,
            )
            result = QuestionResultView(
                request_id=command.request_id, session_id=owner.session_id,
                turn_index=turn.turn_index, mode="accepted",
                execution_profile=investigation.execution_profile or "INVESTIGATE",
                investigation=investigation,
            )
            complete_command(
                record, f"{owner.session_id}:{turn.turn_index}",
                result.model_dump(mode="json"),
            )
        return result

    @staticmethod
    def _conversation_note(action, language):
        notes={
            "answer":("直接回答当前问题。","Answer the current question."),
            "read_local":("核对已留存的本地记录。","Read the scoped local records."),
            "review_sources":("回看本会话已保存的来源。","Review the sources already saved in this conversation."),
            "search":("检索用户已授权的公开来源。","Search the authorized public sources."),
            "investigate":("受理明确提出的调查。","Admit the requested investigation."),
        }
        return notes[action][language!="zh"]

    async def _conversation_checkpoint(self, session, run_id, chat):
        manifest=await get_task_context(session,run_id)
        next_manifest=manifest.model_copy(update={
            "context_revision":manifest.context_revision+1,"object_refs":list(dict.fromkeys([*manifest.object_refs,*chat.object_refs])),
            "relation_refs":list(dict.fromkeys([*manifest.relation_refs,*chat.relation_refs])),
            "evidence_refs":list(dict.fromkeys([*manifest.evidence_refs,*chat.citations])),
            "retrieval_invocation_refs":list(dict.fromkeys([*manifest.retrieval_invocation_refs,*chat.retrieval_refs])),
            "query_intent":{**(manifest.query_intent or {}),"conversation_steps":[s.model_dump(mode="json",exclude_none=True) for s in chat.steps],
                            "conversation_observations":chat.observations,
                            **({"web_search_receipt":chat.current_receipt.model_dump(mode="json",exclude_none=True)}
                               if chat.current_receipt is not None else {})},
        })
        await update_task_context(session,run_id=run_id,manifest=next_manifest,stream_name=self._stream_name,producer="product-conversation")
        await session.commit()

    async def _conversation_tool(self, session, command, owner, chat, choice, run_id, turn_index,
                                 deadline_at, ordinal, prior_project):
        budget_id="budget:"+run_id
        if choice.action=="search":
            if not chat.search_query or self._web_search is None or chat.current_receipt is not None:
                raise ValueError("public search was not authorized for this turn")
            search_id=str(uuid4())
            await self._budget.reserve(session,account_id=budget_id,reservation_group_id="web-search:"+search_id,
                                       quantities={"tool_calls":Decimal(1)})
            await session.commit()
            receipt=await collect_search(session,query=chat.search_query,provider=self._web_search,on_progress=self._on_search_progress,
                invocation_id=search_id,governor=self._budget,invocations=self._retrieval_invocations,
                revision=chat.state.last_world_revision or 0,session_id=owner.session_id,turn_index=turn_index,
                run_id=run_id,allowed=True,count=min(5,command.retrieval_limit),deadline_at=deadline_at)
            chat.retrieval_refs.append("retrieval-invocation:"+search_id)
            got=chat.add_sources(receipt,origin=None)
            note=(f"本轮公开检索返回 {receipt.source_count} 份来源。" if chat.language=="zh" else f"Public search returned {receipt.source_count} sources.")
            if receipt.error_code:
                note=(f"公开检索未能取得材料（{receipt.error_code}）。" if chat.language=="zh" else f"Search did not deliver material ({receipt.error_code}).")
                chat.unknowns.append(note)
            chat.append("search","observed" if got else "unavailable",note,[s.evidence_ref for s in receipt.sources])
            return got
        group=f"conversation-local:{run_id}:{ordinal}"
        await self._budget.reserve(session,account_id=budget_id,reservation_group_id=group,quantities={"tool_calls":Decimal(1)})
        await session.commit()
        charged=0
        try:
            if choice.action=="review_sources":
                receipt=chat.current_receipt or chat.previous_receipt
                if receipt is None:
                    raise ValueError("this account's conversation has no saved source receipt")
                origin=None if chat.current_receipt is not None else chat.previous_origin
                charged=1
                progress=chat.add_sources(receipt,origin=origin)
                note=(f"已核对原有的 {receipt.source_count} 份来源。" if chat.language=="zh" else f"Reviewed {receipt.source_count} previously obtained sources.")
                chat.append("review_sources","observed" if progress else "unavailable",note,[s.evidence_ref for s in receipt.sources],origin)
                return progress
            # The selector supplies a typed read and arguments. It cannot grant access to any
            # object id other than a selected, previously owned or independently resolved public ID.
            if choice.action!="read_local":
                raise ValueError("action is not a registered local reader")
            charged=1
            selected=choice.target_ids or [o["id"] for o in chat.objects if o["selected"]]
            refs=[*selected];unique_cve=[]
            subjects=" ".join([command.question,*(str(t.get("user_input","")) for t in chat.history),
                              *(str(o["key"]) for o in chat.objects),
                              *(s.title for s in (chat.previous_receipt.sources if chat.previous_receipt else []))]).casefold()
            for value in choice.cve_ids:
                identifier=value.strip().upper()
                if not re.fullmatch(r"CVE-[0-9]{4}-[0-9]{4,}",identifier) or identifier.casefold() not in subjects:
                    raise ValueError("the requested public identifier is outside this conversation")
                unique_cve.append(identifier)
            local_view=choice.local_read; term=choice.query.strip()
            project=None; case_id=None
            scoped=command.model_copy(update={"object_id":None,"cve_id":None,"web_search_query":None,
                                               "task_kind":TaskKind.LOOKUP,"question":command.question})
            if local_view=="case":
                if not chat.case: raise ValueError("this conversation has no readable active case")
                case_id=chat.case["id"]
            elif local_view=="pr_title":
                if not term or term.casefold() not in subjects:
                    raise ValueError("an exact PR title must come from the conversation")
                matches=await exact_public_prs(session,term)
                if len(matches)!=1: raise ValueError("the supplied title does not identify one public pull request")
                refs=[matches[0][0]]
            elif local_view in {"project_records","project_fixes"}:
                bound=next((o["key"].removeprefix("github:") for o in chat.objects if o["id"] in refs and o["type"]=="Repo"),None)
                remembered=prior_project if isinstance(prior_project,dict) else {}
                name=(bound or term or (remembered.get("name") if local_view=="project_fixes" else "") or "").strip()
                if not name or (not bound and name.casefold() not in subjects and name!=remembered.get("name")):
                    raise ValueError("the software identity is outside this conversation")
                same=name.casefold()==str(remembered.get("name","")).casefold()
                project=ProjectRequest(names=[name.casefold()],days=choice.days,fixes=local_view=="project_fixes",
                    previous_ids=remembered.get("record_ids",[])[:8] if same else [],previous_labels=remembered.get("record_labels",{}) if same else {})
            elif local_view=="documents":
                if not refs:
                    scoped=scoped.model_copy(update={"task_kind":TaskKind.RETRIEVE,"question":term or command.question})
            if len(unique_cve)==1 and not refs:
                scoped=scoped.model_copy(update={"cve_id":unique_cve[0]})
            elif refs:
                scoped=scoped.model_copy(update={"object_id":refs[0]})
            if not (case_id or project or refs or unique_cve or local_view=="documents"):
                raise ValueError("no authorized object was supplied for the local read")
            comparison=local_view=="compare_cvss"
            observed=await self._load_context(session,scoped,session_context=owner,turn_index=turn_index,
                active_case_id=case_id,skip_retrieval=scoped.task_kind is not TaskKind.RETRIEVE,project=project,
                bound_pr_brief=local_view in {"object","pr_title"},direct_field=local_view if local_view in {"cvss_score","cvss_severity","cvss_vector"} else None,
                comparison_cve_ids=unique_cve if comparison else [],comparison_object_ids=refs if comparison else [])
            if local_view == "documents":
                approved = {}
                permitted_targets = set()
                for source in observed.citation_sources:
                    if not source.evidence_ref.startswith("document-chunk:"):
                        continue
                    public = await get_evidence_by_ref(session, source.evidence_ref)
                    if public is None or public.target.target_kind != "document_chunk":
                        continue
                    subject_id = public.target.detail.get("subject_id")
                    if not isinstance(subject_id, str) or (refs and subject_id not in refs):
                        continue
                    approved[source.evidence_ref] = CitationSource(
                        evidence_ref=source.evidence_ref, source_ref=public.observation.canonical_url
                        or f"source:{public.source.source_id}", locator=public.locator,
                    )
                    permitted_targets.add(subject_id)
                observed.state = observed.state.model_copy(update={
                    "confirmed": [],
                    "tentative": [item for item in observed.state.tentative
                                  if item.evidence_refs and set(item.evidence_refs) <= approved.keys()],
                    "targets": sorted(permitted_targets),
                })
                observed.citation_sources = list(approved.values())
                observed.evidence_refs = list(approved)
                observed.object_refs = ["object:" + value for value in sorted(permitted_targets)]
                observed.relation_refs = []
                observed.direct_answer = None
            progress=chat.add_local(observed)
            if observed.direct_answer and observed.direct_answer.report_paragraphs:
                note=observed.direct_answer.report_paragraphs[0].text
            elif observed.state.confirmed:
                note=observed.state.confirmed[0].proposition
            else:
                note=("本地读取返回 "+str(len(observed.state.tentative))+" 条待核对材料。" if chat.language=="zh"
                      else f"The local read returned {len(observed.state.tentative)} candidate passages.")
            chat.append("read_local","observed" if progress else "unavailable",note,[s.evidence_ref for s in observed.citation_sources])
            return progress
        except Exception:
            if session.in_transaction(): await session.rollback()
            raise
        finally:
            await self._budget.commit(session,account_id=budget_id,reservation_group_id=group,consumed={"tool_calls":Decimal(charged)})
            await session.commit()


    async def _accept_active_case_followup(
        self,
        session: AsyncSession,
        command: AskQuestionCommand,
        session_context: QuestionSessionContext,
        case_id: str,
        record: ProductCommandRecordModel | None,
    ) -> QuestionResultView:
        assert command.task_kind is not None
        investigation = await self._continue_investigation(
            session, command, case_id=case_id,
        )
        turn = await self._sessions.append_turn(
            session,
            session_id=session_context.session_id,
            principal=command.principal,
            request_id=command.request_id,
            question=command.question,
            task_kind=command.task_kind.value,
            target_object_ids=investigation.target_object_ids,
            knowledge_revision=await _current_knowledge_revision(session),
            context_id=None,
            decision_ref=None,
            investigation_ref=f"case:{investigation.case_id}",
        )
        result = QuestionResultView(
            request_id=command.request_id,
            session_id=session_context.session_id,
            turn_index=turn.turn_index,
            mode="accepted",
            execution_profile=investigation.execution_profile or "INVESTIGATE",
            investigation=investigation,
        )
        complete_command(
            record, f"{session_context.session_id}:{turn.turn_index}",
            result.model_dump(mode="json"),
        )
        await session.commit()
        return result

    async def _open_sync_runtime(
        self,
        session: AsyncSession,
        *,
        command: AskQuestionCommand,
        context: _QuestionContext,
        session_context: QuestionSessionContext,
        deadline_at: datetime,
        search_id: str | None = None,
        model_calls: int = 1,
        tool_budget: int | None = None,
        permit_search: bool = False,
    ) -> tuple[str, str, ExecutionProfile]:
        policy = load_runtime_policy(self._policy_path)
        intent = TaskIntentParser().parse(
            raw_request=command.question,
            trigger_ref=f"product-request:{command.request_id}",
            candidate_task_kind=command.task_kind,
            candidate_targets=list(context.state.targets),
            requested_output={"result_type": "DecisionResult"},
            requested_actions=["answer_question"],
        )
        admission = await create_task_contract_service(policy).admit(
            TaskAdmissionRequest(
                intent=intent,
                principal=command.principal,
                policy_revision=policy.policy_revision,
                binding_context={
                    "question": command.question,
                    "target_object_ids": cast(JsonValue, list(context.state.targets)),
                    "product_session_id": session_context.session_id,
                },
            )
        )
        profile = (
            ExecutionProfile.DIRECT
            if command.task_kind is TaskKind.LOOKUP
            else ExecutionProfile.RETRIEVE
        )
        run_id = str(uuid4())
        execution_id = f"execution:{run_id}"
        budget_ref = f"budget:{run_id}"
        manifest = ContextManifest(
            context_id=f"context:{run_id}",
            context_revision=1,
            parent_context_id=(
                session_context.latest_turn.context_id if session_context.latest_turn else None
            ),
            task_contract_ref=(
                f"{admission.contract.task_contract_id}@{admission.contract.contract_revision}"
            ),
            role_ref="DecisionRole@1",
            case_ref=context.case_ref,
            knowledge_revision=context.state.last_world_revision,
            investigation_state_ref=context.investigation_state_ref,
            object_refs=list(context.object_refs),
            relation_refs=list(context.relation_refs),
            evidence_refs=list(context.evidence_refs),
            retrieval_invocation_refs=list(context.retrieval_invocation_refs),
            query_intent=(
                cast(dict[str, JsonValue], context.query_intent.model_dump(mode="json"))
                if context.query_intent is not None else None
            ),
            query_intent_model_ref=context.query_intent_model_ref,
            policy_context_ref=f"policy-context:{policy.policy_revision}",
            capability_envelope_ref=(
                "capability:question:case-read-v1"
                if context.case_ref is not None
                else "capability:question:local-read-v1"
            ),
            budget_ref=budget_ref,
        )
        await create_task_run(
            session,
            contract=admission.contract,
            manifest=manifest,
            role=canonical_roles()["DecisionRole"],
            execution_envelope_ref=execution_id,
            stream_name=self._stream_name,
            case_id=context.case_ref,
            run_id=run_id,
            producer="product-question",
        )
        await self._budget.create_account(
            session,
            account_id=budget_ref,
            task_run_id=run_id,
            limits=BudgetLimits(
                quantities={
                    "wall_seconds": Decimal(command.interactive_timeout_seconds),
                    "agent_turns": Decimal(model_calls),
                    "tool_calls": Decimal(tool_budget if tool_budget is not None else int(bool(search_id))),
                    "model_tokens": Decimal(
                        self._model_token_reservation_per_attempt * (self._model_max_attempts + model_calls - 1)
                    ),
                    "retries": Decimal(max(0, self._model_max_attempts - 1)),
                }
            ),
        )
        if search_id:
            await self._budget.reserve(
                session, account_id=budget_ref, reservation_group_id=f"web-search:{search_id}",
                quantities={"tool_calls": Decimal(1)},
            )
        await self._execution.create(
            session,
            ExecutionEnvelope(
                execution_id=execution_id,
                task_contract_id=admission.contract.task_contract_id,
                task_run_id=run_id,
                role_revision="DecisionRole@1",
                context_manifest_revision=1,
                execution_profile=profile,
                capability_scope=(["web_search"] if permit_search else []),
                deadline_at=deadline_at,
                budget_ref=budget_ref,
                policy_revision=policy.policy_revision,
                identity_scope=["public"],
                network_policy="registered-public-search-only" if permit_search else "local-only",
                side_effect_policy="read-only",
                sandbox_profile_revision="none@1",
                trace_context={
                    "request_id": command.request_id,
                    "trace_id": command.trace_id,
                    "product_session_id": session_context.session_id,
                    "surface": "product-api",
                },
            ),
        )
        await transition_task_run(
            session,
            run_id=run_id,
            target=TaskRunStatus.QUEUED,
            payload_ref="queue:product-question",
            idempotency_key=f"question-queued:{run_id}",
            stream_name=self._stream_name,
            producer="product-question",
        )
        await transition_task_run(
            session,
            run_id=run_id,
            target=TaskRunStatus.RUNNING,
            payload_ref="role:DecisionRole@1",
            idempotency_key=f"question-running:{run_id}",
            stream_name=self._stream_name,
            producer="product-question",
        )
        await self._execution.start(session, execution_id)
        return run_id, execution_id, profile

    async def _guard_session_publication(
        self, session: AsyncSession, context: QuestionSessionContext, run_id: str,
        execution_id: str, record: ProductCommandRecordModel | None,
    ) -> None:
        if await self._sessions.current_head_matches(session, context):
            return
        reason = "conversation_head_changed"
        await self._execution.finish(session, execution_id, status="blocked", stop_reason=reason)
        await transition_task_run(
            session, run_id=run_id, target=TaskRunStatus.BLOCKED, payload_ref=f"task-run:{run_id}",
            idempotency_key=f"question-superseded:{run_id}", stream_name=self._stream_name,
            producer="product-question", stop_reason=reason,
        )
        if record is not None:
            record.status, record.response_ref = "failed", f"task-run:{run_id}"
        await session.commit()
        raise LifecycleConflictError(
            "another turn was published before this answer",
            context={"session_id": context.session_id},
        )

    async def _session_history_payload(
        self,
        session: AsyncSession,
        context: QuestionSessionContext,
    ) -> list[dict[str, JsonValue]]:
        payload: list[dict[str, JsonValue]] = []
        for turn in context.turns:
            item: dict[str, JsonValue] = {
                "turn_index": turn.turn_index,
                "user_input": turn.question[:1200],
                "target_object_ids": cast(JsonValue, list(turn.target_object_ids)),
                "knowledge_revision": turn.knowledge_revision,
            }
            if turn.decision_ref is not None:
                decision = await self._decisions.get_optional(session, turn.decision_ref)
                if decision is not None and decision.stop_reason == "no_bound_investigation_target":
                    # Retain the real question, not the archived non-answer, as the follow-up topic.
                    item["assistant_text"] = (
                        "该轮没有形成有效答复。" if any("\u4e00" <= ch <= "\u9fff" for ch in turn.question)
                        else "No effective answer was delivered on that turn."
                    )
                    item["outcome"] = {"kind": "unanswered", "decision_ref": turn.decision_ref}
                    payload.append(item)
                    continue
                if decision is not None:
                    paragraphs = [paragraph.text for paragraph in decision.report_paragraphs]
                    text = "\n".join(
                        paragraphs or [entry.statement for entry in decision.conclusions]
                    )
                    if not text and decision.report_summary is not None:
                        text = decision.report_summary.text
                    if not text and decision.answer_payload:
                        text = json.dumps(decision.answer_payload, ensure_ascii=False)
                    if text:
                        item["assistant_text"] = text[:1800]
                answer = decision.answer_payload if decision is not None else {}
                compact_answer = (
                    answer if len(json.dumps(answer, ensure_ascii=False)) <= 512 else {}
                )
                item["outcome"] = cast(JsonValue, {
                    "kind": "decision", "decision_ref": turn.decision_ref, "answer": compact_answer,
                    "stop_reason": decision.stop_reason if decision else None,
                    "unknowns": [gap[:260] for gap in decision.unknowns[:4]] if decision else [],
                    "cited_sources": [
                        {"ref": citation.evidence_ref, "source": citation.source_ref}
                        for citation in decision.citations[:5]
                    ] if decision else [],
                })
            elif turn.investigation_ref is not None:
                item["assistant_text"] = (
                    "该轮已受理调查。" if any("\u4e00" <= ch <= "\u9fff" for ch in turn.question)
                    else "An investigation was accepted for that turn."
                )
                item["outcome"] = cast(
                    JsonValue,
                    {
                        "kind": "investigation",
                        "investigation_ref": turn.investigation_ref,
                    },
                )
            payload.append(item)
        return payload

    async def _load_context(
        self,
        session: AsyncSession,
        command: AskQuestionCommand,
        *,
        session_context: QuestionSessionContext,
        turn_index: int,
        active_case_id: str | None = None,
        query_intent: QueryIntent | None = None,
        query_intent_model_ref: str | None = None,
        skip_retrieval: bool = False,
        direct_field: str | None = None,
        project: ProjectRequest | None = None,
        bound_pr_brief: bool = False,
        comparison_cve_ids: list[str] | None = None,
        comparison_object_ids: list[str] | None = None,
        checked_case_read: tuple[int, int] | None = None,
    ) -> _QuestionContext:
        if project is not None:
            revision = await _current_knowledge_revision(session)
            scoped = await read_project_updates(
                session,
                project,
                question=command.question,
                request_id=command.request_id,
                revision=revision,
                chinese=dialog_language(command.ui_locale, command.question, session_context)
                == "zh",
            )
            refs = [item.evidence_ref for item in scoped.citations]
            invocation = await self._retrieval_invocations.record(
                session,
                request_owner_ref=f"product-request:{command.request_id}",
                product_session_id=session_context.session_id,
                product_turn_index=turn_index,
                request=RetrievalRequestCoordinate(
                    operator="project_issue_records",
                    operator_revision="canonical-project-records-v1",
                    query_digest=sha256(project.model_dump_json().encode()).hexdigest(),
                    knowledge_revision=revision,
                    limit=5,
                ),
                result_refs=refs,
                disposition=RetrievalDisposition.EXECUTED,
            )
            return _QuestionContext(
                state=scoped.state,
                direct_answer=scoped.draft,
                citation_sources=scoped.citations,
                object_refs=scoped.object_refs,
                evidence_refs=refs,
                retrieval_invocation_refs=[invocation.ref],
            )
        if active_case_id is not None:
            return await self._load_active_case_context(
                session,
                command,
                session_context=session_context,
                turn_index=turn_index,
                case_id=active_case_id,
                checked_case_read=checked_case_read,
                query_intent=query_intent,
                query_intent_model_ref=query_intent_model_ref,
            )
        view = await _resolve_optional_target(session, command)
        views = {view.object_id: view} if view else {}
        comparison_complete = bool(comparison_cve_ids or comparison_object_ids)
        for identifier in comparison_cve_ids or []:
            candidate = await get_vulnerability_by_cve(session, identifier)
            if candidate is None:
                comparison_complete = False
            else:
                views[candidate.object_id] = candidate
        for object_id in comparison_object_ids or []:
            if object_id not in views:
                candidate = await get_object_by_id(session, object_id)
                if candidate is None:
                    comparison_complete = False
                else:
                    views[object_id] = candidate
        if comparison_complete and len(views) > 1 and is_field_comparison(command.question):
            skip_retrieval = True
        revision = int(await session.scalar(select(func.max(KnowledgeRevisionModel.revision))) or 0)
        confirmed: list[InvestigationStateItem] = []
        tentative: list[InvestigationStateItem] = []
        citations: dict[str, CitationSource] = {}
        object_refs: list[str] = []
        relation_refs: list[str] = []
        evidence_refs: list[str] = []
        retrieval_invocation_refs: list[str] = []
        targets: list[str] = []

        for view in views.values():
            targets.append(view.object_id)
            object_refs.append(f"object:{view.object_id}")
            development_target_ids: list[str] = []
            for claim in view.claims:
                refs = _evidence_refs(claim.evidence, citations)
                if not refs:
                    continue
                confirmed.append(
                    InvestigationStateItem(
                        proposition=render_claim_fact(
                            view.canonical_key,
                            claim.predicate,
                            claim.value,
                            qualifier=claim.qualifier,
                        ),
                        target_ref=f"object:{view.object_id}",
                        evidence_refs=refs,
                        writer="M3Knowledge",
                        reason_code="product_question_context",
                        updated_revision=max(1, claim.created_revision),
                    )
                )
                evidence_refs.extend(refs)
            for relation in view.relations:
                refs = _evidence_refs(relation.evidence, citations)
                if not refs:
                    continue
                relation_ref = f"relation:{relation.relation_id}"
                relation_refs.append(relation_ref)
                confirmed.append(
                    InvestigationStateItem(
                        proposition=render_relation_fact(
                            view.canonical_key,
                            relation.relation_type,
                            relation.target.canonical_key,
                            qualifier=relation.qualifier,
                            target_properties=relation.target.properties,
                        ),
                        target_ref=relation_ref,
                        evidence_refs=refs,
                        writer="M3Knowledge",
                        reason_code="product_question_context",
                        updated_revision=max(1, relation.created_revision),
                    )
                )
                evidence_refs.extend(refs)
                if relation.relation_type == "references-development-object":
                    development_target_ids.append(relation.target.object_id)

            for target_id in _stable_unique(development_target_ids)[
                :_QUESTION_MAX_DEVELOPMENT_TARGETS
            ]:
                target_view = await get_object_by_id(session, target_id)
                if target_view is None:
                    continue
                object_refs.append(f"object:{target_view.object_id}")
                added = 0
                for relation in target_view.relations:
                    if relation.relation_type not in _QUESTION_SECOND_HOP_RELATION_TYPES:
                        continue
                    refs = _evidence_refs(relation.evidence, citations)
                    if not refs:
                        continue
                    relation_ref = f"relation:{relation.relation_id}"
                    relation_refs.append(relation_ref)
                    object_refs.append(f"object:{relation.target.object_id}")
                    confirmed.append(
                        InvestigationStateItem(
                            proposition=render_relation_fact(
                                target_view.canonical_key,
                                relation.relation_type,
                                relation.target.canonical_key,
                                qualifier=relation.qualifier,
                                target_properties=relation.target.properties,
                            ),
                            target_ref=relation_ref,
                            evidence_refs=refs,
                            writer="M3Knowledge",
                            reason_code="product_question_depth2_context",
                            updated_revision=max(1, relation.created_revision),
                        )
                    )
                    evidence_refs.extend(refs)
                    added += 1
                    if added >= _QUESTION_MAX_SECOND_HOP_RELATIONS:
                        break
        if command.task_kind is TaskKind.RETRIEVE and not skip_retrieval:
            candidates, invocation_refs = await self._retrieve_candidates(
                session,
                command,
                session_context=session_context,
                turn_index=turn_index,
                revision=revision,
                query_intent=query_intent,
            )
            retrieval_invocation_refs.extend(invocation_refs)
            for candidate in candidates:
                chunk_id = candidate.document_chunk_id
                text = candidate.payload.get("text")
                if not chunk_id or not isinstance(text, str) or not text.strip():
                    continue
                if (
                    command.cve_id is None
                    and command.object_id is None
                    and candidate.object_id is not None
                ):
                    targets.append(candidate.object_id)
                    object_refs.append(f"object:{candidate.object_id}")
                ref = _document_chunk_ref(candidate)
                source_ref = None
                canonical_url = candidate.payload.get("canonical_url")
                if isinstance(canonical_url, str) and canonical_url:
                    source_ref = canonical_url
                elif candidate.source_id:
                    source_ref = f"source:{candidate.source_id}"
                citations[ref] = CitationSource(
                    evidence_ref=ref,
                    source_ref=source_ref,
                    locator=cast(dict[str, JsonValue], dict(candidate.locator)),
                )
                tentative.append(
                    InvestigationStateItem(
                        proposition=f"retrieved passage: {text[:2000]}",
                        target_ref=f"chunk:{chunk_id}",
                        evidence_refs=[ref],
                        writer="M4Perception",
                        reason_code="bounded_product_retrieval",
                        updated_revision=max(1, revision),
                    )
                )
                evidence_refs.append(ref)

        now = datetime.now(UTC)
        state = InvestigationState(
            case_id=f"question:{command.request_id}",
            case_revision=0,
            goal=command.question,
            targets=_stable_unique(targets),
            confirmed=confirmed,
            tentative=tentative,
            last_world_revision=revision,
            updated_at=now,
        )
        pr_draft = None
        if bound_pr_brief and view and view.object_type == "PullRequest":
            pr_draft = await pull_request_brief(
                session,
                state,
                view,
                citations,
                chinese=dialog_language(command.ui_locale, command.question, session_context)
                == "zh",
            )
            if pr_draft:
                for conclusion in pr_draft.conclusions:
                    evidence_refs.extend(conclusion.evidence_refs)
        return _QuestionContext(
            state=state,
            direct_answer=pr_draft or (
                direct_field_answer(state, view, direct_field)
                if direct_field and view
                else direct_score_order(state, list(views.values()))
                if comparison_complete
                and not command.required_source_roles
                and asks_for_cvss_order(command.question)
                else None
            ),
            citation_sources=list(citations.values()),
            object_refs=_stable_unique(object_refs),
            relation_refs=_stable_unique(relation_refs),
            evidence_refs=_stable_unique(evidence_refs),
            retrieval_invocation_refs=_stable_unique(retrieval_invocation_refs),
            query_intent=query_intent,
            query_intent_model_ref=query_intent_model_ref,
        )

    async def _load_active_case_context(
        self,
        session: AsyncSession,
        command: AskQuestionCommand,
        *,
        session_context: QuestionSessionContext,
        turn_index: int,
        case_id: str,
        checked_case_read: tuple[int, int] | None = None,
        query_intent: QueryIntent | None = None,
        query_intent_model_ref: str | None = None,
    ) -> _QuestionContext:
        state = await self._investigation_state.get_state(session, case_id)
        current_revision = await _current_knowledge_revision(session)
        if (
            command.task_kind is TaskKind.RETRIEVE
            and checked_case_read != (state.case_revision, current_revision)
            and await case_requires_knowledge_refresh(
                session, state, through_revision=current_revision
            )
        ):
            raise LifecycleConflictError(
                "active investigation state must be refreshed before retrieval follow-up",
                context={
                    "case_id": case_id,
                    "case_world_revision": state.last_world_revision,
                    "current_world_revision": current_revision,
                },
            )

        citations = {
            item.evidence_ref: item for item in await _citation_sources_for_state(session, state)
        }
        evidence_refs = _state_evidence_refs(state)
        relation_refs = _stable_unique(
            [
                item.target_ref
                for group in _state_item_groups(state)
                for item in group
                if item.target_ref is not None and item.target_ref.startswith("relation:")
            ]
        )
        object_refs = _stable_unique([f"object:{item}" for item in state.targets])
        retrieval_invocation_refs: list[str] = []
        question_state = _question_state_projection(state, goal=command.question)
        if command.task_kind is TaskKind.RETRIEVE:
            question_state = question_state.model_copy(
                update={"last_world_revision": current_revision}
            )

        if command.task_kind is TaskKind.RETRIEVE:
            candidates, invocation_refs = await self._retrieve_candidates(
                session,
                command,
                session_context=session_context,
                turn_index=turn_index,
                revision=current_revision,
                query_intent=query_intent,
            )
            retrieval_invocation_refs.extend(invocation_refs)
            retrieved_items: list[InvestigationStateItem] = []
            for candidate in candidates:
                chunk_id = candidate.document_chunk_id
                text = candidate.payload.get("text")
                if not chunk_id or not isinstance(text, str) or not text.strip():
                    continue
                ref = _document_chunk_ref(candidate)
                source_ref = None
                canonical_url = candidate.payload.get("canonical_url")
                if isinstance(canonical_url, str) and canonical_url:
                    source_ref = canonical_url
                elif candidate.source_id:
                    source_ref = f"source:{candidate.source_id}"
                citations[ref] = CitationSource(
                    evidence_ref=ref,
                    source_ref=source_ref,
                    locator=cast(dict[str, JsonValue], dict(candidate.locator)),
                )
                retrieved_items.append(
                    InvestigationStateItem(
                        proposition=f"retrieved passage: {text[:2000]}",
                        target_ref=f"chunk:{chunk_id}",
                        evidence_refs=[ref],
                        writer="M4Perception",
                        reason_code="bounded_product_case_retrieval",
                        updated_revision=max(1, current_revision),
                    )
                )
                evidence_refs.append(ref)
            question_state = question_state.model_copy(
                update={
                    "tentative": [*question_state.tentative, *retrieved_items],
                    "updated_at": datetime.now(UTC),
                }
            )

        return _QuestionContext(
            state=question_state,
            citation_sources=list(citations.values()),
            case_ref=case_id,
            investigation_state_ref=f"case:{case_id}@{state.case_revision}",
            object_refs=object_refs,
            relation_refs=relation_refs,
            evidence_refs=_stable_unique(evidence_refs),
            retrieval_invocation_refs=_stable_unique(retrieval_invocation_refs),
            query_intent=query_intent,
            query_intent_model_ref=query_intent_model_ref,
        )

    async def _retrieve_candidates(
        self,
        session: AsyncSession,
        command: AskQuestionCommand,
        *,
        session_context: QuestionSessionContext,
        turn_index: int,
        revision: int,
        query_intent: QueryIntent | None = None,
    ) -> tuple[list[RetrievedCandidate], list[str]]:
        carried = await self._cited_source_followup(
            session, command, session_context=session_context,
            turn_index=turn_index, revision=revision,
        )
        if carried is not None:
            return carried
        found: dict[str, RetrievedCandidate] = {}
        invocation_refs: list[str] = []
        if query_intent is not None:
            phrases = list(dict.fromkeys(query_intent.compiled_queries))[:4]
            per_query_limit = max(1, command.retrieval_limit // len(phrases))
            for phrase in phrases:
                candidates, invocation_ref = await self._retrieve_query(
                    session, command, query=phrase,
                    session_context=session_context, turn_index=turn_index,
                    revision=revision, limit=per_query_limit,
                )
                invocation_refs.append(invocation_ref)
                for candidate in candidates:
                    found.setdefault(candidate.candidate_id, candidate)
            if found:
                return list(found.values())[:command.retrieval_limit], invocation_refs
        for query in lexical_queries(command.question):
            if (
                query != command.question.strip()
                and query.isascii()
                and query.isalpha()
                and len(query) >= 6
            ):
                compact_candidates, compact_ref = await self._retrieve_query(
                    session, command, query=query, session_context=session_context,
                    turn_index=turn_index, revision=revision, compact_name=True,
                )
                invocation_refs.append(compact_ref)
                for candidate in compact_candidates:
                    found.setdefault(candidate.candidate_id, candidate)
                if found:
                    break
            candidates, invocation_ref = await self._retrieve_query(
                session, command, query=query, session_context=session_context,
                turn_index=turn_index, revision=revision,
            )
            invocation_refs.append(invocation_ref)
            for candidate in candidates:
                found.setdefault(candidate.candidate_id, candidate)
            if found:
                break
        return list(found.values())[:command.retrieval_limit], invocation_refs

    async def _cited_source_followup(
        self, session: AsyncSession, command: AskQuestionCommand, *,
        session_context: QuestionSessionContext, turn_index: int, revision: int,
    ) -> tuple[list[RetrievedCandidate], list[str]] | None:
        """Re-read one explicitly referenced source, never promote chat text to evidence."""
        reference = re.search(
            r"(?:同一|这|该)(?:篇|份)([^：:，,。；;]{0,24}?)(?:报道|报告|文章|文档|材料)",  # noqa: RUF001
            command.question,
        )
        if (
            command.cve_id is not None
            or reference is None or needs_semantic_query(command.question)
            or len(lexical_queries(command.question)) != 1
            or re.search(r"另一|其他|其它|换成|改为", command.question)
        ):
            return None
        # resolve() already checks ownership and limits the history to four turns.
        # A failed, uncited turn may intervene; an actual new outcome is a boundary.
        for turn in reversed(session_context.turns):
            if turn.investigation_ref is not None or turn.decision_ref is None:
                return None
            decision = await self._decisions.get_optional(session, turn.decision_ref)
            if decision is None:
                return None
            if not decision.citations:
                if decision.stop_reason in {
                    "no_bound_investigation_target", "evidence_validation_failed",
                }:
                    continue
                return None
            qualifier = reference.group(1).strip()
            if qualifier and qualifier not in turn.question:
                return None
            refs = _stable_unique([item.evidence_ref for item in decision.citations])
            sources = {item.source_ref for item in decision.citations}
            if (
                len(sources) != 1 or None in sources
                or not 1 <= len(refs) <= command.retrieval_limit
                or any(not ref.startswith("document-chunk:") for ref in refs)
            ):
                return None
            candidates = await self._retrieval.by_chunk_refs(session, refs=refs)
            targets = {item.object_id for item in candidates}
            if len(candidates) != len(refs) or len(targets) != 1 or None in targets:
                return None
            target = candidates[0].object_id
            assert target is not None
            if command.object_id is not None and command.object_id != target:
                return None
            current = await DocumentRetrievalOperator().for_object(
                session, object_id=target, limit=100,
            )
            current_refs = {_document_chunk_ref(item) for item in current}
            if not set(refs).issubset(current_refs):
                return None
            invocation = await self._retrieval_invocations.record(
                session, request_owner_ref=f"product-request:{command.request_id}",
                product_session_id=session_context.session_id, product_turn_index=turn_index,
                request=RetrievalRequestCoordinate(
                    operator="document_chunk_refs", operator_revision="decision-cited-current-v1",
                    query_digest=sha256("\n".join(refs).encode()).hexdigest(),
                    knowledge_revision=revision, limit=command.retrieval_limit,
                    source_ids=sorted({item.source_id for item in candidates if item.source_id}),
                ),
                result_refs=refs, disposition=RetrievalDisposition.EXECUTED,
            )
            return candidates, [invocation.ref]
        return None

    async def _retrieve_query(
        self,
        session: AsyncSession,
        command: AskQuestionCommand,
        *,
        query: str,
        compact_name: bool = False,
        session_context: QuestionSessionContext,
        turn_index: int,
        revision: int,
        limit: int | None = None,
    ) -> tuple[list[RetrievedCandidate], str]:
        bounded_limit = limit or command.retrieval_limit
        request = (
            RetrievalRequestCoordinate.compact_name(
                query=query, knowledge_revision=revision, limit=bounded_limit,
            )
            if compact_name else RetrievalRequestCoordinate.lexical(
                query=query, knowledge_revision=revision, limit=bounded_limit,
            )
        )
        started_at = datetime.now(UTC)
        reusable = await self._retrieval_invocations.find_reusable(
            session,
            product_session_id=session_context.session_id,
            before_turn_index=turn_index,
            request=request,
        )
        candidates: list[RetrievedCandidate] | None = None
        disposition = RetrievalDisposition.EXECUTED
        reuse_of_invocation_id: str | None = None
        try:
            if reusable is not None:
                replayed = await self._retrieval.by_chunk_refs(
                    session,
                    refs=reusable.result_refs,
                )
                if len(replayed) == len(reusable.result_refs):
                    candidates = replayed
                    disposition = RetrievalDisposition.REUSED
                    reuse_of_invocation_id = reusable.invocation_id
            if candidates is None:
                candidates = await (
                    self._retrieval.search_compact_name(
                        session, query=query, limit=bounded_limit,
                    ) if compact_name else self._retrieval.search(
                        session, query=query, limit=bounded_limit,
                    )
                )
        except Exception as exc:
            # No TaskRun/Context exists yet. Roll back any provisional command
            # claim, then commit only this failed physical retrieval attempt.
            await session.rollback()
            try:
                await self._retrieval_invocations.record_failed(
                    session,
                    request_owner_ref=f"product-request:{command.request_id}",
                    product_session_id=session_context.session_id,
                    product_turn_index=turn_index,
                    request=request,
                    failure_class=type(exc).__name__,
                    started_at=started_at,
                )
                await session.commit()
            except Exception:
                await session.rollback()
                logging.getLogger(__name__).exception(
                    "failed to persist retrieval attempt", extra={"request_id": command.request_id}
                )
            raise
        invocation = await self._retrieval_invocations.record(
            session,
            request_owner_ref=f"product-request:{command.request_id}",
            product_session_id=session_context.session_id,
            product_turn_index=turn_index,
            request=request,
            result_refs=[_document_chunk_ref(candidate) for candidate in candidates],
            disposition=disposition,
            reuse_of_invocation_id=reuse_of_invocation_id,
            started_at=started_at,
        )
        return candidates, invocation.ref

    async def _start_investigation(
        self,
        session: AsyncSession,
        command: AskQuestionCommand,
        evidence_question: str,
        *,
        purpose: str = "answer_question",
        required_source_roles: list[str] | None = None,
        priority: int | None = None,
        target_object_id: str | None = None,
        target_object_ids: list[str] | None = None,
    ):
        kind = command.task_kind
        assert kind is not None
        if kind in {TaskKind.LOOKUP, TaskKind.RETRIEVE}:
            kind = TaskKind.INVESTIGATE_RELATION
        result = await StartInvestigationUseCase(
            policy_path=self._policy_path,
            task_event_stream_name=self._stream_name,
            model_token_reservation_per_attempt=self._model_token_reservation_per_attempt,
            model_max_attempts=self._model_max_attempts,
        ).execute(
            session,
            StartInvestigationCommand(
                principal=command.principal,
                request_id=command.request_id,
                trace_id=command.trace_id,
                cve_id=(
                    None if target_object_id is not None or target_object_ids else command.cve_id
                ),
                object_id=(
                    None if target_object_ids else target_object_id or command.object_id
                ),
                object_ids=target_object_ids or [],
                goal=command.question,
                evidence_question=evidence_question,
                purpose=purpose,
                task_kind=kind,
                required_source_roles=(
                    list(required_source_roles)
                    if required_source_roles is not None
                    else command.required_source_roles
                ),
                priority=priority if priority is not None else command.priority,
                allow_wait=command.allow_wait,
                timeout_seconds=command.investigation_timeout_seconds,
                agent_turns=command.agent_turns,
                tool_calls=command.tool_calls,
            ),
            commit=False,
        )
        return result.investigation

    async def _continue_investigation(
        self,
        session: AsyncSession,
        command: AskQuestionCommand,
        *,
        case_id: str,
        question: str | None = None,
        purpose: str = "interactive_investigation_followup",
        required_source_roles: list[str] | None = None,
        priority: int | None = None,
    ):
        kind = command.task_kind
        assert kind is not None
        if kind in {TaskKind.LOOKUP, TaskKind.RETRIEVE}:
            kind = TaskKind.INVESTIGATE_RELATION
        result = await ContinueInvestigationUseCase(
            policy_path=self._policy_path,
            task_event_stream_name=self._stream_name,
            model_token_reservation_per_attempt=self._model_token_reservation_per_attempt,
            model_max_attempts=self._model_max_attempts,
        ).execute(
            session,
            ContinueInvestigationCommand(
                principal=command.principal,
                request_id=command.request_id,
                trace_id=command.trace_id,
                case_id=case_id,
                question=question or command.question,
                purpose=purpose,
                task_kind=kind,
                required_source_roles=(
                    list(required_source_roles)
                    if required_source_roles is not None
                    else command.required_source_roles
                ),
                priority=priority if priority is not None else command.priority,
                allow_wait=command.allow_wait,
                timeout_seconds=command.investigation_timeout_seconds,
                agent_turns=command.agent_turns,
                tool_calls=command.tool_calls,
            ),
            commit=False,
        )
        return result.investigation


async def _resolve_optional_target(
    session: AsyncSession,
    command: AskQuestionCommand,
) -> KnowledgeObjectView | None:
    if command.cve_id is not None:
        view = await get_vulnerability_by_cve(session, command.cve_id)
        if view is None:
            raise ResourceNotFoundError(
                "vulnerability not found",
                context={"cve_id": command.cve_id.upper()},
            )
        return view
    if command.object_id is not None:
        view = await get_object_by_id(session, command.object_id)
        if view is None:
            raise ResourceNotFoundError(
                "intelligence object not found",
                context={"object_id": command.object_id},
            )
        return view
    return None


async def _current_knowledge_revision(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.max(KnowledgeRevisionModel.revision))) or 0)


async def _active_session_investigation_case_id(
    session: AsyncSession,
    investigation_ref: str | None,
) -> str | None:
    if investigation_ref is None:
        return None
    prefix = "case:"
    if not investigation_ref.startswith(prefix):
        raise LifecycleConflictError(
            "question session has an invalid investigation reference",
            context={"investigation_ref": investigation_ref},
        )
    case_id = investigation_ref.removeprefix(prefix)
    case = await session.get(InvestigationCaseModel, case_id)
    if case is None:
        raise ResourceNotFoundError(
            "investigation not found",
            context={"case_id": case_id},
        )
    if case.status in {"active", "waiting", "open", "running"}:
        return case_id
    return None


def _state_item_groups(state: InvestigationState) -> list[list[InvestigationStateItem]]:
    return [
        state.confirmed,
        state.tentative,
        state.conflicts,
        state.unknowns,
        state.hypotheses,
    ]


def _state_evidence_refs(state: InvestigationState) -> list[str]:
    return _stable_unique(
        [
            _canonical_evidence_ref(ref)
            for group in _state_item_groups(state)
            for item in group
            for ref in item.evidence_refs
        ]
    )


def _canonical_evidence_ref(ref: str) -> str:
    return ref if ref.startswith("evidence:") else f"evidence:{ref}"


def _question_state_projection(
    state: InvestigationState,
    *,
    goal: str,
) -> InvestigationState:
    def project(items: list[InvestigationStateItem]) -> list[InvestigationStateItem]:
        return [
            item.model_copy(
                update={
                    "evidence_refs": [_canonical_evidence_ref(ref) for ref in item.evidence_refs]
                }
            )
            for item in items
        ]

    return state.model_copy(
        update={
            "goal": goal,
            "confirmed": project(state.confirmed),
            "tentative": project(state.tentative),
            "conflicts": project(state.conflicts),
            "unknowns": project(state.unknowns),
            "hypotheses": project(state.hypotheses),
        }
    )


async def _citation_sources_for_state(
    session: AsyncSession,
    state: InvestigationState,
) -> list[CitationSource]:
    return await decision_citation_sources(
        session, _question_state_projection(state, goal=state.goal)
    )


def _evidence_refs(
    evidence: list[EvidenceRef],
    citations: dict[str, CitationSource],
) -> list[str]:
    refs: list[str] = []
    for item in evidence:
        refs.append(item.evidence_ref)
        source_ref = f"source:{item.source_id}:{item.external_object_id}"
        if item.external_revision:
            source_ref += f"@{item.external_revision}"
        citations[item.evidence_ref] = CitationSource(
            evidence_ref=item.evidence_ref,
            source_ref=source_ref,
            locator=cast(dict[str, JsonValue], dict(item.locator)),
        )
    return _stable_unique(refs)


def _document_chunk_ref(candidate: RetrievedCandidate) -> str:
    chunk_id = candidate.document_chunk_id
    if not chunk_id:
        raise ValueError("retrieval candidate is missing document_chunk_id")
    return f"document-chunk:{chunk_id}@{candidate.revision or 'current'}"


def _stable_unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(item for item in values if item))


def _continuation_investigation_target(
    command: AskQuestionCommand,
    target_objects: list[str],
) -> str | None:
    if command.cve_id is not None or command.object_id is not None:
        return None
    unique = _stable_unique(target_objects)
    return unique[0] if len(unique) == 1 else None


def _bind_session_target(
    command: AskQuestionCommand,
    context: QuestionSessionContext,
) -> AskQuestionCommand:
    if command.cve_id is not None or command.object_id is not None:
        return command
    latest = previous_subject_turn(context)
    if latest is None:
        return command
    targets = _stable_unique(latest.target_object_ids)
    if len(targets) == 1:
        return command.model_copy(update={"object_id": targets[0]})
    if command.task_kind is not TaskKind.RETRIEVE:
        raise LifecycleConflictError(
            "question follow-up requires exactly one carried target",
            context={"session_id": context.session_id, "target_count": len(targets)},
        )
    return command
