from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from re import fullmatch
from typing import Protocol, cast

from pydantic import BaseModel, Field, JsonValue
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.investigation.perception.contracts import Percept
from packages.investigation.runtime.context import (
    materialize_investigation_context_fragments,
    materialize_investigation_prompt,
)
from packages.investigation.runtime.contracts import (
    DelegationAction,
    InvestigationAction,
    InvestigationFrame,
    InvestigationPlannerDecision,
    PerceptionAction,
    StatePatchAction,
    StopAction,
    WaitAction,
)
from packages.investigation.skills.contracts import SkillDisclosureLevel
from packages.investigation.skills.materialize import materialize_skill_selection
from packages.investigation.skills.resolver import SkillResolutionContext, SkillResolver
from packages.investigation.skills.service import SkillStore
from packages.runtime.read import BudgetExceeded, execution_deadline, remaining_model_tokens
from packages.shared.model_provider import ModelProvider
from packages.task_runtime.context.contracts import ContextRefresh
from packages.task_runtime.context.materializer import (
    ContextMaterializer,
    FragmentCacheClass,
    FragmentTrustClass,
    MaterializedFragment,
    PromptAssembly,
)
from packages.task_runtime.context.service import refresh_context
from packages.task_runtime.contracts.roles import canonical_roles
from packages.task_runtime.storage.service import (
    get_task_context,
    update_task_context,
)


class PlannerCapabilityContext(BaseModel):
    capability_view_revision: str = "capability-view:none"
    execution_profile_revision: str | None = None
    visible_capability_classes: list[str] = Field(default_factory=list)
    disclosure_fragments: list[MaterializedFragment] = Field(default_factory=list)
    dynamic_fragments: list[MaterializedFragment] = Field(default_factory=list)
    runtime_disclosure_refs: set[str] = Field(default_factory=set)


class PlannerCapabilityContextProvider(Protocol):
    async def resolve(
        self,
        *,
        task_run_id: str,
        frame: InvestigationFrame,
    ) -> PlannerCapabilityContext: ...


class EmptyPlannerCapabilityContextProvider:
    async def resolve(
        self,
        *,
        task_run_id: str,
        frame: InvestigationFrame,
    ) -> PlannerCapabilityContext:
        del task_run_id, frame
        return PlannerCapabilityContext()


class PromptAssemblyRecorder(Protocol):
    async def persist(
        self,
        session: AsyncSession,
        *,
        assembly: PromptAssembly,
        context_manifest_ref: str,
    ) -> None: ...


class NullPromptAssemblyRecorder:
    async def persist(
        self,
        session: AsyncSession,
        *,
        assembly: PromptAssembly,
        context_manifest_ref: str,
    ) -> None:
        del session, assembly, context_manifest_ref


class SourceInvestigationPlannerDecision(BaseModel):
    """Non-vulnerability objects use local perception and the existing M4 state gate."""

    action: PerceptionAction | StatePatchAction | WaitAction | StopAction = Field(
        discriminator="kind"
    )
    decision_note: str | None = None


