from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from apps.application.commands.ask_question import AskQuestionCommand
from apps.application.question_project_updates import recent_project_request
from apps.application.tests.test_ask_question import (
    CVE,
    OBJECT_ID,
    _factory,
    _FixtureRetrieval,
    _use_case,
)
from packages.intelligence.storage.evidence_models import ObservationModel
from packages.intelligence.storage.knowledge_models import (
    EvidenceLinkModel,
    KnowledgeRevisionModel,
    ObjectModel,
    RelationModel,
)
from packages.investigation.storage.models import InvestigationCaseModel
from packages.runtime.retrieval.storage import RetrievalInvocationModel
from packages.sources.storage.models import SourceModel


async def seed_project(factory):
    async with factory() as session, session.begin():
        original = await session.get(SourceModel, "vendor-test")
        settings = {
            column.name: getattr(original, column.name) for column in SourceModel.__table__.columns
        }
        settings.update(source_id="github-global-advisories", source_role="reference")
        session.add(SourceModel(**settings))
        obs = await session.scalar(select(ObservationModel).limit(1))
        obs.source_id = "github-global-advisories"
        obs.canonical_url = "https://github.com/advisories/GHSA-aaaa-bbbb-cccc"
        obs.updated_at = datetime.now(UTC)
        revision = await session.scalar(select(func.max(KnowledgeRevisionModel.revision)))
        session.add_all(
            [
                ObjectModel(
                    object_id="repo-identity",
                    object_type="Repo",
                    canonical_key="github:atlas-project/atlas",
                    properties={},
                    created_revision=revision,
                ),
                ObjectModel(
                    object_id="cpe-identity",
                    object_type="Product",
                    canonical_key="product:cpe23-sha256:atlas",
                    properties={"vendor": "atlas", "product": "atlas"},
                    created_revision=revision,
                ),
                ObjectModel(
                    object_id="lookalike-cpe",
                    object_type="Product",
                    canonical_key="product:cpe23-sha256:other",
                    properties={"vendor": "unrelated", "product": "atlas"},
                    created_revision=revision,
                ),
            ]
        )
        for identity, kind, key in [
            ("atlas", "Package", "package:pip:atlas"),
            ("other", "Package", "package:pip:atlas-pro"),
            ("atlas-fixed", "SoftwareVersion", "software-version:pip:atlas:3.4.2"),
            ("other-fixed", "SoftwareVersion", "software-version:pip:atlas-pro:99.9.0"),
        ]:
            session.add(
                ObjectModel(
                    object_id=identity,
                    object_type=kind,
                    canonical_key=key,
                    properties={},
                    created_revision=revision,
                )
            )
        for rid, rel, target in [
            ("bound", "affects-package", "atlas"),
            ("fixed", "fixed-version", "atlas-fixed"),
            ("other-fixed", "fixed-version", "other-fixed"),
        ]:
            session.add(
                RelationModel(
                    relation_id=rid,
                    relation_type=rel,
                    source_object_id=OBJECT_ID,
                    target_object_id=target,
                    origin="source_asserted",
                    lifecycle="accepted",
                    qualifier={},
                    created_revision=revision,
                )
            )
            session.add(
                EvidenceLinkModel(
                    evidence_link_id="link-" + rid,
                    target_kind="relation",
                    target_id=rid,
                    observation_id=obs.observation_id,
                    locator={"path": "$.products." + rid},
                    locator_hash="hash-" + rid,
                )
            )


