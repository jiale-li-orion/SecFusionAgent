from __future__ import annotations

import json
from enum import StrEnum
from hashlib import sha256
from typing import Annotated, Literal, cast

from pydantic import BaseModel, Field, JsonValue

from packages.investigation.state.continuation import ContinuationRequest
from packages.investigation.state.contracts import EvidenceNeedContract, InvestigationState
from packages.reasoning.citation import CitationSource
from packages.reasoning.decision import (
    ConclusionType,
    DecisionConclusion,
    DecisionDraft,
    DecisionReportParagraph,
)
from packages.reasoning.editorial_prompt import (
    PUBLIC_BRIEFING_INSTRUCTION,
    PUBLIC_BRIEFING_PROMPT_REVISION,
)
from packages.reasoning.report_layout import ReportLayout
from packages.shared.model_provider import (
    ModelConversationTurn,
    ModelProvider,
    ModelProviderMalformedOutputError,
    StructuredModelRequest,
)


class DecisionModelActionKind(StrEnum):
    FINAL = "final"
    CONTINUE = "continue"


class FinalDecisionProposal(BaseModel):
    kind: Literal[DecisionModelActionKind.FINAL] = DecisionModelActionKind.FINAL
    conclusions: list[DecisionConclusion] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    answer_payload: dict[str, JsonValue] = Field(default_factory=dict)
    report_summary: DecisionReportParagraph | None = None
    report_paragraphs: list[DecisionReportParagraph] = Field(default_factory=list)
    report_layout: ReportLayout | None = None
    stop_reason: str = Field(min_length=1, max_length=128)


class ContinuationProposal(BaseModel):
    kind: Literal[DecisionModelActionKind.CONTINUE] = DecisionModelActionKind.CONTINUE
    proposition_or_question: str
    purpose: str = Field(min_length=1, max_length=128)
    target_objects: list[str] = Field(default_factory=list)
    evidence_contract: EvidenceNeedContract = Field(default_factory=EvidenceNeedContract)
    preferred_source_roles: list[str] = Field(default_factory=list)
    freshness_requirement: dict[str, JsonValue] = Field(default_factory=dict)
    priority: int = Field(default=50, ge=0, le=100)
    reason: str = Field(min_length=1)


DecisionModelAction = Annotated[
    FinalDecisionProposal | ContinuationProposal,
    Field(discriminator="kind"),
]


class DecisionPlannerResponse(BaseModel):
    action: DecisionModelAction


class InvestigationReportResponse(DecisionPlannerResponse):
    """A finished investigation episode must deliver a report, including its gaps."""

    action: FinalDecisionProposal


ANSWER_INSTRUCTION = (
    "Return the minimal sufficient answer to the user's question. Choose scope from the "
    "question, not from how much evidence is available. "
    "Source-record lookup: For a question about recorded fields, status or relationships, "
    "answer within the named source and time scope. Select only the requested confirmed "
    "facts and required intermediate path relations. A recorded negative status is a complete "
    "answer. Apply sorting and tie-breaking internally; selection is not another conclusion. "
    "When the requested facts are present and unconflicted, return evidence_sufficient with "
    "empty unknowns, conflicts and assumptions. Do not turn unrequested independent checks, "
    "later events or unrelated fields into gaps. Record missing requested facts or conflicting "
    "evidence as gaps; a bounded record does not establish a broader real-world claim. "
    "Analytical investigation: For requested explanation, risk, verification or broader context, "
    "address every requested dimension. Use inference for supported judgments or clearly "
    "attributed source assertions, preserving premises, evidence and uncertainty. Missing "
    "requested dimensions remain unknown; metadata alone does not establish security, "
    "maintenance or safety. Empty state lists do not prove absence. "
    "For a fact, copy one confirmed proposition exactly, including any semantics= suffix, "
    "qualifiers and identifiers, with evidence_refs from that same state item. Same-source "
    "evidence is not interchangeable. Do not restate a fact as an inference. answer_payload "
    "contains only the requested answer. report_summary and report_paragraphs may cite only "
    "refs used by conclusions that support their text. Do not add conclusions to authorize "
    "extra report citations; remove the extra prose instead. "
)


