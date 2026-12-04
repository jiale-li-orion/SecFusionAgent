from __future__ import annotations

import pytest
from sqlalchemy import func, select

from apps.api.routes import questions
from apps.api.tests.account_fixtures import account_headers
from apps.api.tests.test_question_web_search import search_application as search_application
from apps.application.question_web_analysis import ReviewPlan
from packages.runtime.retrieval.storage import RetrievalInvocationModel
from packages.shared.config import Settings
from packages.sources.adapters.deepseek_search import SearchCandidate


@pytest.mark.asyncio
@pytest.mark.parametrize("behavior", ["complete", "partial", "failed"])
async def test_advisory_comparison_uses_one_model_step_and_an_owned_snapshot_on_followup(
    search_application, monkeypatch, behavior
):
    client, factory, _ = search_application
    searches = []
    models = []
    one = (
        "Atlas Server versions before 2.3.1 are vulnerable to denial of service. "
        "The issue was fixed in 2.3.1."
    )
    two = (
        "The Boreal Worker issue can cause resource exhaustion. Version 4.1 is not a confirmed fix."
    )

    async def search(query, count):
        searches.append(query)
        return [
            SearchCandidate(
                title="CVE-2026-21001 Atlas Server advisory",
                source="Atlas",
                date=None,
                url="https://atlas.example/advisory/CVE-2026-21001",
                snippet=one,
            ),
            SearchCandidate(
                title="CVE-2026-21002 Boreal Worker advisory",
                source="Boreal",
                date=None,
                url="https://boreal.example/advisory/CVE-2026-21002",
                snippet=two,
            ),
        ]

    class Reviewer:
        name, version = "fixture", "1"

        async def generate_structured(self, request, response_model):
            models.append(request.metadata["model_purpose"])
            assert response_model is ReviewPlan
            previous = request.data["previous_result_for_coreference_only"]
            if len(models) == 1:
                assert previous is None
            else:
                assert previous["decision_id"].startswith("decision:")
                assert previous["previous_fields"] and previous["open_questions"]
            if behavior == "failed":
                raise RuntimeError("controlled provider error")
            candidates = request.data["candidates"]
            impacts = [r["id"] for r in candidates if r["field"] == "availability"]
            stored = [
                r["id"] for r in candidates if r["field"] in {"fixed", "affected", "availability"}
            ]
            # Invalid IDs and incompatible relations cannot enter the Decision.
            return response_model.model_validate(
                {
                    "findings": (stored if behavior == "complete" else impacts) + ["invented"],
                    "relations": [
                        {"kind": "same_impact", "support": impacts},
                        {"kind": "version_contrast", "support": impacts},
                    ],
                    "readings": [
                        {
                            "ref": candidates[0]["ref"],
                            "quote": "The product was fixed in release 99.10.",
                        }
                    ],
                    "gaps": ["fixed_version"],
                }
            )

    async def artifacts(settings):
        return None

    monkeypatch.setattr(questions, "_configured_web_search", lambda settings: search)
    monkeypatch.setattr(
        questions,
        "get_settings",
        lambda: Settings(
            model_base_url="https://model.example", model_name="fixture", model_api_key="fixture"
        ),
    )
    monkeypatch.setattr(questions, "create_runtime_artifact_service", artifacts)
    monkeypatch.setattr(
        questions, "create_recorded_model_provider", lambda *args, **kwargs: Reviewer()
    )
    response = await client.post(
        "/api/v1/questions",
        headers=account_headers(),
        json={
            "question": "综合两份安全公告，确认各自影响范围和修复版本。",  # noqa: RUF001
            "web_search_query": "Atlas Boreal public advisories",
        },
    )
    assert response.status_code == 200, response.text
    first = response.json()
    decision = first["decision"]
    assert decision["stop_reason"] == "partial_evidence"
    assert len(searches) == len(models) == 1
    assert "未授权" not in " ".join(p["text"] for p in decision["report_paragraphs"])
    content = " ".join(p["text"] for p in decision["report_paragraphs"])
    assert "可用性" in content and "2.3.1" in content and "99.10" not in content
    assert not any(
        r["field"] == "fixed" and r["value"] == "4.1"
        for r in decision["answer"]["web_analysis"]["supported_fields"]
    )
    assert decision["unknowns"] and len({r["evidence_ref"] for r in decision["citations"]}) == 2
    call_status = decision["answer"]["web_analysis"]["model_status"]
    assert call_status == ("model_failed" if behavior == "failed" else "verified_plan")
    if behavior == "partial":
        assert decision["answer"]["web_analysis"]["same_receipt_recheck"]
    if behavior != "failed":
        assert any(r["type"] == "inference" for r in decision["conclusions"])
    response = await client.post(
        "/api/v1/questions",
        headers=account_headers(),
        json={
            "session_id": first["session_id"],
            "question": "这些公告共同涉及什么风险，先前版本对应哪一条？",  # noqa: RUF001
        },
    )
    assert response.status_code == 200, response.text
    later = response.json()["decision"]
    analysis = later["answer"]["web_analysis"]
    assert len(searches) == 1 and models == ["m6.web_evidence_review"] * 2
    assert (
        analysis["origin_decision_ref"] == decision["decision_id"]
        and "web_search" not in later["answer"]
    )
    assert all(
        r["locator"]["origin_decision_ref"] == decision["decision_id"] for r in later["citations"]
    )
    assert {r["evidence_ref"] for r in later["citations"]} == {
        r["evidence_ref"] for r in decision["citations"]
    }
    assert all(
        g["quote"] in one or g["quote"] in two or g["field"] == "record"
        for g in analysis["supported_fields"]
    )
    forbidden = await client.post(
        "/api/v1/questions",
        headers=account_headers("other"),
        json={"session_id": first["session_id"], "question": "这些公告哪些已确认？"},  # noqa: RUF001
    )
    assert forbidden.status_code == 403 and len(searches) == 1 and len(models) == 2
    async with factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(RetrievalInvocationModel)
                .where(RetrievalInvocationModel.operator == "web_search")
            )
            == 1
        )