_SOURCE_EVIDENCE_GUIDANCE = MaterializedFragment.build(
    kind="source_investigation_guidance",
    source_ref="runtime-guidance:source-investigation-v6",
    source_revision="source-investigation-v6",
    trust_class=FragmentTrustClass.RUNTIME_CONTROL,
    cache_class=FragmentCacheClass.TASK_STABLE,
    content={
        "instruction": (
            "Investigate the user's actual question, not every available object attribute. "
            "For a repository/security/relationship investigation, language, license, stars "
            "and timestamps alone do not answer the question. Start with TRACE on the "
            "bound object: it follows both incoming and outgoing relations, whereas EXPAND "
            "only follows outgoing relations. Inspect relevant linked advisories, pull "
            "requests, releases or packages using the visible relation source/target object_id "
            "(the linked object may be the source of an incoming edge). Perception relations "
            "carry navigation coordinates; its evidence handles support the association. "
            "Do not discard an edge merely because its relation candidate has no inline "
            "evidence_ref; use the accompanying evidence candidates. Then SEARCH for a short "
            "project name alone (for example the repository basename, not owner/name), or "
            "incident name to find material beyond those edges. SEARCH reads indexed "
            "documents using an AND query: adding many security keywords can hide relevant "
            "passages. It does not read the live web; do not claim an external search occurred. "
            "If the EvidenceNeed asks for current primary or authority evidence missing "
            "from the local index, use OBSERVE_EXTERNAL for one registered source listed "
            "in official_external_observation. Bind target.object_id to this task's object, "
            "set exactly one target.source_ids entry, and set target.query_text to a "
            "known URL on that source or a focused document title/query. The runtime "
            "reads the bounded source index when query_text is not a URL. Read the "
            "returned excerpt, canonical URL, source role and promoted evidence_ref; "
            "record only what the source actually supports. A no-match result does not "
            "prove absence and should lead to a different relevant source or an open gap. "
            "For a bound GitHub development object, use the registered GitHub external "
            "observation when current issue, pull request, commit or release evidence is "
            "needed. Supply the exact same-repository URL if a linked record is the "
            "target; a pull request read includes changed-file patches. Distinguish code "
            "changes actually visible in the patch from claims in a title or description. "
            "To verify whether a fix commit entered a published release tag, read an "
            "exact same-repository /compare/<commit-sha>...<release-tag> URL; only an "
            "ahead/identical comparison after a published release lookup establishes that "
            "commit ancestry. It does not establish which artifact is deployed. "
            "A pull request title is a lead, not proof of a vulnerability or a fix. "
            "For source/document questions, prioritize the requested passages and comparison "
            "dimensions. INSPECT returns at most eight document chunks at a time; when "
            "the Percept says more_document_chunks, inspect the same object with "
            "target.document_offset set to the reported offset, or SEARCH for a focused "
            "section. Persist question-relevant supported subfindings as soon as their "
            "citable passages are available, batching related findings into one StatePatch "
            "with multiple operations instead of spending one model call per metadata field. "
            "Do not wait until every target or comparison dimension is covered before "
            "recording a supported fact. Leave resolves_need_id empty until the whole "
            "EvidenceNeed is satisfied, including requested relationships, conflicts and "
            "external context. Recording object metadata does not resolve those dimensions. "
            "Write findings as readable sentences with the actual object name; use stable "
            "IDs in target_ref, not in the prose. Use the question's language. Use only "
            "evidence_refs visible in the Percepts. For a retrieved document, use "
            "target_ref='object:<candidate.object_id>' and attribute the finding to that "
            "document (for example, the paper reports X); its evidence supports the source "
            "document, not an independently verified assertion about the Case repository. "
            "For relation evidence, use a supported endpoint object. If a relevant search "
            "hit has no evidence_ref, INSPECT its object_id to check the source before "
            "declaring it uncitable. A source's silence "
            "is not proof of a negative "
            "fact. If coverage remains incomplete after a focused search, record each "
            "material gap as an unknown StatePatch without evidence_refs or resolves_need_id, "
            "then WAIT or STOP. Do not repeat the same inspection or claim all questions "
            "are resolved because no conflict has yet been recorded."
            " StatePatch target_ref accepts only object:<id> or incident:<id>, never "
            "relation:<id>. When resolution_deferred appears, partial findings were saved "
            "but the EvidenceNeed remains open; seek the missing source role or independent "
            "source instead of resubmitting the same resolution. "
            "When state_patch_rejected appears, correct the rejected "
            "operation using the retained source evidence instead of repeating it."
        )
    },
)


_DELEGATION_RECOVERY_GUIDANCE = MaterializedFragment.build(
    kind="delegation_recovery_guidance",
    source_ref="runtime-guidance:delegation-recovery-v1",
    source_revision="delegation-recovery-v1",
    trust_class=FragmentTrustClass.RUNTIME_CONTROL,
    cache_class=FragmentCacheClass.TASK_STABLE,
    content={
        "instruction": (
            "The delegated enrichment child ended without completing. Its failure is not "
            "evidence that the investigated claim is false or that the parent task is "
            "finished. Read the child status and stop reason in the latest Percept. Do not "
            "delegate the same target and dimensions again. Inspect existing canonical "
            "evidence or choose another registered source through the permitted external "
            "observation capability. Preserve supported partial findings through the State "
            "Gate. If no permitted route can resolve the EvidenceNeed, record the remaining "
            "gap as unknown and stop with a specific short reason."
        )
    },
)


