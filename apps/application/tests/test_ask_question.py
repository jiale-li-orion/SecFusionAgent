from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from apps.application.commands.ask_question import AskQuestionCommand, AskQuestionUseCase
from apps.application.errors import LifecycleConflictError, PermissionDeniedError
from apps.application.queries.agents import get_agent_task_detail
from apps.application.queries.decisions import DecisionQueries
from apps.application.question_facts import render_relation_fact
from apps.application.question_intent import (
    QueryIntent,
    infer_question_route,
    is_general_methodology_question,
    lexical_queries,
    needs_semantic_query,
    unbound_target_message,
)
from apps.application.question_sessions import QuestionSessionModel, QuestionSessionTurnModel
from apps.evaluation_runtime import load_product_question_session_trace
from apps.runtime_models import register_runtime_models
from packages.intelligence.retrieval.contracts import CandidateKind, RetrievedCandidate
from packages.intelligence.retrieval.operators import LexicalRetrievalOperator
from packages.intelligence.storage.document_models import (
    DocumentChunkModel,
    DocumentModel,
    DocumentRevisionModel,
)
from packages.intelligence.storage.evidence_models import ObservationModel
from packages.intelligence.storage.knowledge_models import (
    ClaimModel,
    EvidenceLinkModel,
    ExternalIdentifierModel,
    KnowledgeChangeModel,
    KnowledgeRevisionModel,
    ObjectModel,
    RelationModel,
)
from packages.investigation.state.contracts import (
    EvidenceNeedContract,
    ProposedState,
    StatePatch,
    StatePatchOperation,
)
from packages.investigation.state.service import InvestigationStateService
from packages.investigation.storage.models import EvidenceNeedModel, InvestigationCaseModel
from packages.reasoning.decision import (
    ConclusionType,
    DecisionConclusion,
    DecisionReportParagraph,
)
from packages.reasoning.model import (
    ContinuationProposal,
    DecisionPlannerResponse,
    FinalDecisionProposal,
    InvestigationReportResponse,
)
from packages.runtime.model.service import RecordedModelProvider
from packages.runtime.retrieval.storage import RetrievalInvocationModel
from packages.runtime.storage.models import ExecutionRunModel
from packages.shared.config import get_settings
from packages.shared.db import Base
from packages.shared.model_provider import StructuredModelRequest
from packages.sources.storage.models import SourceModel
from packages.task_runtime.contracts.models import TaskKind, TaskRunStatus
from packages.task_runtime.storage.models import ContextManifestVersionModel, TaskRunModel
from packages.task_runtime.storage.service import transition_task_run

NOW = datetime(2026, 9, 29, 8, 0, tzinfo=UTC)
CVE = "CVE-2026-51515"
OBJECT_ID = "question-vuln-object"
CLAIM_ID = "question-cvss-claim"
EVIDENCE_ID = "question-cvss-evidence"
RELATION_ID = "question-applicability-relation"
RELATION_EVIDENCE_ID = "question-applicability-evidence"
PRODUCT_ID = "question-product-object"
DOCUMENT_ID = "question-document-object"
PROPOSITION = f"cve:{CVE} cvss_score = 9.8"
RELATION_PROPOSITION = render_relation_fact(
    f"cve:{CVE}",
    "applicability-status",
    "product:fixture:test-product",
    qualifier={
        "state": "fixed",
        "source_semantics": "csaf_vex",
        "csaf_status": "fixed",
        "scope": {"kind": "csaf_product_status", "product_id": "test-product:1.2.3"},
        "product_context": {
            "full_product_id": "test-product:1.2.3",
            "full_product_name": "test-product 1.2.3 as a component of Test Platform",
            "component": {
                "product_id": "test-product:1.2.3",
                "name": "test-product 1.2.3",
            },
            "platform": {"product_id": "test-platform", "name": "Test Platform"},
        },
    },
    target_properties={
        "identity_scheme": "csaf_product_id",
        "csaf_product_id": "test-product:1.2.3",
    },
)


class _Provider:
    name = "fixture-question"
    version = "v1"

    def __init__(self, response: DecisionPlannerResponse) -> None:
        self.response = response
        self.requests: list[StructuredModelRequest] = []

    async def generate_structured(self, request, response_model):
        assert response_model in {DecisionPlannerResponse, InvestigationReportResponse}
        self.requests.append(request)
        return response_model.model_validate(self.response.model_dump())


class _FailingProvider:
    name = "fixture-question-failing"
    version = "v1"

    async def generate_structured(self, request, response_model):
        raise RuntimeError("provider failed")


class _FixtureRetrieval(LexicalRetrievalOperator):
    async def search(
        self,
        session,
        *,
        query: str,
        limit: int = 20,
        source_ids: Sequence[str] | None = None,
    ) -> list[RetrievedCandidate]:
        del session, query, limit, source_ids
        return [
            RetrievedCandidate(
                candidate_id="chunk:question-doc-chunk",
                candidate_kind=CandidateKind.DOCUMENT_CHUNK,
                object_id=DOCUMENT_ID,
                document_chunk_id="question-doc-chunk",
                source_id="vendor-test",
                revision="document-r1",
                locator={"section": "fix"},
                payload={
                    "canonical_url": "https://vendor.example/research-note",
                    "title": "Research note",
                    "text": "The current note does not establish the requested relation.",
                },
            )
        ]


class _ReusableFixtureRetrieval(_FixtureRetrieval):
    def __init__(self) -> None:
        self.search_calls = 0
        self.replay_calls = 0

    async def search(
        self,
        session,
        *,
        query: str,
        limit: int = 20,
        source_ids: Sequence[str] | None = None,
    ) -> list[RetrievedCandidate]:
        self.search_calls += 1
        return await super().search(
            session,
            query=query,
            limit=limit,
            source_ids=source_ids,
        )

    async def by_chunk_refs(
        self,
        session,
        *,
        refs: Sequence[str],
    ) -> list[RetrievedCandidate]:
        self.replay_calls += 1
        assert refs == ["document-chunk:question-doc-chunk@document-r1"]
        return await _FixtureRetrieval.search(
            self,
            session,
            query="replayed",
            limit=len(refs),
        )


async def _factory():
    register_runtime_models()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        session.add(
            SourceModel(
                source_id="vendor-test",
                adapter_type="fixture",
                source_class="vendor",
                authority_scope=["vulnerability"],
                source_role="primary",
                source_family="vendor-test",
                access_mode="fixture",
                update_semantics="immutable",
                discovery_method={},
                time_semantics={},
                identity_semantics={},
                rate_limit_policy={},
                access_rights={},
                retention_mode="durable",
                schedule_policy={},
                schema_version="1",
                definition_hash="source-hash",
                updated_at=NOW,
            )
        )
        observation = ObservationModel(
            observation_id="question-observation",
            source_id="vendor-test",
            acquisition_run_id=None,
            acquisition_trigger="replay",
            external_object_id=CVE,
            external_revision="vendor-r1",
            canonical_url="https://vendor.example/advisory",
            published_at=NOW,
            updated_at=NOW,
            observed_at=NOW,
            content_hash="observation-hash",
            request_metadata={},
            request_metadata_captured=False,
            idempotency_key="question-observation-key",
            created_at=NOW,
        )
        session.add(observation)
        revision = KnowledgeRevisionModel(
            cause_observation_id=observation.observation_id,
            committed_at=NOW,
        )
        session.add(revision)
        await session.flush()
        session.add(
            ObjectModel(
                object_id=DOCUMENT_ID,
                object_type="Document",
                canonical_key="document:fixture:research-note",
                properties={"title": "Research note"},
                created_revision=revision.revision,
            )
        )
        session.add(
            ObjectModel(
                object_id=OBJECT_ID,
                object_type="Vulnerability",
                canonical_key=f"cve:{CVE}",
                properties={"display_name": CVE},
                created_revision=revision.revision,
            )
        )
        session.add(
            ExternalIdentifierModel(
                external_identifier_id="question-cve-id",
                namespace="cve",
                value=CVE,
                object_id=OBJECT_ID,
            )
        )
        session.add(
            ClaimModel(
                claim_id=CLAIM_ID,
                subject_id=OBJECT_ID,
                predicate="cvss_score",
                value=9.8,
                qualifier={},
                origin="source_asserted",
                lifecycle="accepted",
                created_revision=revision.revision,
            )
        )
        session.add(
            EvidenceLinkModel(
                evidence_link_id=EVIDENCE_ID,
                target_kind="claim",
                target_id=CLAIM_ID,
                observation_id=observation.observation_id,
                artifact_id=None,
                locator={"field": "cvss_score"},
                locator_hash="locator-hash",
            )
        )
        session.add(
            ObjectModel(
                object_id=PRODUCT_ID,
                object_type="Product",
                canonical_key="product:fixture:test-product",
                properties={
                    "identity_scheme": "csaf_product_id",
                    "csaf_product_id": "test-product:1.2.3",
                },
                created_revision=revision.revision,
            )
        )
        session.add(
            RelationModel(
                relation_id=RELATION_ID,
                source_object_id=OBJECT_ID,
                relation_type="applicability-status",
                target_object_id=PRODUCT_ID,
                qualifier={
                    "state": "fixed",
                    "source_semantics": "csaf_vex",
                    "csaf_status": "fixed",
                    "scope": {
                        "kind": "csaf_product_status",
                        "product_id": "test-product:1.2.3",
                    },
                    "product_context": {
                        "full_product_id": "test-product:1.2.3",
                        "full_product_name": (
                            "test-product 1.2.3 as a component of Test Platform"
                        ),
                        "component": {
                            "product_id": "test-product:1.2.3",
                            "name": "test-product 1.2.3",
                        },
                        "platform": {
                            "product_id": "test-platform",
                            "name": "Test Platform",
                        },
                    },
                },
                origin="source_asserted",
                lifecycle="accepted",
                created_revision=revision.revision,
            )
        )
        session.add(
            EvidenceLinkModel(
                evidence_link_id=RELATION_EVIDENCE_ID,
                target_kind="relation",
                target_id=RELATION_ID,
                observation_id=observation.observation_id,
                artifact_id=None,
                locator={"field": "product_status.fixed[0]"},
                locator_hash="relation-locator-hash",
            )
        )
    return engine, factory


