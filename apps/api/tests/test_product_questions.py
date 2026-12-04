from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.api.dependencies import database_session
from apps.api.main import create_app
from apps.api.tests.account_fixtures import account_headers, seed_test_accounts
from apps.application.command_idempotency import ProductCommandRecordModel
from apps.application.question_sessions import QuestionSessionStore
from apps.runtime_models import register_runtime_models
from packages.intelligence.storage.knowledge_models import (
    ExternalIdentifierModel,
    KnowledgeRevisionModel,
    ObjectModel,
)
from packages.reasoning.decision import DecisionResult
from packages.reasoning.storage import DecisionResultStore
from packages.runtime.model.storage import ModelAttemptModel, ModelRequestModel
from packages.shared.config import get_settings
from packages.shared.db import Base
from packages.task_runtime.contracts.models import TaskRunStatus
from packages.task_runtime.storage.models import TaskRunModel
from packages.task_runtime.storage.service import transition_task_run

NOW = datetime(2026, 9, 29, 8, 0, tzinfo=UTC)


async def _database():
    register_runtime_models()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        revision = KnowledgeRevisionModel(committed_at=NOW)
        session.add(revision)
        await session.flush()
        session.add(
            ObjectModel(
                object_id="question-api-object",
                object_type="Vulnerability",
                canonical_key="cve:CVE-2026-61616",
                properties={"display_name": "CVE-2026-61616"},
                created_revision=revision.revision,
            )
        )
        session.add(
            ExternalIdentifierModel(
                external_identifier_id="question-api-cve-id",
                namespace="cve",
                value="CVE-2026-61616",
                object_id="question-api-object",
            )
        )
    await seed_test_accounts(factory)
    return engine, factory