class ModelInvestigationPlanner:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        provider: ModelProvider,
        *,
        materializer: ContextMaterializer,
        skill_resolver: SkillResolver | None = None,
        skill_store: SkillStore | None = None,
        capability_context_provider: PlannerCapabilityContextProvider | None = None,
        prompt_assembly_recorder: PromptAssemblyRecorder | None = None,
        model_token_reservation_per_attempt: int = 32768,
        stream_name: str = "secfusion:task-events",
        now: Callable[[], datetime] | None = None,
    ) -> None:
        if model_token_reservation_per_attempt < 1:
            raise ValueError("model token reservation must be positive")
        self._session_factory = session_factory
        self._provider = provider
        self._materializer = materializer
        self._skill_store = skill_store or SkillStore()
        self._skill_resolver = skill_resolver or SkillResolver(self._skill_store)
        self._capability_context_provider = (
            capability_context_provider or EmptyPlannerCapabilityContextProvider()
        )
        self._prompt_assembly_recorder = prompt_assembly_recorder or NullPromptAssemblyRecorder()
        self._model_token_reservation_per_attempt = model_token_reservation_per_attempt
        self._stream_name = stream_name
        self._now = now or (lambda: datetime.now(UTC))

    async def next_action(self, frame: InvestigationFrame) -> InvestigationAction:
        capability_context = await self._capability_context_provider.resolve(
            task_run_id=frame.task_run_id,
            frame=frame,
        )
        async with self._session_factory() as session, session.begin():
            manifest = await get_task_context(session, frame.task_run_id)
            context_fragments = await materialize_investigation_context_fragments(
                session,
                manifest,
            )
            object_types = _task_target_types(context_fragments, frame.state.targets)
            source_task = object_types != ["Vulnerability"]
            role = canonical_roles()["InvestigationRole"]
            selection = await self._skill_resolver.resolve(
                session,
                task=frame.task_contract,
                role=role,
                context=SkillResolutionContext(
                    task_run_id=frame.task_run_id,
                    object_types=object_types,
                    visible_capability_classes=capability_context.visible_capability_classes,
                    available_inputs=[
                        "task_contract",
                        "investigation_state",
                        *(["last_percept"] if frame.last_percept is not None else []),
                    ],
                    state_signature=f"case:{frame.state.case_id}@{frame.state.case_revision}",
                    capability_view_revision=capability_context.capability_view_revision,
                ),
                evidence_need=frame.selected_need,
            )
            if selection.selected_skill_ref is not None and selection.selected_skill_ref not in set(
                manifest.skill_selection_refs
            ):
                manifest = refresh_context(
                    manifest,
                    ContextRefresh(
                        context_revision=manifest.context_revision + 1,
                        knowledge_revision=manifest.knowledge_revision,
                        investigation_state_ref=manifest.investigation_state_ref,
                        add_skill_selection_refs=[selection.selected_skill_ref],
                        cache_hint=None,
                    ),
                )
                await update_task_context(
                    session,
                    run_id=frame.task_run_id,
                    manifest=manifest,
                    stream_name=self._stream_name,
                    producer="InvestigationRole:SkillResolver",
                )

            skill_fragments = await materialize_skill_selection(
                session,
                selection=selection,
                disclosure_level=SkillDisclosureLevel.PROCEDURE,
                store=self._skill_store,
                visible_capabilities=set(capability_context.visible_capability_classes),
                available_state_refs={fragment.source_ref for fragment in context_fragments},
                procedure_entry=frame.iteration == 1 and frame.last_percept is None,
            )
            # A gate rejection is the latest feedback, but is not a source Percept in
            # recent_percepts. Keep it alongside the evidence needed to correct the patch.
            percepts = list(frame.recent_percepts)
            if frame.last_percept is not None and all(
                item.percept_id != frame.last_percept.percept_id for item in percepts
            ):
                percepts.append(frame.last_percept)
            delegation_failed = any(
                item.startswith("delegated_enrichment_")
                for percept in percepts
                for item in percept.unresolved
            )
            ephemeral = [
                fragment
                for percept in percepts
                if percept is not None
                for fragment in _percept_fragments(percept)
            ]
            object_ref_aliases = _visible_object_ref_aliases([*context_fragments, *ephemeral])
            assembly = await materialize_investigation_prompt(
                session,
                task_run_id=frame.task_run_id,
                materializer=self._materializer,
                disclosure_fragments=[
                    *capability_context.disclosure_fragments,
                    *(
                        item
                        for item in skill_fragments
                        if item.cache_class is FragmentCacheClass.TASK_STABLE
                    ),
                    *([_SOURCE_EVIDENCE_GUIDANCE] if source_task else []),
                    *([_DELEGATION_RECOVERY_GUIDANCE] if delegation_failed else []),
                ],
                additional_dynamic_fragments=[
                    *capability_context.dynamic_fragments,
                    *(
                        item
                        for item in skill_fragments
                        if item.cache_class is FragmentCacheClass.STATE_DYNAMIC
                    ),
                ],
                ephemeral_fragments=ephemeral,
                runtime_disclosure_refs=(
                    capability_context.runtime_disclosure_refs
                    | ({_SOURCE_EVIDENCE_GUIDANCE.source_ref} if source_task else set())
                    | ({_DELEGATION_RECOVERY_GUIDANCE.source_ref} if delegation_failed else set())
                ),
                percept_refs=[item.source_ref for item in ephemeral],
                execution_profile_revision=capability_context.execution_profile_revision,
            )
            await self._prompt_assembly_recorder.persist(
                session,
                assembly=assembly,
                context_manifest_ref=f"context:{manifest.context_id}",
            )

        async with self._session_factory() as session, session.begin():
            remaining = await remaining_model_tokens(session, manifest.budget_ref)
            deadline = await execution_deadline(session, assembly.execution_id)
        wall_seconds = (deadline - self._now()).total_seconds() if deadline is not None else None
        if wall_seconds is not None and wall_seconds <= 0:
            return StopAction(reason="deadline_reached")
        if remaining is not None and remaining < self._model_token_reservation_per_attempt:
            return StopAction(reason="budget_exhausted")

        prompt_revision = (
            "investigation-model-v4-source" if source_task else "investigation-model-v1"
        )
        request = assembly.to_model_request()
        request = request.model_copy(
            update={
                "metadata": {
                    **request.metadata,
                    "model_purpose": "m5.investigation_plan",
                "retry_truncated_output": False,
                    "prompt_revision": prompt_revision,
                    "request_owner_ref": f"task-run:{frame.task_run_id}",
                    "execution_id": assembly.execution_id,
                    "task_run_id": assembly.task_run_id,
                    "case_id": frame.state.case_id,
                    "prompt_assembly_id": assembly.assembly_id,
                    "budget_ref": manifest.budget_ref,
                    **(
                        {
                            "model_token_reservation": self._model_token_reservation_per_attempt,
                        }
                        if remaining is not None
                        else {}
                    ),
                    **({"model_wall_seconds": wall_seconds} if wall_seconds is not None else {}),
                    "planner": prompt_revision,
                    "iteration": frame.iteration,
                    "selected_need_id": (
                        frame.selected_need.need_id if frame.selected_need is not None else None
                    ),
                    "model_payload_persistence": "redacted_runtime_artifact",
                    "model_provider": f"{self._provider.name}@{self._provider.version}",
                }
            }
        )
        response_model = (
            InvestigationPlannerDecision
            if "Vulnerability" in object_types
            else SourceInvestigationPlannerDecision
        )
        try:
            decision = cast(
                InvestigationPlannerDecision | SourceInvestigationPlannerDecision,
                await self._provider.generate_structured(request, response_model),
            )
        except BudgetExceeded:
            # A retry or a concurrent reservation can consume the allowance after the read.
            return StopAction(reason="budget_exhausted")
        except TimeoutError:
            if deadline is not None and self._now() >= deadline:
                return StopAction(reason="deadline_reached")
            raise
        return _normalize_action(
            decision.action,
            frame=frame,
            assembly_hash=assembly.assembly_hash,
            provider_ref=f"{self._provider.name}@{self._provider.version}",
            budget_ref=manifest.budget_ref,
            object_ref_aliases=object_ref_aliases,
        )


