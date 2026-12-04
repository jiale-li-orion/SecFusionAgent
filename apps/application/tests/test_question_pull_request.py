from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from apps.application.commands.ask_question import AskQuestionCommand
from apps.application.tests.test_ask_question import _factory, _use_case
from packages.intelligence.storage.evidence_models import ObservationModel
from packages.intelligence.storage.knowledge_models import (
    ClaimModel,
    EvidenceLinkModel,
    KnowledgeRevisionModel,
    ObjectModel,
    RelationModel,
)
from packages.investigation.storage.models import InvestigationCaseModel
from packages.runtime.model.storage import ModelRequestModel
from packages.runtime.retrieval.storage import RetrievalInvocationModel
from packages.sources.storage.models import SourceModel

SHA = "125019bb302f767300fb5d99665e780903a33331"
QUERY = "关于「Fix regression in public cache records」，有哪些已确认的事实和仍待核实的问题？"  # noqa: RUF001


async def _seed(factory, *, merged=True, release_kind="none", valid_repo=True):
    async with factory() as session, session.begin():
        old = await session.get(SourceModel, "vendor-test")
        config = {
            column.name: getattr(old, column.name) for column in SourceModel.__table__.columns
        }
        config.update(source_id="github-target-repos", source_role="primary")
        session.add(SourceModel(**config))
        obs = await session.scalar(select(ObservationModel).limit(1))
        obs.source_id = "github-target-repos"
        obs.canonical_url = "https://github.com/anise/grain/pull/77"
        obs.updated_at = datetime.now(UTC)
        rev = await session.scalar(select(func.max(KnowledgeRevisionModel.revision)))
        for oid, kind, key, props in [
            ("selected", "PullRequest", "github:anise/grain:pull:77", {}),
            ("repo", "Repo", "github:anise/grain", {}),
            ("foreign", "Repo", "github:foreign/grain", {}),
            ("commit", "Commit", "git:commit:" + SHA, {"sha": SHA}),
            (
                "release",
                "Release",
                ("github:foreign/grain" if release_kind == "wrong_repo" else "github:anise/grain")
                + ":release:930",
                {} if release_kind == "missing_tag" else {"tag_name": "v4.2.1"},
            ),
        ]:
            session.add(
                ObjectModel(
                    object_id=oid,
                    object_type=kind,
                    canonical_key=key,
                    properties=props,
                    created_revision=rev,
                )
            )

        def evidence(kind, key, path):
            session.add(
                EvidenceLinkModel(
                    evidence_link_id="brief-" + key,
                    target_kind=kind,
                    target_id=key,
                    observation_id=obs.observation_id,
                    locator={"kind": "jsonpath", "path": path},
                    locator_hash="stable-" + key,
                )
            )

        fields = {
            "github_title": "Fix regression in public cache records",
            "github_state": "closed",
            "github_merged": merged,
        }
        if merged:
            fields["github_merged_at"] = "2026-07-14T11:08:25Z"
        for field, value in fields.items():
            session.add(
                ClaimModel(
                    claim_id=field,
                    subject_id="selected",
                    predicate=field,
                    value=value,
                    qualifier={},
                    created_revision=rev,
                    lifecycle="accepted",
                    origin="source_asserted",
                )
            )
            evidence("claim", field, "$." + field.removeprefix("github_"))

        edges = [
            ("parent", "selected", "repo" if valid_repo else "foreign", "belongs-to-repo"),
            ("commit-link", "selected", "commit", "merged-as" if merged else "head-commit"),
        ]
        if release_kind != "none":
            edges.append(("tag-link", "release", "commit", "release-contains-commit"))
        for eid, src, dst, kind in edges:
            session.add(
                RelationModel(
                    relation_id=eid,
                    source_object_id=src,
                    target_object_id=dst,
                    relation_type=kind,
                    qualifier={},
                    origin="source_asserted",
                    lifecycle="accepted",
                    created_revision=rev,
                )
            )
            evidence("relation", eid, "$." + kind)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("merged", "release_kind", "valid_repo", "reason"),
    [
        (True, "none", True, "partial_evidence"),
        (True, "valid", True, "evidence_sufficient"),
        (False, "valid", True, "partial_evidence"),
        (True, "wrong_repo", True, "partial_evidence"),
        (True, "missing_tag", True, "partial_evidence"),
        (True, "valid", False, "partial_evidence"),
    ],
)
async def test_selected_pull_request_brief_is_grounded_in_current_fields_and_real_release_chain(
    merged, release_kind, valid_repo, reason
):
    engine, factory = await _factory()
    try:
        await _seed(factory, merged=merged, release_kind=release_kind, valid_repo=valid_repo)
        async with factory() as session:
            reply = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="bound-pr-brief",
                    object_id="selected",
                    question=QUERY,
                ),
            )
            assert reply.mode == "completed" and reply.execution_profile == "DIRECT"
            decision = reply.decision
            assert decision.stop_reason == reason
            details = decision.answer["pull_request"]
            assert details["object_id"] == "selected" and details["merged"] is merged
            assert details["repository"] == ("anise/grain" if valid_repo else None)
            assert details["merge_commit"] == (SHA if merged else None)
            refs = {item.evidence_ref for item in decision.citations}
            if merged:
                assert "2026-07-14 11:08:25 UTC" in decision.report_paragraphs[0].text
                assert {"evidence:brief-github_merged", "evidence:brief-github_merged_at"} <= refs
            else:
                assert "未合入" in decision.report_paragraphs[0].text
                assert "evidence:brief-commit-link" not in refs
            assert details["release_tags"] == (
                ["v4.2.1"] if reason == "evidence_sufficient" else []
            )
            if details["release_tags"]:
                assert {"evidence:brief-commit-link", "evidence:brief-tag-link"} <= refs
                assert not decision.unknowns
            else:
                assert any("发行版本" in x for x in decision.unknowns)
                assert "evidence:brief-tag-link" not in refs
            assert await session.scalar(select(func.count()).select_from(ModelRequestModel)) == 0
            assert (
                await session.scalar(select(func.count()).select_from(InvestigationCaseModel)) == 0
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bound_repo_starter_reads_only_that_repo_and_explicit_investigation_still_launches():
    engine, factory = await _factory()
    try:
        await _seed(factory)
        async with factory() as session:
            response = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="bound-repo-recent",
                    object_id="repo",
                    question="最近有哪些安全问题？请列出已确认的事实和来源。",  # noqa: RUF001
                ),
            )
            scope = response.decision.answer["project_updates"]
            assert scope["identity_keys"] == ["github:anise/grain"] and scope["record_ids"] == [
                "selected"
            ]
            assert response.decision.citations[0].evidence_ref == "evidence:brief-github_title"
            assert (
                response.mode == "completed"
                and await session.scalar(select(func.count()).select_from(InvestigationCaseModel))
                == 0
            )
            assert [
                r.operator for r in await session.scalars(select(RetrievalInvocationModel))
            ] == ["project_issue_records"]
            changed = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="switch-subject",
                    object_id="repo",
                    question="换个话题，什么是 CVSS？",  # noqa: RUF001
                ),
            )
            assert (
                changed.decision.stop_reason == "methodology_guidance"
                and changed.decision.citations == []
            )
            action = await _use_case(None).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="explicit-pr-investigate",
                    object_id="selected",
                    question="调查这次更改的公开证据与版本。",
                ),
            )
            assert action.mode == "accepted" and action.investigation.target_object_ids == [
                "selected"
            ]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_unbound_exact_title_repeats_in_same_session_without_model():
    engine, factory = await _factory()
    try:
        await _seed(factory)
        async with factory() as session, session.begin():
            source = await session.get(SourceModel, "github-target-repos")
            source.access_rights = {"classification": "public"}
            from packages.intelligence.storage.evidence_models import EvidenceArtifactModel

            for artifact in await session.scalars(select(EvidenceArtifactModel)):
                artifact.access_rights = {"classification": "public"}
        sid = None
        for index in range(2):
            async with factory() as session:
                reply = await _use_case(None).execute(
                    session,
                    AskQuestionCommand(
                        principal="user:test",
                        request_id=f"typed-pr-{index}",
                        session_id=sid,
                        question="帮我了解 Fix regression in public cache records，有哪些已确认的事实和还未解决的问题？",
                    ),
                )
                sid = reply.session_id
                assert reply.mode == "completed" and reply.execution_profile == "DIRECT"
                assert (
                    reply.decision.citations
                    and reply.decision.stop_reason != "no_bound_investigation_target"
                )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_repeated_public_titles_are_not_merged_and_restricted_titles_are_hidden():
    from packages.intelligence.storage.evidence_models import EvidenceArtifactModel

    from apps.application.question_pull_request import exact_public_prs

    engine, factory = await _factory()
    try:
        await _seed(factory)
        async with factory.begin() as session:
            source = await session.get(SourceModel, "github-target-repos")
            source.access_rights = {"classification": "public"}
            for artifact in await session.scalars(select(EvidenceArtifactModel)):
                artifact.access_rights = {"classification": "public"}
            original = await session.get(ObjectModel, "selected")
            duplicate = ObjectModel(
                object_id="second",
                object_type="PullRequest",
                canonical_key="github:other/grain:pull:2",
                properties={},
                created_revision=original.created_revision,
            )
            session.add(duplicate)
            await session.flush()
            claim = await session.scalar(
                select(ClaimModel).where(
                    ClaimModel.subject_id == "selected", ClaimModel.predicate == "github_title"
                )
            )

            def clone(row, **updates):
                return type(row)(
                    **{
                        c.name: updates.get(c.name, getattr(row, c.name))
                        for c in row.__table__.columns
                    }
                )

            session.add(clone(claim, claim_id="second-title", subject_id="second"))
            link = await session.scalar(
                select(EvidenceLinkModel).where(EvidenceLinkModel.target_id == claim.claim_id)
            )
            session.add(clone(link, evidence_link_id="second-link", target_id="second-title"))
            await session.flush()
            assert len(await exact_public_prs(session, claim.value)) == 2
            source.access_rights = {"classification": "restricted"}
            await session.flush()
            assert await exact_public_prs(session, claim.value) == []
    finally:
        await engine.dispose()