@pytest.mark.asyncio
async def test_product_question_complex_route_returns_accepted_investigation() -> None:
    engine, factory = await _database()
    app = create_app()

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app.dependency_overrides[database_session] = override_session
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=account_headers()
        ) as client:
            response = await client.post(
                "/api/v1/questions",
                headers={"X-Request-ID": "question-http-1", **account_headers("test")},
                json={
                    "question": "Which version first contains the fix?",
                    "cve_id": "CVE-2026-61616",
                    "task_kind": "verify_version_fix",
                    "required_source_roles": ["primary"],
                },
            )
        assert response.status_code == 202, response.text
        payload = response.json()
        assert payload["mode"] == "accepted"
        assert payload["session_id"]
        assert payload["turn_index"] == 1
        assert payload["execution_profile"] == "VERIFY"
        assert payload["decision"] is None
        assert payload["investigation"]["open_evidence_needs"][0]["required_source_roles"] == [
            "primary"
        ]
        assert response.headers["location"].endswith(payload["investigation"]["case_id"])
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_question_command_replay_keeps_one_case_and_one_session_turn() -> None:
    engine, factory = await _database()
    app = create_app()
    app.state.session_factory = factory

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app.dependency_overrides[database_session] = override_session
    payload = {
        "question": "Which version first contains the fix?",
        "cve_id": "CVE-2026-61616",
        "task_kind": "verify_version_fix",
    }
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=account_headers()
        ) as client:
            first = await client.post(
                "/api/v1/questions", headers={"Idempotency-Key": "question-one"}, json=payload
            )
            second = await client.post(
                "/api/v1/questions", headers={"Idempotency-Key": "question-one"}, json=payload
            )
            assert first.status_code == second.status_code == 202
            assert first.json() == second.json()
            history = await client.get(
                f"/api/v1/questions/sessions/{first.json()['session_id']}"
            )
            assert history.status_code == 200
            assert len(history.json()["turns"]) == 1
            changed = await client.post(
                "/api/v1/questions",
                headers={"Idempotency-Key": "question-one"},
                json={**payload, "question": "Different question"},
            )
            assert changed.status_code == 409
            assert changed.json()["code"] == "idempotency_conflict"
            stream = await client.post(
                "/api/v1/questions/stream",
                headers={"Idempotency-Key": "question-one"},
                json=payload,
            )
            assert stream.status_code == 200
            assert "event: result\n" in stream.text
            assert first.json()["session_id"] in stream.text
            cached = await client.get(
                "/api/v1/questions/receipt", headers={"Idempotency-Key": "question-one"}
            )
            assert cached.status_code == 200
            assert cached.json() == {"status": "completed", "result": first.json()}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_question_stream_uses_authenticated_session_and_emits_durable_result() -> None:
    engine, factory = await _database()
    app = create_app()
    app.state.session_factory = factory

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app.dependency_overrides[database_session] = override_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            denied = await client.post(
                "/api/v1/questions/stream",
                json={"question": "Verify this CVE", "cve_id": "CVE-2026-61616"},
            )
            response = await client.post(
                "/api/v1/questions/stream",
                headers=account_headers(),
                json={
                    "question": "Verify this CVE",
                    "cve_id": "CVE-2026-61616",
                    "task_kind": "verify_version_fix",
                    "interactive_timeout_seconds": 90,
                },
            )
        assert denied.status_code == 401
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/event-stream")
        assert "event: status\n" in response.text
        assert "event: result\n" in response.text
        assert '"mode": "accepted"' in response.text
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_question_stream_preserves_failed_run_coordinate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.application.errors import DecisionValidationError

    class RejectedUseCase:
        def __init__(self, **kwargs):
            del kwargs

        async def execute(self, session, command):
            del session, command
            raise DecisionValidationError(
                "The generated answer did not pass evidence validation. Please retry.",
                context={"run_id": "failed-run-1"},
            )

    monkeypatch.setattr("apps.api.routes.questions.AskQuestionUseCase", RejectedUseCase)
    engine, factory = await _database()
    app = create_app()
    app.state.session_factory = factory
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/v1/questions/stream",
                headers=account_headers(),
                json={"question": "Verify this CVE", "cve_id": "CVE-2026-61616"},
            )
        assert response.status_code == 200
        assert '"code": "decision_validation_failed"' in response.text
        assert '"run_id": "failed-run-1"' in response.text
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_product_question_session_lookup_accepts_active_case_without_target() -> None:
    engine, factory = await _database()
    app = create_app()

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app.dependency_overrides[database_session] = override_session
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=account_headers()
        ) as client:
            first_response = await client.post(
                "/api/v1/questions",
                headers={"X-Request-ID": "question-http-case-read-1"},
                json={
                    "question": "Investigate this vulnerability.",
                    "cve_id": "CVE-2026-61616",
                    "task_kind": "investigate_relation",
                },
            )
            assert first_response.status_code == 202, first_response.text
            first = first_response.json()
            second_response = await client.post(
                "/api/v1/questions",
                headers={"X-Request-ID": "question-http-case-read-2"},
                json={
                    "session_id": first["session_id"],
                    "question": "What has this investigation confirmed so far?",
                    "task_kind": "lookup",
                },
            )
        # Transport/schema accepts session-only LOOKUP and reaches the model dependency.
        # Application tests cover the configured-provider Case-read execution itself.
        assert second_response.status_code == 503, second_response.text
        assert second_response.json()["code"] == "dependency_unavailable"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_product_question_session_continues_existing_investigation_case() -> None:
    engine, factory = await _database()
    app = create_app()

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app.dependency_overrides[database_session] = override_session
    settings = get_settings()
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=account_headers()
        ) as client:
            first_response = await client.post(
                "/api/v1/questions",
                headers={"X-Request-ID": "question-http-followup-1", **account_headers("test")},
                json={
                    "question": "Verify the fix evidence.",
                    "cve_id": "CVE-2026-61616",
                    "task_kind": "verify_version_fix",
                },
            )
        assert first_response.status_code == 202, first_response.text
        first = first_response.json()
        case_id = first["investigation"]["case_id"]

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=account_headers()
        ) as client:
            owned_case = await client.get(
                f"/api/v1/investigations/{case_id}",
                headers={**account_headers("test")},
            )
            foreign_case = await client.get(
                f"/api/v1/investigations/{case_id}",
                headers={**account_headers("other")},
            )
        assert owned_case.status_code == 200, owned_case.text
        assert owned_case.json()["continuation_session_id"] == first["session_id"]
        assert owned_case.json()["origin_scope"] == "product"
        assert owned_case.json()["can_cancel"] is True
        assert foreign_case.status_code == 404, foreign_case.text

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=account_headers()
        ) as client:
            history = await client.get(
                f"/api/v1/questions/sessions/{first['session_id']}",
                headers={**account_headers("test")},
            )
            forbidden_history = await client.get(
                f"/api/v1/questions/sessions/{first['session_id']}",
                headers={**account_headers("other")},
            )
            missing_history = await client.get("/api/v1/questions/sessions/missing-session")
        assert history.status_code == 200, history.text
        assert history.json()["turns"][0]["question"] == "Verify the fix evidence."
        assert history.json()["turns"][0]["investigation_ref"] == f"case:{case_id}"
        assert "principal" not in history.json()
        assert forbidden_history.status_code == 403
        assert missing_history.status_code == 404

        async with factory() as session, session.begin():
            run = await session.scalar(
                select(TaskRunModel).where(
                    TaskRunModel.case_id == case_id,
                    TaskRunModel.role_id == "InvestigationRole",
                )
            )
            assert run is not None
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

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=account_headers()
        ) as client:
            second_response = await client.post(
                "/api/v1/questions",
                headers={"X-Request-ID": "question-http-followup-2", **account_headers("test")},
                json={
                    "session_id": first["session_id"],
                    "question": "Verify the remaining primary-source gap.",
                    "task_kind": "verify_version_fix",
                    "required_source_roles": ["primary"],
                },
            )
        assert second_response.status_code == 202, second_response.text
        second = second_response.json()
        assert second["session_id"] == first["session_id"]
        assert second["turn_index"] == 2
        assert second["investigation"]["case_id"] == case_id
        assert len(second["investigation"]["open_evidence_needs"]) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_product_get_decision_reads_immutable_m6_result() -> None:
    engine, factory = await _database()
    app = create_app()

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    async with factory() as session, session.begin():
        await DecisionResultStore(now=lambda: NOW).persist(
            session,
            DecisionResult(
                decision_id="decision:http-read-1",
                case_id="question:http-read-1",
                case_revision=0,
                answer_payload={"answer": "persisted"},
                stop_reason="complete",
                model_prompt_revision="decision-model-v1",
            ),
        )
        await QuestionSessionStore(now=lambda: NOW).append_turn(
            session,
            session_id="http-read-session",
            principal="user:test",
            request_id="http-read-request",
            question="Read the persisted answer.",
            task_kind="lookup",
            target_object_ids=["question-api-object"],
            knowledge_revision=None,
            context_id=None,
            decision_ref="decision:http-read-1",
            investigation_ref=None,
        )
    app.dependency_overrides[database_session] = override_session
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=account_headers()
        ) as client:
            response = await client.get("/api/v1/decisions/decision:http-read-1")
            missing = await client.get("/api/v1/decisions/decision:missing")
        assert response.status_code == 200
        assert response.json()["decision_id"] == "decision:http-read-1"
        assert response.json()["answer"] == {"answer": "persisted"}
        assert missing.status_code == 404
        assert missing.json()["code"] == "resource_not_found"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_product_question_lookup_requires_configured_model_provider() -> None:
    engine, factory = await _database()
    app = create_app()

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app.dependency_overrides[database_session] = override_session
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=account_headers()
        ) as client:
            response = await client.post(
                "/api/v1/questions",
                headers={"X-Request-ID": "question-http-2"},
                json={
                    "question": "What is the CVSS score?",
                    "cve_id": "CVE-2026-61616",
                    "task_kind": "lookup",
                },
            )
        assert response.status_code == 503
        assert response.headers["content-type"].startswith("application/problem+json")
        assert response.json()["code"] == "dependency_unavailable"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_history_decisions_are_batched_within_the_authorized_turn_page() -> None:
    from sqlalchemy import event

    from packages.investigation.cases.service import CaseService
    from packages.investigation.state.contracts import CaseStateEventType
    from packages.investigation.storage.models import CaseStateEventModel

    engine, factory = await _database()
    app = create_app()
    app.state.session_factory = factory

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app.dependency_overrides[database_session] = override_session
    try:
        async with factory() as session, session.begin():
            case = await CaseService().create(
                session,
                task_signature="historical",
                target_object_ids=[],
                goal="Recover a saved note",
                initial_knowledge_revision=None,
            )
            session_store = QuestionSessionStore(now=lambda: NOW)
            for index, name in enumerate(("earlier", "legacy", "missing", "new", "other-session")):
                decision = DecisionResult(
                    decision_id=name,
                    case_id=case.case_id,
                    case_revision=1,
                    answer_payload={"answer": name},
                    stop_reason="complete",
                    model_prompt_revision="test",
                )
                if name == "legacy":
                    payload = decision.model_dump(mode="json")
                    payload["report_paragraphs"] = [
                        {"text": "A retained note.", "evidence_refs": []}
                    ]
                    payload["report_layout"] = {"title": "Historical note"}
                    session.add(
                        CaseStateEventModel(
                            event_id="legacy-event",
                            case_id=case.case_id,
                            case_revision=1,
                            base_case_revision=0,
                            patch_id=name,
                            operation_index=0,
                            event_type=CaseStateEventType.DECISION_CHANGED.value,
                            writer="test",
                            reason_code="test",
                            payload={"decision": payload},
                            created_at=NOW,
                        )
                    )
                elif name != "missing":
                    await DecisionResultStore(now=lambda: NOW).persist(session, decision)
                await session_store.append_turn(
                    session,
                    session_id="separate" if name == "other-session" else "paged-history",
                    principal="user:test",
                    request_id=f"test-history-{index}",
                    question="Read note",
                    task_kind="lookup",
                    target_object_ids=[],
                    knowledge_revision=None,
                    context_id=None,
                    decision_ref=name,
                    investigation_ref=None,
                )

        selects = []

        def count_selects(_connection, _cursor, statement, _parameters, _context, _many):
            if statement.lstrip().upper().startswith("SELECT"):
                selects.append(statement.lower())

        event.listen(engine.sync_engine, "before_cursor_execute", count_selects)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            path = "/api/v1/questions/sessions/paged-history"
            owner = account_headers()
            plain = await client.get(path, headers=owner)
            assert plain.status_code == 200 and "decisions" not in plain.json()
            selects.clear()
            denied = await client.get(
                path, headers=account_headers("other"), params={"include_decisions": True}
            )
            assert denied.status_code == 403
            assert not any("from decision_results" in sql for sql in selects)
            selects.clear()
            result = await client.get(
                path, headers=owner, params={"include_decisions": True, "limit": 3}
            )
            assert result.status_code == 200
            page = result.json()
            assert [row["decision_ref"] for row in page["turns"]] == ["legacy", "missing", "new"]
            assert set(page["decisions"]) == {"legacy", "new"}
            assert sum("from decision_results" in sql for sql in selects) == 1
            assert sum("from case_state_events" in sql for sql in selects) == 1
            for key, projected in page["decisions"].items():
                single = await client.get("/api/v1/decisions/" + key, headers=owner)
                assert single.status_code == 200 and projected == single.json()
            previous = await client.get(
                path,
                headers=owner,
                params={
                    "include_decisions": True,
                    "before_turn": page["next_before_turn"],
                    "limit": 3,
                },
            )
            assert set(previous.json()["decisions"]) == {"earlier"}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_question_receipt_reads_only_the_original_account_and_operation() -> None:
    engine, factory = await _database()
    app = create_app()
    app.state.session_factory = factory

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    async def counts() -> tuple[int, ...]:
        async with factory() as db:
            models = (ProductCommandRecordModel, TaskRunModel, ModelRequestModel, ModelAttemptModel)
            values = [await db.scalar(select(func.count()).select_from(model)) for model in models]
            return tuple(int(value or 0) for value in values)

    app.dependency_overrides[database_session] = override_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            owner = {**account_headers("test"), "Idempotency-Key": "lost-result"}
            result = await client.post(
                "/api/v1/questions", headers=owner, json={"question": "?", "ui_locale": "zh"}
            )
            assert result.status_code == 200, result.text
            assert result.json()["decision"] is not None
            async with factory() as db, db.begin():
                for operation, key, state in (
                    ("ask_question", "in-flight", "pending"),
                    ("ask_question", "terminated", "failed"),
                    ("ask_question", "completed-without-payload", "completed"),
                    ("start_investigation", "foreign-operation", "pending"),
                ):
                    db.add(
                        ProductCommandRecordModel(
                            principal_scope="user:test",
                            operation=operation,
                            key=key,
                            status=state,
                            request_digest="a" * 64,
                            created_at=NOW,
                        )
                    )
            before = await counts()
            unreadable = await client.get(
                "/api/v1/questions/receipt",
                headers={**owner, "Idempotency-Key": "completed-without-payload"},
            )
            assert unreadable.status_code == 409
            for _ in range(2):
                recovered = await client.get("/api/v1/questions/receipt", headers=owner)
                assert recovered.status_code == 200
                assert recovered.json() == {"status": "completed", "result": result.json()}
                assert "no-store" in recovered.headers["Cache-Control"]
            for key, state in (("in-flight", "pending"), ("terminated", "failed")):
                response = await client.get(
                    "/api/v1/questions/receipt",
                    headers={**account_headers("test"), "Idempotency-Key": key},
                )
                assert response.json() == {"status": state, "result": None}
            unknown = await client.get(
                "/api/v1/questions/receipt", headers={**owner, "Idempotency-Key": "missing"}
            )
            other = await client.get(
                "/api/v1/questions/receipt",
                headers={**account_headers("other"), "Idempotency-Key": "lost-result"},
            )
            different = await client.get(
                "/api/v1/questions/receipt",
                headers={**owner, "Idempotency-Key": "foreign-operation"},
            )
            assert unknown.status_code == other.status_code == different.status_code == 404
            assert unknown.json()["detail"] == other.json()["detail"] == different.json()["detail"]
            assert (
                await client.get(
                    "/api/v1/questions/receipt", headers={"Idempotency-Key": "lost-result"}
                )
            ).status_code == 401
            assert (
                await client.get("/api/v1/questions/receipt", headers=account_headers("test"))
            ).status_code == 422
            assert await counts() == before
    finally:
        await engine.dispose()