def _task_target_types(
    fragments: list[MaterializedFragment], target_object_ids: list[str]
) -> list[str]:
    result: set[str] = set()
    targets = set(target_object_ids)
    for fragment in fragments:
        if fragment.kind != "knowledge_object" or not isinstance(fragment.content, dict):
            continue
        if fragment.content.get("object_id") not in targets:
            continue
        object_type = fragment.content.get("object_type")
        if isinstance(object_type, str) and object_type:
            result.add(object_type)
    return sorted(result)


def _percept_fragments(percept: Percept | None) -> list[MaterializedFragment]:
    if percept is None:
        return []
    source_ref = (
        percept.percept_id
        if percept.percept_id.startswith("percept:")
        else f"percept:{percept.percept_id}"
    )
    return [
        MaterializedFragment.build(
            kind="percept",
            source_ref=source_ref,
            source_revision=percept.request_id,
            trust_class=FragmentTrustClass.UNTRUSTED_EXTERNAL,
            cache_class=FragmentCacheClass.EPHEMERAL,
            content=cast(JsonValue, percept.model_dump(mode="json")),
        )
    ]


def _normalize_action(
    action: InvestigationAction,
    *,
    frame: InvestigationFrame,
    assembly_hash: str,
    provider_ref: str,
    budget_ref: str,
    object_ref_aliases: dict[str, str] | None = None,
) -> InvestigationAction:
    if isinstance(action, PerceptionAction):
        request_id = f"perception:{frame.task_run_id}:{frame.iteration}:{assembly_hash[:16]}"
        request = action.request.model_copy(
            update={
                "request_id": request_id,
                "case_id": frame.state.case_id,
                "need_id": frame.selected_need.need_id if frame.selected_need else None,
                "budget_ref": budget_ref,
            }
        )
        return PerceptionAction(request=request)
    if isinstance(action, StatePatchAction):
        patch_id = f"patch:{frame.task_run_id}:{frame.iteration}:{assembly_hash[:16]}"
        operations = [
            operation.model_copy(
                update={
                    "target_ref": _normalize_patch_target_ref(
                        operation.target_ref,
                        frame=frame,
                        object_ref_aliases=object_ref_aliases or {},
                    )
                }
            )
            for operation in action.patch.operations
        ]
        patch = action.patch.model_copy(
            update={
                "patch_id": patch_id,
                "case_id": frame.state.case_id,
                "base_case_revision": frame.state.case_revision,
                "operations": operations,
                "producer": f"InvestigationRole:model:{provider_ref}",
                "model_prompt_revision": assembly_hash,
            }
        )
        return StatePatchAction(patch=patch)
    if isinstance(action, DelegationAction):
        identity = sha256(
            (
                f"{frame.task_run_id}|"
                f"{action.request.target_object_id}|{action.request.cve_id}|"
                f"{','.join(sorted(action.request.required_dimensions))}"
            ).encode()
        ).hexdigest()[:24]
        return DelegationAction(
            request=action.request.model_copy(update={"delegation_id": f"delegation:{identity}"})
        )
    if isinstance(action, (StopAction, WaitAction)):
        # The model may put a paragraph in `reason`, but TaskRun stores a bounded
        # machine-readable stop code. Prose belongs in its decision note and Case state.
        reason = action.reason.strip()
        if fullmatch(r"[a-z][a-z0-9_.:-]{0,89}", reason) is None:
            reason = (
                "planner_stop_unstructured_reason"
                if isinstance(action, StopAction)
                else "waiting_for_evidence"
            )
        return action.model_copy(update={"reason": reason})
    return action