def _use_case(
    provider,
    *,
    retrieval: LexicalRetrievalOperator | None = None,
    query_planner_provider=None,
) -> AskQuestionUseCase:
    settings = get_settings()
    return AskQuestionUseCase(
        policy_path=settings.runtime_policy_path,
        task_event_stream_name=settings.task_event_stream_name,
        model_provider=provider,
        query_planner_provider=query_planner_provider,
        retrieval=retrieval,
    )


async def _complete_investigation_episode(factory, case_id: str) -> None:
    settings = get_settings()
    async with factory() as session, session.begin():
        run = await session.scalar(
            select(TaskRunModel).where(
                TaskRunModel.case_id == case_id,
                TaskRunModel.role_id == "InvestigationRole",
                TaskRunModel.status == TaskRunStatus.QUEUED.value,
            )
        )
        assert run is not None and run.status == TaskRunStatus.QUEUED.value
        await transition_task_run(
            session,
            run_id=run.run_id,
            target=TaskRunStatus.RUNNING,
            payload_ref=f"test:{run.run_id}:running",
            idempotency_key=f"test-running:{run.run_id}",
            stream_name=settings.task_event_stream_name,
            producer="test",
        )
        await transition_task_run(
            session,
            run_id=run.run_id,
            target=TaskRunStatus.COMPLETED,
            payload_ref=f"test:{run.run_id}:completed",
            idempotency_key=f"test-completed:{run.run_id}",
            stream_name=settings.task_event_stream_name,
            producer="test",
            stop_reason="test_episode_complete",
        )


async def _confirm_case_fact(factory, case_id: str) -> int:
    service = InvestigationStateService()
    async with factory() as session, session.begin():
        state = await service.get_state(session, case_id)
        applied = await service.apply_patch(
            session,
            StatePatch(
                patch_id=f"case-read-confirm:{case_id}",
                case_id=case_id,
                base_case_revision=state.case_revision,
                producer="test:case-read",
                operations=[
                    StatePatchOperation(
                        proposition=PROPOSITION,
                        target_ref=f"object:{OBJECT_ID}",
                        proposed_state=ProposedState.CONFIRMED,
                        evidence_refs=[EVIDENCE_ID],
                    )
                ],
            ),
        )
        return applied.state.case_revision


@pytest.mark.asyncio
async def test_lookup_question_runs_read_only_decision_without_durable_case() -> None:
    engine, factory = await _factory()
    provider = _Provider(
        DecisionPlannerResponse(
            action=FinalDecisionProposal(
                conclusions=[
                    DecisionConclusion(
                        statement=PROPOSITION,
                        type=ConclusionType.FACT,
                        evidence_refs=[f"evidence:{EVIDENCE_ID}"],
                    )
                ],
                answer_payload={"cvss_score": 9.8},
                report_paragraphs=[
                    DecisionReportParagraph(
                        text=f"The confirmed CVSS score for {CVE} is 9.8.",
                        evidence_refs=[f"evidence:{EVIDENCE_ID}"],
                    )
                ],
                stop_reason="evidence_sufficient",
            )
        )
    )
    try:
        async with factory() as session:
            result = await _use_case(provider).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-direct-1",
                    question=f"What is the CVSS score for {CVE}?",
                    cve_id=CVE,
                    task_kind=TaskKind.LOOKUP,
                ),
            )
            assert result.mode == "completed"
            assert result.execution_profile == "DIRECT"
            assert result.decision is not None
            assert result.decision.answer == {"cvss_score": 9.8}
            assert result.decision.citations[0].evidence_ref == f"evidence:{EVIDENCE_ID}"
            assert result.decision.citations[0].locator == {"field": "cvss_score"}
            assert result.decision.report_paragraphs[0].text.endswith("9.8.")
            reread = await DecisionQueries().get(session, result.decision.decision_id)
            assert reread.decision_id == result.decision.decision_id
            assert reread.answer == {"cvss_score": 9.8}
            assert reread.report_paragraphs[0].evidence_refs == [f"evidence:{EVIDENCE_ID}"]

        async with factory() as session:
            assert int(
                await session.scalar(select(func.count()).select_from(InvestigationCaseModel)) or 0
            ) == 0
            run = await session.scalar(select(TaskRunModel))
            assert run is not None
            assert run.role_id == "DecisionRole"
            assert run.status == "completed"
            execution = await session.scalar(select(ExecutionRunModel))
            assert execution is not None and execution.status == "completed"
        state_payload = provider.requests[0].data["investigation_state"]
        assert PROPOSITION in str(state_payload)
        metadata = provider.requests[0].metadata
        owner_ref = metadata["request_owner_ref"]
        assert isinstance(owner_ref, str)
        assert owner_ref.startswith("task-run:")
        assert metadata["task_run_id"]
        assert metadata["execution_id"]
        assert metadata["case_id"] is None
        assert metadata["product_request_id"] == "question-direct-1"
        assert metadata["prompt_revision"] == "decision-model-v9"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_lookup_replaces_unsupported_model_fact_with_validated_boundary() -> None:
    engine, factory = await _factory()
    provider = _Provider(DecisionPlannerResponse(action=FinalDecisionProposal(
        conclusions=[DecisionConclusion(
            statement="An unsupported reformulation of the vulnerability fact.",
            type=ConclusionType.FACT,
            evidence_refs=[f"evidence:{EVIDENCE_ID}"],
        )],
        stop_reason="evidence_sufficient",
    )))
    try:
        async with factory() as session:
            result = await _use_case(provider).execute(session, AskQuestionCommand(
                principal="user:test", request_id="question-invalid-decision",
                question=f"Explain the severity and affected scope of {CVE}.", cve_id=CVE,
            ))
            assert result.decision is not None
            assert result.decision.stop_reason == "evidence_validation_failed"
            assert result.decision.conclusions == []
            assert result.decision.citations == []
            assert result.decision.report_paragraphs
        async with factory() as session:
            run = await session.scalar(select(TaskRunModel))
            assert run is not None and run.status == "completed"
            assert run.stop_reason == "evidence_validation_failed"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_lookup_idempotency_replays_decision_without_second_model_call() -> None:
    engine, factory = await _factory()
    provider = _Provider(
        DecisionPlannerResponse(
            action=FinalDecisionProposal(
                conclusions=[DecisionConclusion(
                    statement=PROPOSITION,
                    type=ConclusionType.FACT,
                    evidence_refs=[f"evidence:{EVIDENCE_ID}"],
                )],
                answer_payload={"cvss_score": 9.8},
                stop_reason="evidence_sufficient",
            )
        )
    )
    try:
        async with factory() as session:
            command = AskQuestionCommand(
                principal="user:test",
                request_id="question-idempotent-1",
                idempotency_key="same-question",
                question=f"What is the CVSS score for {CVE}?",
                cve_id=CVE,
                task_kind=TaskKind.LOOKUP,
            )
            first = await _use_case(provider).execute(session, command)
        async with factory() as session:
            second = await _use_case(provider).execute(
                session, command.model_copy(update={"request_id": "question-idempotent-2"})
            )
            assert second == first
            assert len(provider.requests) == 1
            assert int(await session.scalar(
                select(func.count()).select_from(TaskRunModel)
            ) or 0) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pre_context_retrieval_failure_records_attempt_without_empty_session() -> None:
    class TimedOutRetrieval(LexicalRetrievalOperator):
        async def search(
            self, session, *, query: str, limit: int = 20,
            source_ids: Sequence[str] | None = None,
        ) -> list[RetrievedCandidate]:
            raise TimeoutError("fixture retrieval timeout")

    engine, factory = await _factory()
    try:
        async with factory() as session:
            with pytest.raises(TimeoutError):
                await _use_case(_FailingProvider(), retrieval=TimedOutRetrieval()).execute(
                    session,
                    AskQuestionCommand(
                        principal="user:test",
                        request_id="pre-context-retrieval-failure",
                        idempotency_key="retryable-retrieval-failure",
                        question="Find evidence about this fix",
                        cve_id=CVE,
                        task_kind=TaskKind.RETRIEVE,
                    ),
                )
        async with factory() as session:
            attempt = await session.scalar(select(RetrievalInvocationModel))
            assert attempt is not None
            assert attempt.disposition == "failed"
            assert attempt.failure_class == "TimeoutError"
            assert attempt.result_refs == []
            assert int(await session.scalar(
                select(func.count()).select_from(QuestionSessionModel)
            ) or 0) == 0
            assert int(await session.scalar(
                select(func.count()).select_from(TaskRunModel)
            ) or 0) == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("related", [True, False])