@pytest.mark.asyncio
async def test_title_only_receipts_stop_at_the_known_record_identities_without_a_model_call(
    search_application, monkeypatch
):
    client, _, _ = search_application
    calls = []

    async def source(query, count):
        calls.append(query)
        return [
            SearchCandidate(
                title=key,
                url="https://notice.example/" + key,
                snippet="",
                source="Public",
                date=None,
            )
            for key in ("CVE-2026-28101", "CVE-2026-28102")
        ]

    class NoCall:
        name, version = "unexpected", "1"

        async def generate_structured(self, *args):
            raise AssertionError("no substantive source material exists to judge")

    async def artifacts(settings):
        return None

    monkeypatch.setattr(questions, "_configured_web_search", lambda settings: source)
    monkeypatch.setattr(
        questions,
        "get_settings",
        lambda: Settings(
            model_base_url="https://model.example", model_name="fixture", model_api_key="fixture"
        ),
    )
    monkeypatch.setattr(questions, "create_runtime_artifact_service", artifacts)
    monkeypatch.setattr(
        questions, "create_recorded_model_provider", lambda *args, **kwargs: NoCall()
    )
    result = await client.post(
        "/api/v1/questions",
        headers=account_headers(),
        json={
            "question": "对比两份安全公告各自的修复版本",
            "web_search_query": "public advisories",
        },
    )
    assert result.status_code == 200, result.text
    d = result.json()["decision"]
    review = d["answer"]["web_analysis"]
    assert len(calls) == 1 and review["model_status"] == "no_substantive_source_text"
    assert {x["field"] for x in review["supported_fields"]} == {"record"}
    assert len(d["citations"]) == 2 and d["stop_reason"] == "partial_evidence" and d["unknowns"]
