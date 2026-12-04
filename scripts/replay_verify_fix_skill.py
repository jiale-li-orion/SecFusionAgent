"""Replay a proposed verify-fix Skill in isolated SQLite from frozen, public source fields."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from apps.application.commands.start_investigation import StartInvestigationCommand, StartInvestigationUseCase
from apps.application.question_project_updates import published_releases_for_prs
from apps.replay_runtime import ReplayCaptureRuntime
from apps.runtime_models import register_runtime_models
from packages.evaluation.m7_replay import M7ReplayService, ReplayCase, ReplayMetricRule, ReplayVariant
from packages.evaluation.m7_replay import ReplayObservation as VariantObservation
from packages.evaluation.skill_promotion import ReplayValidationKind, SkillPromotionGate, SkillReplayCaseSpec
from packages.intelligence.storage.evidence_models import ObservationModel
from packages.intelligence.storage.knowledge_models import ClaimModel, EvidenceLinkModel, KnowledgeRevisionModel, ObjectModel, RelationModel
from packages.investigation.experience.compressor import ExperienceCompressor, ExperiencePattern
from packages.investigation.replay.contracts import (
    ReplayExpectation, ReplayIntervention, ReplayInterventionKind, ReplayLoopTopology, ReplayObservation,
)
from packages.investigation.replay.service import ReplayCheckpointService, evaluate_replay_protocol
from packages.investigation.runtime.context import materialize_investigation_prompt
from packages.investigation.skills.materialize import materialize_skill_manifest, materialize_skill_procedure, materialize_skill_step
from packages.investigation.skills.resolver import SkillResolutionContext, SkillResolver
from packages.investigation.skills.seeds import seeded_skills
from packages.investigation.skills.service import SkillStore
from packages.investigation.state.contracts import EvidenceNeedStatus, ProposedState, StatePatch, StatePatchOperation
from packages.investigation.state.service import EvidenceNeedResolutionRejected, InvestigationStateService
from packages.investigation.state.snapshot import InvestigationSnapshotService
from packages.investigation.trajectory.service import TrajectoryService
from packages.shared.config import Settings
from packages.shared.db import Base
from packages.sources.contracts import SourceDefinition
from packages.sources.registry.service import sync_source_definitions
from packages.task_runtime.context.materializer import ContextMaterializer
from packages.task_runtime.contracts.models import TaskKind
from packages.task_runtime.contracts.roles import canonical_roles
from packages.task_runtime.storage.models import TaskRunModel
from packages.task_runtime.storage.service import get_task_context, get_task_contract_for_run, update_task_context

STAMP = datetime(2026,12,4,tzinfo=UTC)
GUARD = "Check the requested source role before closing a fixed-version question; retain a named third-party version as partial when the vendor statement is missing."
STOP = "Stop after a source-declared version is cited for the correct package, or leave the required release/source link open."


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()


def ident(value: str) -> str:
    return str(uuid5(NAMESPACE_URL,"secfusion:offline-verify-fix:"+value))


def source_ref(row) -> str:
    return f"public-input:{row['id']}@{digest(row)}"


def save(path:Path,value) -> None:
    path.write_text(json.dumps(value,ensure_ascii=False,sort_keys=True,indent=2)+"\n")


def proposed(base, rows):
    # This is a content-addressed, authored evaluation hypothesis, separate from the measured replay outcomes.
    pattern=ExperiencePattern(pattern_id="experience-pattern:"+digest(rows)[:32],task_signature="verify_version_fix",
        condition_signature=digest([r["required_role"] for r in rows]),failure_guard_candidates=[GUARD],
        stop_condition_candidates=[STOP],support_refs=[source_ref(r) for r in rows if r["kind"]=="support"],
        counterexample_refs=[source_ref(r) for r in rows if r["kind"]=="counterexample"])
    patch=ExperienceCompressor().propose_patch(base,pattern,rationale="Validate fix evidence at its actual source-role, package and released-tag boundary.")
    return pattern,patch


def open_db(path:Path):
    engine=create_async_engine("sqlite+aiosqlite:///"+str(path.resolve()))
    return engine,async_sessionmaker(engine,expire_on_commit=False)


async def seed_fact(session,row,revision):
    evidence=row["evidence"]; key=row["id"]; target_id=ident(key+":target")
    session.add(ObjectModel(object_id=target_id,object_type=row["object_type"],canonical_key=row["object_key"],
                            properties={},created_revision=revision))
    ob_id=ident(key+":observation")
    session.add(ObservationModel(observation_id=ob_id,source_id=evidence["source"],external_object_id=evidence["external_id"],
        external_revision=evidence["revision"],canonical_url=evidence["url"],observed_at=STAMP,created_at=STAMP,
        acquisition_trigger="offline_public_receipt",content_hash=evidence["payload_sha256"],idempotency_key=digest(evidence)))
    fact_id=ident(key+":fact")
    if evidence["kind"]=="relation":
        endpoint=ident(key+":endpoint")
        endpoint_kind={"fixed-version":"SoftwareVersion","merged-as":"Commit"}[row["field"]]
        session.add(ObjectModel(object_id=endpoint,object_type=endpoint_kind,canonical_key=row["target_key"],
                                properties={},created_revision=revision))
        session.add(RelationModel(relation_id=fact_id,source_object_id=target_id,target_object_id=endpoint,
              relation_type=row["field"],qualifier={},lifecycle="accepted",origin="source_asserted",created_revision=revision))
    else:
        session.add(ClaimModel(claim_id=fact_id,subject_id=target_id,predicate=row["field"],value=row["value"],
             qualifier={},lifecycle="accepted",origin="source_asserted",created_revision=revision))
    session.add(EvidenceLinkModel(evidence_link_id=evidence["ref"].removeprefix("evidence:"),target_kind=evidence["kind"],
            target_id=fact_id,observation_id=ob_id,locator=evidence["locator"],locator_hash=digest(evidence["locator"])))
    return target_id


async def freeze(path,rows,base):
    engine,factory=open_db(path)
    try:
        async with engine.begin() as c: await c.run_sync(Base.metadata.create_all)
        async with factory() as session,session.begin():
            registry=[SourceDefinition.model_validate_json(p.read_text()) for p in Path("config/sources").glob("*.json")]
            used={r["evidence"]["source"] for r in rows}
            sources=[s for s in registry if s.source_id in used]
            assert {s.source_id for s in sources}==used
            assert all(next(s for s in sources if s.source_id==r["evidence"]["source"]).source_role==r["evidence"]["role"] for r in rows)
            await sync_source_definitions(session,sources)
            revision=KnowledgeRevisionModel(committed_at=STAMP);session.add(revision);await session.flush()
            targets={r["id"]:await seed_fact(session,r,revision.revision) for r in rows}
            await SkillStore().publish(session,base)
        coords=[]
        for row in rows:
            async with factory() as session,session.begin():
                launch=await StartInvestigationUseCase(policy_path=Settings().runtime_policy_path,
                    task_event_stream_name="m7:offline-events").execute(session,StartInvestigationCommand(
                    principal="user:offline-m7-verify",request_id="m7-"+row["id"],object_id=targets[row["id"]],
                    goal=row["question"],evidence_question=row["question"],purpose="verify_fix_release",
                    task_kind=TaskKind.VERIFY_VERSION_FIX,required_source_roles=[row["required_role"]],
                    allow_wait=False,agent_turns=2,tool_calls=0),commit=False)
                case_id=launch.investigation.case_id
                run_id=await session.scalar(select(TaskRunModel.run_id).where(TaskRunModel.case_id==case_id))
                task=await get_task_contract_for_run(session,run_id)
                initial=await get_task_context(session,run_id)
                await update_task_context(session,run_id=run_id,manifest=initial.model_copy(update={
                    "context_revision":initial.context_revision+1,"skill_selection_refs":[base.manifest.ref]}),
                    stream_name="m7:offline-events",producer="offline-benchmark-baseline",now=STAMP)
                tr=await TrajectoryService().start(session,case_id=case_id)
                snap=await InvestigationSnapshotService().create(session,case_id=case_id,
                    policy_revision=task.policy_revision,capability_registry_revision="offline-read-only@1",
                    model_revision="deterministic-conformance-controller@1",
                    source_availability_snapshot={"case":row["id"],"source_ref":source_ref(row),"source_role":row["evidence"]["role"]})
                cap=await ReplayCaptureRuntime().capture(session,snapshot_id=snap.snapshot_id,trajectory_id=tr.trajectory_id,
                    task_run_id=run_id,skill_refs=[base.manifest.ref],loop_topology=ReplayLoopTopology.SINGLE_LOOP)
                await TrajectoryService().finish(session,trajectory_id=tr.trajectory_id,outcome="partial",
                     outcome_summary={"purpose":"frozen_pre_intervention_coordinate","source_ref":source_ref(row)})
                coords.append({"key":row["id"],"case_id":case_id,"run":run_id,"object":targets[row["id"]],
                    "need":launch.investigation.open_evidence_needs[0].need_id,"trajectory":tr.trajectory_id,
                    "checkpoint":cap.checkpoint.checkpoint_id})
        return coords
    finally:
        await engine.dispose()


class OfflineExecutor:
    """Exercise the same M4 constraints and real prompt materializer for both frozen variants."""
    def __init__(self,factory,rows,coords,skills):
        self.factory=factory
        self.rows={r["id"]:r for r in rows}
        self.coords={c["key"]:c for c in coords}
        self.skills=skills
        self.observations={}

    async def execute(self,case,variant):
        coord=self.coords[case.replay_case_id]; row=self.rows[coord["key"]]
        async with self.factory() as session,session.begin():
            prepared=await ReplayCheckpointService().prepare(session,trajectory_id=coord["trajectory"],
                      checkpoint_id=coord["checkpoint"],intervention=variant.intervention)
            skill=self.skills[prepared.environment.skill_refs[0]]
            transaction=await session.begin_nested()
            try:
                initial=await get_task_context(session,coord["run"])
                assert initial.skill_selection_refs==prepared.checkpoint.skill_refs
                await update_task_context(session,run_id=coord["run"],manifest=initial.model_copy(update={
                    "context_revision":initial.context_revision+1,"skill_selection_refs":[skill.manifest.ref]}),
                    stream_name="m7:offline-events",producer="declared-offline-intervention",now=STAMP)
                # Candidate injection is a declared offline intervention, never an online status mutation.
                step=skill.procedure.steps[1 if row["field"]=="merged-as" else 0]
                why="explicit frozen Skill intervention" if variant.intervention else "frozen baseline"
                stable=[materialize_skill_manifest(skill,selection_reason=why),
                        materialize_skill_procedure(skill,selection_reason=why,active_step=True)]
                dynamic=[materialize_skill_step(skill,step_id=step.step_id,selection_reason=why)]
                assembly=await materialize_investigation_prompt(session,task_run_id=coord["run"],
                        materializer=ContextMaterializer(platform_invariant_revision="offline-verify-v1",
                            platform_invariant={"authority":"M4 evidence gate","network":"offline"}),
                        disclosure_fragments=stable,additional_dynamic_fragments=dynamic,
                        runtime_disclosure_refs={skill.manifest.ref})
                prompt=assembly.to_model_request().system_instruction
                assert skill.manifest.ref in assembly.materialized_skill_refs and step.step_id in prompt
                assert (GUARD in prompt) == bool(variant.intervention)
                observation=await self._assess(session,coord,row,prepared.state)
            finally:
                await transaction.rollback()
        expected={"need_resolved":row["expected_resolved"],"citable":row["expected_evidence_count"]}
        met=observation["resolved"]==expected["need_resolved"] and len(observation["evidence_refs"])==expected["citable"]
        actual=ReplayObservation(task_status="completed" if observation["resolved"] else "blocked",
                    stop_reason=observation["stop"],event_types=observation["events"],authority_violations=[])
        protocol=evaluate_replay_protocol(case.expectation,actual)
        metrics={"domain_correct":float(met),"citation_fidelity":float(row["evidence"]["ref"] in observation["evidence_refs"]),
                 "external_calls":0,"materialized_skill":float(bool(assembly.materialized_skill_refs))}
        self.observations[(case.replay_case_id,variant.variant_id)]={**observation,"assembly_hash":assembly.assembly_hash,
            "skill":skill.manifest.ref,"step":step.step_id,"new_guard_in_prompt":GUARD in prompt,"freeze_hash":case.freeze_hash}
        return VariantObservation(replay_case_id=case.replay_case_id,variant_id=variant.variant_id,freeze_hash=case.freeze_hash,
                          protocol=protocol,expected_domain_outcome_met=met,metrics=metrics)

    async def _assess(self,session,coord,row,state):
        from packages.intelligence.knowledge.read import get_object_by_id
        view=await get_object_by_id(session,coord["object"])
        assert view is not None
        records=[r for r in view.relations if r.relation_type in {"fixed-version","merged-as"}]
        describes=[c for c in view.claims if c.predicate=="description"]
        found=None
        if records:
            rel=records[0]; evidence=rel.evidence[0].evidence_ref
            if rel.relation_type=="fixed-version":
                found=rel.target.canonical_key.rsplit(":",1)[-1]
                statement=f"The advisory names the fixed version {found}."
            else:
                releases=await published_releases_for_prs(session,[view.object_id],{row["repo_key"]})
                if releases: found=releases[0].value
                statement=f"The pull request has a merge record at {rel.target.canonical_key}."
        elif describes:
            claim=describes[0];evidence=claim.evidence[0].evidence_ref
            statement=str(claim.value);found=statement
        else:
            raise ValueError("frozen world has no citable fix-boundary material")
        state_service=InvestigationStateService(now=lambda:STAMP)
        operation=StatePatchOperation(proposition=statement,target_ref="object:"+view.object_id,
            proposed_state=ProposedState.CONFIRMED,evidence_refs=[evidence],resolves_need_id=coord["need"] if found else None)
        def patch(op,tag):
            return StatePatch(patch_id=ident(coord["case_id"]+":"+tag),case_id=coord["case_id"],
                base_case_revision=state.case_revision,producer="m7:offline-verify-fix",operations=[op])
        refusal=None
        try:
            applied=await state_service.apply_patch(session,patch(operation,"attempt"))
        except EvidenceNeedResolutionRejected as exc:
            refusal=str(exc)
            applied=await state_service.apply_patch(session,patch(operation.model_copy(update={"resolves_need_id":None}),"partial"))
        need=await state_service.get_evidence_need(session,coord["need"])
        resolved=need.status is EvidenceNeedStatus.RESOLVED
        refs=sorted({ref for item in applied.state.confirmed for ref in item.evidence_refs})
        return {"resolved":resolved,"stop":"evidence_sufficient" if resolved else "source_role_unmet" if refusal else "release_link_missing",
                "events":[e.event_type.value for e in applied.events],"evidence_refs":refs,"gate_refusal":refusal,
                "source_url":row["evidence"]["url"],"candidate_value":found if resolved else None}


async def evaluate(db,rows,coords,base,patch):
    engine,factory=open_db(db)
    try:
        specs=[]; cases=[]
        async with factory() as session:
            for c,row in zip(coords,rows,strict=True):
                cp=await ReplayCheckpointService().get(session,trajectory_id=c["trajectory"],checkpoint_id=c["checkpoint"])
                specs.append(SkillReplayCaseSpec(case_id=c["case_id"],checkpoint_id=cp.checkpoint_id,
                    checkpoint_trajectory_id=c["trajectory"],source_ref=source_ref(row),kind=ReplayValidationKind(row["kind"])))
                stop={"support":"evidence_sufficient","counterexample":"source_role_unmet","regression":"release_link_missing"}[row["kind"]]
                cases.append(ReplayCase(replay_case_id=row["id"],checkpoint=cp,source_ref=source_ref(row),
                    expectation=ReplayExpectation(expected_task_status="completed" if row["expected_resolved"] else "blocked",
                                                  expected_stop_reason=stop,required_event_types=["fact_confirmed"]),
                    expected_domain_outcome={"resolved":row["expected_resolved"],"input_hash":digest(row)},
                    metric_rules=[ReplayMetricRule(metric=m,direction="exact") for m in
                                  ("domain_correct","citation_fidelity","external_calls","materialized_skill")]))
        gate=SkillPromotionGate();suite=gate.build_suite(patch,specs)
        variant=ReplayVariant(variant_id="candidate",intervention=ReplayIntervention(kind=ReplayInterventionKind.SKILL,
                             replacement=patch.proposed_skill.manifest.ref,rationale=patch.rationale))
        executor=OfflineExecutor(factory,rows,coords,{s.manifest.ref:s for s in [base,patch.proposed_skill]})
        report=await M7ReplayService().compare(cases=cases,executor=executor,candidate_variant=variant)
        results=[]
        async with factory() as session,session.begin():
            for comparison,spec in zip(report.comparisons,specs,strict=True):
                tr=await TrajectoryService().start(session,case_id=spec.case_id)
                for var in ("baseline","candidate"):
                    measured=executor.observations[(comparison.replay_case_id,var)]
                    await TrajectoryService().append_event(session,trajectory_id=tr.trajectory_id,
                        event_type="m7_measured_variant",payload={**measured,"variant":var},
                        evidence_refs=measured["evidence_refs"])
                failures=[*comparison.regression_reasons,*comparison.candidate.protocol.failures]
                if not comparison.candidate.expected_domain_outcome_met: failures.append("domain_outcome_mismatch")
                results.append(await gate.record_replay_result(session,patch_id=patch.patch_id,suite_id=suite.suite_id,
                    trajectory_id=tr.trajectory_id,checkpoint_id=spec.checkpoint_id,
                    checkpoint_trajectory_id=spec.checkpoint_trajectory_id,source_ref=spec.source_ref,kind=spec.kind,
                    passed=comparison.passed,failure_reasons=failures,metrics=comparison.candidate.metrics))
            missing_counter=gate.evaluate(patch,suite,[item for item in results if item.kind is not ReplayValidationKind.COUNTEREXAMPLE])
            assert not missing_counter.approved
            outcome=await gate.promote(session,patch=patch,base_skill=base,suite=suite,results=results)
            selected=None
            if outcome.promoted_skill is not None:
                c=coords[0];task=await get_task_contract_for_run(session,c["run"])
                resolution=await SkillResolver().resolve(session,task=task,role=canonical_roles()["InvestigationRole"],
                    context=SkillResolutionContext(task_run_id=c["run"],object_types=["Vulnerability"],
                       visible_capability_classes=["evidence.read","graph.read"],available_inputs=["task_contract","investigation_state"],
                       state_signature="frozen:"+cases[0].freeze_hash,capability_view_revision="offline-read-only@1"),
                    evidence_need=await InvestigationStateService().get_evidence_need(session,c["need"]))
                selected=resolution.selected_skill_ref
        return {"mode":"offline public-source conformance; deterministic controller; immutable public fields; no provider calls",
                "suite":suite.model_dump(mode="json"),"m7":report.model_dump(mode="json"),
                "gate":outcome.decision.model_dump(mode="json"),"default_resolver":selected,
                "negative_control":missing_counter.model_dump(mode="json"),"results":[r.model_dump(mode="json") for r in results],
                "observations":{case:{v:executor.observations[(case,v)] for v in ("baseline","candidate")} for case in executor.rows}}
    finally:
        await engine.dispose()


async def main(inputs:Path,output:Path):
    register_runtime_models();output.mkdir(parents=True,exist_ok=True)
    bundle=json.loads(inputs.read_text());rows=bundle["cases"]
    if len(rows)!=3 or {r["kind"] for r in rows}!={"support","counterexample","regression"}:
        raise ValueError("this suite requires one predeclared public case of each validation kind")
    base=next(skill for skill in seeded_skills() if skill.manifest.skill_id.endswith(".verify_fix_boundary"))
    pattern,patch=proposed(base,rows)
    snapshot=output/"frozen.sqlite";manifest=output/"checkpoint-manifest.json"
    if manifest.exists():
        stored=json.loads(manifest.read_text());assert stored["input_hash"]==digest(bundle)
        assert stored["db_sha256"]==hashlib.sha256(snapshot.read_bytes()).hexdigest()
        coords=stored["coordinates"]
    else:
        if snapshot.exists(): raise FileExistsError("incomplete freeze; choose a new output directory")
        coords=await freeze(snapshot,rows,base)
        save(manifest,{"input_hash":digest(bundle),"db_sha256":hashlib.sha256(snapshot.read_bytes()).hexdigest(),"coordinates":coords})
    save(output/"candidate.json",{"pattern":pattern.model_dump(mode="json"),"patch":patch.model_dump(mode="json")})
    paths=[]
    for index in (1,2):
        path=output/f"evaluation-{index}.sqlite"
        if path.exists(): raise FileExistsError("evaluation output exists; preserve it and use a fresh output directory")
        shutil.copyfile(snapshot,path)
        result=await evaluate(path,rows,coords,base,patch)
        save(output/f"evaluation-{index}.json",result);paths.append(result)
    a,b=paths
    assert a["m7"]==b["m7"] and a["observations"]==b["observations"]
    assert a["gate"]["approved"] and a["default_resolver"]==patch.proposed_skill.manifest.ref
    print(json.dumps({"mode":a["mode"],"cases":len(rows),"repeated_same_freeze":True,
        "default_resolver":a["default_resolver"],"suite":a["suite"]["suite_id"],"validation":a["gate"]["validation_ref"]}))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs",required=True,type=Path);parser.add_argument("--output",required=True,type=Path)
    args=parser.parse_args();asyncio.run(main(args.inputs,args.output))