async def test_retrieve_session_refreshes_only_relevant_changes(related: bool) -> None:
    engine, factory = await _factory()
    provider = _Provider(
        DecisionPlannerResponse(
            action=FinalDecisionProposal(
                conclusions=[],
                answer_payload={},
                stop_reason="evidence_sufficient",
            )
        )
    )
    try:
        async with factory() as session:
            first = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-case-retrieve-investigate",
                    question="Investigate this vulnerability.",
                    cve_id=CVE,
                    task_kind=TaskKind.INVESTIGATE_RELATION,
                ),
            )
        assert first.investigation is not None
        await _complete_investigation_episode(factory, first.investigation.case_id)

        async with factory() as session, session.begin():
            revision = KnowledgeRevisionModel(committed_at=NOW)
            session.add(revision)
            await session.flush()
            session.add(KnowledgeChangeModel(
                change_id="question-case-change", revision=revision.revision, committed_at=NOW,
                changed_ids={"objects": [OBJECT_ID if related else "unrelated-object"]},
            ))

        async with factory() as session:
            followup = await _use_case(provider, retrieval=_FixtureRetrieval()).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-case-retrieve-stale",
                    session_id=first.session_id,
                    question="Retrieve more evidence for the active investigation.",
                    task_kind=TaskKind.RETRIEVE,
                ),
            )

        assert followup.turn_index == 2
        assert followup.mode == ("accepted" if related else "completed")
        if related:
            assert followup.investigation is not None
            assert followup.investigation.case_id == first.investigation.case_id
            assert provider.requests == []
        else:
            assert followup.decision is not None
            assert len(provider.requests) == 1
        async with factory() as session:
            investigations = await session.scalar(
                select(func.count()).select_from(TaskRunModel).where(
                    TaskRunModel.role_id == "InvestigationRole"
                )
            )
            assert investigations == (2 if related else 1)
            assert int(
                await session.scalar(select(func.count()).select_from(TaskRunModel)) or 0
            ) == 2
            assert int(
                await session.scalar(select(func.count()).select_from(QuestionSessionTurnModel))
                or 0
            ) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_case_read_continuation_keeps_same_investigation_case() -> None:
    engine, factory = await _factory()
    provider = _Provider(
        DecisionPlannerResponse(
            action=ContinuationProposal(
                proposition_or_question="Which primary source closes the remaining gap?",
                purpose="case_read_followup_gap",
                target_objects=[OBJECT_ID],
                preferred_source_roles=["primary"],
                evidence_contract=EvidenceNeedContract(required_source_roles=["primary"]),
                priority=85,
                reason="active case still has an evidence gap",
            )
        )
    )
    try:
        async with factory() as session:
            first = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-case-continuation-investigate",
                    question="Investigate this vulnerability.",
                    cve_id=CVE,
                    task_kind=TaskKind.INVESTIGATE_RELATION,
                ),
            )
        assert first.investigation is not None
        case_id = first.investigation.case_id
        await _complete_investigation_episode(factory, case_id)

        async with factory() as session:
            second = await _use_case(provider).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-case-continuation-read",
                    session_id=first.session_id,
                    question="What evidence is still missing?",
                    task_kind=TaskKind.LOOKUP,
                ),
            )
        assert second.mode == "accepted"
        assert second.investigation is not None
        assert second.investigation.case_id == case_id
        assert any(
            item.question == "Which primary source closes the remaining gap?"
            and item.purpose == "case_read_followup_gap"
            and item.priority == 85
            for item in second.investigation.open_evidence_needs
        )

        async with factory() as session:
            assert int(
                await session.scalar(select(func.count()).select_from(InvestigationCaseModel)) or 0
            ) == 1
            assert int(
                await session.scalar(select(func.count()).select_from(EvidenceNeedModel)) or 0
            ) == 2
            investigation_runs = list(
                await session.scalars(
                    select(TaskRunModel)
                    .where(
                        TaskRunModel.case_id == case_id,
                        TaskRunModel.role_id == "InvestigationRole",
                    )
                    .order_by(TaskRunModel.created_at)
                )
            )
            assert [item.status for item in investigation_runs] == ["completed", "queued"]
            turns = list(
                await session.scalars(
                    select(QuestionSessionTurnModel)
                    .where(QuestionSessionTurnModel.session_id == first.session_id)
                    .order_by(QuestionSessionTurnModel.turn_index)
                )
            )
            assert [turn.investigation_ref for turn in turns] == [
                f"case:{case_id}",
                f"case:{case_id}",
            ]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_lookup_session_reads_live_case_without_m4_decision_commit() -> None:
    engine, factory = await _factory()
    provider = _Provider(
        DecisionPlannerResponse(
            action=FinalDecisionProposal(
                conclusions=[
                    DecisionConclusion(
                        statement=PROPOSITION,
                        type=ConclusionType.FACT,
                        evidence_refs=[f"evidence:{EVIDENCE_ID}"],
                    )
                ],
                answer_payload={"cvss_score": 9.8},
                stop_reason="evidence_sufficient",
            )
        )
    )
    try:
        async with factory() as session:
            first = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-case-read-investigate",
                    question="Investigate this vulnerability.",
                    cve_id=CVE,
                    task_kind=TaskKind.INVESTIGATE_RELATION,
                ),
            )
        assert first.investigation is not None
        case_id = first.investigation.case_id
        case_revision = await _confirm_case_fact(factory, case_id)

        async with factory() as session:
            second = await _use_case(provider).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-case-read-lookup",
                    session_id=first.session_id,
                    question="What has this investigation confirmed so far?",
                    task_kind=TaskKind.LOOKUP,
                ),
            )
        assert second.mode == "completed"
        assert second.decision is not None
        assert second.decision.answer == {"cvss_score": 9.8}
        state_payload = provider.requests[0].data["investigation_state"]
        assert isinstance(state_payload, dict)
        assert state_payload["case_id"] == case_id
        assert state_payload["goal"] == "What has this investigation confirmed so far?"
        assert PROPOSITION in str(state_payload["confirmed"])
        assert provider.requests[0].metadata["case_id"] == case_id

        async with factory() as session:
            decision_run = await session.scalar(
                select(TaskRunModel).where(
                    TaskRunModel.role_id == "DecisionRole",
                    TaskRunModel.case_id == case_id,
                )
            )
            assert decision_run is not None
            context = await session.get(
                ContextManifestVersionModel,
                decision_run.context_manifest_version_id,
            )
            assert context is not None
            assert context.manifest_json["case_ref"] == case_id
            assert context.manifest_json["investigation_state_ref"] == (
                f"case:{case_id}@{case_revision}"
            )
            assert context.manifest_json["capability_envelope_ref"] == (
                "capability:question:case-read-v1"
            )
            state = await InvestigationStateService().get_state(session, case_id)
            assert state.case_revision == case_revision
            assert state.current_decision is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_investigation_followup_rejects_concurrent_runtime_episode() -> None:
    engine, factory = await _factory()
    try:
        async with factory() as session:
            first = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-investigation-concurrent-1",
                    question="Investigate this vulnerability.",
                    cve_id=CVE,
                    task_kind=TaskKind.INVESTIGATE_RELATION,
                ),
            )
        assert first.investigation is not None

        async with factory() as session:
            with pytest.raises(
                LifecycleConflictError,
                match="already has an active runtime episode",
            ):
                await _use_case(None).execute(
                    session,
                    AskQuestionCommand(
                        principal="user:test",
                        request_id="question-investigation-concurrent-2",
                        session_id=first.session_id,
                        question="Investigate another gap in the same case.",
                        task_kind=TaskKind.INVESTIGATE_RELATION,
                    ),
                )

        async with factory() as session:
            assert int(
                await session.scalar(select(func.count()).select_from(InvestigationCaseModel)) or 0
            ) == 1
            assert int(
                await session.scalar(select(func.count()).select_from(EvidenceNeedModel)) or 0
            ) == 1
            assert int(
                await session.scalar(select(func.count()).select_from(TaskRunModel)) or 0
            ) == 1
            turns = list(
                await session.scalars(
                    select(QuestionSessionTurnModel).where(
                        QuestionSessionTurnModel.session_id == first.session_id
                    )
                )
            )
            assert len(turns) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_investigation_followup_reuses_case_after_prior_episode_finishes() -> None:
    engine, factory = await _factory()
    try:
        async with factory() as session:
            first = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-investigation-session-1",
                    question="Investigate the fix evidence for this vulnerability.",
                    cve_id=CVE,
                    task_kind=TaskKind.INVESTIGATE_RELATION,
                ),
            )
        assert first.investigation is not None
        case_id = first.investigation.case_id
        await _complete_investigation_episode(factory, case_id)

        async with factory() as session:
            second = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-investigation-session-2",
                    session_id=first.session_id,
                    question="Now verify the remaining primary-source gap.",
                    task_kind=TaskKind.INVESTIGATE_RELATION,
                    required_source_roles=["primary"],
                    priority=75,
                ),
            )
        assert second.session_id == first.session_id
        assert second.turn_index == 2
        assert second.investigation is not None
        assert second.investigation.case_id == case_id
        assert len(second.investigation.open_evidence_needs) == 2
        assert any(
            item.question == "Now verify the remaining primary-source gap."
            and item.required_source_roles == ["primary"]
            and item.priority == 75
            for item in second.investigation.open_evidence_needs
        )

        async with factory() as session:
            assert int(
                await session.scalar(select(func.count()).select_from(InvestigationCaseModel)) or 0
            ) == 1
            assert int(
                await session.scalar(select(func.count()).select_from(EvidenceNeedModel)) or 0
            ) == 2
            runs = list(
                await session.scalars(
                    select(TaskRunModel)
                    .where(TaskRunModel.case_id == case_id)
                    .order_by(TaskRunModel.created_at)
                )
            )
            assert [run.status for run in runs] == ["completed", "queued"]
            turns = list(
                await session.scalars(
                    select(QuestionSessionTurnModel)
                    .where(QuestionSessionTurnModel.session_id == first.session_id)
                    .order_by(QuestionSessionTurnModel.turn_index)
                )
            )
            assert [turn.investigation_ref for turn in turns] == [
                f"case:{case_id}",
                f"case:{case_id}",
            ]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_identical_retrieve_followup_reuses_prior_chunk_results() -> None:
    engine, factory = await _factory()
    retrieval = _ReusableFixtureRetrieval()
    response = DecisionPlannerResponse(
        action=FinalDecisionProposal(
            conclusions=[
                DecisionConclusion(
                    statement=PROPOSITION,
                    type=ConclusionType.FACT,
                    evidence_refs=[f"evidence:{EVIDENCE_ID}"],
                )
            ],
            answer_payload={"score": 9.8},
            stop_reason="evidence_sufficient",
        )
    )
    question = f"Retrieve supporting context for the CVSS score of {CVE}."
    try:
        async with factory() as session:
            first = await _use_case(_Provider(response), retrieval=retrieval).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-reuse-1",
                    question=question,
                    cve_id=CVE,
                    task_kind=TaskKind.RETRIEVE,
                ),
            )
        async with factory() as session:
            second = await _use_case(_Provider(response), retrieval=retrieval).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-reuse-2",
                    session_id=first.session_id,
                    question=question,
                    task_kind=TaskKind.RETRIEVE,
                ),
            )

        assert first.mode == "completed" and second.mode == "completed"
        assert second.turn_index == 2
        assert retrieval.search_calls == 1
        assert retrieval.replay_calls == 1

        async with factory() as session:
            invocations = list(
                await session.scalars(
                    select(RetrievalInvocationModel).order_by(
                        RetrievalInvocationModel.product_turn_index
                    )
                )
            )
            assert [item.disposition for item in invocations] == ["executed", "reused"]
            assert invocations[1].reuse_of_invocation_id == invocations[0].invocation_id
            assert invocations[0].request_digest == invocations[1].request_digest
            assert invocations[0].result_refs == invocations[1].result_refs

            runs = list(
                await session.scalars(
                    select(TaskRunModel)
                    .where(TaskRunModel.role_id == "DecisionRole")
                    .order_by(TaskRunModel.created_at)
                )
            )
            contexts = [
                await session.get(ContextManifestVersionModel, run.context_manifest_version_id)
                for run in runs
            ]
            assert all(context is not None for context in contexts)
            assert contexts[0] is not None and contexts[1] is not None
            assert contexts[0].manifest_json["retrieval_invocation_refs"] == [
                f"retrieval-invocation:{invocations[0].invocation_id}"
            ]
            assert contexts[1].manifest_json["retrieval_invocation_refs"] == [
                f"retrieval-invocation:{invocations[1].invocation_id}"
            ]
            trace = await load_product_question_session_trace(session, first.session_id)
            assert trace.turns[0].retrieval_refs == invocations[0].result_refs
            assert trace.turns[1].retrieval_refs == invocations[1].result_refs
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", [
    "same_source", "same_bound_source", "new_target", "missing", "stale", "ambiguous",
])
async def test_same_source_followup_recovers_cited_material_after_unbound_turn(boundary) -> None:
    engine, factory = await _factory()
    refs = ["document-chunk:followup-chunk@followup-r1", "document-chunk:other-chunk@other-r1"]

    class FirstTurnRetrieval(LexicalRetrievalOperator):
        calls = 0

        async def search(self, session, *, query, limit=20, source_ids=None):
            self.calls += 1
            return await self.by_chunk_refs(session, refs=refs) if self.calls == 1 else []

    retrieval = FirstTurnRetrieval()
    cited = refs if boundary == "ambiguous" else refs[:1]
    response = DecisionPlannerResponse(action=FinalDecisionProposal(
        conclusions=[DecisionConclusion(
            statement="The report does not establish the requested relation.",
            type=ConclusionType.INFERENCE, evidence_refs=cited,
        )], answer_payload={"analysis": "bounded source analysis"},
        stop_reason="evidence_sufficient",
    ))
    try:
        async with factory() as session, session.begin():
            for prefix, object_id in [("followup", DOCUMENT_ID), ("other", PRODUCT_ID)]:
                session.add(DocumentModel(
                    document_id=f"{prefix}-document", object_id=object_id, source_id="vendor-test",
                    external_object_id=prefix, canonical_url=f"https://vendor.example/{prefix}",
                    created_at=NOW,
                ))
                session.add(DocumentRevisionModel(
                    document_revision_id=f"{prefix}-r1", document_id=f"{prefix}-document",
                    observation_id="question-observation", title="Research report",
                    content_hash=prefix, parser_name=prefix, parser_version="1", created_at=NOW,
                ))
                session.add(DocumentChunkModel(
                    chunk_id=f"{prefix}-chunk", document_revision_id=f"{prefix}-r1", ordinal=0,
                    text="The report does not establish the requested relation.",
                    locator={"section": "analysis"}, content_hash=prefix, chunker_version="1",
                ))
        async with factory() as session:
            first = await _use_case(_Provider(response), retrieval=retrieval).execute(
                session, AskQuestionCommand(principal="user:test", request_id="cited-first",
                    question="请说明研究报告中的观点，并保留引用。"),  # noqa: RUF001
            )
        assert first.decision is not None and first.decision.stop_reason == "evidence_sufficient"
        missing = _Provider(DecisionPlannerResponse(action=ContinuationProposal(
            purpose="missing_source", proposition_or_question="Which report was referenced?",
            reason="The current turn contains no source material.",
        )))
        async with factory() as session:
            failed = await _use_case(missing, retrieval=retrieval).execute(
                session, AskQuestionCommand(principal="user:test", request_id="cited-unbound",
                    session_id=first.session_id, question="请补充说明。"),
            )
        assert failed.decision is not None
        assert failed.decision.stop_reason == "no_bound_investigation_target"
        async with factory() as session, session.begin():
            if boundary == "missing":
                chunk = await session.get(DocumentChunkModel, "followup-chunk")
                await session.delete(chunk)
            if boundary == "stale":
                session.add(DocumentRevisionModel(
                    document_revision_id="followup-r2", document_id="followup-document",
                    observation_id="question-observation", title="Changed research report",
                    content_hash="changed", parser_name="followup", parser_version="2",
                    created_at=NOW + timedelta(seconds=1),
                ))
        provider = _Provider(response)
        async with factory() as session:
            third = await _use_case(provider, retrieval=retrieval).execute(
                session, AskQuestionCommand(principal="user:test", request_id="cited-followup",
                    session_id=first.session_id,
                    object_id=OBJECT_ID if boundary == "new_target" else None,
                    question=(
                        "请继续分析这同一篇研究报告：区分其中观点和推断，"  # noqa: RUF001
                        "并说明尚不能判断什么。请保留引用。"
                    )),
            )
        assert third.session_id == first.session_id and third.turn_index == 3
        assert third.decision is not None
        if boundary == "same_bound_source":
            async with factory() as session:
                fourth = await _use_case(provider, retrieval=retrieval).execute(
                    session, AskQuestionCommand(
                        principal="user:test", request_id="cited-bound-followup",
                        session_id=first.session_id, question="请继续说明这篇研究报告的判断边界。",
                    ),
                )
            assert fourth.turn_index == 4 and fourth.decision is not None
            assert fourth.decision.stop_reason == "evidence_sufficient"
        if boundary in {"same_source", "same_bound_source"}:
            assert third.decision.stop_reason == "evidence_sufficient"
            state = provider.requests[0].data["investigation_state"]
            assert isinstance(state, dict)
            assert state["targets"] == [DOCUMENT_ID]
            tentative = state["tentative"]
            assert isinstance(tentative, list)
            assert len(tentative) == 1 and isinstance(tentative[0], dict)
            assert tentative[0]["evidence_refs"] == refs[:1]
            assert retrieval.calls == 2
            async with factory() as session:
                invocation = await session.scalar(select(RetrievalInvocationModel).where(
                    RetrievalInvocationModel.product_session_id == first.session_id,
                    RetrievalInvocationModel.product_turn_index == 3,
                ))
                assert invocation is not None and invocation.result_refs == refs[:1]
                assert invocation.operator == "document_chunk_refs"
        else:
            assert third.decision.stop_reason == "evidence_validation_failed"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_followup_question_carries_target_and_non_evidence_session_history() -> None:
    engine, factory = await _factory()
    first_provider = _Provider(
        DecisionPlannerResponse(
            action=FinalDecisionProposal(
                conclusions=[
                    DecisionConclusion(
                        statement=PROPOSITION,
                        type=ConclusionType.FACT,
                        evidence_refs=[f"evidence:{EVIDENCE_ID}"],
                    )
                ],
                answer_payload={"score": 9.8},
                stop_reason="evidence_sufficient",
            )
        )
    )
    second_provider = _Provider(
        DecisionPlannerResponse(
            action=FinalDecisionProposal(
                conclusions=[
                    DecisionConclusion(
                        statement=PROPOSITION,
                        type=ConclusionType.FACT,
                        evidence_refs=[f"evidence:{EVIDENCE_ID}"],
                    )
                ],
                answer_payload={"score": 9.8, "followup": True},
                stop_reason="evidence_sufficient",
            )
        )
    )
    try:
        async with factory() as session:
            first = await _use_case(first_provider).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-session-1",
                    question=f"What is the CVSS score for {CVE}?",
                    cve_id=CVE,
                    task_kind=TaskKind.LOOKUP,
                ),
            )
        assert first.mode == "completed"
        assert first.turn_index == 1

        async with factory() as session:
            second = await _use_case(second_provider).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-session-2",
                    session_id=first.session_id,
                    question="What about that same vulnerability?",
                    task_kind=TaskKind.LOOKUP,
                ),
            )
        assert second.mode == "completed"
        assert second.session_id == first.session_id
        assert second.turn_index == 2

        request = second_provider.requests[0]
        state_payload = request.data["investigation_state"]
        history_payload = request.data["session_context"]
        assert isinstance(state_payload, dict)
        assert isinstance(history_payload, list)
        assert state_payload["targets"] == [OBJECT_ID]
        assert len(history_payload) == 1
        first_turn = history_payload[0]
        assert isinstance(first_turn, dict)
        assert first_turn["user_input"] == f"What is the CVSS score for {CVE}?"
        outcome = first_turn["outcome"]
        assert isinstance(outcome, dict)
        assert outcome["answer"] == {"score": 9.8}
        assert request.metadata["product_session_id"] == first.session_id
        assert request.metadata["product_turn_index"] == 2

        async with factory() as session:
            stored_session = await session.get(QuestionSessionModel, first.session_id)
            turns = list(
                await session.scalars(
                    select(QuestionSessionTurnModel)
                    .where(QuestionSessionTurnModel.session_id == first.session_id)
                    .order_by(QuestionSessionTurnModel.turn_index)
                )
            )
            runs = list(
                await session.scalars(
                    select(TaskRunModel)
                    .where(TaskRunModel.role_id == "DecisionRole")
                    .order_by(TaskRunModel.created_at)
                )
            )
            assert stored_session is not None
            assert stored_session.principal == "user:test"
            assert [turn.turn_index for turn in turns] == [1, 2]
            assert [turn.target_object_ids for turn in turns] == [[OBJECT_ID], [OBJECT_ID]]
            assert all(turn.decision_ref is not None for turn in turns)
            assert len(runs) == 2
            first_context = await session.get(
                ContextManifestVersionModel,
                runs[0].context_manifest_version_id,
            )
            second_context = await session.get(
                ContextManifestVersionModel,
                runs[1].context_manifest_version_id,
            )
            assert first_context is not None and second_context is not None
            assert second_context.parent_context_id == first_context.context_id
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_question_session_rejects_cross_principal_followup() -> None:
    engine, factory = await _factory()
    provider = _Provider(
        DecisionPlannerResponse(
            action=FinalDecisionProposal(
                conclusions=[
                    DecisionConclusion(
                        statement=PROPOSITION,
                        type=ConclusionType.FACT,
                        evidence_refs=[f"evidence:{EVIDENCE_ID}"],
                    )
                ],
                answer_payload={"score": 9.8},
                stop_reason="evidence_sufficient",
            )
        )
    )
    try:
        async with factory() as session:
            first = await _use_case(provider).execute(
                session,
                AskQuestionCommand(
                    principal="user:owner",
                    request_id="question-session-owner",
                    question=f"What is the CVSS score for {CVE}?",
                    cve_id=CVE,
                ),
            )
        async with factory() as session:
            with pytest.raises(PermissionDeniedError, match="belongs to another principal"):
                await _use_case(provider).execute(
                    session,
                    AskQuestionCommand(
                        principal="user:other",
                        request_id="question-session-other",
                        session_id=first.session_id,
                        question="Follow up on that result",
                        task_kind=TaskKind.LOOKUP,
                    ),
                )
    finally:
        await engine.dispose()


