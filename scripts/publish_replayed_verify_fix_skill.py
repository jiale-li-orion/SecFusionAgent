"""Publish exactly the Skill returned by the M7 gate from a retained, content-addressed replay bundle."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import shutil
import tempfile
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker,create_async_engine

from apps.runtime_models import register_runtime_models
from packages.evaluation.skill_promotion import SkillPromotionGate,SkillPromotionSuite,SkillReplayResult
from packages.investigation.experience.compressor import SkillPatchCandidate
from packages.investigation.replay import ReplayCheckpointService
from packages.investigation.skills.service import SkillStore
from packages.investigation.skills.storage import SkillVersionModel
from packages.shared.config import get_settings


def sha(data:bytes):
    return hashlib.sha256(data).hexdigest()


def load(path):
    return json.loads(path.read_text())


async def verify(directory:Path, expected_validation:str, seal_hash:str):
    seal_path=directory/"evidence-manifest.json"
    if sha(seal_path.read_bytes())!=seal_hash:
        raise ValueError("release manifest fingerprint mismatch")
    seal=load(seal_path)
    if seal["validation_ref"]!=expected_validation:
        raise ValueError("release refers to a different validation")
    required={"public-inputs.json","frozen.sqlite","checkpoint-manifest.json","candidate.json",
              "evaluation-1.sqlite","evaluation-1.json","evaluation-2.sqlite","evaluation-2.json",
              "replay_verify_fix_skill.py"}
    if set(seal["files"])!=required:
        raise ValueError("release evidence inventory mismatch")
    for name,hash_value in seal["files"].items():
        if sha((directory/name).read_bytes())!=hash_value:
            raise ValueError("release evidence digest mismatch: "+name)
    first,second=(load(directory/f"evaluation-{n}.json") for n in (1,2))
    if first["m7"] != second["m7"] or first["observations"]!=second["observations"]:
        raise ValueError("repeated frozen execution disagrees")
    if first["negative_control"]["approved"] or first["gate"]["validation_ref"]!=expected_validation:
        raise ValueError("negative control or validation coordinate failed")
    patch=SkillPatchCandidate.model_validate(load(directory/"candidate.json")["patch"])
    suite=SkillPromotionSuite.model_validate(first["suite"])
    results=[SkillReplayResult.model_validate(value) for value in first["results"]]
    gate=SkillPromotionGate()
    if gate.build_suite(patch,suite.cases)!=suite:
        raise ValueError("suite is not the declared patch's frozen suite")
    if sorted(r.kind.value for r in results)!=["counterexample","regression","support"]:
        raise ValueError("all three replay validation kinds are required")
    coordinates=[]
    with tempfile.TemporaryDirectory(prefix="m7-verify-gate-") as tmp:
        copy=Path(tmp)/"eval.sqlite"
        shutil.copyfile(directory/"evaluation-1.sqlite",copy)
        engine=create_async_engine("sqlite+aiosqlite:///"+str(copy))
        try:
            async with async_sessionmaker(engine,expire_on_commit=False)() as session,session.begin():
                store=SkillStore();base=await store.get(session,patch.target_skill_ref)
                for result in results:
                    cp=await ReplayCheckpointService().get(session,trajectory_id=result.checkpoint_trajectory_id,
                                                           checkpoint_id=result.checkpoint_id)
                    if cp.case_id!=result.case_id or cp.source_availability_snapshot.get("source_ref")!=result.source_ref:
                        raise ValueError("stored checkpoint does not match its declared public source/case")
                    coordinates.append({"case":result.case_id,"kind":result.kind.value,"checkpoint":cp.checkpoint_id,
                        "checkpoint_trajectory":result.checkpoint_trajectory_id,"result_trajectory":result.trajectory_id,
                        "result_ref":result.result_ref,"source_ref":result.source_ref})
                outcome=await gate.promote(session,patch=patch,base_skill=base,suite=suite,results=results)
                generated=outcome.promoted_skill
                if not outcome.decision.approved or outcome.decision.validation_ref!=expected_validation or generated is None:
                    raise ValueError("the M7 gate rejected this publication")
                retained=await store.get(session,generated.manifest.ref)
                if retained!=generated or generated.manifest.ref!=first["default_resolver"]:
                    raise ValueError("retained, generated and resolved skills differ")
                value_hash=lambda s: sha(json.dumps(s.model_dump(mode="json"),sort_keys=True,
                                             separators=(",",":"),ensure_ascii=False).encode())
                return base,generated,{"validated":expected_validation,"skill_ref":generated.manifest.ref,
                      "skill_hash":value_hash(generated),"base_ref":base.manifest.ref,"base_hash":value_hash(base),
                      "evidence_seal":seal_hash,"archive":seal["retained_path"],"suite":suite.suite_id,
                      "coordinates":coordinates,"evidence_mode":first["mode"]}
        finally:
            await engine.dispose()


async def main(args):
    register_runtime_models()
    base,generated,receipt=await verify(args.evidence,args.validation_ref,args.seal_sha256)
    if args.apply:
        if generated.manifest.skill_id!="investigation.verify_fix_boundary" or generated.manifest.version!=2:
            raise ValueError("unexpected release target for verify-fix promotion")
        engine=create_async_engine(get_settings().database_url)
        try:
            async with async_sessionmaker(engine,expire_on_commit=False)() as session,session.begin():
                store=SkillStore()
                if await store.get(session,base.manifest.ref)!=base:
                    raise ValueError("online base differs from the frozen base version")
                def other_query():
                    return select(SkillVersionModel.skill_id,SkillVersionModel.version,SkillVersionModel.status,SkillVersionModel.content_hash).where(
                        SkillVersionModel.namespace=="investigation",SkillVersionModel.skill_id!=generated.manifest.skill_id
                    ).order_by(SkillVersionModel.skill_id,SkillVersionModel.version)
                before=list(await session.execute(other_query()))
                if not before or any(row.status!="candidate" for row in before):
                    raise ValueError("other built-in investigation skills do not have the declared candidate-only status")
                in_store=await store.publish(session,generated)
                if in_store!=generated or list(await session.execute(other_query()))!=before:
                    raise ValueError("published Skill or surrounding library differs")
                receipt["remaining_candidates"]=[r.skill_id+"@"+str(r.version) for r in before]
        finally:
            await engine.dispose()
    receipt["applied"]=args.apply
    print(json.dumps(receipt,sort_keys=True,ensure_ascii=False))


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--evidence",type=Path,required=True);cli.add_argument("--validation-ref",required=True)
    cli.add_argument("--seal-sha256",required=True);cli.add_argument("--apply",action="store_true")
    asyncio.run(main(cli.parse_args()))
