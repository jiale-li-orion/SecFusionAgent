from datetime import UTC, datetime

import pytest

from apps.application.question_web_analysis import _options, review_sources
from apps.application.question_web_search import SearchReceipt, WebSource
from packages.investigation.state.contracts import InvestigationState
from packages.reasoning.decision import DecisionDraft


def source(ref, title, snippet, url):
    return WebSource(evidence_ref=ref, source_ref="Public", title=title, snippet=snippet, url=url)


def receipt(*sources):
    return SearchReceipt(phase="completed", sources=list(sources), source_count=len(sources))


@pytest.mark.asyncio
async def test_mixed_language_receipt_keeps_release_bounds_with_a_business_readout():
    batch = receipt(
        source(
            "index",
            'Vulnerability Lookup - "providerMetadata": {',
            '"vendor": "sample"',
            "https://records.example.org/search?page=1",
        ),
        source(
            "dir",
            'Registry - "score": "HIGH"',
            "### CVE-2026-41001 Summary Cedar from 0.22.0 before 0.24.0 contains "
            "an improper input validation vulnerability.",
            "https://records.example.org/search?page=2",
        ),
        source(
            "jvn",
            "JVNDB-2026-015678: サンプル",
            "Cedarにおける脆弱性。バージョン0.1.0から0.19.0未満の間に"
            "サービス拒否 (DoS) 脆弱性が存在していました。",
            "https://jvndb.jvn.jp/ja/JVNDB-2026-015678",
        ),
        source(
            "nvd",
            "Information Technology Laboratory",
            "A service crash is possible. Affected Products "
            "cedar-team | Cedar | Affected < 0.23.1rc0",
            "https://nvd.nist.gov/vuln/detail/CVE-2026-41002",
        ),
    )
    state = InvestigationState(
        case_id="sample",
        case_revision=1,
        goal="比较各公告的影响范围和修复版本。",
        updated_at=datetime.now(UTC),
    )
    base = DecisionDraft(
        case_id="sample", case_revision=1, stop_reason="review", model_prompt_revision="fixture"
    )
    result = await review_sources(
        None, state, batch, base, [], {}, source_decision=None, chinese=True
    )
    text = " ".join(p.text for p in result.report_paragraphs)
    fields = result.answer_payload["web_analysis"]["supported_fields"]
    assert all(item["ref"] != "index" for item in fields)
    assert {(i["label"], i["value"]) for i in fields if i["field"] == "affected"} == {
        ("CVE-2026-41001", ">= 0.22.0, < 0.24.0"),
        ("JVNDB-2026-015678", ">= 0.1.0, < 0.19.0"),
        ("CVE-2026-41002", "< 0.23.1rc0"),
    }
    assert "JVN" in text and "NVD" in text and "服务可用性" in text and "0.23.1rc0" in text
    assert not any(
        marker in text for marker in ("providerMetadata", "score", "サービス", "affected")
    )
    assert len(result.report_paragraphs) <= 5 and all(
        c.locator.get("url") for c in result.citations
    )
    assert not any(i["field"] == "fixed" for i in fields)


def test_fields_exclude_mismatched_ids_and_do_not_promote_a_title_or_negation():
    batch = receipt(
        source(
            "mixed",
            "CVE-2026-41003",
            "CVE-2026-41004 is affected before 5.0.",
            "https://docs.example.org/41003",
        ),
        source(
            "versions",
            "CVE-2026-41005: fixed in 9.9",
            "Version 4.1 is not a confirmed fix. Version 2.5 is not affected.",
            "https://docs.example.org/41005",
        ),
    )
    fields = _options(batch)
    assert [o.field for o in fields if o.ref == "mixed"] == ["record"]
    parsed = {(o.field, o.value) for o in fields if o.ref == "versions"}
    assert ("fix_unconfirmed", "4.1") in parsed and ("unaffected", "2.5") in parsed
    assert not any(o.field == "fixed" for o in fields)
    repeated = source(
        "title-only",
        "CVE-2026-41006 fixed in 9.9",
        "### CVE-2026-41006 fixed in 9.9",
        "https://docs.example.org/41006",
    )
    assert [option.field for option in _options(receipt(repeated))] == ["record"]