def test_chat_intent_keeps_natural_question_and_extracts_stable_identifiers() -> None:
    assert infer_question_route("你知道Huggingface事件吗", cve_id=None, object_id=None) == (
        TaskKind.RETRIEVE, None,
    )
    assert lexical_queries("你知道Huggingface事件吗") == ["你知道Huggingface事件吗", "Huggingface"]
    assert infer_question_route(f"{CVE} 影响哪个版本?", cve_id=None, object_id=None) == (
        TaskKind.RETRIEVE, CVE,
    )
    assert "多个" in unbound_target_message("这件事是什么", ambiguous=True)
    assert needs_semantic_query("比较两个事件的攻击入口")
    assert not needs_semantic_query("你知道Huggingface事件吗")


@pytest.mark.asyncio
async def test_natural_chat_falls_back_to_named_term_and_escalates_with_trace() -> None:
    class SelectiveRetrieval(_FixtureRetrieval):
        def __init__(self) -> None:
            self.queries: list[str] = []

        async def search(self, session, *, query: str, limit: int = 20, source_ids=None):
            self.queries.append(query)
            return []

        async def search_compact_name(self, session, *, query: str, limit: int = 20):
            self.queries.append(f"compact:{query}")
            return await super().search(session, query=query, limit=limit)

    engine, factory = await _factory()
    retrieval = SelectiveRetrieval()
    provider = _Provider(DecisionPlannerResponse(action=ContinuationProposal(
        proposition_or_question="Verify the event against a primary source",
        purpose="verify_retrieved_document",
        target_objects=[DOCUMENT_ID],
        reason="the retrieved passage needs primary confirmation",
    )))
    try:
        async with factory() as session:
            result = await _use_case(provider, retrieval=retrieval).execute(
                session,
                AskQuestionCommand(
                    principal="user:test", request_id="natural-chat-fallback-1",
                    question="你知道Huggingface事件吗",
                ),
            )
        assert result.mode == "accepted"
        assert result.investigation is not None
        assert result.investigation.target_object_ids == [DOCUMENT_ID]
        assert retrieval.queries == ["你知道Huggingface事件吗", "compact:Huggingface"]
        async with factory() as session:
            invocations = list(await session.scalars(select(RetrievalInvocationModel)))
            assert len(invocations) == 2
            turn = await session.scalar(select(QuestionSessionTurnModel))
            assert turn is not None and turn.task_kind == "retrieve"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_natural_chat_without_any_target_returns_clear_unknown() -> None:
    class NoResultsRetrieval(LexicalRetrievalOperator):
        async def search(self, session, *, query: str, limit: int = 20, source_ids=None):
            return []

        async def search_compact_name(self, session, *, query: str, limit: int = 20):
            return []

    engine, factory = await _factory()
    provider = _Provider(DecisionPlannerResponse(action=ContinuationProposal(
        proposition_or_question="Find a source for the event",
        purpose="find_missing_event",
        target_objects=[],
        reason="No bounded source is available",
    )))
    try:
        async with factory() as session:
            result = await _use_case(provider, retrieval=NoResultsRetrieval()).execute(
                session,
                AskQuestionCommand(
                    principal="user:test", request_id="natural-chat-empty-1",
                    question="你知道不存在的事件吗",
                ),
            )
        assert result.mode == "completed"
        assert result.decision is not None
        assert result.decision.answer == {"status": "insufficient_evidence"}
        assert result.decision.report_paragraphs[0].evidence_refs == []
        assert "没有找到可继续调查的对象" in result.decision.report_paragraphs[0].text
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_general_fix_verification_question_answers_method_without_target() -> None:
    class UnexpectedRetrieval(LexicalRetrievalOperator):
        async def search(self, session, *, query: str, limit: int = 20, source_ids=None):
            raise AssertionError("general method question should not search for a case")

    question = "评估一个漏洞是否已经修复时，应核对哪些版本、补丁和证据？"  # noqa: RUF001
    assert is_general_methodology_question(question)
    assert not is_general_methodology_question("如何验证 vLLM 0.9.0 的漏洞修复?")
    assert not is_general_methodology_question("如何验证 CVE-2026-51515 的修复?")
    provider = _Provider(DecisionPlannerResponse(action=FinalDecisionProposal(
        conclusions=[DecisionConclusion(
            statement="先确认受影响与已修复版本的准确范围。",
            type=ConclusionType.RECOMMENDATION,
        )],
        answer_payload={"response_type": "methodology"},
        report_paragraphs=[DecisionReportParagraph(
            text="先对照原始公告确认受影响版本和修复版本, 再核对补丁是否进入对应分支。"
        )],
        stop_reason="methodology_guidance",
    )))
    engine, factory = await _factory()
    try:
        async with factory() as session:
            result = await _use_case(provider, retrieval=UnexpectedRetrieval()).execute(
                session,
                AskQuestionCommand(
                    principal="user:test", request_id="general-fix-method-1", question=question,
                ),
            )
        assert result.mode == "completed"
        assert result.decision is not None
        assert result.decision.answer == {"response_type": "methodology"}
        assert "修复版本" in result.decision.report_paragraphs[0].text
        assert result.decision.citations == []
        assert provider.requests[0].data["methodology_mode"] is True
        assert "without requesting a target" in provider.requests[0].system_instruction
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_complex_chat_compiles_model_query_intent_into_audited_retrievals() -> None:
    class QueryPlanner:
        name = "fixture-query-planner"
        version = "v1"

        def __init__(self) -> None:
            self.requests: list[StructuredModelRequest] = []

        async def generate_structured(self, request, response_model):
            assert response_model is QueryIntent
            self.requests.append(request)
            return QueryIntent(
                original_text=request.data["question"],
                targets=["Hugging Face", "Bitget"],
                comparison_dimensions=["attack entry"],
                candidate_subquestions=["How did each incident begin?"],
                search_phrases=["Hugging Face Incident", "Bitget Incident"],
            )

    class RecordingRetrieval(_FixtureRetrieval):
        def __init__(self) -> None:
            self.queries: list[str] = []

        async def search(self, session, *, query: str, limit: int = 20, source_ids=None):
            self.queries.append(query)
            return await super().search(session, query=query, limit=limit, source_ids=source_ids)

    engine, factory = await _factory()
    planner = QueryPlanner()
    retrieval = RecordingRetrieval()
    provider = _Provider(DecisionPlannerResponse(action=ContinuationProposal(
        proposition_or_question="Check the reported attack entry",
        purpose="verify_compared_incidents",
        target_objects=[DOCUMENT_ID],
        reason="the passages need primary confirmation",
    )))
    try:
        async with factory() as session:
            result = await _use_case(
                provider, retrieval=retrieval,
                query_planner_provider=RecordedModelProvider(factory, planner),
            ).execute(session, AskQuestionCommand(
                principal="user:test", request_id="complex-chat-plan-1",
                question="比较 Hugging Face 与 Bitget 事件的攻击入口",
            ))
        assert result.mode == "accepted"
        assert retrieval.queries == ["Hugging Face", "Bitget"]
        assert planner.requests[0].metadata["model_purpose"] == "product.query_intent"
        async with factory() as session:
            run = await session.scalar(
                select(TaskRunModel).where(TaskRunModel.role_id == "DecisionRole")
            )
            assert run is not None
            context = await session.get(
                ContextManifestVersionModel, run.context_manifest_version_id,
            )
            assert context is not None
            assert context.manifest_json["query_intent"]["comparison_dimensions"] == [
                "attack entry",
            ]
            assert context.manifest_json["query_intent"]["compiled_queries"] == [
                "Hugging Face", "Bitget",
            ]
            assert len(context.manifest_json["retrieval_invocation_refs"]) == 2
            assert context.manifest_json["query_intent_model_ref"].startswith("model-request:")
            detail = await get_agent_task_detail(session, run.run_id, principal="user:test")
            assert detail is not None
            assert [attempt.purpose for attempt in detail.model_attempts] == [
                "product.query_intent",
            ]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_targetless_retrieve_continuation_binds_retrieved_document_target() -> None:
    engine, factory = await _factory()
    provider = _Provider(
        DecisionPlannerResponse(
            action=ContinuationProposal(
                proposition_or_question="Which primary source can verify the missing relation?",
                purpose="verify_retrieved_document",
                target_objects=[DOCUMENT_ID],
                preferred_source_roles=["primary"],
                evidence_contract=EvidenceNeedContract(required_source_roles=["primary"]),
                priority=70,
                reason="retrieved passage is insufficient for a confirmed answer",
            )
        )
    )
    try:
        async with factory() as session:
            result = await _use_case(
                provider,
                retrieval=_FixtureRetrieval(),
            ).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-retrieve-escalate-1",
                    question="What does the research note establish about the fix?",
                    task_kind=TaskKind.RETRIEVE,
                ),
            )
        assert result.mode == "accepted"
        assert result.execution_profile == "INVESTIGATE"
        assert result.investigation is not None
        assert result.investigation.target_object_ids == [DOCUMENT_ID]

        state_payload = provider.requests[0].data["investigation_state"]
        assert isinstance(state_payload, dict)
        assert state_payload["targets"] == [DOCUMENT_ID]
        async with factory() as session:
            need = await session.get(
                EvidenceNeedModel,
                result.investigation.open_evidence_needs[0].need_id,
            )
            assert need is not None
            assert need.target_objects == [DOCUMENT_ID]
            assert need.proposition_or_question == (
                "What does the research note establish about the fix?"
            )
            assert need.purpose == "verify_retrieved_answer"
            assert need.evidence_contract["required_source_roles"] == []
            runs = list(
                await session.scalars(select(TaskRunModel).order_by(TaskRunModel.created_at))
            )
            assert len(runs) == 2
            assert runs[0].role_id == "DecisionRole"
            assert runs[0].status == "completed"
            assert runs[1].role_id == "InvestigationRole"
            assert runs[1].status == "queued"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_comparison_continuation_keeps_both_canonical_targets() -> None:
    class TwoTargetRetrieval(_FixtureRetrieval):
        async def search(self, session, *, query: str, limit: int = 20, source_ids=None):
            first = await super().search(
                session, query=query, limit=limit, source_ids=source_ids,
            )
            return [*first, RetrievedCandidate(
                candidate_id="chunk:question-second-chunk",
                candidate_kind=CandidateKind.DOCUMENT_CHUNK,
                object_id=OBJECT_ID,
                document_chunk_id="question-second-chunk",
                source_id="vendor-test",
                revision="document-r1",
                locator={"section": "comparison"},
                payload={"text": "The second target needs an independent check."},
            )]

    engine, factory = await _factory()
    provider = _Provider(DecisionPlannerResponse(action=ContinuationProposal(
        proposition_or_question="Compare both sources with primary evidence",
        purpose="compare_two_targets",
        target_objects=[DOCUMENT_ID, OBJECT_ID],
        reason="both sources need verification",
    )))
    try:
        async with factory() as session:
            result = await _use_case(provider, retrieval=TwoTargetRetrieval()).execute(
                session, AskQuestionCommand(
                    principal="user:test", request_id="comparison-two-targets-1",
                    question="Compare both reported events", task_kind=TaskKind.RETRIEVE,
                ),
            )
        assert result.mode == "accepted"
        assert result.investigation is not None
        assert result.investigation.target_object_ids == [DOCUMENT_ID, OBJECT_ID]
        async with factory() as session:
            need = await session.get(
                EvidenceNeedModel, result.investigation.open_evidence_needs[0].need_id,
            )
            assert need is not None and need.target_objects == [DOCUMENT_ID, OBJECT_ID]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_targetless_retrieve_continuation_rejects_target_escape() -> None:
    engine, factory = await _factory()
    provider = _Provider(
        DecisionPlannerResponse(
            action=ContinuationProposal(
                proposition_or_question="Fetch another object",
                purpose="escape_attempt",
                target_objects=[OBJECT_ID],
                reason="try a target outside bounded retrieval results",
            )
        )
    )
    try:
        async with factory() as session:
            with pytest.raises(ValueError, match="target_objects escape M4 state"):
                await _use_case(provider, retrieval=_FixtureRetrieval()).execute(
                    session,
                    AskQuestionCommand(
                        principal="user:test",
                        request_id="question-retrieve-escape-1",
                        question="Find evidence about the research note",
                        task_kind=TaskKind.RETRIEVE,
                    ),
                )
        async with factory() as session:
            assert int(
                await session.scalar(select(func.count()).select_from(InvestigationCaseModel)) or 0
            ) == 0
            run = await session.scalar(select(TaskRunModel))
            assert run is not None
            assert run.status == "failed"
            assert run.stop_reason == "question_reasoning_failed"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_targetless_retrieve_continuation_binds_single_found_target() -> None:
    engine, factory = await _factory()
    provider = _Provider(
        DecisionPlannerResponse(
            action=ContinuationProposal(
                proposition_or_question="Need more evidence",
                purpose="missing_target_selection",
                target_objects=[],
                reason="no durable target was selected",
            )
        )
    )
    try:
        async with factory() as session:
            result = await _use_case(provider, retrieval=_FixtureRetrieval()).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-retrieve-blocked-1",
                    question="Find more evidence about the research note",
                    task_kind=TaskKind.RETRIEVE,
                ),
            )
        assert result.mode == "accepted"
        assert result.investigation is not None
        assert result.investigation.target_object_ids == [DOCUMENT_ID]
        async with factory() as session:
            assert int(
                await session.scalar(select(func.count()).select_from(InvestigationCaseModel)) or 0
            ) == 1
            run = await session.scalar(select(TaskRunModel))
            execution = await session.scalar(select(ExecutionRunModel))
            assert run is not None and run.status == "completed"
            assert execution is not None and execution.status == "completed"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_lookup_expands_bounded_development_graph_to_second_hop() -> None:
    engine, factory = await _factory()
    first_relation_id = "question-dev-reference-relation"
    first_evidence_id = "question-dev-reference-evidence"
    second_relation_id = "question-merged-as-relation"
    second_evidence_id = "question-merged-as-evidence"
    pr_id = "question-pr-object"
    commit_id = "question-commit-object"
    pr_key = "github:vllm-project/vllm:pull:43426"
    commit_key = "git:commit:2b94d1c0caf69d4108d720986f4e792960b02cf7"
    first_fact = render_relation_fact(
        f"cve:{CVE}",
        "references-development-object",
        pr_key,
        qualifier={
            "reference_url": "https://github.com/vllm-project/vllm/pull/43426",
            "reference_kind": "pull_request",
        },
        target_properties={"number": 43426},
    )
    second_fact = render_relation_fact(
        pr_key,
        "merged-as",
        commit_key,
        qualifier={},
        target_properties={"sha": "2b94d1c0caf69d4108d720986f4e792960b02cf7"},
    )
    provider = _Provider(
        DecisionPlannerResponse(
            action=FinalDecisionProposal(
                conclusions=[
                    DecisionConclusion(
                        statement=second_fact,
                        type=ConclusionType.FACT,
                        evidence_refs=[f"evidence:{second_evidence_id}"],
                    )
                ],
                answer_payload={"merge_commit": commit_key},
                stop_reason="evidence_sufficient",
            )
        )
    )
    try:
        async with factory() as session, session.begin():
            revision = int(
                await session.scalar(select(func.max(KnowledgeRevisionModel.revision))) or 1
            )
            session.add_all(
                [
                    ObjectModel(
                        object_id=pr_id,
                        object_type="PullRequest",
                        canonical_key=pr_key,
                        properties={"number": 43426},
                        created_revision=revision,
                    ),
                    ObjectModel(
                        object_id=commit_id,
                        object_type="Commit",
                        canonical_key=commit_key,
                        properties={"sha": commit_key.removeprefix("git:commit:")},
                        created_revision=revision,
                    ),
                    RelationModel(
                        relation_id=first_relation_id,
                        source_object_id=OBJECT_ID,
                        relation_type="references-development-object",
                        target_object_id=pr_id,
                        qualifier={
                            "reference_url": (
                                "https://github.com/vllm-project/vllm/pull/43426"
                            ),
                            "reference_kind": "pull_request",
                        },
                        origin="deterministic_derived",
                        lifecycle="accepted",
                        created_revision=revision,
                    ),
                    RelationModel(
                        relation_id=second_relation_id,
                        source_object_id=pr_id,
                        relation_type="merged-as",
                        target_object_id=commit_id,
                        qualifier={},
                        origin="source_asserted",
                        lifecycle="accepted",
                        created_revision=revision,
                    ),
                    EvidenceLinkModel(
                        evidence_link_id=first_evidence_id,
                        target_kind="relation",
                        target_id=first_relation_id,
                        observation_id="question-observation",
                        artifact_id=None,
                        locator={"field": "references"},
                        locator_hash="dev-reference-locator",
                    ),
                    EvidenceLinkModel(
                        evidence_link_id=second_evidence_id,
                        target_kind="relation",
                        target_id=second_relation_id,
                        observation_id="question-observation",
                        artifact_id=None,
                        locator={"field": "merge_commit_sha"},
                        locator_hash="merged-as-locator",
                    ),
                ]
            )

        async with factory() as session:
            result = await _use_case(provider).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-depth2-1",
                    question=f"Which commit was the referenced fix PR for {CVE} merged as?",
                    cve_id=CVE,
                    task_kind=TaskKind.LOOKUP,
                ),
            )
        assert result.mode == "completed"
        assert result.decision is not None
        assert result.decision.answer == {"merge_commit": commit_key}
        state_payload = provider.requests[0].data["investigation_state"]
        assert first_fact in str(state_payload)
        assert second_fact in str(state_payload)

        async with factory() as session:
            run = await session.scalar(
                select(TaskRunModel).where(
                    TaskRunModel.run_id == provider.requests[0].metadata["task_run_id"]
                )
            )
            assert run is not None
            context = await session.get(
                ContextManifestVersionModel,
                run.context_manifest_version_id,
            )
            assert context is not None
            assert f"relation:{first_relation_id}" in context.manifest_json["relation_refs"]
            assert f"relation:{second_relation_id}" in context.manifest_json["relation_refs"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_lookup_relation_context_preserves_compact_applicability_semantics() -> None:
    engine, factory = await _factory()
    provider = _Provider(
        DecisionPlannerResponse(
            action=FinalDecisionProposal(
                conclusions=[
                    DecisionConclusion(
                        statement=RELATION_PROPOSITION,
                        type=ConclusionType.FACT,
                        evidence_refs=[f"evidence:{RELATION_EVIDENCE_ID}"],
                    )
                ],
                answer_payload={"status": "fixed", "product": "test-product:1.2.3"},
                stop_reason="evidence_sufficient",
            )
        )
    )
    try:
        async with factory() as session:
            result = await _use_case(provider).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-relation-1",
                    question=f"What is the applicability status for {CVE}?",
                    cve_id=CVE,
                    task_kind=TaskKind.LOOKUP,
                ),
            )
        assert result.mode == "completed"
        assert result.decision is not None
        assert result.decision.citations[0].evidence_ref == (
            f"evidence:{RELATION_EVIDENCE_ID}"
        )
        state_payload = provider.requests[0].data["investigation_state"]
        assert RELATION_PROPOSITION in str(state_payload)
        assert "fixed" in RELATION_PROPOSITION
        assert "test-product 1.2.3" in RELATION_PROPOSITION
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_lookup_continuation_escalates_to_durable_investigation() -> None:
    engine, factory = await _factory()
    provider = _Provider(
        DecisionPlannerResponse(
            action=ContinuationProposal(
                proposition_or_question="Which primary advisory confirms the fixed release?",
                purpose="verify_fix_release",
                target_objects=[OBJECT_ID],
                preferred_source_roles=["primary"],
                evidence_contract=EvidenceNeedContract(required_source_roles=["primary"]),
                priority=80,
                reason="current evidence does not establish a fixed release",
            )
        )
    )
    try:
        async with factory() as session:
            result = await _use_case(provider).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="question-escalate-1",
                    question=f"Which version fixes {CVE}?",
                    cve_id=CVE,
                    task_kind=TaskKind.LOOKUP,
                ),
            )
            assert result.mode == "accepted"
            assert result.execution_profile == "INVESTIGATE"
            assert result.investigation is not None
            assert result.investigation.status == "active"
            assert result.investigation.open_evidence_needs[0].purpose == "verify_fix_release"
            assert result.investigation.open_evidence_needs[0].priority == 80
            assert result.investigation.open_evidence_needs[0].required_source_roles == ["primary"]

        async with factory() as session:
            runs = list(
                await session.scalars(select(TaskRunModel).order_by(TaskRunModel.created_at))
            )
            assert len(runs) == 2
            assert runs[0].role_id == "DecisionRole"
            assert runs[0].status == "completed"
            assert runs[0].stop_reason == "escalated_to_investigation"
            assert runs[1].role_id == "InvestigationRole"
            assert runs[1].status == "queued"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_question_runtime_terminates_failed_model_attempt() -> None:
    engine, factory = await _factory()
    try:
        async with factory() as session:
            with pytest.raises(RuntimeError, match="provider failed"):
                await _use_case(_FailingProvider()).execute(
                    session,
                    AskQuestionCommand(
                        principal="user:test",
                        request_id="question-failure-1",
                        question=f"Explain the severity and affected scope of {CVE}.",
                        cve_id=CVE,
                    ),
                )
        async with factory() as session:
            run = await session.scalar(select(TaskRunModel))
            execution = await session.scalar(select(ExecutionRunModel))
            assert run is not None and run.status == "failed"
            assert run.stop_reason == "question_reasoning_failed"
            assert execution is not None and execution.status == "failed"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_question_timeout_returns_retryable_problem_after_terminating_runtime() -> None:
    from unittest.mock import AsyncMock

    from apps.application.errors import DeadlineExceededError

    retrieval = AsyncMock(spec=LexicalRetrievalOperator)
    retrieval.search.return_value = []
    retrieval.search_compact_name.return_value = []

    class TimedOutProvider:
        name = 'timeout-fixture'
        version = '1'

        async def generate_structured(self, request, response_model):
            raise TimeoutError('logical deadline exhausted')

    engine, factory = await _factory()
    try:
        async with factory() as session:
            with pytest.raises(DeadlineExceededError) as failure:
                await _use_case(TimedOutProvider(), retrieval=retrieval).execute(
                    session,
                    AskQuestionCommand(
                        principal="user:test",
                        request_id="question-timeout",
                        question="Unmatched fixture quux90347",
                        task_kind=TaskKind.RETRIEVE,
                    ),
                )
            assert failure.value.retryable
            assert failure.value.context['timeout_seconds'] == 5
        async with factory() as session:
            run = await session.scalar(select(TaskRunModel))
            execution = await session.scalar(select(ExecutionRunModel))
            assert run.status == 'failed'
            assert run.stop_reason == 'question_deadline_exceeded'
            assert execution.status == 'failed'
    finally:
        await engine.dispose()