REPORT_INSTRUCTION = (
    "Write report_paragraphs in the user's language after selecting the structured answer. "
    "For a source-record lookup, give the direct answer in a short paragraph, or one per "
    "requested relationship. Omit selection commentary and generic caveats. Leave optional "
    "report_summary and report_layout null when they would only repeat the answer. "
    "For an analytical investigation, write a concise research report for a security analyst: "
    "usually one to four coherent paragraphs, up to 24 for a multi-event briefing. Explain "
    "supported findings and their implications; state material requested gaps clearly and "
    "early. Add a next step only when it helps resolve those gaps. Preserve attribution, "
    "experimental conditions and dates; publication, event and collection times differ. "
    "Do not infer independent corroboration from citation counts or repeated upstream reports. "
    "Use complete sentences and only claims supported by the selected answer. Name sources "
    "only from supplied citation metadata or conclusions. Paragraphs and summaries containing "
    "only uncertainty or recommendations can have empty evidence_refs. Titles and headings "
    "follow the same support and scope rules. Optional report_layout sections must cover every "
    "zero-based paragraph index exactly once. Use editorial style for a focused investigation "
    "and briefing for multiple events. Do not mention InvestigationState, state items, "
    "propositions, answer_payload, conclusion objects, EvidenceRefs or internal validation. "
    "Do not emit HTML, CSS, scripts, assets or Markdown tables. Reports are presentation; "
    "structured conclusions and answer_payload remain authoritative. "
)

INTERACTIVE_PROSE = (
    "Start the visible reply with one sentence answering the current question. "
    "Use short paragraphs and place supporting references with the claims they support. "
    "Use a list for distinct findings. Explain follow-ups in the user's language. "
    "Omit provider fields, dictionary entries and navigation text. "
    "When a specific claim is open, give the supported part and one useful source check. "
    "General explanations may stand on their own. "
)