def _normalize_patch_target_ref(
    target_ref: str | None,
    *,
    frame: InvestigationFrame,
    object_ref_aliases: dict[str, str] | None = None,
) -> str | None:
    if target_ref is None:
        return None
    if target_ref in set(frame.state.targets):
        return f"object:{target_ref}"
    alias = (object_ref_aliases or {}).get(target_ref)
    if alias is not None:
        return alias
    return target_ref


def _visible_object_ref_aliases(fragments: list[MaterializedFragment]) -> dict[str, str]:
    """Map model-visible object identities to the stable M4 target-ref form.

    Knowledge-object fragments can embed relation targets as full object views. The model may
    therefore emit a canonical key (for example ``software-version:npm:knowns:0.30.0``) even
    though the M4 write gate intentionally accepts only stable ``object:<uuid>`` refs. Resolve
    aliases only from the already-materialized Evidence World that was shown to the model; do not
    perform a broader database lookup or weaken M4 validation.
    """

    aliases: dict[str, str] = {}
    for fragment in fragments:
        _collect_object_ref_aliases(fragment.content, aliases)
    return aliases


def _collect_object_ref_aliases(value: JsonValue, aliases: dict[str, str]) -> None:
    if isinstance(value, dict):
        object_id = value.get("object_id")
        canonical_key = value.get("canonical_key")
        if isinstance(object_id, str) and object_id:
            stable_ref = f"object:{object_id}"
            aliases.setdefault(object_id, stable_ref)
            aliases.setdefault(stable_ref, stable_ref)
            if isinstance(canonical_key, str) and canonical_key:
                aliases.setdefault(canonical_key, stable_ref)
        for child in value.values():
            _collect_object_ref_aliases(child, aliases)
        return
    if isinstance(value, list):
        for child in value:
            _collect_object_ref_aliases(child, aliases)