@pytest.mark.parametrize('question,scoped,expected', [
    (
        '调查 vllm-project/vllm 的关联证据、冲突、未知与外部上下文。',
        True, TaskKind.INVESTIGATE_RELATION,
    ),
    ('请深入调查这个项目的安全风险和关联证据', True, TaskKind.INVESTIGATE_RELATION),
    (
        'Please investigate the repository and its security context.',
        True, TaskKind.INVESTIGATE_RELATION,
    ),
    ('不要调查，只告诉我这个仓库的许可证', True, TaskKind.LOOKUP),  # noqa: RUF001
    ('这份调查报告的发布日期是什么？', True, TaskKind.LOOKUP),  # noqa: RUF001
    ('What does this investigation report say?', True, TaskKind.LOOKUP),
    ('调查 Hugging Face 事件', False, TaskKind.RETRIEVE),
])
def test_scoped_investigation_intent_is_not_downgraded_to_metadata_lookup(
    question: str, scoped: bool, expected: TaskKind,
) -> None:
    kind, _ = infer_question_route(
        question, cve_id=None, object_id=DOCUMENT_ID if scoped else None,
    )
    assert kind is expected


@pytest.mark.asyncio
async def test_dossier_investigate_starts_real_case_with_the_full_question() -> None:
    engine, factory = await _factory()
    question = '调查 vllm-project/vllm 的关联证据、冲突、未知与外部上下文。'
    provider = _Provider(DecisionPlannerResponse(action=FinalDecisionProposal(
        answer_payload={'license': 'Apache-2.0'}, stop_reason='evidence_sufficient',
    )))
    try:
        async with factory() as session:
            result = await _use_case(provider).execute(session, AskQuestionCommand(
                principal='user:test', request_id='repository-investigation-intent',
                question=question, object_id=DOCUMENT_ID,
            ))
        assert result.mode == 'accepted'
        assert result.execution_profile == 'INVESTIGATE'
        assert result.decision is None
        assert result.investigation is not None
        assert result.investigation.goal == question
        assert result.investigation.open_evidence_needs[0].question == question
        assert provider.requests == []
        async with factory() as session:
            turn = await session.scalar(select(QuestionSessionTurnModel))
            assert turn is not None and turn.task_kind == 'investigate_relation'
            assert turn.investigation_ref == f'case:{result.investigation.case_id}'
            run = await session.scalar(select(TaskRunModel))
            assert run is not None and run.role_id == 'InvestigationRole'
        await _complete_investigation_episode(factory, result.investigation.case_id)
        async with factory() as session:
            followup = await _use_case(provider).execute(session, AskQuestionCommand(
                principal='user:test', request_id='repository-investigation-followup',
                session_id=result.session_id, question='继续调查其外部安全上下文',
            ))
        assert followup.mode == 'accepted'
        assert followup.investigation is not None
        assert followup.investigation.case_id == result.investigation.case_id
        assert followup.turn_index == 2
        assert provider.requests == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_natural_followup_can_repeat_case_cve_but_cannot_change_it() -> None:
    engine, factory = await _factory()
    try:
        async with factory() as session:
            first = await _use_case(None).execute(session, AskQuestionCommand(
                principal="user:test", request_id="cve-intent-first",
                question=f"调查 {CVE} 的修复情况",
            ))
        assert first.investigation is not None
        await _complete_investigation_episode(factory, first.investigation.case_id)
        async with factory() as session:
            second = await _use_case(None).execute(session, AskQuestionCommand(
                principal="user:test", request_id="cve-intent-followup",
                session_id=first.session_id, question=f"继续调查 {CVE} 的修复版本",
            ))
        assert second.investigation is not None
        assert second.investigation.case_id == first.investigation.case_id
        assert second.turn_index == 2
        await _complete_investigation_episode(factory, first.investigation.case_id)
        async with factory() as session:
            with pytest.raises(LifecycleConflictError, match="cannot rebind"):
                await _use_case(None).execute(session, AskQuestionCommand(
                    principal="user:test", request_id="cve-intent-escape",
                    session_id=first.session_id, question="继续调查 CVE-2026-99999 的修复版本",
                ))
    finally:
        await engine.dispose()