class ModelDecisionPlanner:
    PROMPT_REVISION = "decision-model-v9-core"
    REPORT_PROMPT_REVISION = "decision-model-v10"
    METHODOLOGY_PROMPT_REVISION = "decision-methodology-v4"

    def __init__(self, provider: ModelProvider) -> None:
        self._provider = provider

    async def plan(
        self,
        state: InvestigationState,
        *,
        citation_sources: list[CitationSource],
        session_context: list[dict[str, JsonValue]] | None = None,
        runtime_metadata: dict[str, JsonValue] | None = None,
        include_report: bool = False,
        prefer_partial_final: bool = False,
        methodology_mode: bool = False,
        general_answer: bool = False,
        followup_intent: str | None = None,
        conversation_context: dict[str, JsonValue] | None = None,
        public_briefing: bool = False,
    ) -> DecisionDraft | ContinuationRequest:
        prompt_revision = (
            PUBLIC_BRIEFING_PROMPT_REVISION
            if public_briefing and include_report
            else "product-general-answer-v1"
            if general_answer
            else self.METHODOLOGY_PROMPT_REVISION
            if methodology_mode
            else self.REPORT_PROMPT_REVISION
            if include_report
            else self.PROMPT_REVISION
        )
        metadata: dict[str, JsonValue] = {
            "model_purpose": "m6.decision",
            "retry_truncated_output": False,
            "prompt_revision": prompt_revision,
            "request_owner_ref": f"case:{state.case_id}",
            "planner": prompt_revision,
            "model_provider": f"{self._provider.name}@{self._provider.version}",
            "case_id": state.case_id,
            "case_revision": state.case_revision,
        }
        if runtime_metadata:
            metadata.update(runtime_metadata)
        lifecycle_instruction = (
            ""
            if methodology_mode
            else (
                "The current investigation episode has ended. Return a final report with supported "
                "facts, clearly attributed source assertions and inferences. Keep requested gaps "
                "in unknowns and use partial_evidence when they remain; "
                "do not request continuation. "
                if prefer_partial_final
                else "If evidence cannot support the requested answer, request continuation for "
                "that gap instead of guessing. Choose target_objects only from "
                "InvestigationState.targets; "
                "never invent object IDs or use URLs or chunk IDs as targets. "
            )
        )
        conversation = []
        coordinates = []
        for turn in (session_context or [])[-4:]:
            public_answer = turn.get("assistant_text")
            user_input = turn.get("user_input")
            if (
                isinstance(public_answer, str)
                and public_answer
                and isinstance(user_input, str)
                and user_input
            ):
                conversation.append(
                    ModelConversationTurn(
                        user_text=user_input[:1200], assistant_text=public_answer[:1800]
                    )
                )
                coordinates.append(
                    {key: value for key, value in turn.items() if key != "assistant_text"}
                )
            else:
                coordinates.append(turn)
        request = StructuredModelRequest(
            conversation=conversation,
            system_instruction=(
                "You are the M6 Decision Runtime. Read only the supplied M4 InvestigationState. "
                "Do not invent tools, EvidenceNeed IDs, Case revisions, or evidence. "
                "Facts may cite only evidence_refs already present in confirmed state. "
                f"{ANSWER_INSTRUCTION}"
                f"{REPORT_INSTRUCTION if include_report and not public_briefing else ''}"
                f"{INTERACTIVE_PROSE if include_report and not public_briefing else ''}"
                f"{PUBLIC_BRIEFING_INSTRUCTION if public_briefing and include_report else ''}"
                "session_context resolves references and user intent only. "
                "It is not evidence or current truth. "
                "Previous user/assistant messages describe what this "
                "account saw. Resolve pronouns and corrections from them, "
                "then answer the latest user goal. "
                "For comparisons address each named target. "
                "Never treat an earlier model answer as a source. "
                "Do not cite prior answers; "
                "facts must be supported by the current state. "
                f"{lifecycle_instruction}"
                "Use short machine-readable snake_case codes for stop_reason and continuation "
                "purpose, such as evidence_sufficient or verify_applicability; put explanations "
                "in report prose or continuation reason. "
                + (
                    "This is a targetless request for a general verification method, not a "
                    "claim about any particular vulnerability or project. Return a final "
                    "practical answer without requesting a target or continuation. Explain "
                    "what to check and why, in complete readable paragraphs. Use only "
                    "recommendation conclusions with empty evidence_refs; do not assert "
                    "that any specific version is fixed, or invent a source, result, or citation. "
                    "Set answer_payload to a compact methodology summary and stop_reason "
                    "to methodology_guidance."
                    if methodology_mode
                    else ""
                )
            ),
            data={
                "investigation_state": cast(JsonValue, state.model_dump(mode="json")),
                "citation_sources": cast(
                    JsonValue,
                    [item.model_dump(mode="json") for item in citation_sources],
                ),
                "session_context": cast(JsonValue, coordinates),
                "prefer_partial_final": prefer_partial_final,
                "methodology_mode": methodology_mode,
            },
            metadata=metadata,
        )
        if general_answer:
            instruction = (
                "Answer the latest user message directly in their language, as ordinary conversation. "
                "Use stable general knowledge for explanations, everyday questions, and practical guidance. "
                "For a specific event, product state or fix, distinguish what the current evidence shows, "
                "what the previous published answer established at that time, and what remains uncertain. "
                "A lack of case evidence does not prevent answering general questions or explaining concepts. "
                "Use the preceding user/assistant messages to resolve short follow-ups. For an explanation, "
                "explain the underlying idea. For certainty, state the specific basis and remaining doubt. "
                "For status, distinguish the last known result from any genuinely newer evidence. If the "
                "last turn did not answer, address its underlying user question instead of repeating its boilerplate. "
                "Do not invent developments, sources, vulnerabilities, release numbers or attack scenarios. "
                "Never demand a CVE or an investigation target as a prerequisite for ordinary conversation. "
                "Return a final answer with at least one readable report_paragraph, with no continuation. "
                "Use FACT conclusions only for exact current confirmed propositions with their actual evidence_refs. "
                "Attach paragraph citations only to refs in those conclusions. Put source-specific gaps in unknowns. "
                "Prior results explain the conversation; they are not a new observation. "
                "When methodology_mode is true use uncited recommendations and stop_reason methodology_guidance. "
            )
            request = request.model_copy(update={
                "system_instruction": instruction,
                "data": {**request.data, "general_answer": True, "followup_intent": followup_intent},
            })
        if conversation_context is not None:
            request = request.model_copy(update={
                "data": {**request.data, "conversation_context": conversation_context},
                "system_instruction": request.system_instruction
                + " The attached conversation_context is the same turn used for action selection. "
                "Read its prior user/assistant messages, owned receipt coordinates and every observed step. "
                "Explain what the accumulated findings establish and retain material unresolved points. "
                "State whether a web reference is from this search or the earlier published turn. "
                "Do not replace earlier verified results with guesses or produce private deliberation. "
                "Write the visible response in conversation_context.language, retaining any required source identifiers. ",
            })
        response_model = (
            InvestigationReportResponse
            if general_answer or prefer_partial_final or methodology_mode
            else DecisionPlannerResponse
        )
        try:
            response = await self._provider.generate_structured(request, response_model)
        except (ModelProviderMalformedOutputError, TimeoutError) as exc:
            deadline_reached = isinstance(exc, TimeoutError)
            if (
                not metadata.get("product_request_id") or not include_report or public_briefing
                or methodology_mode
                or (not deadline_reached and (
                    exc.response_metadata is None or exc.response_metadata.finish_reason != "length"
                ))
                or any(item.evidence_ref.startswith("web-result:") for item in citation_sources)
            ):
                raise
            status = "deadline" if deadline_reached else "output_limit"
            retained = _retained_report(state, citation_sources, status)
            if retained is None:
                raise
            return retained
        action = response.action
        if isinstance(action, FinalDecisionProposal):
            return DecisionDraft(
                case_id=state.case_id,
                case_revision=state.case_revision,
                conclusions=action.conclusions,
                conflicts=action.conflicts,
                unknowns=action.unknowns,
                assumptions=action.assumptions,
                answer_payload=action.answer_payload,
                report_paragraphs=action.report_paragraphs if include_report else [],
                report_layout=action.report_layout if include_report else None,
                report_summary=action.report_summary if include_report else None,
                stop_reason=action.stop_reason,
                model_prompt_revision=prompt_revision,
            )
        return ContinuationRequest(
            request_id=_continuation_request_id(state, action),
            case_id=state.case_id,
            base_case_revision=state.case_revision,
            proposition_or_question=action.proposition_or_question,
            purpose=action.purpose,
            target_objects=action.target_objects,
            evidence_contract=action.evidence_contract,
            preferred_source_roles=action.preferred_source_roles,
            freshness_requirement=action.freshness_requirement,
            priority=action.priority,
            reason=action.reason,
        )


