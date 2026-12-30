"""CreatorHub 图文内容工作台 API（T11 · 方案 B 后端挂接）.

将独立版 Content Studio 的六类内容资产迁入 CreatorHub SQLModel，并通过
真实的 MatrixGroup / media_library / prepare_publish / preflight / submit_once
/ task_queue / risk_control 链路完成“审核锁定 → 带入矩阵群发 / 人工交接”。

设计约束：
- 新增内容表全部沿用独立版的表名与字段语义，旧库可通过 SQLModel 自动迁移新增；
- 发布只允许走已有预检、幂等与队列入口（matrix._create_matrix_tasks + submit_once），
  不绕开 prepare_publish、不直接向外部平台发请求；
- PublishTask 的 content_* 字段全部可选，旧发布链路行为不变。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import hashlib
import json
from pathlib import Path
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field as PydanticField
from sqlmodel import select

from app.content import platform_specs as ps
from app.content import variant_rules as vr
from app.db import get_session
from app.models import (
    AccountRiskState,
    ContentActivity,
    ContentAsset,
    ContentBrief,
    ContentDistributionPlan,
    ContentDraft,
    ContentDraftVersion,
    ContentMaterial,
    ContentOutlineItem,
    ContentProject,
    ContentQualityRun,
    ContentReview,
    ContentVariant,
    DouyinAccount,
    MatrixGroup,
    PublishTask,
)
from app.services import media_library
from app.services.publish_rules import VISIBILITIES
from app.services.task_rules import has_publish_session
from app.submissions import submit_once

router = APIRouter(prefix="/api/content-studio", tags=["content-studio"])

CONNECTOR_CONTRACT_VERSION = "creatorhub-connector/v1"
PRESET_SCHEMA_VERSION = "creatorhub:publish-preset/v1"
MANUAL_HANDOFF_SCHEMA_VERSION = "content-studio-manual-handoff/v1"
CORE_PLATFORMS: tuple[str, ...] = ("xhs", "wechat_oa", "zhihu", "toutiao")
DEFAULT_AUDIENCE_TAGS: tuple[str, ...] = ()


# ───────────────────────────── 基础工具 ─────────────────────────────


def _now() -> datetime:
    return datetime.utcnow()


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat() + ("Z" if value.tzinfo is None else "")


def _as_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _as_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _clean_list(values: Any, *, limit: int = 30, max_len: int = 120) -> list[str]:
    if not isinstance(values, list):
        return []
    out: list[str] = []
    for item in values:
        text = str(item or "").strip()[:max_len]
        if text and text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def _clean_text(value: Any, *, max_len: int = 4000) -> str:
    return str(value or "").strip()[:max_len]


def _require_project(session, project_id: int) -> ContentProject:
    project = session.get(ContentProject, project_id)
    if not project:
        raise HTTPException(404, "内容项目不存在")
    return project


def _require_variant(session, project_id: int, variant_id: int) -> ContentVariant:
    variant = session.get(ContentVariant, variant_id)
    if not variant or variant.project_id != project_id:
        raise HTTPException(404, "平台版本不存在")
    return variant


def _log_activity(
    session,
    project: ContentProject | None,
    action: str,
    detail: str = "",
    *,
    kind: str = "update",
    badge: str = "",
    tone: str = "plain",
    project_id: int | None = None,
    project_title: str = "",
) -> ContentActivity:
    row = ContentActivity(
        project_id=project.id if project else project_id,
        project_title=(project.title if project else project_title) or "",
        action=action[:160],
        detail=detail[:400],
        kind=kind,
        badge=badge[:24],
        tone=tone[:16],
        created_at=_now(),
    )
    session.add(row)
    return row


def _project_platforms(project: ContentProject) -> list[str]:
    raw = _as_list(project.platforms_json)
    cleaned: list[str] = []
    for item in raw:
        pid = ps.resolve_platform_id(str(item or ""))
        if pid and pid not in cleaned:
            cleaned.append(pid)
    return cleaned or list(CORE_PLATFORMS)


def _project_dict(project: ContentProject) -> dict[str, Any]:
    return {
        "id": project.id,
        "title": project.title,
        "description": project.description,
        "format": project.format,
        "status": project.status,
        "profile_name": project.profile_name,
        "group_name": project.group_name,
        "goal": project.goal,
        "audience": project.audience,
        "audience_tags": _as_list(project.audience_tags_json),
        "platforms": _project_platforms(project),
        "completion": int(project.completion or 0),
        "quality_gate": project.quality_gate,
        "version": int(project.version or 1),
        "cover": project.cover,
        "planned_date": project.planned_date.isoformat() if project.planned_date else None,
        "published_at": _iso(project.published_at),
        "is_seed": bool(project.is_seed),
        "created_at": _iso(project.created_at),
        "updated_at": _iso(project.updated_at),
    }


def _brief_dict(brief: ContentBrief) -> dict[str, Any]:
    return {
        "id": brief.id,
        "project_id": brief.project_id,
        "profile_id": brief.profile_id,
        "persona_group": brief.persona_group,
        "persona_name": brief.persona_name,
        "target_audience": brief.target_audience,
        "content_pillars": _as_list(brief.content_pillars_json),
        "article_goal": brief.article_goal,
        "core_argument": brief.core_argument,
        "key_points": _as_list(brief.key_points_json),
        "evidence": _as_list(brief.evidence_json),
        "cta": brief.cta,
        "tone": brief.tone,
        "constraints": _as_list(brief.constraints_json),
        "updated_at": _iso(brief.updated_at),
    }


def _outline_dict(item: ContentOutlineItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "project_id": item.project_id,
        "order_index": item.order_index,
        "section": item.section,
        "title": item.title,
        "note": item.note,
    }


def _material_dict(item: ContentMaterial) -> dict[str, Any]:
    return {
        "id": item.id,
        "project_id": item.project_id,
        "title": item.title,
        "source": item.source,
        "source_url": item.source_url,
        "excerpt": item.excerpt,
        "thumbnail": item.thumbnail,
        "kind": item.kind,
        "media_ref": item.media_ref,
        "is_mock": bool(item.is_mock),
        "created_at": _iso(item.created_at),
    }


def _draft_dict(draft: ContentDraft, versions: list[ContentDraftVersion] | None = None) -> dict[str, Any]:
    return {
        "id": draft.id,
        "project_id": draft.project_id,
        "title": draft.title,
        "tags": _as_list(draft.tags_json),
        "body_markdown": draft.body_markdown,
        "visual_anchor": draft.visual_anchor,
        "current_version_no": int(draft.current_version_no or 1),
        "latest_snapshot_no": max((v.version_no for v in versions), default=int(draft.current_version_no or 1)) if versions is not None else int(draft.current_version_no or 1),
        "title_count": len(draft.title or ""),
        "body_count": len(draft.body_markdown or ""),
        "last_autosaved_at": _iso(draft.last_autosaved_at),
        "updated_at": _iso(draft.updated_at),
        "created_at": _iso(draft.created_at),
        "versions": [
            {
                "version_no": v.version_no,
                "title": v.title,
                "body_markdown": v.body_markdown,
                "tag_count": len(_as_list(v.tags_json)),
                "note": v.note,
                "char_count": v.char_count,
                "created_at": _iso(v.created_at),
            }
            for v in (versions or [])
        ],
    }


def _variant_dict(variant: ContentVariant) -> dict[str, Any]:
    return {
        "id": variant.id,
        "project_id": variant.project_id,
        "platform": variant.platform,
        "content_type": variant.content_type,
        "title": variant.title,
        "body_markdown": variant.body_markdown,
        "tags": _as_list(variant.tags_json),
        "media_refs": _as_list(variant.media_refs_json),
        "options": _as_dict(variant.options_json),
        "platform_check": _as_dict(variant.platform_check_json),
        "version_hash": variant.version_hash,
        "status": variant.status,
        "source_draft_version": int(variant.source_draft_version or 0),
        "title_count": len(variant.title or ""),
        "body_count": len(variant.body_markdown or ""),
        "created_at": _iso(variant.created_at),
        "updated_at": _iso(variant.updated_at),
    }


def _asset_dict(asset: ContentAsset) -> dict[str, Any]:
    return {
        "id": asset.id,
        "project_id": asset.project_id,
        "variant_id": asset.variant_id,
        "kind": asset.kind,
        "variant": asset.variant,
        "title": asset.title,
        "style_id": asset.style_id,
        "path": asset.path,
        "ref": asset.ref,
        "mime": asset.mime,
        "width": asset.width,
        "height": asset.height,
        "meta": _as_dict(asset.meta_json),
        "audit": _as_dict(asset.audit_json),
        "audit_status": asset.audit_status,
        "version": int(asset.version or 1),
        "selected": bool(asset.selected),
        "source": asset.source,
        "created_at": _iso(asset.created_at),
        "updated_at": _iso(asset.updated_at),
    }


def _review_dict(review: ContentReview) -> dict[str, Any]:
    return {
        "id": review.id,
        "project_id": review.project_id,
        "version_no": int(review.version_no or 1),
        "version_hash": review.version_hash,
        "checklist": _as_list(review.checklist_json),
        "gate": _as_dict(review.gate_json),
        "snapshot": _as_dict(review.snapshot_json),
        "approved_by": review.approved_by,
        "approved_at": _iso(review.approved_at),
        "status": review.status,
        "note": review.note,
        "previous_project_status": review.previous_project_status,
        "invalidated_at": _iso(review.invalidated_at),
        "invalidated_reason": review.invalidated_reason,
        "created_at": _iso(review.created_at),
        "updated_at": _iso(review.updated_at),
    }


def _plan_dict(plan: ContentDistributionPlan) -> dict[str, Any]:
    return {
        "id": plan.id,
        "project_id": plan.project_id,
        "variant_id": plan.variant_id,
        "platform": plan.platform,
        "channel": plan.channel,
        "mode": plan.mode,
        "account_hint": plan.account_hint,
        "scheduled_at": _iso(plan.scheduled_at),
        "status": plan.status,
        "external_url": plan.external_url,
        "version_hash": plan.version_hash,
        "version_no": int(plan.version_no or 0),
        "created_at": _iso(plan.created_at),
        "updated_at": _iso(plan.updated_at),
    }


def _platform_spec_dict(spec: ps.PlatformSpec, *, form_id: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": spec.id,
        "name": spec.name,
        "short_name": spec.short_name,
        "dot_tone": spec.dot_tone,
        "status": spec.status.value,
        "image_text_eligible": spec.image_text_eligible,
        "content_types": list(spec.content_types),
        "workbench_role": spec.workbench_role,
        "distribution_mode": spec.distribution_mode.value,
        "supported_distribution_modes": [m.value for m in spec.supported_distribution_modes],
        "creatorhub_auto_publish": spec.creatorhub_auto_publish,
        "creatorhub_draft": spec.creatorhub_draft,
        "creatorhub_risk_control": spec.creatorhub_risk_control,
        "manual_handoff": spec.manual_handoff,
        "constraint_summary": spec.constraint_summary,
        "notes": list(spec.notes),
        "aliases": list(spec.aliases),
    }
    forms = {}
    for key, form in spec.content_forms.items():
        forms[key] = form.model_dump(mode="json")
    payload["content_forms"] = forms
    if form_id and form_id in forms:
        payload["selected_form"] = forms[form_id]
    return payload


def _core_specs() -> list[ps.PlatformSpec]:
    specs: list[ps.PlatformSpec] = []
    for pid in CORE_PLATFORMS:
        spec = ps.get_platform_spec(pid)
        if spec:
            specs.append(spec)
    return specs


def _recompute_project(session, project: ContentProject) -> None:
    brief = session.exec(select(ContentBrief).where(ContentBrief.project_id == project.id)).first()
    draft = session.exec(select(ContentDraft).where(ContentDraft.project_id == project.id)).first()
    variants = session.exec(select(ContentVariant).where(ContentVariant.project_id == project.id)).all()
    approved = session.exec(
        select(ContentReview).where(ContentReview.project_id == project.id, ContentReview.status == "approved")
    ).first()
    score = 0
    if brief and (brief.article_goal or brief.core_argument or brief.target_audience):
        score += 20
    if draft and (draft.title or draft.body_markdown):
        score += 25
    if variants:
        score += 30
    if approved:
        score += 25
    project.completion = max(0, min(100, score))
    if project.status == "draft" and (score > 0 or variants):
        project.status = "in_progress"
    project.updated_at = _now()
    session.add(project)


def _invalidate_approved_review(session, project: ContentProject, reason: str) -> bool:
    approvals = session.exec(
        select(ContentReview).where(ContentReview.project_id == project.id, ContentReview.status == "approved")
    ).all()
    if not approvals:
        return False
    now = _now()
    for review in approvals:
        review.status = "invalidated"
        review.invalidated_at = now
        review.invalidated_reason = reason[:240]
        review.updated_at = now
        session.add(review)
    if project.status in {"locked", "pending_review"}:
        project.status = "in_progress"
    _log_activity(session, project, "审核版本失效", reason, kind="review", badge="已失效", tone="warn")
    return True


def _variant_content(
    platform: str,
    content_type: str | None,
    title: str,
    body_markdown: str,
    tags: list[str],
    media_refs: list[dict[str, Any]],
    options: dict[str, Any],
) -> tuple[str, Any, Any, Any, str]:
    spec = ps.get_platform_spec(platform)
    if not spec:
        raise HTTPException(422, f"平台不在 platform_specs 中：{platform}")
    resolved_type = vr.choose_content_type(spec, content_type)
    if not resolved_type:
        raise HTTPException(422, f"{spec.name} 不支持图文内容形态")
    validation, checks, suggestions = vr.evaluate_variant(
        platform,
        resolved_type,
        title=title,
        body_markdown=body_markdown,
        tags=tags,
        media_refs=media_refs,
        options=options,
    )
    version_hash = vr.compute_version_hash(
        platform=platform,
        content_type=resolved_type,
        title=title,
        body_markdown=body_markdown,
        tags=tags,
        media_refs=vr.normalize_media_refs(media_refs),
        options=vr.normalize_options(options),
    )
    check_payload = {
        "validation": validation.model_dump(mode="json"),
        "checks": checks,
        "suggestions": suggestions,
        "version_hash": version_hash,
        "platform_id": platform,
        "content_type": resolved_type,
        "spec_version": validation.spec_version,
        "checked_at": _iso(_now()),
    }
    return resolved_type, validation, check_payload, suggestions, version_hash


def _variant_body_format(platform: str, content_type: str) -> str:
    spec = ps.get_platform_spec(platform)
    if not spec:
        return "plain"
    form = spec.content_forms.get(content_type)
    return form.body_format if form else "plain"


# ───────────────────────────── 请求模型 ─────────────────────────────


class ProjectCreate(BaseModel):
    title: str = PydanticField(min_length=1, max_length=120)
    description: str = PydanticField(default="", max_length=600)
    format: str = "article"
    status: str = "draft"
    profile_name: str = PydanticField(default="", max_length=80)
    group_name: str = PydanticField(default="", max_length=80)
    goal: str = PydanticField(default="", max_length=400)
    audience: str = PydanticField(default="", max_length=400)
    audience_tags: list[str] = PydanticField(default_factory=list, max_length=12)
    platforms: list[str] = PydanticField(default_factory=list, max_length=12)
    completion: int = PydanticField(default=0, ge=0, le=100)
    quality_gate: str = "not_run"
    version: int = PydanticField(default=1, ge=1, le=999)
    cover: str = PydanticField(default="", max_length=500)
    planned_date: date | None = None


class ProjectUpdate(BaseModel):
    title: str | None = PydanticField(default=None, min_length=1, max_length=120)
    description: str | None = PydanticField(default=None, max_length=600)
    format: str | None = None
    status: str | None = None
    profile_name: str | None = PydanticField(default=None, max_length=80)
    group_name: str | None = PydanticField(default=None, max_length=80)
    goal: str | None = PydanticField(default=None, max_length=400)
    audience: str | None = PydanticField(default=None, max_length=400)
    audience_tags: list[str] | None = None
    platforms: list[str] | None = None
    cover: str | None = PydanticField(default=None, max_length=500)
    planned_date: date | None = None


class BriefUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    profile_id: str | None = PydanticField(default=None, max_length=64)
    persona_group: str = PydanticField(default="", max_length=120)
    persona_name: str = PydanticField(default="", max_length=120)
    target_audience: str = PydanticField(default="", max_length=4000)
    content_pillars: list[str] = PydanticField(default_factory=list, max_length=20)
    article_goal: str = PydanticField(default="", max_length=4000)
    core_argument: str = PydanticField(default="", max_length=8000)
    key_points: list[str] = PydanticField(default_factory=list, max_length=30)
    evidence: list[Any] = PydanticField(default_factory=list, max_length=30)
    cta: str = PydanticField(default="", max_length=2000)
    tone: str = PydanticField(default="", max_length=4000)
    constraints: list[str] = PydanticField(default_factory=list, max_length=30)


class OutlineItemIn(BaseModel):
    section: str = PydanticField(default="", max_length=40)
    title: str = PydanticField(default="", max_length=240)
    note: str = PydanticField(default="", max_length=1200)


class OutlineReplaceIn(BaseModel):
    items: list[OutlineItemIn] = PydanticField(default_factory=list, max_length=50)


class MaterialCreate(BaseModel):
    title: str = PydanticField(default="", max_length=240)
    source: str = PydanticField(default="media-hub", max_length=120)
    source_url: str = PydanticField(default="", max_length=600)
    excerpt: str = PydanticField(default="", max_length=8000)
    thumbnail: str = PydanticField(default="", max_length=600)
    kind: str = PydanticField(default="collected", max_length=32)
    media_ref: str = PydanticField(default="", max_length=600)
    is_mock: bool = False


class DraftSaveIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = PydanticField(default="", max_length=120)
    tags: list[str] = PydanticField(default_factory=list, max_length=20)
    body_markdown: str = PydanticField(default="", max_length=200000)
    visual_anchor: str = PydanticField(default="", max_length=4000)
    note: str = PydanticField(default="", max_length=240)
    snapshot: bool = True


class VariantCreateIn(BaseModel):
    platform: str = PydanticField(min_length=1, max_length=64)
    content_type: str | None = PydanticField(default=None, max_length=32)
    derive_from_draft: bool = True


class VariantSaveIn(BaseModel):
    content_type: str | None = PydanticField(default=None, max_length=32)
    title: str | None = PydanticField(default=None, max_length=300)
    body_markdown: str | None = PydanticField(default=None, max_length=200000)
    tags: list[str] | None = PydanticField(default=None, max_length=30)
    media_refs: list[dict[str, Any]] | None = PydanticField(default=None, max_length=30)
    options: dict[str, Any] | None = None
    status: str | None = None


class VariantDeriveIn(BaseModel):
    overwrite: bool = True
    source_draft_version: int | None = None


class VariantValidateIn(BaseModel):
    platform: str
    content_type: str | None = None
    title: str = ""
    body_markdown: str = ""
    tags: list[str] = PydanticField(default_factory=list, max_length=30)
    media_refs: list[dict[str, Any]] = PydanticField(default_factory=list, max_length=30)
    options: dict[str, Any] = PydanticField(default_factory=dict)


class AssetRegisterIn(BaseModel):
    kind: str = PydanticField(default="cover", max_length=24)
    variant: str = PydanticField(default="", max_length=24)
    title: str = PydanticField(default="", max_length=200)
    path: str = PydanticField(default="", max_length=600)
    ref: str = PydanticField(default="", max_length=600)
    mime: str = PydanticField(default="image/png", max_length=80)
    width: int = 0
    height: int = 0
    selected: bool = False
    meta: dict[str, Any] = PydanticField(default_factory=dict)
    source: str = PydanticField(default="registered", max_length=24)


class AssetUpdateIn(BaseModel):
    title: str | None = PydanticField(default=None, max_length=200)
    selected: bool | None = None
    path: str | None = PydanticField(default=None, max_length=600)
    ref: str | None = PydanticField(default=None, max_length=600)
    meta: dict[str, Any] | None = None


class QualityRunIn(BaseModel):
    platform: str | None = None
    variant_id: int | None = None


class ReviewApproveIn(BaseModel):
    approved_by: str = PydanticField(default="本地审核人", max_length=120)
    note: str = PydanticField(default="", max_length=400)
    checklist: list[Any] = PydanticField(default_factory=list, max_length=40)


class PushIn(BaseModel):
    platform: str | None = None
    account_ids: list[int] = PydanticField(default_factory=list, max_length=20)
    delivery_mode: str | None = None
    publish_action: str | None = None
    save_as_draft: bool | None = None
    visibility: str = "public"
    media_type: str = "images"
    media_paths: list[str] | None = None
    cover_path: str = ""
    scheduled_at: str | None = None
    stagger_minutes: int = PydanticField(default=0, ge=0, le=1440)


class ManualHandoffIn(BaseModel):
    platform: str | None = None
    account_hint: str = PydanticField(default="", max_length=160)
    scheduled_at: datetime | None = None
    note: str = PydanticField(default="", max_length=300)


class PresetPushIn(BaseModel):
    preset: dict[str, Any]
    delivery_mode: str | None = None
    publish_action: str | None = None
    save_as_draft: bool | None = None
    visibility: str = "public"
    media_type: str | None = None
    media_paths: list[str] | None = None
    cover_path: str | None = None
    scheduled_at: str | None = None
    stagger_minutes: int = PydanticField(default=0, ge=0, le=1440)


# ───────────────────────────── 元数据 / 总览 ─────────────────────────────


@router.get("/meta")
def content_studio_meta():
    doc = ps.get_platform_specs_document()
    return {
        "contract_version": CONNECTOR_CONTRACT_VERSION,
        "preset_schema_version": PRESET_SCHEMA_VERSION,
        "spec_version": doc.version,
        "core_platforms": [_platform_spec_dict(spec) for spec in _core_specs()],
        "platforms": [_platform_spec_dict(spec) for spec in doc.platforms if spec.image_text_eligible],
        "content_types": [item.model_dump(mode="json") for item in doc.content_types],
        "connector": _connector_status_payload(),
    }


@router.get("/overview")
def content_studio_overview(limit: int = Query(20, ge=1, le=100)):
    with get_session() as session:
        projects = session.exec(select(ContentProject).order_by(ContentProject.updated_at.desc())).all()
        activities = session.exec(select(ContentActivity).order_by(ContentActivity.created_at.desc()).limit(limit)).all()
        counts = {"total": len(projects), "draft": 0, "in_progress": 0, "pending_review": 0, "locked": 0, "published": 0, "archived": 0}
        for project in projects:
            key = project.status if project.status in counts else "draft"
            counts[key] = counts.get(key, 0) + 1
        variant_counts = {}
        for v in session.exec(select(ContentVariant)).all():
            variant_counts[v.project_id] = variant_counts.get(v.project_id, 0) + 1
        items = []
        for project in projects[:limit]:
            row = _project_dict(project)
            row["variant_count"] = variant_counts.get(project.id, 0)
            items.append(row)
        calendar = []
        for project in projects:
            if project.planned_date:
                calendar.append({
                    "project_id": project.id,
                    "title": project.title,
                    "planned_date": project.planned_date.isoformat(),
                    "status": project.status,
                })
        return {
            "counts": counts,
            "projects": items,
            "activities": [
                {
                    "id": a.id,
                    "project_id": a.project_id,
                    "project_title": a.project_title,
                    "action": a.action,
                    "detail": a.detail,
                    "kind": a.kind,
                    "badge": a.badge,
                    "tone": a.tone,
                    "created_at": _iso(a.created_at),
                }
                for a in activities
            ],
            "calendar": calendar,
        }


@router.get("/activities")
def list_content_activities(limit: int = Query(30, ge=1, le=200)):
    with get_session() as session:
        rows = session.exec(select(ContentActivity).order_by(ContentActivity.created_at.desc()).limit(limit)).all()
        return {"items": [
            {"id": a.id, "project_id": a.project_id, "project_title": a.project_title, "action": a.action,
             "detail": a.detail, "kind": a.kind, "badge": a.badge, "tone": a.tone, "created_at": _iso(a.created_at)}
            for a in rows
        ]}


@router.get("/platform-specs")
def list_content_platform_specs():
    doc = ps.get_platform_specs_document()
    return {
        "version": doc.version,
        "platforms": [_platform_spec_dict(spec) for spec in doc.platforms],
    }


# ───────────────────────────── 项目 CRUD ─────────────────────────────


@router.get("/projects")
def list_content_projects(
    status: str = "",
    q: str = "",
    platform: str = "",
    limit: int = Query(100, ge=1, le=500),
):
    with get_session() as session:
        rows = session.exec(select(ContentProject).order_by(ContentProject.updated_at.desc())).all()
        variant_counts = {}
        for v in session.exec(select(ContentVariant)).all():
            variant_counts[v.project_id] = variant_counts.get(v.project_id, 0) + 1
        qn = q.strip().lower()
        out = []
        for project in rows:
            if status and project.status != status:
                continue
            if platform and platform not in _project_platforms(project):
                continue
            if qn and qn not in f"{project.title} {project.description} {project.goal} {project.audience}".lower():
                continue
            item = _project_dict(project)
            item["variant_count"] = variant_counts.get(project.id, 0)
            out.append(item)
            if len(out) >= limit:
                break
        return {"items": out, "count": len(out)}


@router.post("/projects", status_code=201)
def create_content_project(body: ProjectCreate):
    title = _clean_text(body.title, max_len=120)
    if not title:
        raise HTTPException(422, "请输入项目标题")
    platforms: list[str] = []
    for item in (body.platforms or list(CORE_PLATFORMS)):
        pid = ps.resolve_platform_id(str(item or ""))
        if pid and pid not in platforms:
            platforms.append(pid)
    if not platforms:
        platforms = list(CORE_PLATFORMS)
    with get_session() as session:
        project = ContentProject(
            title=title,
            description=_clean_text(body.description, max_len=600),
            format=_clean_text(body.format, max_len=20) or "article",
            status=_clean_text(body.status, max_len=20) or "draft",
            profile_name=_clean_text(body.profile_name, max_len=80),
            group_name=_clean_text(body.group_name, max_len=80),
            goal=_clean_text(body.goal, max_len=400),
            audience=_clean_text(body.audience, max_len=400),
            audience_tags_json=_dump(_clean_list(body.audience_tags, limit=12, max_len=40)),
            platforms_json=_dump(platforms),
            completion=int(body.completion or 0),
            quality_gate=_clean_text(body.quality_gate, max_len=20) or "not_run",
            version=int(body.version or 1),
            cover=_clean_text(body.cover, max_len=500),
            planned_date=body.planned_date,
            created_at=_now(),
            updated_at=_now(),
        )
        session.add(project)
        session.flush()
        brief = ContentBrief(project_id=project.id, persona_group=project.group_name, persona_name=project.profile_name)
        draft = ContentDraft(project_id=project.id)
        session.add(brief)
        session.add(draft)
        _log_activity(session, project, "新建内容项目", f"目标平台 {', '.join(platforms)}", kind="create", badge="草稿", tone="accent")
        session.commit()
        session.refresh(project)
        session.refresh(brief)
        session.refresh(draft)
        return {"project": _project_dict(project), "brief": _brief_dict(brief), "draft": _draft_dict(draft, [])}


@router.get("/projects/{project_id}")
def get_content_project(project_id: int):
    with get_session() as session:
        project = _require_project(session, project_id)
        brief = session.exec(select(ContentBrief).where(ContentBrief.project_id == project_id)).first()
        outline = session.exec(
            select(ContentOutlineItem).where(ContentOutlineItem.project_id == project_id).order_by(ContentOutlineItem.order_index, ContentOutlineItem.id)
        ).all()
        materials = session.exec(select(ContentMaterial).where(ContentMaterial.project_id == project_id).order_by(ContentMaterial.id.desc())).all()
        draft = session.exec(select(ContentDraft).where(ContentDraft.project_id == project_id)).first()
        versions = session.exec(
            select(ContentDraftVersion).where(ContentDraftVersion.project_id == project_id).order_by(ContentDraftVersion.version_no.desc())
        ).all() if draft else []
        variants = session.exec(
            select(ContentVariant).where(ContentVariant.project_id == project_id).order_by(ContentVariant.id)
        ).all()
        assets = session.exec(
            select(ContentAsset).where(ContentAsset.project_id == project_id).order_by(ContentAsset.id.desc())
        ).all()
        reviews = session.exec(
            select(ContentReview).where(ContentReview.project_id == project_id).order_by(ContentReview.id.desc())
        ).all()
        plans = session.exec(
            select(ContentDistributionPlan).where(ContentDistributionPlan.project_id == project_id).order_by(ContentDistributionPlan.id)
        ).all()
        quality_runs = session.exec(
            select(ContentQualityRun).where(ContentQualityRun.project_id == project_id).order_by(ContentQualityRun.id.desc()).limit(20)
        ).all()
        latest_approved = next((r for r in reviews if r.status == "approved"), None)
        snapshot, digest = _build_review_snapshot(session, project)
        stale_assets = [a for a in assets if a.selected]
        platforms = _project_platforms(project)
        platform_cards = []
        for pid in platforms:
            spec = ps.get_platform_spec(pid)
            if not spec:
                continue
            variant = next((v for v in variants if v.platform == pid), None)
            platform_cards.append({
                "platform": pid,
                "spec": _platform_spec_dict(spec, form_id=variant.content_type if variant else None),
                "variant_id": variant.id if variant else None,
                "variant_status": variant.status if variant else "missing",
                "variant_hash": variant.version_hash if variant else "",
                "has_variant": bool(variant),
            })
        return {
            "project": _project_dict(project),
            "brief": _brief_dict(brief) if brief else None,
            "outline": [_outline_dict(item) for item in outline],
            "materials": [_material_dict(item) for item in materials],
            "draft": _draft_dict(draft, versions) if draft else None,
            "variants": [_variant_dict(v) for v in variants],
            "assets": [_asset_dict(a) for a in assets],
            "selected_assets": [_asset_dict(a) for a in stale_assets],
            "platform_cards": platform_cards,
            "reviews": [_review_dict(r) for r in reviews],
            "latest_approved_review": _review_dict(latest_approved) if latest_approved else None,
            "reviews_current": bool(latest_approved and latest_approved.version_hash == digest),
            "current_version_hash": digest,
            "distribution_plans": [_plan_dict(p) for p in plans],
            "quality_runs": [
                {"id": q.id, "platform": q.platform, "overall": q.overall, "version_hash": q.version_hash,
                 "created_at": _iso(q.created_at), "result": _as_dict(q.result_json)}
                for q in quality_runs
            ],
            "connector": _connector_bundle(session),
        }


@router.patch("/projects/{project_id}")
def update_content_project(project_id: int, body: ProjectUpdate):
    with get_session() as session:
        project = _require_project(session, project_id)
        fields = body.model_fields_set
        if "title" in fields and body.title is not None:
            title = _clean_text(body.title, max_len=120)
            if not title:
                raise HTTPException(422, "项目标题不能为空")
            project.title = title
        for attr, maxlen in (("description", 600), ("profile_name", 80), ("group_name", 80), ("goal", 400), ("audience", 400), ("cover", 500)):
            if attr in fields and getattr(body, attr) is not None:
                setattr(project, attr, _clean_text(getattr(body, attr), max_len=maxlen))
        if "format" in fields and body.format:
            project.format = _clean_text(body.format, max_len=20)
        if "status" in fields and body.status:
            project.status = _clean_text(body.status, max_len=20)
        if "audience_tags" in fields and body.audience_tags is not None:
            project.audience_tags_json = _dump(_clean_list(body.audience_tags, limit=12, max_len=40))
        if "platforms" in fields and body.platforms is not None:
            cleaned = []
            for item in body.platforms:
                pid = ps.resolve_platform_id(str(item or ""))
                if pid and pid not in cleaned:
                    cleaned.append(pid)
            project.platforms_json = _dump(cleaned or list(CORE_PLATFORMS))
        if "planned_date" in fields:
            project.planned_date = body.planned_date
        _invalidate_approved_review(session, project, "项目内容已修改，请重新审核并锁定版本")
        _recompute_project(session, project)
        _log_activity(session, project, "更新项目信息", "", kind="update", badge="已保存", tone="plain")
        session.add(project)
        session.commit()
        session.refresh(project)
        return {"project": _project_dict(project)}


@router.delete("/projects/{project_id}")
def delete_content_project(project_id: int):
    with get_session() as session:
        project = _require_project(session, project_id)
        for model in (ContentBrief, ContentOutlineItem, ContentMaterial, ContentDraft, ContentDraftVersion,
                      ContentVariant, ContentAsset, ContentQualityRun, ContentDistributionPlan, ContentReview):
            rows = session.exec(select(model).where(model.project_id == project_id)).all()
            for row in rows:
                session.delete(row)
        activities = session.exec(select(ContentActivity).where(ContentActivity.project_id == project_id)).all()
        for row in activities:
            session.delete(row)
        session.delete(project)
        session.commit()
        return {"ok": True, "deleted_project_id": project_id}


# ───────────────────────────── Brief / Outline / Material ─────────────────────────────


@router.get("/projects/{project_id}/brief")
def get_content_brief(project_id: int):
    with get_session() as session:
        _require_project(session, project_id)
        brief = session.exec(select(ContentBrief).where(ContentBrief.project_id == project_id)).first()
        return {"brief": _brief_dict(brief) if brief else None}


@router.put("/projects/{project_id}/brief")
def save_content_brief(project_id: int, body: BriefUpdate):
    with get_session() as session:
        project = _require_project(session, project_id)
        brief = session.exec(select(ContentBrief).where(ContentBrief.project_id == project_id)).first()
        if not brief:
            brief = ContentBrief(project_id=project_id)
        brief.profile_id = body.profile_id or None
        brief.persona_group = _clean_text(body.persona_group, max_len=120)
        brief.persona_name = _clean_text(body.persona_name, max_len=120)
        brief.target_audience = _clean_text(body.target_audience, max_len=4000)
        brief.content_pillars_json = _dump(_clean_list(body.content_pillars, limit=20, max_len=80))
        brief.article_goal = _clean_text(body.article_goal, max_len=4000)
        brief.core_argument = _clean_text(body.core_argument, max_len=8000)
        brief.key_points_json = _dump(_clean_list(body.key_points, limit=30, max_len=500))
        brief.evidence_json = _dump(body.evidence[:30])
        brief.cta = _clean_text(body.cta, max_len=2000)
        brief.tone = _clean_text(body.tone, max_len=4000)
        brief.constraints_json = _dump(_clean_list(body.constraints, limit=30, max_len=400))
        brief.updated_at = _now()
        session.add(brief)
        _invalidate_approved_review(session, project, "Brief 已修改，请重新审核并锁定版本")
        _recompute_project(session, project)
        _log_activity(session, project, "保存内容 Brief", brief.article_goal or brief.core_argument, kind="brief", badge="已保存", tone="plain")
        session.commit()
        session.refresh(brief)
        return {"brief": _brief_dict(brief)}


@router.put("/projects/{project_id}/outline")
def replace_content_outline(project_id: int, body: OutlineReplaceIn):
    with get_session() as session:
        project = _require_project(session, project_id)
        existing = session.exec(select(ContentOutlineItem).where(ContentOutlineItem.project_id == project_id)).all()
        for row in existing:
            session.delete(row)
        session.flush()
        for idx, item in enumerate(body.items):
            session.add(ContentOutlineItem(
                project_id=project_id, order_index=idx, section=_clean_text(item.section, max_len=40),
                title=_clean_text(item.title, max_len=240), note=_clean_text(item.note, max_len=1200),
            ))
        _invalidate_approved_review(session, project, "文章骨架已修改，请重新审核并锁定版本")
        _recompute_project(session, project)
        _log_activity(session, project, "更新文章骨架", f"{len(body.items)} 个段落", kind="outline", badge="已保存", tone="plain")
        session.commit()
        rows = session.exec(select(ContentOutlineItem).where(ContentOutlineItem.project_id == project_id).order_by(ContentOutlineItem.order_index)).all()
        return {"items": [_outline_dict(r) for r in rows]}


@router.get("/projects/{project_id}/materials")
def list_content_materials(project_id: int):
    with get_session() as session:
        _require_project(session, project_id)
        rows = session.exec(select(ContentMaterial).where(ContentMaterial.project_id == project_id).order_by(ContentMaterial.id.desc())).all()
        return {"items": [_material_dict(r) for r in rows]}


@router.post("/projects/{project_id}/materials", status_code=201)
def add_content_material(project_id: int, body: MaterialCreate):
    with get_session() as session:
        project = _require_project(session, project_id)
        material = ContentMaterial(
            project_id=project_id, title=_clean_text(body.title, max_len=240), source=_clean_text(body.source, max_len=120),
            source_url=_clean_text(body.source_url, max_len=600), excerpt=_clean_text(body.excerpt, max_len=8000),
            thumbnail=_clean_text(body.thumbnail, max_len=600), kind=_clean_text(body.kind, max_len=32) or "collected",
            media_ref=_clean_text(body.media_ref, max_len=600), is_mock=bool(body.is_mock),
        )
        session.add(material)
        _invalidate_approved_review(session, project, "素材已变化，请重新审核并锁定版本")
        _log_activity(session, project, "添加素材", material.title, kind="material", badge="已添加", tone="plain")
        session.commit()
        session.refresh(material)
        return {"material": _material_dict(material)}


@router.delete("/projects/{project_id}/materials/{material_id}")
def delete_content_material(project_id: int, material_id: int):
    with get_session() as session:
        project = _require_project(session, project_id)
        material = session.get(ContentMaterial, material_id)
        if not material or material.project_id != project_id:
            raise HTTPException(404, "素材不存在")
        session.delete(material)
        _invalidate_approved_review(session, project, "素材已删除，请重新审核并锁定版本")
        _log_activity(session, project, "删除素材", material.title, kind="material", badge="已删除", tone="warn")
        session.commit()
        return {"ok": True}


# ───────────────────────────── 母稿与版本 ─────────────────────────────


@router.get("/projects/{project_id}/draft")
def get_content_draft(project_id: int):
    with get_session() as session:
        _require_project(session, project_id)
        draft = session.exec(select(ContentDraft).where(ContentDraft.project_id == project_id)).first()
        if not draft:
            draft = ContentDraft(project_id=project_id)
            session.add(draft)
            session.commit()
            session.refresh(draft)
        versions = session.exec(
            select(ContentDraftVersion).where(ContentDraftVersion.project_id == project_id).order_by(ContentDraftVersion.version_no.desc())
        ).all()
        return {"draft": _draft_dict(draft, versions)}


@router.put("/projects/{project_id}/draft")
def save_content_draft(project_id: int, body: DraftSaveIn):
    with get_session() as session:
        project = _require_project(session, project_id)
        draft = session.exec(select(ContentDraft).where(ContentDraft.project_id == project_id)).first()
        if not draft:
            draft = ContentDraft(project_id=project_id)
            session.add(draft)
            session.flush()
        before = (draft.title or "", draft.body_markdown or "", draft.tags_json or "[]", draft.visual_anchor or "")
        draft.title = _clean_text(body.title, max_len=120)
        draft.tags_json = _dump(_clean_list(body.tags, limit=20, max_len=32))
        draft.body_markdown = body.body_markdown or ""
        draft.visual_anchor = _clean_text(body.visual_anchor, max_len=4000)
        changed = before != (draft.title, draft.body_markdown, draft.tags_json, draft.visual_anchor)
        draft.last_autosaved_at = _now()
        draft.updated_at = _now()
        if body.snapshot and changed:
            latest = session.exec(
                select(ContentDraftVersion).where(ContentDraftVersion.project_id == project_id).order_by(ContentDraftVersion.version_no.desc())
            ).first()
            next_no = (latest.version_no + 1) if latest else 1
            draft.current_version_no = next_no
            session.add(ContentDraftVersion(
                project_id=project_id, version_no=next_no, title=draft.title, tags_json=draft.tags_json,
                body_markdown=draft.body_markdown, visual_anchor=draft.visual_anchor,
                note=_clean_text(body.note, max_len=240), char_count=len(draft.body_markdown), created_at=_now(),
            ))
        session.add(draft)
        if changed:
            _invalidate_approved_review(session, project, "母稿已修改，请重新审核并锁定版本")
        _recompute_project(session, project)
        _log_activity(session, project, "保存母稿", draft.title, kind="draft", badge=f"v{draft.current_version_no}", tone="plain")
        session.commit()
        session.refresh(draft)
        versions = session.exec(
            select(ContentDraftVersion).where(ContentDraftVersion.project_id == project_id).order_by(ContentDraftVersion.version_no.desc())
        ).all()
        return {"draft": _draft_dict(draft, versions)}


# ───────────────────────────── 平台版本 ─────────────────────────────


def _apply_variant_content(variant: ContentVariant, *, content_type: str | None = None, title: str | None = None,
                           body_markdown: str | None = None, tags: list[str] | None = None,
                           media_refs: list[dict[str, Any]] | None = None, options: dict[str, Any] | None = None,
                           status: str | None = None, source_draft_version: int | None = None) -> None:
    variant.content_type = (content_type or variant.content_type or "article").strip()
    if title is not None:
        variant.title = title
    if body_markdown is not None:
        variant.body_markdown = body_markdown
    if tags is not None:
        variant.tags_json = _dump(_clean_list(tags, limit=30, max_len=40))
    if media_refs is not None:
        cleaned = []
        for item in media_refs[:30]:
            if isinstance(item, dict):
                ref = str(item.get("ref") or "").strip()[:600]
                if not ref:
                    continue
                cleaned.append({
                    "ref": ref, "kind": str(item.get("kind") or "image")[:24],
                    "ratio": str(item.get("ratio") or "")[:16], "caption": str(item.get("caption") or "")[:240],
                })
            elif item:
                cleaned.append({"ref": str(item)[:600], "kind": "image", "ratio": "", "caption": ""})
        variant.media_refs_json = _dump(cleaned)
    if options is not None:
        variant.options_json = _dump(options)
    if status:
        variant.status = status if status in {"draft", "ready"} else "draft"
    if source_draft_version is not None:
        variant.source_draft_version = int(source_draft_version)
    spec = ps.get_platform_spec(variant.platform)
    if spec:
        form = spec.content_forms.get(variant.content_type)
        if form and form.cover_ratio:
            opts = _as_dict(variant.options_json)
            if not str(opts.get("cover_ratio") or "").strip():
                opts["cover_ratio"] = form.cover_ratio
                variant.options_json = _dump(opts)
    resolved_type, _validation, check_payload, _suggestions, version_hash = _variant_content(
        variant.platform, variant.content_type, variant.title or "", variant.body_markdown or "",
        _as_list(variant.tags_json), _as_list(variant.media_refs_json), _as_dict(variant.options_json),
    )
    variant.content_type = resolved_type
    variant.platform_check_json = _dump(check_payload)
    variant.version_hash = version_hash
    variant.updated_at = _now()


@router.get("/projects/{project_id}/variants")
def list_content_variants(project_id: int):
    with get_session() as session:
        _require_project(session, project_id)
        rows = session.exec(select(ContentVariant).where(ContentVariant.project_id == project_id).order_by(ContentVariant.id)).all()
        return {"items": [_variant_dict(v) for v in rows]}


@router.post("/projects/{project_id}/variants", status_code=201)
def create_content_variant(project_id: int, body: VariantCreateIn):
    with get_session() as session:
        project = _require_project(session, project_id)
        spec = ps.get_platform_spec(body.platform)
        if not spec:
            raise HTTPException(422, f"未知平台：{body.platform}")
        platform = spec.id
        existing = session.exec(
            select(ContentVariant).where(ContentVariant.project_id == project_id, ContentVariant.platform == platform)
        ).first()
        if existing:
            return {"variant": _variant_dict(existing), "created": False}
        draft = session.exec(select(ContentDraft).where(ContentDraft.project_id == project_id)).first()
        content_type = vr.choose_content_type(spec, body.content_type)
        if not content_type:
            raise HTTPException(422, f"{spec.name} 不支持图文内容形态")
        variant = ContentVariant(
            project_id=project_id, platform=platform, content_type=content_type, title="", body_markdown="",
            tags_json="[]", media_refs_json="[]", options_json="{}", platform_check_json="{}", version_hash="",
            status="draft", source_draft_version=0,
        )
        if body.derive_from_draft and draft:
            variant.title = draft.title or ""
            variant.body_markdown = draft.body_markdown or ""
            variant.tags_json = draft.tags_json or "[]"
            variant.source_draft_version = int(draft.current_version_no or 1)
        _apply_variant_content(variant)
        session.add(variant)
        platforms = _project_platforms(project)
        if platform not in platforms:
            platforms.append(platform)
            project.platforms_json = _dump(platforms)
        _invalidate_approved_review(session, project, "新增平台版本，请重新审核并锁定版本")
        _recompute_project(session, project)
        _log_activity(session, project, "创建平台版本", spec.name, kind="variant", badge="草稿", tone="plain")
        session.commit()
        session.refresh(variant)
        return {"variant": _variant_dict(variant), "created": True}


@router.patch("/projects/{project_id}/variants/{variant_id}")
def save_content_variant(project_id: int, variant_id: int, body: VariantSaveIn):
    with get_session() as session:
        project = _require_project(session, project_id)
        variant = _require_variant(session, project_id, variant_id)
        before = (variant.title, variant.body_markdown, variant.tags_json, variant.media_refs_json, variant.options_json, variant.content_type)
        _apply_variant_content(
            variant, content_type=body.content_type, title=body.title, body_markdown=body.body_markdown,
            tags=body.tags, media_refs=body.media_refs, options=body.options, status=body.status,
        )
        changed = before != (variant.title, variant.body_markdown, variant.tags_json, variant.media_refs_json, variant.options_json, variant.content_type)
        session.add(variant)
        if changed:
            _invalidate_approved_review(session, project, "平台版本已修改，请重新审核并锁定版本")
        _recompute_project(session, project)
        _log_activity(session, project, "保存平台版本", f"{variant.platform} · {variant.title[:50]}", kind="variant", badge=variant.status, tone="plain")
        session.commit()
        session.refresh(variant)
        return {"variant": _variant_dict(variant)}


@router.post("/projects/{project_id}/variants/{variant_id}/derive")
def derive_content_variant(project_id: int, variant_id: int, body: VariantDeriveIn):
    with get_session() as session:
        project = _require_project(session, project_id)
        variant = _require_variant(session, project_id, variant_id)
        draft = session.exec(select(ContentDraft).where(ContentDraft.project_id == project_id)).first()
        if not draft:
            raise HTTPException(404, "母稿不存在")
        if not body.overwrite and variant.body_markdown:
            raise HTTPException(409, "平台版本已有内容，未覆盖")
        _apply_variant_content(
            variant, title=draft.title, body_markdown=draft.body_markdown, tags=_as_list(draft.tags_json),
            source_draft_version=int(draft.current_version_no or 1),
        )
        session.add(variant)
        _invalidate_approved_review(session, project, "平台版本已重新派生，请重新审核并锁定版本")
        _recompute_project(session, project)
        _log_activity(session, project, "重新派生平台版本", variant.platform, kind="variant", badge="已派生", tone="plain")
        session.commit()
        session.refresh(variant)
        return {"variant": _variant_dict(variant)}


@router.post("/variants/validate")
def validate_content_variant(body: VariantValidateIn):
    spec = ps.get_platform_spec(body.platform)
    if not spec:
        raise HTTPException(422, f"未知平台：{body.platform}")
    content_type = vr.choose_content_type(spec, body.content_type) or (body.content_type or "article")
    validation, checks, suggestions = vr.evaluate_variant(
        spec.id, content_type, title=body.title, body_markdown=body.body_markdown,
        tags=body.tags, media_refs=body.media_refs, options=body.options,
    )
    version_hash = vr.compute_version_hash(
        platform=spec.id, content_type=content_type, title=body.title, body_markdown=body.body_markdown,
        tags=body.tags, media_refs=vr.normalize_media_refs(body.media_refs), options=vr.normalize_options(body.options),
    )
    return {
        "platform": spec.id, "content_type": content_type, "version_hash": version_hash,
        "validation": validation.model_dump(mode="json"), "checks": checks, "suggestions": suggestions,
        "spec_version": validation.spec_version,
    }


# ───────────────────────────── 视觉资产 ─────────────────────────────


@router.get("/projects/{project_id}/assets")
def list_content_assets(project_id: int):
    with get_session() as session:
        _require_project(session, project_id)
        rows = session.exec(select(ContentAsset).where(ContentAsset.project_id == project_id).order_by(ContentAsset.id.desc())).all()
        return {"items": [_asset_dict(a) for a in rows]}


@router.post("/projects/{project_id}/assets", status_code=201)
def register_content_asset(project_id: int, body: AssetRegisterIn):
    with get_session() as session:
        project = _require_project(session, project_id)
        ref = _clean_text(body.ref, max_len=600)
        path = _clean_text(body.path, max_len=600)
        if not ref and not path:
            raise HTTPException(422, "请提供素材引用或本地路径")
        if ref and not path:
            parts = ref.split(":")
            if len(parts) == 4:
                try:
                    info = media_library.resolve_refs([ref])[0]
                    path = info["path"]
                    body.mime = "image/png" if info.get("media_type") == "images" else "video/mp4"
                    body.width = int(info.get("width") or 0)
                    body.height = int(info.get("height") or 0)
                except HTTPException:
                    pass
            elif not ref.startswith(("http://", "https://")):
                candidate = Path(ref).expanduser()
                if candidate.is_file():
                    path = str(candidate.resolve())
        if body.selected:
            same = session.exec(
                select(ContentAsset).where(ContentAsset.project_id == project_id, ContentAsset.kind == body.kind, ContentAsset.variant == body.variant)
            ).all()
            for row in same:
                row.selected = False
                row.updated_at = _now()
                session.add(row)
        latest = session.exec(
            select(ContentAsset).where(ContentAsset.project_id == project_id, ContentAsset.kind == body.kind, ContentAsset.variant == body.variant)
        ).all()
        version = max((int(a.version or 1) for a in latest), default=0) + 1
        asset = ContentAsset(
            project_id=project_id, kind=_clean_text(body.kind, max_len=24) or "cover", variant=_clean_text(body.variant, max_len=24),
            title=_clean_text(body.title, max_len=200), path=path, ref=ref, mime=_clean_text(body.mime, max_len=80) or "image/png",
            width=int(body.width or 0), height=int(body.height or 0), meta_json=_dump(body.meta or {}),
            audit_json="{}", audit_status="NOT_RUN", version=version, selected=bool(body.selected),
            source=_clean_text(body.source, max_len=24) or "registered",
        )
        session.add(asset)
        _invalidate_approved_review(session, project, "视觉资产已变化，请重新审核并锁定版本")
        _log_activity(session, project, "登记视觉资产", asset.title or asset.kind, kind="asset", badge=asset.kind, tone="plain")
        session.commit()
        session.refresh(asset)
        return {"asset": _asset_dict(asset)}


@router.patch("/projects/{project_id}/assets/{asset_id}")
def update_content_asset(project_id: int, asset_id: int, body: AssetUpdateIn):
    with get_session() as session:
        project = _require_project(session, project_id)
        asset = session.get(ContentAsset, asset_id)
        if not asset or asset.project_id != project_id:
            raise HTTPException(404, "视觉资产不存在")
        if body.title is not None:
            asset.title = _clean_text(body.title, max_len=200)
        if body.path is not None:
            asset.path = _clean_text(body.path, max_len=600)
        if body.ref is not None:
            asset.ref = _clean_text(body.ref, max_len=600)
        if body.meta is not None:
            asset.meta_json = _dump(body.meta)
        if body.selected is not None:
            if body.selected:
                same = session.exec(
                    select(ContentAsset).where(ContentAsset.project_id == project_id, ContentAsset.kind == asset.kind, ContentAsset.variant == asset.variant)
                ).all()
                for row in same:
                    row.selected = row.id == asset.id
                    row.updated_at = _now()
                    session.add(row)
            asset.selected = bool(body.selected)
        asset.updated_at = _now()
        session.add(asset)
        _invalidate_approved_review(session, project, "视觉资产选择已变化，请重新审核并锁定版本")
        _log_activity(session, project, "更新视觉资产", asset.title or asset.kind, kind="asset", badge="已选择" if asset.selected else "已更新", tone="plain")
        session.commit()
        session.refresh(asset)
        return {"asset": _asset_dict(asset)}


@router.delete("/projects/{project_id}/assets/{asset_id}")
def delete_content_asset(project_id: int, asset_id: int):
    with get_session() as session:
        project = _require_project(session, project_id)
        asset = session.get(ContentAsset, asset_id)
        if not asset or asset.project_id != project_id:
            raise HTTPException(404, "视觉资产不存在")
        session.delete(asset)
        _invalidate_approved_review(session, project, "视觉资产已删除，请重新审核并锁定版本")
        _log_activity(session, project, "删除视觉资产", asset.title or asset.kind, kind="asset", badge="已删除", tone="warn")
        session.commit()
        return {"ok": True}


# ───────────────────────────── 质量门 ─────────────────────────────


@router.post("/projects/{project_id}/quality-check")
def run_content_quality_check(project_id: int, body: QualityRunIn):
    with get_session() as session:
        project = _require_project(session, project_id)
        variants = session.exec(select(ContentVariant).where(ContentVariant.project_id == project_id)).all()
        variant = None
        if body.variant_id is not None:
            variant = _require_variant(session, project_id, body.variant_id)
        else:
            platform = body.platform or (_project_platforms(project)[0] if _project_platforms(project) else "xhs")
            variant = next((v for v in variants if v.platform == platform), None)
        if not variant:
            raise HTTPException(404, "请先创建平台版本再运行质量门")
        validation, checks, suggestions = vr.evaluate_variant(
            variant.platform, variant.content_type, title=variant.title, body_markdown=variant.body_markdown,
            tags=_as_list(variant.tags_json), media_refs=_as_list(variant.media_refs_json), options=_as_dict(variant.options_json),
        )
        status = validation.status
        overall = "blocked" if status == "blocked" else "warn" if status == "warn" else "ok"
        result_payload = {
            "platform": variant.platform, "content_type": variant.content_type, "version_hash": variant.version_hash,
            "overall": overall, "validation": validation.model_dump(mode="json"), "checks": checks, "suggestions": suggestions,
            "checked_at": _iso(_now()),
        }
        run = ContentQualityRun(
            project_id=project_id, platform=variant.platform, content_source="variant", version_hash=variant.version_hash,
            overall=overall, result_json=_dump(result_payload), provider="local",
        )
        session.add(run)
        project.quality_gate = overall
        project.updated_at = _now()
        session.add(project)
        _log_activity(session, project, "运行质量门", f"{variant.platform} · {overall}", kind="quality", badge=overall, tone="warn" if overall != "ok" else "accent")
        session.commit()
        session.refresh(run)
        return {"run_id": run.id, **result_payload}


@router.get("/projects/{project_id}/quality-runs")
def list_content_quality_runs(project_id: int):
    with get_session() as session:
        _require_project(session, project_id)
        rows = session.exec(select(ContentQualityRun).where(ContentQualityRun.project_id == project_id).order_by(ContentQualityRun.id.desc())).all()
        return {"items": [
            {"id": r.id, "platform": r.platform, "overall": r.overall, "version_hash": r.version_hash,
             "created_at": _iso(r.created_at), "result": _as_dict(r.result_json)}
            for r in rows
        ]}


# ───────────────────────────── 审核快照 / 锁定 ─────────────────────────────


def _build_review_snapshot(session, project: ContentProject) -> tuple[dict[str, Any], str]:
    brief = session.exec(select(ContentBrief).where(ContentBrief.project_id == project.id)).first()
    draft = session.exec(select(ContentDraft).where(ContentDraft.project_id == project.id)).first()
    variants = session.exec(select(ContentVariant).where(ContentVariant.project_id == project.id).order_by(ContentVariant.id)).all()
    assets = session.exec(select(ContentAsset).where(ContentAsset.project_id == project.id).order_by(ContentAsset.id)).all()
    snapshot = {
        "project": {"id": project.id, "title": project.title, "goal": project.goal, "platforms": _project_platforms(project)},
        "brief": _brief_dict(brief) if brief else None,
        "draft": {
            "title": draft.title, "body_markdown": draft.body_markdown, "tags": _as_list(draft.tags_json),
            "visual_anchor": draft.visual_anchor, "version_no": int(draft.current_version_no or 1),
        } if draft else None,
        "variants": [
            {
                "id": v.id, "platform": v.platform, "content_type": v.content_type, "title": v.title,
                "body_markdown": v.body_markdown, "tags": _as_list(v.tags_json), "media_refs": _as_list(v.media_refs_json),
                "options": _as_dict(v.options_json), "version_hash": v.version_hash, "status": v.status,
            }
            for v in variants
        ],
        "assets": [
            {"id": a.id, "kind": a.kind, "ref": a.ref, "path": a.path, "selected": bool(a.selected)}
            for a in assets
        ],
    }
    raw = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return snapshot, hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _refresh_variant_hashes(session, project_id: int) -> list[ContentVariant]:
    variants = session.exec(select(ContentVariant).where(ContentVariant.project_id == project_id).order_by(ContentVariant.id)).all()
    for variant in variants:
        _apply_variant_content(variant)
        session.add(variant)
    return variants


@router.get("/projects/{project_id}/reviews")
def list_content_reviews(project_id: int):
    with get_session() as session:
        project = _require_project(session, project_id)
        rows = session.exec(select(ContentReview).where(ContentReview.project_id == project_id).order_by(ContentReview.id.desc())).all()
        _snapshot, digest = _build_review_snapshot(session, project)
        approved = next((r for r in rows if r.status == "approved"), None)
        return {
            "items": [_review_dict(r) for r in rows],
            "current_version_hash": digest,
            "current_approved_id": approved.id if approved and approved.version_hash == digest else None,
            "reviews_current": bool(approved and approved.version_hash == digest),
        }


@router.post("/projects/{project_id}/review/approve")
def approve_content_review(project_id: int, body: ReviewApproveIn):
    with get_session() as session:
        project = _require_project(session, project_id)
        variants = _refresh_variant_hashes(session, project_id)
        if not variants:
            raise HTTPException(422, "请先创建至少一个平台版本，再提交审核")
        snapshot, digest = _build_review_snapshot(session, project)
        now = _now()
        previous_status = project.status
        existing = session.exec(
            select(ContentReview).where(ContentReview.project_id == project_id, ContentReview.status == "approved")
        ).all()
        for review in existing:
            review.status = "invalidated"
            review.invalidated_at = now
            review.invalidated_reason = "被新的审核快照替代"
            review.updated_at = now
            session.add(review)
        latest = session.exec(select(ContentReview).where(ContentReview.project_id == project_id).order_by(ContentReview.id.desc())).first()
        version_no = int(project.version or 1) + 1 if latest else 1
        project.version = version_no
        gate = {
            "quality_gate": project.quality_gate,
            "variant_checks": [
                {"variant_id": v.id, "platform": v.platform, "version_hash": v.version_hash,
                 "status": (_as_dict(v.platform_check_json).get("validation") or {}).get("status", "unknown")}
                for v in variants
            ],
        }
        checklist = body.checklist or [
            {"key": "brief", "label": "Brief 与受众清晰", "done": True},
            {"key": "platform_variants", "label": "平台版本已确认", "done": True},
            {"key": "quality_gate", "label": "质量门已运行", "done": project.quality_gate != "not_run"},
            {"key": "human_review", "label": "人工审核确认", "done": True},
        ]
        review = ContentReview(
            project_id=project_id, version_no=version_no, version_hash=digest, checklist_json=_dump(checklist),
            gate_json=_dump(gate), snapshot_json=_dump(snapshot), approved_by=_clean_text(body.approved_by, max_len=120) or "本地审核人",
            approved_at=now, status="approved", note=_clean_text(body.note, max_len=400),
            previous_project_status=previous_status, created_at=now, updated_at=now,
        )
        session.add(review)
        project.status = "locked"
        project.updated_at = now
        session.add(project)
        _log_activity(session, project, "审核通过并锁定版本", f"v{version_no} · {digest[:12]}", kind="review", badge="已锁定", tone="accent")
        session.commit()
        session.refresh(review)
        session.refresh(project)
        return {"review": _review_dict(review), "project": _project_dict(project)}


def _latest_approved_review(session, project_id: int) -> ContentReview | None:
    return session.exec(
        select(ContentReview).where(ContentReview.project_id == project_id, ContentReview.status == "approved").order_by(ContentReview.id.desc())
    ).first()


def _assert_review_current(session, project: ContentProject, variant: ContentVariant | None = None) -> tuple[ContentReview, int]:
    review = _latest_approved_review(session, project.id)
    if not review:
        raise HTTPException(409, "请先完成审核并锁定版本，再带入 CreatorHub 发布")
    _snapshot, digest = _build_review_snapshot(session, project)
    if review.version_hash != digest:
        raise HTTPException(409, "审核版本已失效（内容已修改），请重新审核并锁定版本")
    if variant is not None:
        snapshot = _as_dict(review.snapshot_json)
        match = next((v for v in (snapshot.get("variants") or []) if int(v.get("id") or 0) == variant.id), None)
        if not match or match.get("version_hash") != variant.version_hash:
            raise HTTPException(409, "当前平台版本不在已锁定审核快照中，请重新审核")
    return review, int(review.version_no or 1)


# ───────────────────────────── Connector（真实实现） ─────────────────────────────


def _risk_state_for(account: DouyinAccount, state: AccountRiskState | None, now: datetime) -> str:
    if account.status != "active":
        return "invalid"
    if state and (
        bool(state.manual_review_required)
        or (state.cooldown_until and state.cooldown_until > now)
        or int(state.risk_level or 0) > 0
    ):
        return "risk"
    if account.write_paused_until and account.write_paused_until > now:
        return "paused"
    return "normal"


def _account_display_name(account: DouyinAccount) -> str:
    return account.alias or account.nickname or f"账号 #{account.id}"


def _connector_status_payload() -> dict[str, Any]:
    with get_session() as session:
        accounts = session.exec(select(DouyinAccount)).all()
        groups = session.exec(select(MatrixGroup)).all()
        risks = session.exec(select(AccountRiskState)).all()
        pending = session.exec(select(PublishTask).where(PublishTask.status.in_(("pending", "publishing")))).all()
        now = _now()
        abnormal = 0
        risk_map = {r.account_id: r for r in risks}
        for acc in accounts:
            if _risk_state_for(acc, risk_map.get(acc.id), now) in {"risk", "paused", "invalid"}:
                abnormal += 1
        publishable = sum(1 for acc in accounts if acc.status == "active" and acc.account_role != "crawler" and has_publish_session(acc))
        entries = [
            {"key": "accounts", "label": "账号矩阵 / 登录状态", "connected": True, "status": f"{len(accounts)} 个账号 · {len(groups)} 个分组", "detail": f"{publishable} 个账号具备发布登录态"},
            {"key": "risk", "label": "账号监控 / 风控处理", "connected": True, "status": "正常" if abnormal == 0 else f"{abnormal} 个账号需关注", "detail": "复用 CreatorHub AccountRiskState / risk.preflight"},
            {"key": "queue", "label": "发布队列 / 结果回填", "connected": True, "status": f"{len(pending)} 个发布任务在队列", "detail": "复用 PublishTask 调度、预检与错峰"},
            {"key": "publish", "label": "矩阵群发 / 预检", "connected": True, "status": "可提交", "detail": "复用 MatrixBatchPublisher / prepare_publish / submit_once"},
            {"key": "handoff", "label": "人工交接", "connected": True, "status": "可记录", "detail": "文章平台人工发布包写入 distribution_plan"},
        ]
        return {
            "contract_version": CONNECTOR_CONTRACT_VERSION,
            "mode": "creatorhub",
            "connected": True,
            "label": "CreatorHub 本地控制面",
            "entries": entries,
        }


def _list_connector_accounts(session, group: str = "", platform: str = "") -> list[dict[str, Any]]:
    query = select(DouyinAccount)
    if platform:
        query = query.where(DouyinAccount.platform == platform)
    accounts = session.exec(query.order_by(DouyinAccount.id)).all()
    groups = {g.name: g for g in session.exec(select(MatrixGroup)).all()}
    ids = [a.id for a in accounts if a.id is not None]
    risk_states = {r.account_id: r for r in session.exec(
        select(AccountRiskState).where(AccountRiskState.account_id.in_(ids))
    ).all()} if ids else {}
    now = _now()
    out: list[dict[str, Any]] = []
    for account in accounts:
        if group and account.group_name != group:
            continue
        state = risk_states.get(account.id)
        group_row = groups.get(account.group_name)
        out.append({
            "id": account.id,
            "platform": account.platform,
            "display_name": _account_display_name(account),
            "nickname": account.nickname,
            "alias": account.alias,
            "group_name": account.group_name,
            "group_color": group_row.color if group_row else "slate",
            "role": account.account_role,
            "login_state": "active" if account.status == "active" else account.status,
            "can_publish": bool(account.status == "active" and (account.account_role or "").lower() != "crawler" and has_publish_session(account)),
            "risk_state": _risk_state_for(account, state, now),
            "risk_level": int(state.risk_level or 0) if state else 0,
            "cooldown_until": _iso(state.cooldown_until) if state else None,
            "manual_review_required": bool(state.manual_review_required) if state else False,
            "write_paused_until": _iso(account.write_paused_until),
            "connected": True,
            "mock": False,
        })
    return out


def _list_connector_risk(session) -> list[dict[str, Any]]:
    accounts = {a.id: a for a in session.exec(select(DouyinAccount)).all()}
    states = {r.account_id: r for r in session.exec(select(AccountRiskState)).all()}
    now = _now()
    out: list[dict[str, Any]] = []
    for aid, account in accounts.items():
        state = states.get(aid)
        out.append({
            "account_id": aid,
            "platform": account.platform,
            "display_name": _account_display_name(account),
            "state": _risk_state_for(account, state, now),
            "risk_level": int(state.risk_level or 0) if state else 0,
            "cooldown_until": _iso(state.cooldown_until) if state else None,
            "manual_review_required": bool(state.manual_review_required) if state else False,
            "reason": (state.last_risk_reason if state else "") or account.write_pause_reason or "",
            "updated_at": _iso(state.updated_at) if state else None,
            "connected": True,
            "mock": False,
        })
    return out


def _connector_bundle(session) -> dict[str, Any]:
    accounts = _list_connector_accounts(session)
    risk = {item["account_id"]: item for item in _list_connector_risk(session)}
    groups = [
        {"id": g.id, "name": g.name, "color": g.color, "description": g.description,
         "account_count": sum(1 for a in accounts if a["group_name"] == g.name)}
        for g in session.exec(select(MatrixGroup).order_by(MatrixGroup.sort_order, MatrixGroup.id)).all()
    ]
    return {"status": _connector_status_payload(), "groups": groups, "accounts": accounts, "risk_states": list(risk.values())}


@router.get("/connector/status")
def connector_status():
    return _connector_status_payload()


@router.get("/connector/groups")
def connector_groups():
    with get_session() as session:
        accounts = _list_connector_accounts(session)
        groups = [
            {"id": g.id, "name": g.name, "color": g.color, "description": g.description,
             "account_count": sum(1 for a in accounts if a["group_name"] == g.name)}
            for g in session.exec(select(MatrixGroup).order_by(MatrixGroup.sort_order, MatrixGroup.id)).all()
        ]
        return {"items": groups, "count": len(groups)}


@router.get("/connector/accounts")
def connector_accounts(group: str = "", platform: str = ""):
    with get_session() as session:
        rows = _list_connector_accounts(session, group=group, platform=platform)
        return {"items": rows, "count": len(rows), "connected": True}


@router.get("/connector/risk")
def connector_risk():
    with get_session() as session:
        rows = _list_connector_risk(session)
        return {"items": rows, "count": len(rows), "connected": True}


# ───────────────────────────── 发布预设 / 带入群发 / 人工交接 ─────────────────────────────


def _resolve_media_paths(variant: ContentVariant, override_paths: list[str] | None = None, override_cover: str | None = None) -> dict[str, Any]:
    media_paths: list[str] = []
    media_refs: list[str] = []
    unresolved: list[str] = []
    cover_path = override_cover or ""
    cover_ref = ""
    options = _as_dict(variant.options_json)
    if options.get("cover_ref"):
        cover_ref = str(options.get("cover_ref") or "")
    if override_paths is not None and len(override_paths) > 0:
        media_paths = [str(p).strip() for p in override_paths if str(p).strip()]
    else:
        items = _as_list(variant.media_refs_json)
        for item in items:
            if not isinstance(item, dict):
                continue
            ref = str(item.get("ref") or "").strip()
            kind = str(item.get("kind") or "image").lower()
            if not ref:
                continue
            if kind == "cover" and not cover_path:
                cover_path = _try_resolve_ref(ref)
                if cover_path:
                    cover_ref = ref
                else:
                    unresolved.append(ref)
                continue
            resolved = _try_resolve_ref(ref)
            if resolved:
                media_paths.append(resolved)
                if len(ref.split(":")) == 4:
                    media_refs.append(ref)
            else:
                unresolved.append(ref)
        if cover_ref and not cover_path:
            cover_path = _try_resolve_ref(cover_ref) or ""
    all_library = bool(media_refs) and len(media_refs) == len(media_paths)
    return {
        "media_paths": media_paths,
        "media_refs": media_refs if all_library else [],
        "cover_path": cover_path,
        "cover_ref": cover_ref if (cover_path and len(cover_ref.split(":")) == 4) else "",
        "unresolved": unresolved,
    }


def _try_resolve_ref(ref: str) -> str:
    """Resolve a media-library signed ref or a local path into an absolute path."""
    ref = (ref or "").strip()
    if not ref:
        return ""
    if ref.startswith(("http://", "https://")):
        return ""
    if len(ref.split(":")) == 4:
        try:
            return media_library.resolve_refs([ref])[0]["path"]
        except HTTPException:
            return ""
    try:
        candidate = Path(ref).expanduser()
        if candidate.is_file():
            return str(candidate.resolve())
    except OSError:
        return ""
    return ""


def _build_publish_preset(session, project: ContentProject, variant: ContentVariant, *, account_ids: list[int] | None = None,
                          media_paths: list[str] | None = None, cover_path: str | None = None,
                          delivery_mode: str | None = None) -> dict[str, Any]:
    spec = ps.get_platform_spec(variant.platform)
    body_format = _variant_body_format(variant.platform, variant.content_type)
    resolved = _resolve_media_paths(variant, media_paths, cover_path)
    mode = delivery_mode or (spec.distribution_mode.value if spec else "manual_handoff")
    tags = _as_list(variant.tags_json)
    preset = {
        "schema_version": PRESET_SCHEMA_VERSION,
        "channel": "creatorhub:publish-preset",
        "generated_at": _iso(_now()),
        "content_project_id": project.id,
        "content_variant_id": variant.id,
        "content_version_hash": variant.version_hash,
        "version_no": int(project.version or 1),
        "media_type": "images",
        "media_paths": resolved["media_paths"],
        "media_urls": [],
        "cover_path": resolved["cover_path"],
        "cover_preview_url": "",
        "title": variant.title,
        "desc": variant.body_markdown,
        "topics": ",".join(str(t) for t in tags),
        "platform_overrides": {
            variant.platform: {"title": variant.title, "desc": variant.body_markdown, "topics": ",".join(str(t) for t in tags)}
        },
        "accountIds": list(account_ids or []),
        "source_platform": variant.platform,
        "source_content_id": None,
        "body_format": body_format,
        "delivery_mode": mode,
        "platform": variant.platform,
        "platform_name": spec.name if spec else variant.platform,
        "content_type": variant.content_type,
        "tags": tags,
        "media_refs": resolved["media_refs"],
        "cover_ref": resolved["cover_ref"],
        "unresolved_media_refs": resolved["unresolved"],
        "supported_by_matrix": variant.platform in VISIBILITIES,
        "platform_spec_version": ps.get_platform_specs_document().version,
    }
    return preset


@router.get("/projects/{project_id}/variants/{variant_id}/publish-preset")
def get_publish_preset(project_id: int, variant_id: int):
    with get_session() as session:
        project = _require_project(session, project_id)
        variant = _require_variant(session, project_id, variant_id)
        preset = _build_publish_preset(session, project, variant)
        review = _latest_approved_review(session, project_id)
        ready = False
        reasons: list[str] = []
        if not review:
            reasons.append("尚未审核锁定")
        else:
            _snapshot, digest = _build_review_snapshot(session, project)
            if review.version_hash != digest:
                reasons.append("审核版本已失效")
            elif not preset["supported_by_matrix"]:
                reasons.append("该平台暂由人工交接处理")
            elif not preset["media_paths"]:
                reasons.append("缺少可用本地素材（可添加素材或改存草稿）")
            else:
                ready = True
        return {
            "preset": preset,
            "matrix_request": {
                "account_ids": [], "visibility": "public", "media_type": "images", "media_paths": preset["media_paths"],
                "cover_path": preset["cover_path"], "publish_action": "publish" if preset["delivery_mode"] == "creatorhub_auto_publish" else "draft",
                "save_as_draft": preset["delivery_mode"] == "creatorhub_draft", "title": preset["title"], "desc": preset["desc"],
                "topics": preset["topics"], "scheduled_at": None, "stagger_minutes": 0,
                "source_platform": variant.platform, "source_content_id": None, "platform_overrides": preset["platform_overrides"],
                "media_refs": preset["media_refs"], "cover_ref": preset["cover_ref"], "require_all": True,
            },
            "validation": {"valid": ready, "errors": reasons, "schema_version": PRESET_SCHEMA_VERSION},
            "ready_for_creatorhub": ready,
        }


def _submit_matrix_push(session, request: Request, project: ContentProject, variant: ContentVariant, review: ContentReview,
                        preset: dict[str, Any], *, account_ids: list[int], delivery_mode: str, publish_action: str | None,
                        save_as_draft: bool | None, visibility: str, media_type: str, stagger_minutes: int,
                        scheduled_at: str | None) -> dict[str, Any]:
    from app.api import matrix as matrix_api

    platform = variant.platform
    if platform not in VISIBILITIES:
        raise HTTPException(422, f"{platform} 暂不支持 CreatorHub 矩阵群发，请走人工交接")
    if not account_ids:
        raise HTTPException(422, "请至少选择一个 CreatorHub 发布账号")
    if delivery_mode not in {"creatorhub_auto_publish", "creatorhub_draft", "manual_handoff"}:
        raise HTTPException(422, "delivery_mode 必须是 creatorhub_auto_publish / creatorhub_draft / manual_handoff")
    resolved = _resolve_media_paths(variant, preset.get("media_paths"), preset.get("cover_path"))
    media_paths = resolved["media_paths"]
    media_refs = resolved["media_refs"]
    cover_path = resolved["cover_path"]
    cover_ref = resolved["cover_ref"]
    if delivery_mode == "creatorhub_draft":
        as_draft = True
        action = "draft"
    elif delivery_mode == "creatorhub_auto_publish":
        as_draft = bool(save_as_draft)
        action = publish_action or "publish"
    else:
        raise HTTPException(422, "manual_handoff 请调用人工交接接口")
    if action not in {"publish", "draft"}:
        raise HTTPException(422, "publish_action 必须是 publish 或 draft")
    tags = _as_list(variant.tags_json)
    body_format = _variant_body_format(platform, variant.content_type)
    content_options = {
        "content_project_id": project.id,
        "content_variant_id": variant.id,
        "content_version_hash": variant.version_hash,
        "platform": platform,
        "platform_name": (ps.get_platform_spec(platform).name if ps.get_platform_spec(platform) else platform),
        "content_type": variant.content_type,
        "body_format": body_format,
        "delivery_mode": delivery_mode,
        "media_refs": _as_list(variant.media_refs_json),
        "platform_spec_version": ps.get_platform_specs_document().version,
        "review_version_no": int(review.version_no or 1),
    }
    matrix_body = matrix_api.MatrixBatchPublishIn(
        account_ids=account_ids,
        visibility=visibility,
        media_type=media_type,
        media_paths=media_paths,
        cover_path=cover_path,
        publish_action=action,
        save_as_draft=as_draft,
        title=variant.title,
        desc=variant.body_markdown,
        topics=",".join(str(t) for t in tags),
        location="",
        scheduled_at=scheduled_at,
        stagger_minutes=stagger_minutes,
        source_platform=platform,
        source_content_id=None,
        platform_overrides={},
        media_refs=media_refs,
        cover_ref=cover_ref,
        require_all=True,
        content_project_id=project.id,
        content_variant_id=variant.id,
        content_version_hash=variant.version_hash,
        body_format=body_format,
        delivery_mode=delivery_mode,
        content_options=content_options,
    )
    body_for_idem = matrix_body.model_dump(mode="json", exclude={"require_all", "media_refs", "cover_ref"})
    result, created = submit_once(
        session, request=request, scope="content-studio-publish", body=body_for_idem,
        create=lambda: matrix_api._create_matrix_tasks(session, matrix_body),
    )
    plan = session.exec(
        select(ContentDistributionPlan).where(ContentDistributionPlan.project_id == project.id, ContentDistributionPlan.platform == platform)
    ).first()
    if not plan:
        plan = ContentDistributionPlan(project_id=project.id, platform=platform)
    plan.variant_id = variant.id
    plan.channel = "matrix_batch"
    plan.mode = "draft" if as_draft else "auto"
    plan.status = "draft_created" if as_draft else "queued"
    plan.version_hash = variant.version_hash
    plan.version_no = int(review.version_no or 1)
    plan.updated_at = _now()
    session.add(plan)
    _log_activity(session, project, "带入 CreatorHub 矩阵群发", f"{platform} · {len(result.get('tasks') or [])} 个任务", kind="publish", badge="已入队" if not as_draft else "草稿", tone="accent")
    session.commit()
    risk_states = {item["account_id"]: item for item in _list_connector_risk(session)}
    risk_warnings = [
        {"account_id": aid, "state": risk_states[aid]["state"], "reason": risk_states[aid]["reason"]}
        for aid in account_ids if aid in risk_states and risk_states[aid]["state"] in {"risk", "paused", "invalid"}
    ]
    return {
        "ok": True,
        "mode": "creatorhub",
        "connected": True,
        "status": "draft_created" if as_draft else "queued",
        "created_count": int(result.get("created_count") or 0),
        "skipped_count": int(result.get("skipped_count") or 0),
        "tasks": result.get("tasks") or [],
        "skipped": result.get("skipped") or [],
        "warnings": result.get("warnings") or [],
        "risk_warnings": risk_warnings,
        "replayed": bool(result.get("replayed")),
        "delivery_mode": delivery_mode,
        "platform": platform,
        "content_project_id": project.id,
        "content_variant_id": variant.id,
        "content_version_hash": variant.version_hash,
        "preset": preset,
        "connector": {"contract_version": CONNECTOR_CONTRACT_VERSION, "mode": "creatorhub", "connected": True},
    }


def _open_manual_handoff(session, project: ContentProject, variant: ContentVariant, review: ContentReview, *,
                         account_hint: str = "", scheduled_at: datetime | None = None, note: str = "") -> dict[str, Any]:
    spec = ps.get_platform_spec(variant.platform)
    resolved = _resolve_media_paths(variant)
    tags = _as_list(variant.tags_json)
    manifest = {
        "schema_version": MANUAL_HANDOFF_SCHEMA_VERSION,
        "generated_at": _iso(_now()),
        "content_project_id": project.id,
        "content_variant_id": variant.id,
        "content_version_hash": variant.version_hash,
        "version_no": int(review.version_no or 1),
        "platform": variant.platform,
        "platform_name": spec.name if spec else variant.platform,
        "content_type": variant.content_type,
        "title": variant.title,
        "body_markdown": variant.body_markdown,
        "tags": tags,
        "media_paths": resolved["media_paths"],
        "cover_path": resolved["cover_path"],
        "unresolved_media_refs": resolved["unresolved"],
        "platform_check": _as_dict(variant.platform_check_json),
        "account_hint": account_hint,
        "note": note,
    }
    plan = session.exec(
        select(ContentDistributionPlan).where(ContentDistributionPlan.project_id == project.id, ContentDistributionPlan.platform == variant.platform)
    ).first()
    if not plan:
        plan = ContentDistributionPlan(project_id=project.id, platform=variant.platform)
    plan.variant_id = variant.id
    plan.channel = "manual_handoff"
    plan.mode = "manual"
    plan.account_hint = account_hint[:160]
    plan.scheduled_at = scheduled_at
    plan.status = "handoff_ready"
    plan.version_hash = variant.version_hash
    plan.version_no = int(review.version_no or 1)
    plan.updated_at = _now()
    session.add(plan)
    _log_activity(session, project, "生成人工发布包", f"{variant.platform} · v{review.version_no}", kind="handoff", badge="人工交接", tone="accent")
    session.commit()
    session.refresh(plan)
    raw = _dump(manifest)
    receipt = "handoff_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
    return {
        "ok": True,
        "mode": "creatorhub",
        "connected": True,
        "status": "handoff_ready",
        "receipt_id": receipt,
        "contract_version": CONNECTOR_CONTRACT_VERSION,
        "platform": variant.platform,
        "manifest": manifest,
        "distribution_plan": _plan_dict(plan),
        "message": "人工发布包已生成并记录到内容项目时间线；文章平台自动适配器由 T12（TAS-259）接入。",
    }


@router.post("/projects/{project_id}/push")
def push_content_to_creatorhub(project_id: int, body: PushIn, request: Request = None):
    with get_session() as session:
        project = _require_project(session, project_id)
        variants = session.exec(select(ContentVariant).where(ContentVariant.project_id == project_id)).all()
        platform = body.platform or (_project_platforms(project)[0] if _project_platforms(project) else "")
        variant = next((v for v in variants if v.platform == platform), None)
        if not variant:
            raise HTTPException(404, "该平台版本尚未创建")
        review, _version_no = _assert_review_current(session, project, variant)
        spec = ps.get_platform_spec(variant.platform)
        default_mode = spec.distribution_mode.value if spec else "manual_handoff"
        delivery_mode = body.delivery_mode or default_mode
        if delivery_mode == "manual_handoff":
            return _open_manual_handoff(session, project, variant, review, note="来自带入发布请求")
        preset = _build_publish_preset(session, project, variant, account_ids=body.account_ids, media_paths=body.media_paths, cover_path=body.cover_path, delivery_mode=delivery_mode)
        return _submit_matrix_push(
            session, request, project, variant, review, preset,
            account_ids=body.account_ids, delivery_mode=delivery_mode, publish_action=body.publish_action,
            save_as_draft=body.save_as_draft, visibility=body.visibility, media_type=body.media_type,
            stagger_minutes=body.stagger_minutes, scheduled_at=body.scheduled_at,
        )


@router.post("/projects/{project_id}/manual-handoff")
def manual_handoff_content(project_id: int, body: ManualHandoffIn = None):
    body = body or ManualHandoffIn()
    with get_session() as session:
        project = _require_project(session, project_id)
        variants = session.exec(select(ContentVariant).where(ContentVariant.project_id == project_id)).all()
        platform = body.platform or (_project_platforms(project)[0] if _project_platforms(project) else "")
        variant = next((v for v in variants if v.platform == platform), None)
        if not variant:
            raise HTTPException(404, "该平台版本尚未创建")
        review, _version_no = _assert_review_current(session, project, variant)
        return _open_manual_handoff(session, project, variant, review, account_hint=body.account_hint, scheduled_at=body.scheduled_at, note=body.note)


@router.post("/connector/push-publish-preset")
def connector_push_publish_preset(body: PresetPushIn, request: Request = None):
    preset = dict(body.preset or {})
    project_id = preset.get("content_project_id")
    variant_id = preset.get("content_variant_id")
    if not project_id or not variant_id:
        raise HTTPException(422, "publish_preset 缺少 content_project_id / content_variant_id")
    with get_session() as session:
        project = _require_project(session, int(project_id))
        variant = _require_variant(session, project.id, int(variant_id))
        if preset.get("content_version_hash") and preset["content_version_hash"] != variant.version_hash:
            raise HTTPException(409, "publish_preset 版本哈希与当前平台版本不一致，请重新生成")
        review, _version_no = _assert_review_current(session, project, variant)
        account_ids = [int(a) for a in (preset.get("accountIds") or []) if str(a).isdigit()]
        if body.media_paths is not None:
            preset["media_paths"] = body.media_paths
        if body.cover_path is not None:
            preset["cover_path"] = body.cover_path
        delivery_mode = body.delivery_mode or str(preset.get("delivery_mode") or "") or (ps.get_platform_spec(variant.platform).distribution_mode.value if ps.get_platform_spec(variant.platform) else "manual_handoff")
        if delivery_mode == "manual_handoff":
            return _open_manual_handoff(session, project, variant, review)
        return _submit_matrix_push(
            session, request, project, variant, review, preset,
            account_ids=account_ids, delivery_mode=delivery_mode, publish_action=body.publish_action,
            save_as_draft=body.save_as_draft, visibility=body.visibility,
            media_type=body.media_type or str(preset.get("media_type") or "images"),
            stagger_minutes=body.stagger_minutes, scheduled_at=body.scheduled_at,
        )


@router.post("/connector/open-manual-handoff")
def connector_open_manual_handoff(body: ManualHandoffIn = None):
    if not body or not body.platform:
        raise HTTPException(422, "请提供 platform")
    payload = ManualHandoffIn(platform=body.platform, account_hint=body.account_hint, scheduled_at=body.scheduled_at, note=body.note)
    with get_session() as session:
        projects = session.exec(select(ContentProject).order_by(ContentProject.updated_at.desc())).all()
        for project in projects:
            variants = session.exec(select(ContentVariant).where(ContentVariant.project_id == project.id)).all()
            variant = next((v for v in variants if v.platform == payload.platform), None)
            if not variant:
                continue
            review, _version_no = _assert_review_current(session, project, variant)
            return _open_manual_handoff(session, project, variant, review, account_hint=payload.account_hint, scheduled_at=payload.scheduled_at, note=payload.note)
        raise HTTPException(404, "没有找到已锁定版本的对应平台内容")