@pytest.mark.asyncio
async def test_public_chat_reads_supported_scalar_with_no_model_or_retrieval() -> None:
    engine, factory = await _factory()
    try:
        async with factory() as session:
            result = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="exact-cvss",
                    question=f"{CVE}的 CVSS 评分是多少？",  # noqa: RUF001
                ),
            )
            assert result.execution_profile == "DIRECT"
            assert result.decision is not None
            assert result.decision.answer["cvss_score"] == 9.8
            assert result.decision.conclusions[0].statement == PROPOSITION
            assert [item.evidence_ref for item in result.decision.citations] == [
                f"evidence:{EVIDENCE_ID}"
            ]
            assert "CVSS 评分为 9.8" in result.decision.report_paragraphs[0].text
            assert (
                await session.scalar(select(func.count()).select_from(RetrievalInvocationModel))
                == 0
            )
            assert (
                await session.scalar(select(func.count()).select_from(InvestigationCaseModel)) == 0
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("question", "expected"), [
    ("什么是 CVSS？", "技术严重性"),  # noqa: RUF001
    ("CVSS 与 EPSS 有什么区别？", "概率"),  # noqa: RUF001
    ("你好，你能做什么？", "查询漏洞评分和来源"),  # noqa: RUF001
])
async def test_general_questions_answer_without_incident_evidence(
    question: str, expected: str
) -> None:
    engine, factory = await _factory()
    try:
        async with factory() as session:
            result = await _use_case(None).execute(session, AskQuestionCommand(
                principal="user:test", request_id="general-help", question=question,
            ))
            assert result.decision is not None
            assert expected in result.decision.report_paragraphs[0].text
            assert result.decision.stop_reason == "methodology_guidance"
            assert result.decision.citations == []
            assert (
                await session.scalar(select(func.count()).select_from(RetrievalInvocationModel))
                == 0
            )
    finally:
        await engine.dispose()