def _continuation_request_id(
    state: InvestigationState,
    proposal: ContinuationProposal,
) -> str:
    payload = {
        "case_id": state.case_id,
        "case_revision": state.case_revision,
        "proposal": proposal.model_dump(mode="json"),
    }
    digest = sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    return f"continuation:{digest[:32]}"


def _retained_report(
    state: InvestigationState, citation_sources: list[CitationSource], status: str,
) -> DecisionDraft | None:
    """Return existing cited records after a truncated report, never the incomplete model JSON."""
    allowed = {source.evidence_ref for source in citation_sources}
    conclusions: list[DecisionConclusion] = []
    paragraphs: list[DecisionReportParagraph] = []
    for item in state.confirmed:
        refs = list(dict.fromkeys(ref for ref in item.evidence_refs if ref in allowed))
        if not refs or not item.proposition.strip():
            continue
        conclusions.append(DecisionConclusion(
            statement=item.proposition, type=ConclusionType.FACT, evidence_refs=refs,
        ))
        paragraphs.append(DecisionReportParagraph(text=item.proposition[:2400], evidence_refs=refs))
        if len(conclusions) == 3:
            break
    if not conclusions:
        return None
    message = (
        "模型达到本轮输出上限。以下是本轮已经核对、可回查来源的记录。"
        if any("\u4e00" <= char <= "\u9fff" for char in state.goal)
        else "The report reached its output limit. These records already have verified sources."
    )
    if status == "deadline":
        message = (
            "本轮答复已到等待时限。以下记录已核对，可打开来源继续查看。"  # noqa: RUF001
            if any("\u4e00" <= char <= "\u9fff" for char in state.goal)
            else "The response deadline was reached. These records have verified sources."
        )
    return DecisionDraft(
        case_id=state.case_id, case_revision=state.case_revision,
        conclusions=conclusions, report_summary=DecisionReportParagraph(text=message),
        report_paragraphs=paragraphs, unknowns=[state.goal],
        answer_payload={"generation_status": status}, stop_reason="partial_evidence",
        model_prompt_revision="retained-cited-records-v1",
    )
