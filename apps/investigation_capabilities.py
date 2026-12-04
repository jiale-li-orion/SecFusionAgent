from __future__ import annotations

import json
from hashlib import sha256
from typing import cast

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.investigation.perception.runtime import LocalReadOperators
from packages.investigation.runtime.contracts import InvestigationFrame
from packages.investigation.runtime.planner import PlannerCapabilityContext
from packages.runtime.capability.contracts import ExecutionClass
from packages.runtime.capability.registry import CapabilityRegistry
from packages.runtime.execution.service import ExecutionRunService
from packages.runtime.policy.engine import StaticPolicyEngine
from packages.task_runtime.context.materializer import (
    FragmentCacheClass,
    FragmentTrustClass,
    MaterializedFragment,
)
from packages.task_runtime.contracts.execution import ExecutionEnvelope
from packages.task_runtime.contracts.models import EffectCeiling, effect_within_ceiling
from packages.task_runtime.contracts.roles import canonical_roles
from packages.task_runtime.storage.service import get_task_run


class CapabilityPlannerContextProvider:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        registry: CapabilityRegistry,
        policy_engine: StaticPolicyEngine,
        *,
        semantic_class_map: dict[str, list[str]] | None = None,
        local_reads: LocalReadOperators | None = None,
        healthy_refs: set[str] | None = None,
        available_execution_classes: set[ExecutionClass] | None = None,
        satisfiable_obligation_kinds: set[str] | None = None,
        execution_service: ExecutionRunService | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._registry = registry
        self._local_reads = local_reads
        self._policy = policy_engine
        self._semantic_class_map = {
            key: sorted(set(values)) for key, values in (semantic_class_map or {}).items()
        }
        self._healthy_refs = healthy_refs
        self._available_execution_classes = available_execution_classes
        self._satisfiable_obligation_kinds = satisfiable_obligation_kinds or set()
        self._execution = execution_service or ExecutionRunService()

    async def resolve(
        self,
        *,
        task_run_id: str,
        frame: InvestigationFrame,
    ) -> PlannerCapabilityContext:
        async with self._session_factory() as session:
            run = await get_task_run(session, task_run_id)
            envelope = await self._execution.get(session, run.execution_envelope_ref)
        visible = self._registry.visible_capabilities(
            task=frame.task_contract,
            task_run_id=task_run_id,
            policy_engine=self._policy,
            capability_scope=set(envelope.capability_scope),
            healthy_refs=self._healthy_refs,
            available_execution_classes=self._available_execution_classes,
            satisfiable_obligation_kinds=self._satisfiable_obligation_kinds,
        )
        cards = [card.model_dump(mode="json") for card in visible.cards]
        view_payload: dict[str, JsonValue] = {
            "registry_revision": visible.registry_revision,
            "cards": cast(JsonValue, cards),
        }
        digest = sha256(
            json.dumps(
                view_payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        view_revision = f"{visible.registry_revision}:{digest[:16]}"
        source_ref = f"capability-view:{view_revision}"
        classes: set[str] = set()
        for card in visible.cards:
            classes.add(card.capability_id)
            classes.update(self._semantic_class_map.get(card.capability_id, []))
        fragment = MaterializedFragment.build(
            kind="capability_cards",
            source_ref=source_ref,
            source_revision=view_revision,
            trust_class=FragmentTrustClass.RUNTIME_CONTROL,
            cache_class=FragmentCacheClass.STATE_DYNAMIC,
            content=view_payload,
        )
        dynamic = [fragment]
        disclosure_refs = {source_ref}
        local = self._local_read_view(frame, envelope)
        if local is not None:
            reads, local_fragment = local
            classes.update(reads)
            dynamic.append(local_fragment)
            disclosure_refs.add(local_fragment.source_ref)
            view_revision += f":{local_fragment.content_hash[:16]}"
        return PlannerCapabilityContext(
            capability_view_revision=view_revision,
            execution_profile_revision=f"{envelope.execution_profile.value}@1",
            visible_capability_classes=sorted(classes),
            dynamic_fragments=dynamic,
            runtime_disclosure_refs=disclosure_refs,
        )

    def _local_read_view(
        self, frame: InvestigationFrame, envelope: ExecutionEnvelope,
    ) -> tuple[dict[str, str], MaterializedFragment] | None:
        task = frame.task_contract
        case_id = frame.state.case_id
        role = canonical_roles()["InvestigationRole"]
        if (
            self._local_reads is None
            or envelope.task_run_id != frame.task_run_id
            or envelope.task_contract_id != task.task_contract_id
            or envelope.role_revision != f"{role.role_id}@{role.version}"
            or not role.accepts(task.task_kind)
            or envelope.case_id != case_id
            or f"case:{case_id}" not in task.target_resources
            or task.evidence_contract.get("authority") != "m1_m3_evidence_world"
            or task.evidence_contract.get("access", "read_only") != "read_only"
            or not effect_within_ceiling(EffectCeiling.READ_ONLY, task.effect_ceiling)
            or (self._available_execution_classes is not None
                and ExecutionClass.TRUSTED_LOCAL_READ not in self._available_execution_classes)
        ):
            return None
        targets = set(frame.state.targets)
        if frame.selected_need is not None and frame.selected_need.target_objects:
            targets.intersection_update(frame.selected_need.target_objects)
        allowed = sorted(f"object:{target}" for target in targets if f"object:{target}" in task.target_resources)
        reads = self._local_reads.semantic_classes()
        if not reads or not allowed:
            return None
        ref = f"local-perception-reads:{task.task_contract_id}@{task.contract_revision}"
        fragment = MaterializedFragment.build(
            kind="local_perception_reads", source_ref=ref, source_revision="m1-m3-read-v1",
            trust_class=FragmentTrustClass.RUNTIME_CONTROL, cache_class=FragmentCacheClass.STATE_DYNAMIC,
            content={"authority": "m1_m3_evidence_world", "object_refs": allowed, "operators": reads},
        )
        return reads, fragment