@pytest.mark.asyncio
async def test_session_elaboration_uses_displayed_assistant_and_no_global_search() -> None:
    class NoSearch(_FixtureRetrieval):
        async def search(self, *args, **kwargs):
            raise AssertionError("elaboration of an explanation should not query the corpus")

    engine, factory = await _factory()
    provider = _Provider(DecisionPlannerResponse(action=FinalDecisionProposal(
        answer_payload={"response_type": "methodology"},
        report_paragraphs=[DecisionReportParagraph(text="例如，先查看一条漏洞评分引用，再打开公告核对。")],  # noqa: RUF001
        stop_reason="methodology_guidance",
    )))
    try:
        async with factory() as session:
            first = await _use_case(None).execute(session, AskQuestionCommand(
                principal="user:test", request_id="dialog-first", question="什么是证据链？"))  # noqa: RUF001
            second = await _use_case(provider, retrieval=NoSearch()).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="dialog-example",
                    question="举个例子？",  # noqa: RUF001
                    session_id=first.session_id,
                ),
            )
            assert second.decision.stop_reason == "methodology_guidance"
            assert second.turn_index == 2
            request = provider.requests[0]
            assert len(request.conversation) == 1
            assert request.conversation[0].user_text == "什么是证据链？"  # noqa: RUF001
            assert (
                request.conversation[0].assistant_text == first.decision.report_paragraphs[0].text
            )
            assert request.data["investigation_state"]["targets"] == []
            assert (
                await session.scalar(select(func.count()).select_from(RetrievalInvocationModel))
                == 0
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_correction_and_plural_followup_bind_current_evidence_for_both_subjects() -> None:
    engine, factory = await _factory()
    second_cve = "CVE-2026-51516"
    try:
        async with factory() as session, session.begin():
            revision = await session.scalar(select(func.max(KnowledgeRevisionModel.revision)))
            obj = ObjectModel(object_id="other-qa-vuln", object_type="Vulnerability",
                canonical_key=f"cve:{second_cve}", properties={}, created_revision=revision)
            session.add(obj)
            session.add(ExternalIdentifierModel(external_identifier_id="other-qa-cve-id",
                namespace="cve", value=second_cve, object_id=obj.object_id))
            session.add(ClaimModel(claim_id="other-qa-claim", subject_id=obj.object_id,
                predicate="cvss_score", value=4.2, qualifier={}, origin="source_asserted",
                lifecycle="accepted", created_revision=revision))
            first_link = await session.get(EvidenceLinkModel, EVIDENCE_ID)
            session.add(EvidenceLinkModel(evidence_link_id="other-qa-evidence", target_kind="claim",
                target_id="other-qa-claim", observation_id=first_link.observation_id,
                locator={"field": "other_cvss_score"}, locator_hash="other-qa-locator"))
        provider = _Provider(DecisionPlannerResponse(action=FinalDecisionProposal(
            answer_payload={}, stop_reason="evidence_sufficient")))
        async with factory() as session:
            first = await _use_case(None).execute(session, AskQuestionCommand(principal="user:test",
                request_id="subjects-original", question=f"{CVE} 的 CVSS 评分是多少？"))  # noqa: RUF001
            second = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="subjects-corrected",
                    question=f"改问 {second_cve} 的 CVSS 评分是多少？",  # noqa: RUF001
                    session_id=first.session_id,
                ),
            )
            assert second.decision.answer["cvss_score"] == 4.2
            comparison = await _use_case(provider, retrieval=_FixtureRetrieval()).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="subjects-compare",
                    question="这两个漏洞哪个 CVSS 评分更高？",  # noqa: RUF001
                    session_id=first.session_id,
                ),
            )
            assert comparison.turn_index == 3 and comparison.mode == "completed"
            assert provider.requests == []
            assert comparison.decision.answer["scores"] == {CVE: 9.8, second_cve: 4.2}
            assert comparison.decision.answer["higher"] == CVE
            assert {item.evidence_ref for item in comparison.decision.citations} == {
                f"evidence:{EVIDENCE_ID}", "evidence:other-qa-evidence",
            }
            qualitative = await _use_case(provider, retrieval=_FixtureRetrieval()).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="subjects-qualitative",
                    session_id=first.session_id,
                    question="这两个漏洞的 CVSS 评分差异能够说明哪些处置问题？",  # noqa: RUF001
                ),
            )
            assert qualitative.turn_index == 4
            state = provider.requests[0].data["investigation_state"]
            assert set(state["targets"]) == {OBJECT_ID, obj.object_id}
            assert {item["proposition"] for item in state["confirmed"]} >= {
                PROPOSITION,
                f"cve:{second_cve} cvss_score = 4.2",
            }
            fresh = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="subjects-new-topic",
                    question="换个话题，什么是 KEV？",  # noqa: RUF001
                    session_id=first.session_id,
                ),
            )
            assert fresh.decision.stop_reason == "methodology_guidance"
            assert fresh.decision.citations == []
            assert (
                await session.scalar(select(func.count()).select_from(RetrievalInvocationModel))
                == 0
            )
    finally:
        await engine.dispose()

