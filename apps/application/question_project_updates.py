"""Read recent bugs through canonical project identities and source evidence."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from pydantic import BaseModel, Field
from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from packages.intelligence.storage.evidence_models import ObservationModel
from packages.intelligence.storage.knowledge_models import (
    ClaimModel,
    EvidenceLinkModel,
    ObjectModel,
    RelationModel,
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

_RECENT = re.compile(
    r"最近|近期|近来|最新|这几天|这周|本周|近[一二两三四五六七八九十\d]+\s*[周天日月]|recent|latest|new(?:est)?\b|past\s+\d+",
    re.I,
)
_ISSUE = re.compile(
    r"bugs?|issues?|regressions?|vulnerabilit|adviso|patch|release|漏洞|缺陷|回归|问题|修复|版本|公告",
    re.I,
)
_ACTIVE = re.compile(
    r"^(?:请(?:你|帮我)?|帮我|麻烦)?(?:继续|深入|主动|详细|进一步)?(?:调查|追查|查证|核实)|"
    r"^\s*(?:please )?(?:investigate|verify)\b",
    re.I,
)
_FIX = re.compile(
    r"修复版本|哪个版本.{0,8}(?:修|解决)|哪一版.{0,8}修|(?:修复|修好|解决).{0,6}(?:哪|版本)|"
    r"which (?:release|version).{0,18}(?:fix|patch)|what version.{0,12}(?:fix|patch)",
    re.I,
)
_NAME = re.compile(
    r"(?<![A-Za-z0-9_$])(?:https?://github\.com/)?@?[A-Za-z0-9][A-Za-z0-9_+.-]*(?:/[A-Za-z0-9][A-Za-z0-9_+.-]*)?",
    re.I,
)
_STOP = set(
    "you know do does any the is are me tell what which in of for with most it about "
    "show have has there a please software "
    "bug bugs issue issues regression regressions vulnerability vulnerabilities latest recent "
    "recently new newest "
    "security advisory advisories version versions release releases patch fixes "
    "fix fixed project repository "
    "published days day weeks months past last".split()
)
_BUG_TITLE = re.compile(
    r"(?<![a-z])(?:bugs?|bugfix|fix(?:es|ed)?|regressions?|crash(?:es)?|security|incorrect|"
    r"fail(?:s|ure)?)(?![a-z])|修复|漏洞|回归|缺陷",
    re.I,
)
_PUBLIC = {
    "nvd-cves-2",
    "github-global-advisories",
    "cve-program-cvelist-v5",
    "redhat-csaf-vex",
    "osv-vulnerabilities",
    "osv",
    "cisa-kev",
    "github-target-repos",
}


class ProjectRequest(BaseModel):
    names: list[str]
    days: int = 30
    previous_ids: list[str] = Field(default_factory=list)
    fixes: bool = False
    previous_labels: dict[str, str] = Field(default_factory=dict)


def asks_for_recent_project_records(question: str) -> bool:
    return bool(
        _RECENT.search(question) and _ISSUE.search(question) and not _ACTIVE.search(question)
    )


def recent_project_request(
    question: str, *, bound_repo: str | None = None,
) -> ProjectRequest | None:
    if not asks_for_recent_project_records(question):
        return None
    names = []
    for value in _NAME.findall(question):
        name = (
            value.casefold()
            .removeprefix("https://github.com/")
            .removeprefix("http://github.com/")
            .strip("./")
        )
        if len(name) < 2 or name in _STOP or name.isdigit() or name.startswith(("cve-", "ghsa-")):
            continue
        if name not in names:
            names.append(name)
    if bound_repo is not None:
        names = [bound_repo]
    if not names or len(names) > 3:
        return None
    duration = re.search(
        r"(?:近|过去|past|last)\s*(\d{1,3})\s*(天|日|周|个月|月|days?|weeks?|months?)",
        question,
        re.I,
    )
    days = 30
    if duration:
        unit = duration[2].lower()
        multiple = (
            7
            if unit == "周" or unit.startswith("week")
            else 30
            if "月" in unit or unit.startswith("month")
            else 1
        )
        days = min(365, max(1, int(duration[1]) * multiple))
    elif re.search(r"本周|这周|近一周|last week", question, re.I):
        days = 7
    return ProjectRequest(names=names, days=days)


def asks_for_project_fix(question: str) -> bool:
    return bool(_FIX.search(question) and not _ACTIVE.search(question))


def _like(value: str) -> str:
    return value.replace("!", "!!").replace("_", "!_").replace("%", "!%")


async def bound_repository_request(
    session: AsyncSession, question: str, object_id: str,
) -> ProjectRequest | None:
    if not asks_for_recent_project_records(question):
        return None
    key = await session.scalar(select(ObjectModel.canonical_key).where(
        ObjectModel.object_id == object_id, ObjectModel.object_type == "Repo",
        ObjectModel.superseded_revision.is_(None),
    ))
    if key and key.startswith("github:") and "/" in key:
        return recent_project_request(question, bound_repo=key.removeprefix("github:"))
    return None


async def _identities(session: AsyncSession, names: list[str]):
    result = {}
    for name in names:
        key = func.lower(ObjectModel.canonical_key)
        if "/" in name and not name.startswith("@"):
            where = and_(ObjectModel.object_type == "Repo", key == "github:" + name)
        else:
            escaped = _like(name)
            where = or_(
                and_(
                    ObjectModel.object_type == "Package",
                    key.like("package:%:" + escaped, escape="!"),
                ),
                and_(
                    ObjectModel.object_type == "Repo", key.like("github:%/" + escaped, escape="!")
                ),
                and_(
                    ObjectModel.object_type.in_(["Product", "SoftwareProduct"]),
                    or_(
                        func.lower(ObjectModel.properties["name"].as_string()) == name,
                        func.lower(ObjectModel.properties["product"].as_string()) == name,
                    ),
                ),
            )
        matches = list(
            await session.scalars(
                select(ObjectModel)
                .where(where, ObjectModel.superseded_revision.is_(None))
                .order_by(ObjectModel.canonical_key)
                .limit(12)
            )
        )
        if matches:
            result[name] = matches
    return result


class Located(BaseModel):
    record_id: str
    label: str
    field: str
    value: str
    when: datetime
    date_kind: str
    ref: str
    source: str
    role: str
    url: str
    locator: dict
    additional: list[CitationSource] = Field(default_factory=list)


def _located(obj, field, value, evidence, observation, role):
    url = observation.canonical_url or obj.properties.get("html_url")
    if (
        not isinstance(url, str)
        or urlsplit(url).scheme not in {"http", "https"}
        or not urlsplit(url).hostname
    ):
        return None
    external = observation.updated_at or observation.published_at
    date = external or observation.observed_at
    if date.tzinfo is None:
        date = date.replace(tzinfo=UTC)
    return Located(
        record_id=obj.object_id,
        label=obj.canonical_key.removeprefix("cve:"),
        field=field,
        value=value,
        when=date,
        date_kind="updated"
        if observation.updated_at
        else "published"
        if observation.published_at
        else "observed",
        ref="evidence:" + evidence.evidence_link_id,
        source=observation.source_id,
        role=role,
        url=url,
        locator=evidence.locator,
    )


def _joined(query, table, kind):
    id_column = table.relation_id if kind == "relation" else table.claim_id
    return (
        query.join(
            EvidenceLinkModel,
            and_(EvidenceLinkModel.target_kind == kind, EvidenceLinkModel.target_id == id_column),
        )
        .join(ObservationModel, ObservationModel.observation_id == EvidenceLinkModel.observation_id)
        .join(SourceModel, SourceModel.source_id == ObservationModel.source_id)
        .where(ObservationModel.source_id.in_(_PUBLIC))
    )


def _recent(query):
    stamp = func.coalesce(
        ObservationModel.updated_at, ObservationModel.published_at, ObservationModel.observed_at
    )
    return query.order_by(stamp.desc(), EvidenceLinkModel.evidence_link_id).limit(40)


async def _relations(session, packages, request, name):
    subject, target = aliased(ObjectModel), aliased(ObjectModel)
    predicate = (
        and_(
            RelationModel.relation_type == "fixed-version",
            RelationModel.source_object_id.in_(request.previous_ids),
            func.lower(target.canonical_key).like(
                "software-version:%:" + _like(name) + ":%", escape="!"
            ),
        )
        if request.fixes
        else and_(
            RelationModel.relation_type.in_(
                ("affects-package", "affects-product", "applicability-status")
            ),
            RelationModel.target_object_id.in_(packages),
        )
    )
    query = (
        select(
            subject,
            target,
            RelationModel,
            EvidenceLinkModel,
            ObservationModel,
            SourceModel.source_role,
        )
        .select_from(RelationModel)
        .join(subject, subject.object_id == RelationModel.source_object_id)
        .join(target, target.object_id == RelationModel.target_object_id)
        .where(
            subject.object_type == "Vulnerability",
            subject.superseded_revision.is_(None),
            target.superseded_revision.is_(None),
            RelationModel.superseded_revision.is_(None),
            RelationModel.lifecycle == "accepted",
            predicate,
        )
    )
    result = []
    for obj, other, rel, ev, obs, role in await session.execute(
        _recent(_joined(query, RelationModel, "relation"))
    ):
        if rel.relation_type == "applicability-status" and rel.qualifier.get("state") not in {
            "affected",
            "known_affected",
        }:
            continue
        value = other.canonical_key.rsplit(":", 1)[-1] if request.fixes else other.canonical_key
        row = _located(obj, "fixed" if request.fixes else "advisory", value, ev, obs, role)
        if row:
            result.append(row)
    return result


async def _repo_issues(session, repos):
    if not repos:
        return []
    subject = ObjectModel
    query = (
        select(subject, ClaimModel, EvidenceLinkModel, ObservationModel, SourceModel.source_role)
        .select_from(ClaimModel)
        .join(subject, subject.object_id == ClaimModel.subject_id)
        .join(
            RelationModel,
            and_(
                RelationModel.source_object_id == subject.object_id,
                RelationModel.relation_type == "belongs-to-repo",
                RelationModel.target_object_id.in_(repos),
                RelationModel.superseded_revision.is_(None),
                RelationModel.lifecycle == "accepted",
            ),
        )
        .where(
            subject.object_type.in_(("PullRequest", "Issue")),
            subject.superseded_revision.is_(None),
            ClaimModel.predicate == "github_title",
            ClaimModel.lifecycle == "accepted",
            ClaimModel.superseded_revision.is_(None),
            ObservationModel.source_id == "github-target-repos",
            or_(
                *(
                    cast(ClaimModel.value, String).ilike("%" + word + "%")
                    for word in (
                        "bug",
                        "fix",
                        "regression",
                        "crash",
                        "security",
                        "incorrect",
                        "fail",
                        "修复",
                        "漏洞",
                        "回归",
                    )
                )
            ),
        )
    )
    result = []
    for obj, claim, ev, obs, role in await session.execute(
        _recent(_joined(query, ClaimModel, "claim"))
    ):
        if isinstance(claim.value, str) and _BUG_TITLE.search(claim.value):
            row = _located(
                obj,
                "pr" if obj.object_type == "PullRequest" else "issue",
                claim.value,
                ev,
                obs,
                role,
            )
            if row:
                result.append(row)
    return result


async def published_releases_for_prs(
    session: AsyncSession, pr_ids: list[str], repository_keys: set[str],
) -> list[Located]:
    if not repository_keys or not pr_ids:
        return []
    change, release, commit = aliased(ObjectModel), aliased(ObjectModel), aliased(ObjectModel)
    merged, contained = aliased(RelationModel), aliased(RelationModel)
    merge_ev, release_ev = aliased(EvidenceLinkModel), aliased(EvidenceLinkModel)
    merge_obs, release_obs = aliased(ObservationModel), aliased(ObservationModel)
    query = (
        select(change, release, merge_ev, merge_obs, release_ev, release_obs)
        .select_from(merged)
        .join(change, change.object_id == merged.source_object_id)
        .join(commit, commit.object_id == merged.target_object_id)
        .join(
            contained,
            and_(
                contained.target_object_id == merged.target_object_id,
                contained.relation_type == "release-contains-commit",
            ),
        )
        .join(release, release.object_id == contained.source_object_id)
        .join(
            merge_ev,
            and_(merge_ev.target_kind == "relation", merge_ev.target_id == merged.relation_id),
        )
        .join(
            release_ev,
            and_(
                release_ev.target_kind == "relation", release_ev.target_id == contained.relation_id
            ),
        )
        .join(merge_obs, merge_obs.observation_id == merge_ev.observation_id)
        .join(release_obs, release_obs.observation_id == release_ev.observation_id)
        .where(
            change.object_id.in_(pr_ids),
            change.object_type == "PullRequest",
            release.object_type == "Release",
            commit.object_type == "Commit",
            commit.superseded_revision.is_(None),
            merged.relation_type == "merged-as",
            merged.lifecycle == "accepted",
            contained.lifecycle == "accepted",
            merged.superseded_revision.is_(None),
            contained.superseded_revision.is_(None),
            change.superseded_revision.is_(None),
            release.superseded_revision.is_(None),
            merge_obs.source_id == "github-target-repos",
            release_obs.source_id == "github-target-repos",
        )
        .order_by(release.canonical_key)
        .limit(18)
    )
    result = []
    for obj, tag, me, mo, ev, obs in await session.execute(query):
        if not any(
            obj.canonical_key.startswith(key + ":pull:")
            and tag.canonical_key.startswith(key + ":release:")
            for key in repository_keys
        ):
            continue
        release_tag = tag.properties.get("tag_name")
        if not isinstance(release_tag, str) or not release_tag.strip():
            continue
        row = _located(obj, "contains", str(release_tag), ev, obs, "primary")
        if row and mo.canonical_url:
            row.additional = [
                CitationSource(
                    evidence_ref="evidence:" + me.evidence_link_id,
                    source_ref=mo.canonical_url,
                    locator=me.locator,
                )
            ]
            result.append(row)
    return result


class ProjectRead(BaseModel):
    state: InvestigationState
    draft: DecisionDraft
    citations: list[CitationSource]
    object_refs: list[str]


async def read_project_updates(
    session: AsyncSession,
    request: ProjectRequest,
    *,
    question: str,
    request_id: str,
    revision: int,
    chinese: bool,
    now: datetime | None = None,
) -> ProjectRead:
    now = now or datetime.now(UTC)
    identities = await _identities(session, request.names)
    name = next(iter(identities), request.names[0])
    objects = identities.get(name, [])
    repos = [obj for obj in objects if obj.object_type == "Repo"]
    packages = [obj for obj in objects if obj.object_type == "Package"]
    products = [obj for obj in objects if obj.object_type in {"Product", "SoftwareProduct"}]
    aliases = {name, *(obj.canonical_key.removeprefix("github:").split("/")[0] for obj in repos)}
    if repos or packages:
        products = [
            obj for obj in products
            if str(obj.properties.get("vendor", "")).casefold() in aliases
        ]
    vendors = {str(obj.properties.get("vendor", "")).casefold() for obj in products}
    ecosystems = {obj.canonical_key.split(":")[1] for obj in packages}
    if "pip" in ecosystems:
        ecosystems.discard("pip")
        ecosystems.add("pypi")
    ambiguous = (
        len(identities) > 1 or len(repos) > 1 or len(ecosystems) > 1
        or (not repos and not packages and len(vendors) > 1)
    )
    objects = [*repos, *packages, *products]
    packages = [*packages, *products]
    all_rows = []
    if objects and not ambiguous:
        if packages or request.fixes:
            all_rows.extend(
                await _relations(session, [o.object_id for o in packages], request, name)
            )
        if request.fixes:
            all_rows.extend(await published_releases_for_prs(
                session, request.previous_ids, {repo.canonical_key for repo in repos},
            ))
        if not request.fixes:
            all_rows.extend(await _repo_issues(session, [o.object_id for o in repos]))
    rank = {"primary": 3, "authority": 2, "reference": 1}
    rows = []
    seen = set()
    for row in sorted(
        all_rows,
        key=lambda r: (
            r.when >= now - timedelta(days=request.days),
            r.date_kind != "observed",
            rank.get(r.role, 0),
            r.when,
        ),
        reverse=True,
    ):
        key = (row.record_id, row.value) if request.fixes else row.record_id
        if key not in seen and row.when <= now:
            seen.add(key)
            rows.append(row)
    # Include both known vulnerability attribution and actual maintainer activity when each exists.
    rows.sort(key=lambda r: r.when, reverse=True)
    if not request.fixes:
        recent = [r for r in rows if r.when >= now - timedelta(days=request.days)]
        candidates = recent or rows
        picked = candidates[:4]
        for category in ("advisory", "pr"):
            other = next((r for r in candidates if r.field == category), None)
            if other and not any(r.field == category for r in picked):
                picked = [*picked[:3], other] if len(picked) >= 4 else [*picked, other]
        rows = picked
    else:
        rows = rows[:5]
    facts = []
    cites = []
    paragraphs = []
    conclusions = []
    for r in rows:
        day = r.when.date().isoformat()
        date_zh = {"updated": "来源更新", "published": "来源发布", "observed": "本地留存"}[
            r.date_kind
        ]
        if r.field == "advisory":
            text = (
                f"{r.label} 的公开记录列出了 {name}（{day}，{date_zh}）。"  # noqa: RUF001
                if chinese
                else f"{r.label} lists {name} ({r.date_kind} {day})."
            )
        elif r.field == "fixed":
            text = (
                f"{r.label} 的公告把 {r.value} 列为 {name} 的修复版本（{day}，{date_zh}）。"  # noqa: RUF001
                if chinese
                else f"{r.label} names fix {r.value} for {name} ({r.date_kind} {day})."
            )
        elif r.field == "contains":
            label = r.label.removeprefix("github:").replace(":pull:", " PR #")
            text = (
                f"仓库发布 {r.value} 包含 {label} 的合并提交（{day}，{date_zh}）。"  # noqa: RUF001
                if chinese
                else f"Release {r.value} contains the merge of {label} ({r.date_kind} {day})."
            )
        else:
            label = (
                r.label.removeprefix("github:").replace(":pull:", " PR #").replace(":issue:", " #")
            )
            text = (
                f"{label} 记录了“{r.value}”（{day}，{date_zh}）。"  # noqa: RUF001
                if chinese
                else f"{label} records “{r.value}” ({r.date_kind} {day})."
            )
        refs = [r.ref, *(source.evidence_ref for source in r.additional)]
        facts.append(
            InvestigationStateItem(
                proposition=text,
                target_ref="object:" + r.record_id,
                evidence_refs=refs,
                writer="M3Knowledge",
                reason_code="project_issue_record",
                updated_revision=max(1, revision),
            )
        )
        cites.append(CitationSource(evidence_ref=r.ref, source_ref=r.url, locator=r.locator))
        cites.extend(r.additional)
        conclusions.append(
            DecisionConclusion(type=ConclusionType.FACT, statement=text, evidence_refs=refs)
        )
        paragraphs.append(DecisionReportParagraph(text=text, evidence_refs=refs))
    unknowns = []
    if ambiguous:
        message = (
            "有多个同名软件或仓库。请给出仓库全名或包的生态和名称。"
            if chinese
            else "Several identities match. Specify the owner/repository or package ecosystem."
        )
    elif not rows and request.fixes:
        message = (
            f"所列的 {name} 记录尚缺已发布修复版本的证据。可以指定其中一条公告或 PR 核对发布说明。"
            if chinese
            else f"The listed {name} records lack a verified fixed version. "
            "A specific advisory or release note would resolve that gap."
        )
    elif request.fixes and set(request.previous_ids) - {r.record_id for r in rows}:
        missing = [
            request.previous_labels.get(key, "")
            for key in request.previous_ids
            if key not in {r.record_id for r in rows}
        ]
        names = ", ".join(name for name in missing[:3] if name)
        message = (
            f"其余已列记录（{names or name}）尚缺能将其对应到已发布版本的证据。"  # noqa: RUF001
            if chinese
            else f"The remaining listed records ({names or name}) lack a cited release mapping."
        )
    elif not rows:
        message = (
            f"本地公开记录里还没有能明确归到 {name} 的漏洞公告或仓库缺陷。"
            "可以给出仓库全名，或打开联网查找维护方公告。"  # noqa: RUF001
            if chinese
            else f"No verified local advisory or issue matches {name}. "
            "Provide its repository owner/name or enable web search for current notices."
        )
    elif not request.fixes and all(
        r.when < now - timedelta(days=request.days) or r.date_kind == "observed" for r in rows
    ):
        message = (
            f"这些是本地能核对的 {name} 记录。近 {request.days} 天的公开发布或更新时间仍待确认。"
            if chinese
            else f"These are the latest local {name} records. "
            f"Publication or updates in the last {request.days} days remain unconfirmed."
        )
    else:
        message = ""
    if message:
        unknowns.append(message)
        paragraphs.insert(0, DecisionReportParagraph(text=message))
    root = (packages or repos)[:1] if not ambiguous else []
    state = InvestigationState(
        case_id="question:" + request_id,
        case_revision=0,
        goal=question,
        targets=[o.object_id for o in root],
        confirmed=facts,
        last_world_revision=revision,
        updated_at=now,
    )
    meta = {
        "name": name,
        "identity_keys": [o.canonical_key for o in objects],
        "record_ids": list(dict.fromkeys(r.record_id for r in rows)) or request.previous_ids,
        "window_days": request.days,
        "as_of": now.date().isoformat(),
        "record_labels": {r.record_id: r.label for r in rows} or request.previous_labels,
        "fixes": request.fixes,
    }
    draft = DecisionDraft(
        case_id=state.case_id,
        case_revision=0,
        conclusions=conclusions,
        report_paragraphs=paragraphs,
        unknowns=unknowns,
        answer_payload={"project_updates": meta},
        stop_reason=(
            "clarification_needed"
            if ambiguous
            else "partial_evidence"
            if unknowns and facts
            else "project_records_unavailable"
            if unknowns
            else "evidence_sufficient"
        ),
        model_prompt_revision="public-project-records-v1",
    )
    return ProjectRead(
        state=state,
        draft=draft,
        citations=cites,
        object_refs=["object:" + o.object_id for o in objects],
    )
