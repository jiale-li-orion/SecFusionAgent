from __future__ import annotations

import json
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.api.dependencies import database_session
from apps.api.main import create_app
from apps.api.routes import questions
from apps.api.tests.account_fixtures import account_headers, seed_test_accounts
from apps.application.question_web_search import SearchUnavailable
from packages.intelligence.retrieval.operators import LexicalRetrievalOperator
from packages.intelligence.storage.knowledge_models import KnowledgeRevisionModel
from packages.runtime.retrieval.storage import RetrievalInvocationModel
from packages.runtime.storage.models import BudgetReservationModel
from packages.shared.config import Settings
from packages.shared.db import Base
from packages.sources.adapters.deepseek_search import SearchCandidate
from packages.task_runtime.storage.models import ContextManifestVersionModel


@pytest.fixture
async def search_application(monkeypatch):
    app = create_app()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    await seed_test_accounts(factory)
    app.state.session_factory = factory

    async def database() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app.dependency_overrides[database_session] = database

    async def local_empty(*args, **kwargs):
        return []

    monkeypatch.setattr(LexicalRetrievalOperator, "search", local_empty)
    monkeypatch.setattr(LexicalRetrievalOperator, "search_compact_name", local_empty)
    monkeypatch.setattr(
        questions, "get_settings", lambda: Settings(model_base_url=None, model_name=None)
    )
    calls = []

    async def provider(query, count):
        calls.append((query, count))
        if query == "error":
            raise SearchUnavailable("search_billing_required")
        if query == "empty":
            return []
        return [
            SearchCandidate(
                title="Release note",
                url="https://vendor.example.org/notes",
                snippet="Revision 2 is published.",
                date=None,
                source="Vendor",
            )
        ]

    monkeypatch.setattr(questions, "_configured_web_search", lambda settings: provider)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, factory, calls
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_explicit_search_bound_to_one_turn_and_paid_once_on_both_surfaces(search_application):
    client, factory, calls = search_application
    path = "/api/v1/questions"
    body = {
        "question": "Find the release note; do not send this private context",
        "web_search_query": "public release",
    }
    headers = {**account_headers(), "Idempotency-Key": "same-search"}
    r = await client.post(path, headers=headers, json=body)
    assert r.status_code == 200, r.text
    assert calls == [("public release", 5)]
    result = r.json()
    d = result["decision"]
    (citation,) = d["citations"]
    (source,) = d["answer"]["web_search"]["sources"]
    assert citation["evidence_ref"] == source["evidence_ref"] and source["evidence_ref"].startswith(
        "web-result:"
    )
    assert citation["locator"]["url"] == source["url"]
    assert (
        d["report_paragraphs"][0]["text"] == "Revision 2 is published."
        and d["report_paragraphs"][0]["evidence_refs"]
    )
    again = await client.post(path + "/stream", headers=headers, json=body)
    assert "event: retrieval" in again.text and '"phase": "completed"' in again.text
    assert "event: result" in again.text and len(calls) == 1
    conflict = await client.post(
        path, headers=headers, json={**body, "web_search_query": "other public data"}
    )
    assert conflict.status_code == 409 and len(calls) == 1
    denied = await client.post(
        path, json={**body, "session_id": result["session_id"]}, headers=account_headers("other")
    )
    assert denied.status_code == 403 and len(calls) == 1
    replay = await client.get("/api/v1/decisions/" + d["decision_id"], headers=account_headers())
    assert replay.json()["answer"]["web_search"] == d["answer"]["web_search"]
    private = await client.get(
        "/api/v1/decisions/" + d["decision_id"], headers=account_headers("other")
    )
    assert private.status_code in {403, 404}
    report = await client.get(
        "/api/v1/decisions/" + d["decision_id"] + "/report.html", headers=account_headers()
    )
    assert report.status_code == 200 and source["url"] in report.text
    async with factory() as session:
        receipt = (
            await session.scalars(
                select(RetrievalInvocationModel).where(
                    RetrievalInvocationModel.operator == "web_search"
                )
            )
        ).one()
        assert (
            receipt.disposition == "executed" and receipt.product_session_id == result["session_id"]
        )
        assert receipt.result_refs == [source["evidence_ref"]]
        manifest = await session.scalar(select(ContextManifestVersionModel))
        assert (
            "retrieval-invocation:" + receipt.invocation_id
            in manifest.manifest_json["retrieval_invocation_refs"]
        )
        budget = await session.scalar(
            select(BudgetReservationModel).where(
                BudgetReservationModel.resource_type == "tool_calls"
            )
        )
        assert budget.status == "committed" and budget.amount_committed == 1
        assert await session.scalar(select(func.count()).select_from(KnowledgeRevisionModel)) == 0


