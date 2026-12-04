"""Compose a selected GitHub pull request's brief from the current, cited knowledge view."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from sqlalchemy import func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.application.question_facts import render_claim_fact, render_relation_fact
from apps.application.question_project_updates import published_releases_for_prs
from packages.intelligence.knowledge.read import KnowledgeObjectView
from packages.intelligence.storage.evidence_models import EvidenceArtifactModel, ObservationModel
from packages.intelligence.storage.knowledge_models import (
    ClaimModel,
    EvidenceLinkModel,
    ObjectModel,
)
from packages.investigation.state.contracts import InvestigationState, InvestigationStateItem
from packages.reasoning.citation import CitationSource
from packages.reasoning.decision import (
    ConclusionType,
    DecisionConclusion,
    DecisionDraft,
    DecisionReportParagraph,
)
from packages.sources.storage.models import SourceModel

_BRIEF = re.compile(
    r"已确认的?事实|已确认的?信息|哪些事实.{0,8}确认|待核实的?问题|已知事实|"
    r"what is confirmed|confirmed facts|what do we know|what remains to be verified",
    re.I,
)
_MERGE_QUERY = re.compile(
    r"(?:这个|这条|该|此)?\s*(?:PR|拉取请求|合并请求)?\s*"
    r"(?:已经|已|是否|什么时候|何时)?(?:合入|合并)(?:了|过)?(?:吗|么|时间)?[？?。!！]?$",  # noqa: RUF001
    re.I,
)


def asks_for_pull_request_brief(question: str) -> bool:
    text = question.strip()
    overview = re.fullmatch(
        r"(?:请)?(?:帮我)?(?:了解|介绍|概述)(?:一下)?\s*(?:这(?:条|个|次))?\s*"
        r"(?:PR|合并请求|代码改动|[「“][^」”]{1,250}[」”])\s*[?？。！!]*"  # noqa: RUF001
        r"|(?:please )?(?:summarize|describe|introduce) (?:this |the )?pull request[?.!]*",
        text,
        re.I,
    )
    return bool(_BRIEF.search(text) or _MERGE_QUERY.fullmatch(text) or overview)


def named_pr_title(question: str) -> str | None:
    """Recognize a named-record brief, including the older recommendation wording."""
    if not asks_for_pull_request_brief(question):
        return None
    match = re.search(r"[「“\"]([^」”\"]{4,400})[」”\"]", question)
    if not match:
        match = re.search(
            r"(?:帮我了解|请介绍|请概述|help me understand|tell me about)\s*(.{4,400}?)"
            r"(?:[，,。]\s*(?:有哪些|哪些|what)|[.]\s*what)",
            question, re.I,
        )
    return match.group(1).strip() if match else None


async def exact_public_prs(session: AsyncSession, title: str) -> list[tuple[str, str]]:
    scalar = (
        ClaimModel.value.op("#>>")(literal_column("'{}'"))
        if session.get_bind().dialect.name == "postgresql"
        else func.json_extract(ClaimModel.value, "$")
    )
    restricted = select(EvidenceArtifactModel.artifact_id).where(
        EvidenceArtifactModel.observation_id == ObservationModel.observation_id,
        or_(EvidenceArtifactModel.access_rights["classification"].as_string().is_(None),
            EvidenceArtifactModel.access_rights["classification"].as_string() != "public"),
    ).exists()
    query = (
        select(ObjectModel.object_id, ObjectModel.canonical_key)
        .join(ClaimModel, ClaimModel.subject_id == ObjectModel.object_id)
        .join(EvidenceLinkModel, EvidenceLinkModel.target_id == ClaimModel.claim_id)
        .join(ObservationModel, ObservationModel.observation_id == EvidenceLinkModel.observation_id)
        .join(SourceModel, SourceModel.source_id == ObservationModel.source_id)
        .where(ObjectModel.object_type == "PullRequest", ObjectModel.superseded_revision.is_(None),
               ClaimModel.predicate == "github_title", ClaimModel.lifecycle == "accepted",
               ClaimModel.superseded_revision.is_(None), EvidenceLinkModel.target_kind == "claim",
               SourceModel.source_id == "github-target-repos",
               SourceModel.access_rights["classification"].as_string() == "public", ~restricted,
               func.lower(scalar) == title.lower())
        .distinct().order_by(ObjectModel.canonical_key).limit(6)
    )
    return [(row.object_id, row.canonical_key) for row in await session.execute(query)]


def _refs(evidence) -> list[str]:
    return list(
        dict.fromkeys(
            item.evidence_ref for item in evidence if item.source_id == "github-target-repos"
        )
    )


def _claim(view: KnowledgeObjectView, predicate: str):
    candidates = {}
    for claim in view.claims:
        if claim.predicate == predicate and (refs := _refs(claim.evidence)):
            statement = render_claim_fact(
                view.canonical_key, predicate, claim.value, qualifier=claim.qualifier
            )
            candidates.setdefault(
                statement,
                (
                    claim.value,
                    DecisionConclusion(
                        type=ConclusionType.FACT, statement=statement, evidence_refs=refs
                    ),
                ),
            )
    return next(iter(candidates.values())) if len(candidates) == 1 else (None, None)


def _relation(
    view: KnowledgeObjectView, kind: str, target_kind: str, target_key: str | None = None
):
    candidates = {}
    for relation in view.relations:
        target = relation.target
        if relation.relation_type != kind or target.object_type != target_kind:
            continue
        if target_key is not None and target.canonical_key != target_key:
            continue
        refs = _refs(relation.evidence)
        if not refs:
            continue
        statement = render_relation_fact(
            view.canonical_key,
            kind,
            target.canonical_key,
            qualifier=relation.qualifier,
            target_properties=target.properties,
        )
        candidates.setdefault(
            target.canonical_key,
            (
                target,
                DecisionConclusion(
                    type=ConclusionType.FACT, statement=statement, evidence_refs=refs
                ),
            ),
        )
    return next(iter(candidates.values())) if len(candidates) == 1 else (None, None)


async def pull_request_brief(
    session: AsyncSession,
    state: InvestigationState,
    view: KnowledgeObjectView,
    citations: dict[str, CitationSource],
    *,
    chinese: bool,
) -> DecisionDraft | None:
    key = re.fullmatch(r"github:([^/:]+/[^:]+):pull:(\d+)", view.canonical_key, re.I)
    if view.object_type != "PullRequest" or not key:
        return None
    repo_name, number = key.groups()
    repo, repo_fact = _relation(view, "belongs-to-repo", "Repo", f"github:{repo_name}")
    commit, commit_fact = _relation(view, "merged-as", "Commit")
    merged, merged_fact = _claim(view, "github_merged")
    stamped, date_fact = _claim(view, "github_merged_at")
    status, status_fact = _claim(view, "github_state")
    title, title_fact = _claim(view, "github_title")
    if not isinstance(merged, bool):
        merged, merged_fact = None, None
    timestamp = None
    if isinstance(stamped, str):
        try:
            instant = datetime.fromisoformat(stamped.replace("Z", "+00:00"))
            if instant.tzinfo is not None:
                timestamp = instant.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        except ValueError:
            pass
    sha = commit.canonical_key.removeprefix("git:commit:") if commit else ""
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", sha) or (
        commit and commit.properties.get("sha") and commit.properties["sha"] != sha
    ):
        sha, commit_fact = "", None
    label = f"{repo_name} PR #{number}" if repo else f"PR #{number}"
    conclusions = []
    body = []
    missing = []

    def paragraph(text, *facts):
        refs = []
        for fact in facts:
            if fact:
                if fact not in conclusions:
                    conclusions.append(fact)
                refs.extend(fact.evidence_refs)
        body.append(DecisionReportParagraph(text=text, evidence_refs=list(dict.fromkeys(refs))))

    inconsistent = (merged is False and bool(timestamp or sha)) or (
        merged is True and status == "open"
    )
    if inconsistent:
        missing.append(
            "GitHub 的合入标记与关联记录有冲突，合入状态仍待核对。"  # noqa: RUF001
            if chinese
            else "The merge flag conflicts with the linked GitHub records."
        )
    elif merged is True:
        text = (
            (f"{label} 已于 {timestamp} 合入。" if timestamp else f"{label} 已合入。")
            if chinese
            else (f"{label} was merged at {timestamp}." if timestamp else f"{label} was merged.")
        )
        paragraph(text, repo_fact, merged_fact, date_fact if timestamp else None)
    elif merged is False:
        paragraph(
            f"{label} 的合入标记为未合入。" if chinese else f"GitHub marks {label} as unmerged.",
            repo_fact,
            merged_fact,
        )
    else:
        missing.append(
            "合入状态还缺少可核对的 GitHub 字段。"
            if chinese
            else "A citable GitHub merge flag is still missing."
        )
    if status in {"open", "closed"}:
        readable = {"open": "开放", "closed": "已关闭"}[status]
        paragraph(
            f"GitHub 将 {label} 的状态记录为{readable}。"
            if chinese
            else f"The GitHub state of {label} is {status}.",
            repo_fact,
            status_fact,
        )
    if sha and merged is True and not inconsistent:
        paragraph(
            f"对应的合并提交为 {sha}。" if chinese else f"The merge commit is {sha}.", commit_fact
        )
    if isinstance(title, str) and title.strip():
        paragraph(
            f"PR 标题为“{title[:400]}”。" if chinese else f"The PR is titled “{title[:400]}”.",
            title_fact,
        )
    if repo is None:
        missing.append(
            "归属仓库仍需与这个 PR 完全对应的仓库记录。"
            if chinese
            else "A matching repository relationship is still missing."
        )
    tags = []
    if repo and sha and merged is True and not inconsistent:
        for release in await published_releases_for_prs(
            session, [view.object_id], {repo.canonical_key}
        ):
            if release.value in tags or len(tags) >= 3:
                continue
            tags.append(release.value)
            refs = [release.ref, *(item.evidence_ref for item in release.additional)]
            citations[release.ref] = CitationSource(
                evidence_ref=release.ref, source_ref=release.url, locator=release.locator
            )
            citations.update({item.evidence_ref: item for item in release.additional})
            statement = (
                f"已核实 {repo_name} 的发布标签 {release.value} 包含 {label} 的合并提交。"
                if chinese
                else f"Release {release.value} of {repo_name} contains the merge of {label}."
            )
            state.confirmed.append(
                InvestigationStateItem(
                    proposition=statement,
                    target_ref=f"object:{view.object_id}",
                    evidence_refs=refs,
                    writer="M3Knowledge",
                    reason_code="verified_release_containment",
                    updated_revision=max(1, state.last_world_revision or 1),
                )
            )
            paragraph(
                statement,
                DecisionConclusion(
                    type=ConclusionType.FACT, statement=statement, evidence_refs=refs
                ),
            )
    if not tags:
        missing.append(
            "对应的发行版本仍待核实。可核对发布标签是否包含合并提交，或查找维护者明确列出该改动的发布说明。"  # noqa: RUF001
            if chinese
            else "The released version remains open. Check a tag containing the merge commit "
            "or a release note that names this change."
        )
    if isinstance(title, str) and re.search(r"\bCVE\b|漏洞编号", title, re.I):
        missing.append(
            "具体修复了哪条漏洞，需要明确关联这个改动和漏洞编号的公告。"  # noqa: RUF001
            if chinese
            else "A vulnerability fix requires an advisory linking its identifier to this change."
        )
    if missing:
        body.append(DecisionReportParagraph(text=" ".join(missing)))
    return DecisionDraft(
        case_id=state.case_id,
        case_revision=state.case_revision,
        conclusions=conclusions,
        report_paragraphs=body,
        unknowns=missing,
        answer_payload={
            "pull_request": {
                "object_id": view.object_id,
                "repository": repo_name if repo else None,
                "number": int(number),
                "merged": None if inconsistent else merged,
                "merged_at": stamped if timestamp and merged is True and not inconsistent else None,
                "status": status if status in {"open", "closed"} else None,
                "merge_commit": sha if merged is True and not inconsistent else None,
                "release_tags": tags,
            }
        },
        stop_reason="partial_evidence" if missing else "evidence_sufficient",
        model_prompt_revision="bound-pull-request-brief-v1",
    )
