"""Integration between Skill resolution and the local operators actually used by M5."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from apps import investigation_runtime
from apps.investigation_capabilities import CapabilityPlannerContextProvider
from apps.model_runtime import RuntimePromptAssemblyRecorder
from packages.investigation.perception.contracts import (
    EvidenceTarget,
    PerceptionOperation,
    PerceptionRequest,
    PerceptionTarget,
)
from packages.investigation.perception.planner import PerceptionPlanner
from packages.investigation.perception.runtime import LocalReadOperators, PerceptionRuntime
from packages.investigation.runtime.contracts import InvestigationFrame
from packages.investigation.runtime.planner import ModelInvestigationPlanner
from packages.investigation.runtime.test_model_planner import STREAM, _database, _seed
from packages.investigation.skills.materialize import materialize_skill_step
from packages.investigation.skills.service import SkillStore
from packages.runtime.artifacts import MemoryRuntimeBlobStore, RuntimeArtifactService
from packages.runtime.capability.contracts import ExecutionClass
from packages.runtime.capability.registry import CapabilityRegistry
from packages.runtime.execution.service import ExecutionRunService
from packages.runtime.model.storage import PromptAssemblyRecordModel
from packages.runtime.policy.loader import load_runtime_policy
from packages.shared.config import Settings
from packages.task_runtime.context.materializer import ContextMaterializer
from packages.task_runtime.contracts.execution import ExecutionEnvelope
from packages.task_runtime.contracts.models import ExecutionProfile


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("installed", {"evidence.read", "graph.read"}),
        ("graph_only", {"graph.read"}),
        ("unregistered", set()),
        ("authority_missing", set()),
        ("different_target", set()),
        ("local_class_disallowed", set()),
    ],
)
async def test_only_installed_and_admitted_reads_materialize_a_skill_and_its_actual_step(
    mode, expected
):
    engine, factory = await _database()
    try:
        run_id, object_id, contract, state, need, skill_ref = await _seed(factory)
        if mode == "authority_missing":
            contract = contract.model_copy(update={"evidence_contract": {"authority": "unrelated"}})
        if mode == "different_target":
            contract = contract.model_copy(
                update={"target_resources": [f"case:{state.case_id}", "object:other"]}
            )
        frame = InvestigationFrame(
            task_run_id=run_id, task_contract=contract, state=state, selected_need=need, iteration=1
        )
        async with factory() as session, session.begin():
            await ExecutionRunService().create(
                session,
                ExecutionEnvelope(
                    execution_id=f"execution:{run_id}",
                    task_contract_id=contract.task_contract_id,
                    task_run_id=run_id,
                    case_id=state.case_id,
                    role_revision="InvestigationRole@1",
                    context_manifest_revision=1,
                    execution_profile=ExecutionProfile.VERIFY,
                    deadline_at=datetime.now(UTC) + timedelta(minutes=5),
                    budget_ref=f"budget:{run_id}",
                    policy_revision=contract.policy_revision,
                    network_policy="local-only",
                    side_effect_policy="read-only",
                    sandbox_profile_revision="none",
                ),
            )
        local = (
            None
            if mode == "unregistered"
            else LocalReadOperators(evidence=None)
            if mode == "graph_only"
            else LocalReadOperators()
        )
        provider = CapabilityPlannerContextProvider(
            factory,
            CapabilityRegistry(
                revision="no-external",
                contracts=[],
                descriptors={},
                implementations=[],
                bindings=[],
            ),
            load_runtime_policy(Settings().runtime_policy_path),
            local_reads=local,
            available_execution_classes=(
                {ExecutionClass.PROXIED_PROVIDER_READ} if mode == "local_class_disallowed" else None
            ),
        )
        view = await provider.resolve(task_run_id=run_id, frame=frame)
        assert set(view.visible_capability_classes) == expected
        physical = next(f for f in view.dynamic_fragments if f.kind == "capability_cards")
        assert physical.content["cards"] == []
        local_view = [f for f in view.dynamic_fragments if f.kind == "local_perception_reads"]
        if expected:
            assert set(local_view[0].content["operators"]) == expected
            assert local_view[0].content["object_refs"] == [f"object:{object_id}"]
            assert local_view[0].source_ref != physical.source_ref
        else:
            assert local_view == []

        class ControlledPlanner:
            name, version = "fixture-stop", "1"

            async def generate_structured(self, request, response_model):
                return response_model.model_validate(
                    {"action": {"kind": "stop", "reason": "fixture_done"}}
                )

        planner = ModelInvestigationPlanner(
            factory,
            ControlledPlanner(),
            stream_name=STREAM,
            materializer=ContextMaterializer(
                platform_invariant_revision="fixture@1", platform_invariant={"state": "M4"}
            ),
            capability_context_provider=provider,
            prompt_assembly_recorder=RuntimePromptAssemblyRecorder(),
        )
        await planner.next_action(frame)
        async with factory() as session:
            recorded = await session.scalar(
                select(PromptAssemblyRecordModel).where(
                    PromptAssemblyRecordModel.task_run_id == run_id
                )
            )
            assert recorded is not None
            steps = [r for r in recorded.fragment_manifest_json if r["kind"] == "skill_step"]
            if mode == "installed":
                assert recorded.materialized_skill_refs_json == [skill_ref]
                assert len(steps) == 1
                published = await SkillStore().get(session, skill_ref)
                exact = materialize_skill_step(
                    published,
                    step_id="inspect_fix_candidate",
                    selection_reason=steps[0]["selection_reason"],
                )
                assert (
                    exact.fragment_id == steps[0]["fragment_id"]
                    and exact.content_hash == steps[0]["content_hash"]
                )
                assert (
                    steps[0]["source_ref"] == skill_ref
                    and steps[0]["cache_class"] == "state_dynamic"
                )
            else:
                assert recorded.materialized_skill_refs_json == [] and steps == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_absent_evidence_operator_is_unavailable_to_the_actual_perception_runtime():
    engine, factory = await _database()
    try:
        run_id, object_id, _, _, _, _ = await _seed(factory)
        runtime = PerceptionRuntime(local_reads=LocalReadOperators(evidence=None))
        request = PerceptionRequest(
            request_id="uninstalled-evidence",
            operation=PerceptionOperation.INSPECT,
            target=PerceptionTarget(
                evidence_targets=[EvidenceTarget(target_kind="object", target_id=object_id)]
            ),
        )
        async with factory() as session:
            result = await runtime.execute(
                session, request=request, plan=PerceptionPlanner().plan(request), task_run_id=run_id
            )
            assert "physical_operator_unavailable:evidence" in result.unresolved
            assert result.evidence_handles == []
    finally:
        await engine.dispose()

@pytest.mark.asyncio
async def test_configured_investigation_role_assembles_the_step_with_no_external_cards(monkeypatch):
    engine, factory = await _database()
    try:
        run, _, contract, state, _, skill_ref = await _seed(factory)
        async with factory() as db, db.begin():
            await ExecutionRunService().create(db, ExecutionEnvelope(
                execution_id=f"execution:{run}", task_contract_id=contract.task_contract_id,
                task_run_id=run, case_id=state.case_id, role_revision="InvestigationRole@1",
                context_manifest_revision=1, execution_profile=ExecutionProfile.VERIFY,
                deadline_at=datetime.now(UTC)+timedelta(minutes=3), budget_ref=f"budget:{run}",
                policy_revision=contract.policy_revision, network_policy="local-only",
                side_effect_policy="read-only", sandbox_profile_revision="none"))

        class Stop:
            name, version = "fixture-factory", "1"
            async def generate_structured(self, request, response_model):
                return response_model.model_validate({"action":{"kind":"stop","reason":"fixture_complete"}})

        def unexpected_network(request):
            pytest.fail("fixture should never make an external read")

        monkeypatch.setattr(investigation_runtime, "create_recorded_model_provider",lambda *a,**kw: Stop())
        async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_network)) as client:
            role = investigation_runtime.create_configured_investigation_runtime(
                Settings(model_base_url="https://fixture.invalid",model_name="fixture"), factory, client,
                artifact_service=RuntimeArtifactService(MemoryRuntimeBlobStore()))
            await role.run(run)
        async with factory() as db:
            record=await db.scalar(select(PromptAssemblyRecordModel).where(PromptAssemblyRecordModel.task_run_id==run))
            assert record.materialized_skill_refs_json==[skill_ref]
            assert {f["kind"] for f in record.fragment_manifest_json} >= {
                "skill_manifest", "skill_procedure", "skill_step", "local_perception_reads", "capability_cards"}
            step=next(f for f in record.fragment_manifest_json if f["kind"]=="skill_step")
            expected=materialize_skill_step(await SkillStore().get(db,skill_ref),
                step_id="inspect_fix_candidate",selection_reason=step["selection_reason"])
            assert step["content_hash"]==expected.content_hash
    finally:
        await engine.dispose()