@pytest.mark.asyncio
async def test_search_stream_and_local_answers_survive_provider_limits(search_application):
    client, factory, calls = search_application
    body = {"question": "CVE 和 CVSS 有什么区别?"}
    headers = account_headers()
    unrequested = await client.post("/api/v1/questions", headers=headers, json=body)
    assert (
        unrequested.status_code == 200
        and "web_search" not in unrequested.json()["decision"]["answer"]
    )
    for query, tools, expected, code in [
        ("error", 1, "unavailable", "search_billing_required"),
        ("empty", 1, "completed", None),
        ("skip", 0, "unavailable", "search_budget_exhausted"),
    ]:
        resp = await client.post(
            "/api/v1/questions/stream",
            headers=headers,
            json={**body, "web_search_query": query, "tool_calls": tools},
        )
        assert resp.status_code == 200
        frames = [
            (key.removeprefix("event: "), json.loads(value.removeprefix("data: ")))
            for block in resp.text.strip().split("\n\n")
            for key, value in [block.split("\n", 1)]
        ]
        receipts = [v for k, v in frames if k == "retrieval"]
        assert [v["phase"] for v in receipts] == (["searching", expected] if tools else [expected])
        assert receipts[-1].get("error_code") == code and receipts[-1]["source_count"] == 0
        d = frames[-1][1]["decision"]
        assert d["answer"]["web_search"] == receipts[-1]
        assert "CVE" in d["report_paragraphs"][0]["text"]
    assert calls == [("error", 5), ("empty", 5)]
    async with factory() as session:
        rows = list(
            await session.scalars(
                select(RetrievalInvocationModel).where(
                    RetrievalInvocationModel.operator == "web_search"
                )
            )
        )
        assert {(r.disposition, r.failure_class) for r in rows} == {
            ("executed", None),
            ("failed", "search_billing_required"),
        }


