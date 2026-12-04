from __future__ import annotations

import json
from typing import Any

from packages.intelligence.knowledge.read import KnowledgeObjectView
from packages.investigation.state.contracts import InvestigationState
from packages.reasoning.decision import (
    ConclusionType,
    DecisionConclusion,
    DecisionDraft,
    DecisionReportParagraph,
)


def direct_field_answer(
    state: InvestigationState, view: KnowledgeObjectView, predicate: str,
) -> DecisionDraft | None:
    """Render a single supported scalar from the same M4 proposition used by M6."""
    matches = [claim for claim in view.claims if claim.predicate == predicate]
    if len(matches) != 1:
        return None
    claim = matches[0]
    if (
        not claim.evidence or isinstance(claim.value, bool)
        or not isinstance(claim.value, (str, int, float))
        or claim.qualifier.get("vocabulary_scope") == "source_specific"
    ):
        return None
    statement = render_claim_fact(
        view.canonical_key, predicate, claim.value, qualifier=claim.qualifier
    )
    refs = list(dict.fromkeys(item.evidence_ref for item in claim.evidence))
    labels = {
        "cvss_score": "CVSS 评分",
        "cvss_severity": "CVSS 严重程度",
        "cvss_vector": "CVSS 向量",
    }
    target = view.canonical_key.removeprefix("cve:")
    labels_en = predicate.replace("_", " ").replace("cvss", "CVSS")
    paragraph = (
        f"{target} 的{labels[predicate]}为 {claim.value}。"
        if any("\u4e00" <= char <= "\u9fff" for char in state.goal)
        else f"{target} has a {labels_en} of {claim.value}."
    )
    return DecisionDraft(
        case_id=state.case_id,
        case_revision=state.case_revision,
        conclusions=[
            DecisionConclusion(type=ConclusionType.FACT, statement=statement, evidence_refs=refs)
        ],
        answer_payload={predicate: claim.value},
        report_paragraphs=[DecisionReportParagraph(text=paragraph, evidence_refs=refs)],
        stop_reason="evidence_sufficient",
        model_prompt_revision="product-field-read-v1",
    )


def direct_score_order(
    state: InvestigationState, views: list[KnowledgeObjectView]
) -> DecisionDraft | None:
    if len(views) != 2:
        return None
    scores: dict[str, float] = {}
    facts: list[DecisionConclusion] = []
    paragraphs: list[DecisionReportParagraph] = []
    for view in views:
        answer = direct_field_answer(state, view, "cvss_score")
        if answer is None:
            return None
        value = answer.answer_payload["cvss_score"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 10:
            return None
        scores[view.canonical_key.removeprefix("cve:")] = value
        facts.extend(answer.conclusions)
        paragraphs.extend(answer.report_paragraphs)
    left, right = scores
    higher = max(scores, key=lambda key: scores[key]) if scores[left] != scores[right] else None
    conclusion = f"{higher} 的 CVSS 评分较高。" if higher else "两个漏洞的 CVSS 评分相同。"
    refs = list(dict.fromkeys(ref for fact in facts for ref in fact.evidence_refs))
    return DecisionDraft(
        case_id=state.case_id,
        case_revision=state.case_revision,
        conclusions=[
            *facts,
            DecisionConclusion(
                type=ConclusionType.INFERENCE, statement=conclusion, evidence_refs=refs
            ),
        ],
        report_paragraphs=[
            *paragraphs,
            DecisionReportParagraph(text=conclusion, evidence_refs=refs),
        ],
        stop_reason="evidence_sufficient",
        answer_payload={"scores": scores, "higher": higher},
        model_prompt_revision="product-field-comparison-v1",
    )


def render_claim_fact(
    subject_key: str,
    predicate: str,
    value: object,
    *,
    qualifier: dict[str, object] | None = None,
) -> str:
    base = f"{subject_key} {predicate} = {_render(value)}"
    semantics = compact_claim_semantics(predicate, qualifier or {})
    if not semantics:
        return base
    return f"{base} semantics={_render(semantics)}"


def compact_claim_semantics(
    predicate: str,
    qualifier: dict[str, object],
) -> dict[str, object]:
    """Preserve qualifier fields only when they are part of the claim's semantic identity."""

    result: dict[str, object] = {}
    if qualifier.get("vocabulary_scope") == "source_specific":
        source_id = qualifier.get("source_id")
        if source_id not in (None, ""):
            result["source_id"] = source_id
    if predicate not in {"epss_probability", "epss_percentile"}:
        return result
    source_semantics = qualifier.get("source_semantics")
    if source_semantics not in (None, ""):
        result["source_semantics"] = source_semantics
    elif "source_id" not in result:
        source_id = qualifier.get("source_id")
        if source_id not in (None, ""):
            result["source_id"] = source_id
    score_date = qualifier.get("score_date")
    if score_date not in (None, ""):
        result["score_date"] = score_date
    return result


def render_relation_fact(
    source_key: str,
    relation_type: str,
    target_key: str,
    *,
    qualifier: dict[str, object],
    target_properties: dict[str, object] | None = None,
) -> str:
    semantics = compact_relation_semantics(
        qualifier,
        target_properties=target_properties or {},
    )
    base = f"{source_key} {relation_type} {target_key}"
    if not semantics:
        return base
    return f"{base} semantics={_render(semantics)}"


def compact_relation_semantics(
    qualifier: dict[str, object],
    *,
    target_properties: dict[str, object],
) -> dict[str, object]:
    """Keep relation meaning while dropping provenance-only and bulky snapshot payloads."""

    result: dict[str, object] = {}
    for key in (
        "state",
        "source_semantics",
        "source_status",
        "csaf_status",
        "version_range",
        "platform",
        "scope",
        "justification",
    ):
        value = qualifier.get(key)
        if value not in (None, {}, []):
            result[key] = value

    product_context = qualifier.get("product_context")
    if isinstance(product_context, dict):
        compact = _compact_product_context(product_context)
        if compact:
            result["product_context"] = compact

    configuration = qualifier.get("configuration")
    if isinstance(configuration, dict):
        compact_configuration = _compact_configuration(configuration)
        if compact_configuration:
            result["configuration"] = compact_configuration

    target_context = _compact_target_context(target_properties)
    if target_context and qualifier.get("source_semantics") != "csaf_vex":
        result["target_context"] = target_context
    return result


def _compact_product_context(value: dict[str, Any]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key in ("relationship_category",):
        item = value.get(key)
        if item not in (None, ""):
            result[key] = item
    for key in ("component", "platform"):
        item = value.get(key)
        if not isinstance(item, dict):
            continue
        compact = {
            nested_key: item[nested_key]
            for nested_key in ("product_id", "name", "purl", "cpe")
            if item.get(nested_key) not in (None, "")
        }
        if compact:
            result[key] = compact
    return result


def _compact_configuration(value: dict[str, Any]) -> dict[str, object]:
    return {
        key: value[key]
        for key in (
            "root_index",
            "root_operator",
            "root_negate",
            "node_path",
            "node_operator",
            "node_negate",
            "match_criteria_id",
            "match_index",
        )
        if value.get(key) not in (None, "", [], {})
    }


def _compact_target_context(value: dict[str, Any]) -> dict[str, object]:
    return {
        key: value[key]
        for key in (
            "display_name",
            "name",
            "vendor",
            "product",
            "package",
            "version",
            "csaf_product_id",
            "identity_scheme",
        )
        if value.get(key) not in (None, "")
    }


def _render(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