@pytest.mark.asyncio
async def test_natural_recent_project_question_then_fix_reads_the_same_public_canonical_scope():
    engine, factory = await _factory()
    try:
        await seed_project(factory)
        async with factory() as session:
            use = _use_case(None, retrieval=_FixtureRetrieval())
            first = await use.execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="recent-atlas",
                    question="你知道Atlas最近的Bug吗",
                ),
            )
            assert first.mode == "completed" and first.execution_profile == "RETRIEVE"
            assert first.decision.answer["project_updates"]["identity_keys"] == [
                "github:atlas-project/atlas",
                "package:pip:atlas",
                "product:cpe23-sha256:atlas",
            ]
            assert CVE in first.decision.report_paragraphs[0].text
            assert [c.evidence_ref for c in first.decision.citations] == ["evidence:link-bound"]
            second = await use.execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="fix-atlas",
                    session_id=first.session_id,
                    question="那哪个版本修了？",  # noqa: RUF001
                ),
            )
            assert second.mode == "completed" and second.turn_index == 2
            assert (
                CVE in second.decision.report_paragraphs[0].text
                and "3.4.2" in second.decision.report_paragraphs[0].text
            )
            assert "99.9.0" not in second.model_dump_json()
            assert [c.evidence_ref for c in second.decision.citations] == ["evidence:link-fixed"]
            assert (
                await session.scalar(select(func.count()).select_from(InvestigationCaseModel)) == 0
            )
            assert [
                r.operator for r in await session.scalars(select(RetrievalInvocationModel))
            ] == ["project_issue_records"] * 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_unrelated_paper_is_never_an_investigation_target_for_an_uncovered_project():
    engine, factory = await _factory()
    try:
        async with factory() as session:
            result = await _use_case(None, retrieval=_FixtureRetrieval()).execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="project-missing",
                    question="What are the latest bugs in BorealWorker?",
                ),
            )
            assert (
                result.mode == "completed"
                and result.decision.stop_reason == "project_records_unavailable"
            )
            assert result.decision.answer["project_updates"]["name"] == "borealworker"
            assert result.decision.citations == []
            assert (
                await session.scalar(select(func.count()).select_from(InvestigationCaseModel)) == 0
            )
        assert recent_project_request("请深入调查 Atlas 最近的漏洞") is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_owner_repository_keeps_issue_titles_and_requires_release_containment() -> None:
    from packages.intelligence.storage.knowledge_models import ClaimModel

    engine, factory = await _factory()
    try:
        async with factory() as session, session.begin():
            old = await session.get(SourceModel, "vendor-test")
            config = {col.name: getattr(old, col.name) for col in SourceModel.__table__.columns}
            config.update(source_id="github-target-repos", source_role="primary")
            session.add(SourceModel(**config))
            obs = await session.scalar(select(ObservationModel).limit(1))
            obs.source_id, obs.updated_at = "github-target-repos", datetime.now(UTC)
            obs.canonical_url = "https://github.com/group/core/pull/42"
            rev = await session.scalar(select(func.max(KnowledgeRevisionModel.revision)))
            for key, kind, name, props in [
                ("repo", "Repo", "github:group/core", {}),
                ("pr", "PullRequest", "github:group/core:pull:42", {}),
                ("commit", "Commit", "github:group/core:commit:abc", {}),
                ("release", "Release", "github:group/core:release:2008", {"tag_name": "v3.4.2"}),
            ]:
                session.add(
                    ObjectModel(
                        object_id=key,
                        object_type=kind,
                        canonical_key=name,
                        properties=props,
                        created_revision=rev,
                    )
                )
            session.add(
                ClaimModel(
                    claim_id="title",
                    subject_id="pr",
                    predicate="github_title",
                    value="Fix invalid cache state",
                    qualifier={},
                    origin="source_asserted",
                    lifecycle="accepted",
                    created_revision=rev,
                )
            )
            for key, src, dst, kind in [
                ("parent", "pr", "repo", "belongs-to-repo"),
                ("merge", "pr", "commit", "merged-as"),
                ("published", "release", "commit", "release-contains-commit"),
            ]:
                session.add(
                    RelationModel(
                        relation_id=key,
                        source_object_id=src,
                        target_object_id=dst,
                        relation_type=kind,
                        qualifier={},
                        origin="source_asserted",
                        lifecycle="accepted",
                        created_revision=rev,
                    )
                )
            for key, kind in [("title", "claim"), ("merge", "relation"), ("published", "relation")]:
                session.add(
                    EvidenceLinkModel(
                        evidence_link_id="repo-" + key,
                        target_kind=kind,
                        target_id=key,
                        observation_id=obs.observation_id,
                        locator={"path": key},
                        locator_hash="repo-" + key,
                    )
                )
        async with factory() as session:
            use = _use_case(None, retrieval=_FixtureRetrieval())
            first = await use.execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="repo-recent",
                    question="group/core 最近的 bug 有哪些",
                ),
            )
            assert "group/core PR #42" in first.decision.report_paragraphs[0].text
            second = await use.execute(
                session,
                AskQuestionCommand(
                    principal="user:test",
                    request_id="repo-mapped",
                    session_id=first.session_id,
                    question="那哪个版本修了",
                ),
            )
            assert "v3.4.2" in second.decision.report_paragraphs[0].text
            assert {c.evidence_ref for c in second.decision.citations} == {
                "evidence:repo-merge",
                "evidence:repo-published",
            }
            assert (
                await session.scalar(select(func.count()).select_from(InvestigationCaseModel)) == 0
            )
    finally:
        await engine.dispose()