def test_search_credentials_are_bound_to_the_official_https_origin(monkeypatch):
    for url in [
        "https://api.deepseek.com.bad.org",
        "https://api.deepseek.com:444",
        "https://api.deepseek.com:invalid",
        "https://site.example/v1",
        "http://api.deepseek.com",
        "https://user@api.deepseek.com",
    ]:
        assert (
            questions._configured_web_search(
                Settings(model_base_url=url, model_api_key="private", deepseek_search_api_key=None)
            )
            is None
        )
    assert questions._configured_web_search(
        Settings(
            model_base_url="https://api.deepseek.com/v1",
            model_api_key="permitted",
            deepseek_search_api_key=None,
        )
    )
    assert questions._configured_web_search(
        Settings(model_base_url=None, deepseek_search_api_key="dedicated")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("behavior", ["selected", "invented", "failure"])
async def test_web_only_model_selection_displays_verified_source_text(
    search_application, monkeypatch, behavior
):
    client, _, calls = search_application
    monkeypatch.setattr(
        questions,
        "get_settings",
        lambda: Settings(
            model_base_url="https://model.example.org",
            model_name="fixture",
            model_api_key="fixture",
        ),
    )

    async def artifacts(settings):
        return None

    monkeypatch.setattr(questions, "create_runtime_artifact_service", artifacts)
    invocations = []

    class Selection:
        name, version = "fixture", "1"

        async def generate_structured(self, request, response_model):
            invocations.append(request)
            assert request.metadata["model_purpose"] == "m6.web_source_selection"
            if behavior == "failure":
                raise RuntimeError("fixture model unavailable")
            candidate = request.data["sources"][0]
            return response_model.model_validate(
                {
                    "excerpts": [
                        {
                            "evidence_ref": candidate["evidence_ref"],
                            "quote": "Revision 2"
                            if behavior == "selected"
                            else "an invented release",
                        }
                    ]
                }
            )

    monkeypatch.setattr(
        questions, "create_recorded_model_provider", lambda *args, **kwargs: Selection()
    )
    response = await client.post(
        "/api/v1/questions",
        headers=account_headers(),
        json={
            "question": "Which revision does the source record?",
            "web_search_query": "public release",
        },
    )
    assert response.status_code == 200, response.text
    decision = response.json()["decision"]
    assert len(invocations) == len(calls) == 1
    assert decision["answer"]["web_synthesis"] == (
        "model_selected_excerpts" if behavior == "selected" else "source_summary"
    )
    assert "Revision 2 is published." in decision["report_paragraphs"][0]["text"]
    assert (
        decision["answer"]["web_selection_status"]
        == {
            "selected": "verified_excerpt",
            "invented": "no_verified_excerpt",
            "failure": "model_failed",
        }[behavior]
    )
    assert "invented release" not in response.text


@pytest.mark.parametrize(
    "model_choice", ["no_model", "competing_protocol", "incomplete_quote", "navigation"]
)
def test_web_answer_leads_with_direct_negation_and_keeps_qualified_sources(model_choice) -> None:
    from datetime import UTC, datetime

    from apps.application.question_web_search import (
        SearchReceipt,
        WebExcerpt,
        WebSource,
        _rank_passages,
        _verified_selection,
        attach_search,
        local_search_fallback,
    )
    from packages.investigation.state.contracts import InvestigationState

    question = "Does Acme /v1/checks retain records, and what should the client send?"
    primary_text = "Acme /v1/checks does not retain records unless the client resubmits them."
    receipt = SearchReceipt(
        phase="completed",
        source_count=3,
        sources=[
            WebSource(
                evidence_ref="web-result:responses",
                source_ref="Acme",
                title="Responses API",
                url="https://acme.example/responses",
                snippet="# Responses API POST ## https://acme.example/responses. "
                "Acme Responses retains records between requests. ## response stringrequired",
            ),
            WebSource(
                evidence_ref="web-result:checks",
                source_ref="Acme",
                title="Checks guide",
                url="https://acme.example/checks",
                snippet="# Checks API POST ## example. "
                + primary_text
                + " The code example below uses Python. ## tokens stringrequired",
            ),
            WebSource(
                evidence_ref="web-result:other",
                source_ref="Other",
                title="Acme compatible messages",
                url="https://other.example/messages",
                snippet="# Messages API. The client sends all records in messages.",
            ),
        ],
    )
    state = InvestigationState(
        case_id="web-test", case_revision=0, goal=question, updated_at=datetime.now(UTC)
    )
    choices = {
        "no_model": [],
        "competing_protocol": [
            ("web-result:responses", "Acme Responses retains records between requests.")
        ],
        "incomplete_quote": [("web-result:checks", "retain records")],
        "navigation": [("web-result:checks", "## tokens stringrequired")],
    }
    selected = _verified_selection(
        _rank_passages(question, receipt),
        [WebExcerpt(evidence_ref=ref, quote=quote) for ref, quote in choices[model_choice]],
    )
    result = attach_search(state, local_search_fallback(state, receipt), [], receipt, selected)
    assert [p.text for p in result.report_paragraphs] == [primary_text]
    assert [c.evidence_ref for c in result.citations] == ["web-result:checks"]
    assert (
        result.answer_payload["web_search"]["sources"][0]["snippet"] == receipt.sources[0].snippet
    )
    assert result.answer_payload["web_search"]["source_count"] == 3
    assert (result.answer_payload["web_synthesis"] == "model_selected_excerpts") == (
        model_choice == "incomplete_quote"
    )


def test_plain_product_question_keeps_local_facts_and_competitor_in_collapsed_sources() -> None:
    from datetime import UTC, datetime

    from apps.application.question_web_search import (
        SearchReceipt,
        WebSource,
        attach_search,
        local_search_fallback,
    )
    from packages.investigation.state.contracts import InvestigationState, InvestigationStateItem
    from packages.reasoning.citation import CitationSource

    question = "Does Atlas Cache retain saved entries after logout?"
    fact = "The local environment uses version 3."
    state = InvestigationState(
        case_id="web-test",
        case_revision=2,
        goal=question,
        updated_at=datetime.now(UTC),
        confirmed=[
            InvestigationStateItem(
                proposition=fact,
                evidence_refs=["local:ref"],
                writer="M3",
                reason_code="fixture",
                updated_revision=1,
            )
        ],
    )
    direct = "Atlas Cache does not retain the entries after logout."
    receipt = SearchReceipt(
        phase="completed",
        source_count=2,
        sources=[
            WebSource(
                evidence_ref="web-result:peer",
                source_ref="Peer",
                title="Boreal Cache",
                url="https://boreal.example/guide",
                snippet="Boreal Cache retains entries after logout.",
            ),
            WebSource(
                evidence_ref="web-result:owned",
                source_ref="Atlas",
                title="Atlas Cache",
                url="https://atlas.example/guide",
                snippet="# Atlas Cache settings. " + direct,
            ),
        ],
    )
    result = attach_search(
        state,
        local_search_fallback(state, receipt),
        [CitationSource(evidence_ref="local:ref")],
        receipt,
    )
    assert [p.text for p in result.report_paragraphs] == [direct, fact]
    assert {c.evidence_ref for c in result.citations} == {"local:ref", "web-result:owned"}