@pytest.mark.asyncio
async def test_pending_followup_blocks_duplicate_calls_and_completed_request_replays() -> (
    None
):
    engine, factory = await _factory()
    try:
        async with factory() as session:
            first = await _use_case(None).execute(session, AskQuestionCommand(
                principal="user:test", request_id="overlap-first", question="什么是 CVSS？"))  # noqa: RUF001
        caller = AskQuestionCommand(
            principal="user:test",
            request_id="overlap-followup",
            session_id=first.session_id,
            question="举个例子？",  # noqa: RUF001
            idempotency_key="same-principal-followup",
        )

        class ConcurrentCheck(_Provider):
            async def generate_structured(self, request, response_model):
                async with factory() as competing:
                    with pytest.raises(LifecycleConflictError, match="previous question"):
                        await _use_case(None).execute(competing, caller.model_copy(update={
                            "request_id": "overlap-other", "idempotency_key": "other-request"}))
                    await competing.rollback()
                return await super().generate_structured(request, response_model)

        provider = ConcurrentCheck(DecisionPlannerResponse(action=FinalDecisionProposal(
            report_paragraphs=[DecisionReportParagraph(text="先核对两个评分所用的版本。")],
            stop_reason="methodology_guidance")))
        async with factory() as session:
            accepted = await _use_case(provider).execute(session, caller)
        async with factory() as session:
            replay = await _use_case(None).execute(
                session, caller.model_copy(update={"request_id": "later-replay"})
            )
            assert replay == accepted
            assert len(provider.requests) == 1
            assert (
                await session.scalar(select(func.count()).select_from(QuestionSessionTurnModel))
                == 2
            )
    finally:
        await engine.dispose()

@pytest.mark.asyncio
async def test_outdated_response_cannot_attach_to_a_newer_conversation_head() -> None:
    from apps.application.question_sessions import QuestionSessionStore

    engine, factory = await _factory()
    try:
        async with factory() as session:
            first = await _use_case(None).execute(session, AskQuestionCommand(
                principal="user:test", request_id="old-head-first", question="什么是证据链？"))  # noqa: RUF001

        class LateAnswer(_Provider):
            async def generate_structured(self, request, response_model):
                # A different turn has already published while this provider response was delayed.
                async with factory() as winner, winner.begin():
                    await QuestionSessionStore().append_turn(
                        winner,
                        session_id=first.session_id,
                        principal="user:test",
                        request_id="winning-turn",
                        question="下一问",
                        task_kind="retrieve",
                        target_object_ids=[],
                        knowledge_revision=1,
                        context_id=None,
                        decision_ref=first.decision.decision_id,
                        investigation_ref=None,
                    )
                return await super().generate_structured(request, response_model)

        provider = LateAnswer(
            DecisionPlannerResponse(
                action=FinalDecisionProposal(
                    report_paragraphs=[DecisionReportParagraph(text="例如查看来源。")],
                    stop_reason="methodology_guidance",
                )
            )
        )
        async with factory() as session:
            with pytest.raises(LifecycleConflictError, match="another turn was published"):
                await _use_case(provider).execute(
                    session,
                    AskQuestionCommand(
                        principal="user:test",
                        request_id="late-provider-result",
                        question="举个例子？",  # noqa: RUF001
                        session_id=first.session_id,
                    ),
                )
        async with factory() as session:
            assert (
                await session.scalar(select(func.count()).select_from(QuestionSessionTurnModel))
                == 2
            )
            stopped = await session.scalar(
                select(TaskRunModel).where(TaskRunModel.stop_reason == "conversation_head_changed")
            )
            assert stopped is not None and stopped.status == "blocked"
    finally:
        await engine.dispose()

@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "locale", "expected"),
    [
        ("?", None, "你想了解什么"),
        (" ？ ? … ", "zh", "你想了解什么"),  # noqa: RUF001
        ("??", "en", "What would you like"),
        ("谢谢！", None, "不客气"),  # noqa: RUF001
        ("thanks!", None, "welcome"),
        ("继续", None, "你想了解什么"),
    ],
)
async def test_short_conversation_turns_work_without_model_or_search(
    text, locale, expected
) -> None:
    engine, factory = await _factory()
    try:
        async with factory() as session:
            result = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="short-question",
                    question=text,
                    ui_locale=locale,
                ),
            )
            assert expected in result.decision.report_paragraphs[0].text
            assert result.decision.stop_reason in {
                "clarification_needed",
                "conversation_acknowledgement",
            }
            assert (
                await session.scalar(select(func.count()).select_from(RetrievalInvocationModel))
                == 0
            )
            assert (
                await session.scalar(select(func.count()).select_from(InvestigationCaseModel)) == 0
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_question_mark_keeps_real_subject_and_locale_across_session() -> None:
    engine, factory = await _factory()
    try:
        async with factory() as session:
            original = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="mark-origin",
                    question=f"What is the CVSS score for {CVE}?",
                ),
            )
            mark = await _use_case(None).execute(session, AskQuestionCommand(principal="user:test",
                request_id="mark-again", session_id=original.session_id, question="?"))
            assert mark.decision.stop_reason == "clarification_needed"
            assert (
                CVE in mark.decision.report_paragraphs[0].text
                and "earlier question" in mark.decision.report_paragraphs[0].text
            )
            resumed = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="mark-back",
                    session_id=original.session_id,
                    question="它的 CVSS 评分是多少？",  # noqa: RUF001
                ),
            )
            assert resumed.decision.answer["cvss_score"] == 9.8
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_social_checkin_never_runs_the_open_case_and_followup_resumes_the_same_case() -> None:
    from apps.application.question_dialogue import dialogue_intent

    for question in ("你还能查这个CVE吗", "这个服务还好吗", "谢谢，帮我查个公告"):  # noqa: RUF001
        assert dialogue_intent(question) is None
    engine, factory = await _factory()
    try:
        async with factory() as session:
            first = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="social-case",
                    question=f"调查 {CVE} 的修复情况",
                ),
            )
        cid = first.investigation.case_id
        async with factory() as session:
            for index, question in enumerate(
                ("你还好吗", "你在吗", "忙吗", "非常感谢你的耐心解答")
            ):
                reply = await _use_case(None).execute(
                    session,
                    AskQuestionCommand(
                        principal="user:test",
                        request_id=f"social-case-{index}",
                        question=question,
                        session_id=first.session_id,
                        ui_locale="zh",
                    ),
                )
                assert reply.mode == "completed"
                assert reply.decision.stop_reason == "conversation_acknowledgement"
                assert reply.decision.citations == []
                assert ("不客气" if index == 3 else "我在") in reply.decision.report_paragraphs[
                    0
                ].text
            assert (
                await session.scalar(select(func.count()).select_from(RetrievalInvocationModel))
                == 0
            )
            assert (
                await session.scalar(select(func.count()).select_from(InvestigationCaseModel)) == 1
            )
        await _complete_investigation_episode(factory, cid)
        async with factory() as session:
            again = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="social-resume",
                    question="继续调查此漏洞的修复状态",
                    session_id=first.session_id,
                ),
            )
            assert again.investigation.case_id == cid
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_question_deadline_preserves_the_available_verified_evidence():
    class Slow:
        name, version = "fixture", "1"

        async def generate_structured(self, request, response_model):
            assert request.metadata["model_deadline_epoch"] > 0
            raise TimeoutError("user deadline")

    engine, factory = await _factory()
    try:
        async with factory() as session:
            result = await _use_case(Slow()).execute(
                session,
                AskQuestionCommand(
                    principal="user:test", request_id="partial-timeout",
                    question=f"Explain the severity and affected scope of {CVE}.", cve_id=CVE,
                ),
            )
            assert result.decision is not None
            assert result.decision.stop_reason == "partial_evidence"
            assert result.decision.answer["generation_status"] == "deadline"
            assert result.decision.citations
    finally:
        await engine.dispose()
