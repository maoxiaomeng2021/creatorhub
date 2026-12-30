"""Canonical platform capability specs and reusable constraint validation.

The JSON file next to this module is the single source of truth. Pydantic
validates it once at import time; the API, profile importer and downstream
T05 constraint checks all consume the same validated models.
"""

from __future__ import annotations

import json
import re
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

SPEC_FILE = Path(__file__).with_name("platform_specs.json")


class DistributionMode(str, Enum):
    manual_handoff = "manual_handoff"
    creatorhub_auto_publish = "creatorhub_auto_publish"
    creatorhub_draft = "creatorhub_draft"


class PlatformStatus(str, Enum):
    active = "active"
    planned = "planned"
    manual_only = "manual_only"
    video_only = "video_only"
    not_supported = "not_supported"


class ContentTypeSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    name: str
    short_name: str
    workbench_produces: bool
    description: str = ""


class ContentFormSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title_limit: int | None = Field(default=None, ge=1)
    title_required: bool = True
    body_limit: int | None = Field(default=None, ge=1)
    body_limit_kind: Literal["characters", "utf16", "weighted"] = "characters"
    body_min: int | None = Field(default=None, ge=0)
    body_format: Literal["markdown", "html", "rich_text", "plain"] = "markdown"
    media_min: int | None = Field(default=None, ge=0)
    media_max: int | None = Field(default=None, ge=0)
    media_required: bool = False
    media_ratio: list[str] = Field(default_factory=list)
    cover_ratio: str | None = None
    cover_required: bool = False
    tags_min: int | None = Field(default=None, ge=0)
    tags_max: int | None = Field(default=None, ge=0)
    summary_min: int | None = Field(default=None, ge=0)
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_limits(self) -> "ContentFormSpec":
        if (
            self.media_min is not None
            and self.media_max is not None
            and self.media_min > self.media_max
        ):
            raise ValueError("media_min cannot be greater than media_max")
        if self.tags_min is not None and self.tags_max is not None and self.tags_min > self.tags_max:
            raise ValueError("tags_min cannot be greater than tags_max")
        if self.media_required and not self.media_min:
            object.__setattr__(self, "media_min", 1)
        return self


class PlatformSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    name: str
    short_name: str
    dot_tone: str = "gray"
    status: PlatformStatus
    image_text_eligible: bool
    content_types: list[str] = Field(min_length=1)
    workbench_role: str
    distribution_mode: DistributionMode
    supported_distribution_modes: list[DistributionMode]
    creatorhub_auto_publish: bool
    creatorhub_draft: bool
    creatorhub_collect: bool = False
    creatorhub_monitor: bool = False
    creatorhub_risk_control: bool = False
    creatorhub_metrics: bool = False
    manual_handoff: bool = True
    account_requirement: str = "platform_editor_login"
    aliases: list[str] = Field(default_factory=list)
    constraint_summary: str = ""
    content_forms: dict[str, ContentFormSpec]
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_forms(self) -> "PlatformSpec":
        if self.distribution_mode not in self.supported_distribution_modes:
            raise ValueError("distribution_mode must be listed in supported_distribution_modes")
        missing = [form for form in self.content_types if form not in self.content_forms]
        if missing:
            raise ValueError(f"content_forms missing entries for: {missing}")
        extra = [form for form in self.content_forms if form not in self.content_types]
        if extra:
            raise ValueError(f"content_forms has forms not declared in content_types: {extra}")
        if self.status == PlatformStatus.video_only:
            if self.image_text_eligible:
                raise ValueError("video_only platforms cannot be image_text_eligible")
            non_video = [form for form in self.content_types if form != "video"]
            if non_video:
                raise ValueError("video_only platforms may only expose the video form")
        return self

    @computed_field
    @property
    def capabilities(self) -> dict[str, bool | str]:
        """Convenience projection used by the API and downstream adapters."""
        return {
            "creatorhub_auto_publish": self.creatorhub_auto_publish,
            "creatorhub_draft": self.creatorhub_draft,
            "creatorhub_collect": self.creatorhub_collect,
            "creatorhub_monitor": self.creatorhub_monitor,
            "creatorhub_risk_control": self.creatorhub_risk_control,
            "creatorhub_metrics": self.creatorhub_metrics,
            "manual_handoff": self.manual_handoff,
            "account_requirement": self.account_requirement,
        }


class CollectionFieldSpec(BaseModel):
    label: str
    type: str
    description: str = ""


class CollectionPlaceholder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = "collection"
    name: str = "合集 / 期刊"
    status: PlatformStatus = PlatformStatus.planned
    enabled: bool = False
    fields: list[str]
    field_specs: dict[str, CollectionFieldSpec] = Field(default_factory=dict)
    note: str = ""


class PlatformSpecsDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str
    source_document: str
    updated_at: str
    content_types: list[ContentTypeSpec]
    collection_placeholder: CollectionPlaceholder
    platforms: list[PlatformSpec]

    @model_validator(mode="after")
    def validate_document(self) -> "PlatformSpecsDocument":
        type_ids = [item.id for item in self.content_types]
        if len(type_ids) != len(set(type_ids)):
            raise ValueError("content type ids must be unique")
        platform_ids = [item.id for item in self.platforms]
        if len(platform_ids) != len(set(platform_ids)):
            raise ValueError("platform ids must be unique")
        known_types = set(type_ids)
        for platform in self.platforms:
            unknown = [form for form in platform.content_types if form not in known_types]
            if unknown:
                raise ValueError(f"platform {platform.id} uses unknown content types: {unknown}")
        return self

    @computed_field
    @property
    def items(self) -> list[PlatformSpec]:
        """Alias kept for clients that treat the collection as an item list."""
        return self.platforms

    def get(self, platform_id: str) -> PlatformSpec | None:
        resolved = resolve_platform_id(platform_id, self)
        if not resolved:
            return None
        return next((item for item in self.platforms if item.id == resolved), None)


@lru_cache(maxsize=1)
def get_platform_specs_document() -> PlatformSpecsDocument:
    raw = json.loads(SPEC_FILE.read_text(encoding="utf-8"))
    return PlatformSpecsDocument.model_validate(raw)


_PLATFORM_SPECS = get_platform_specs_document()
_PLATFORM_BY_ID = {item.id: item for item in _PLATFORM_SPECS.platforms}
_ALIAS_TO_ID: dict[str, str] = {}
for _platform in _PLATFORM_SPECS.platforms:
    for _alias in (_platform.id, _platform.name, _platform.short_name, *_platform.aliases):
        _ALIAS_TO_ID[re.sub(r"\s+", " ", _alias.strip().lower())] = _platform.id


def resolve_platform_id(value: str | None, document: PlatformSpecsDocument | None = None) -> str | None:
    if not value:
        return None
    key = re.sub(r"\s+", " ", str(value).strip().lower())
    if document is not None and document is not _PLATFORM_SPECS:
        for item in document.platforms:
            for alias in (item.id, item.name, item.short_name, *item.aliases):
                if re.sub(r"\s+", " ", alias.strip().lower()) == key:
                    return item.id
        return None
    return _ALIAS_TO_ID.get(key)


def list_platform_specs() -> tuple[PlatformSpec, ...]:
    return tuple(_PLATFORM_SPECS.platforms)


def get_platform_spec(platform_id: str) -> PlatformSpec | None:
    return _PLATFORM_SPECS.get(platform_id)


def get_platform_spec_by_id(platform_id: str) -> PlatformSpec | None:
    return _PLATFORM_BY_ID.get(platform_id)


def _parse_ratio(value: str | None) -> float | None:
    if not value:
        return None
    raw = str(value).strip().replace("：", ":").replace("×", ":").replace("x", ":")
    try:
        if ":" in raw:
            left, right = raw.split(":", 1)
            width, height = float(left), float(right)
            return width / height if height else None
        return float(raw)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _ratios_match(actual: str, allowed: str) -> bool:
    a = _parse_ratio(actual)
    b = _parse_ratio(allowed)
    if a is None or b is None:
        return actual.strip().lower() == allowed.strip().lower()
    return abs(a - b) <= 0.015


def _text_units(text: str, kind: str) -> int:
    if kind == "utf16":
        return len(text.encode("utf-16-le")) // 2
    if kind == "weighted":
        units = 0
        for char in text:
            code = ord(char)
            if code in {10, 13} or code <= 4351 or 8192 <= code <= 8205 or code == 65279:
                units += 1
            else:
                units += 2
        return units
    return len(text)


class ValidationIssue(BaseModel):
    code: str
    severity: Literal["blocked", "warn"]
    field: str
    message: str
    actual: int | str | list[str] | None = None
    limit: int | str | list[str] | None = None


class ValidationResult(BaseModel):
    platform_id: str
    platform_name: str
    content_type: str
    spec_version: str
    status: Literal["ok", "warn", "blocked"]
    issues: list[ValidationIssue] = Field(default_factory=list)
    limits: dict[str, int | str | list[str] | bool | None] = Field(default_factory=dict)


def validate_content(
    platform_id: str,
    content_type: str,
    *,
    title: str = "",
    body: str = "",
    tags: Sequence[str] | None = None,
    media_count: int | None = None,
    media_ratios: Sequence[str] | None = None,
    cover_ratio: str | None = None,
    summary: str | None = None,
) -> ValidationResult:
    """Validate one platform variant against the canonical specs.

    The function is deliberately pure and side-effect free so T05's live
    validation and quality gate can reuse it without duplicating limits.
    """
    version = _PLATFORM_SPECS.version
    spec = get_platform_spec(platform_id)
    if spec is None:
        issue = ValidationIssue(
            code="unknown_platform",
            severity="blocked",
            field="platform_id",
            message=f"未知平台：{platform_id}",
            actual=platform_id,
        )
        return ValidationResult(
            platform_id=platform_id,
            platform_name="",
            content_type=content_type,
            spec_version=version,
            status="blocked",
            issues=[issue],
        )

    if content_type not in spec.content_types:
        code = (
            "video_only_not_image_text_target"
            if spec.status == PlatformStatus.video_only
            else "content_type_not_supported"
        )
        message = (
            f"{spec.name} 是视频平台，不进入图文目标；可产出脚本/分镜并交接 CreatorHub。"
            if code == "video_only_not_image_text_target"
            else f"{spec.name} 不支持内容形态：{content_type}"
        )
        return ValidationResult(
            platform_id=spec.id,
            platform_name=spec.name,
            content_type=content_type,
            spec_version=version,
            status="blocked",
            issues=[
                ValidationIssue(
                    code=code,
                    severity="blocked",
                    field="content_type",
                    message=message,
                    actual=content_type,
                    limit=list(spec.content_types),
                )
            ],
            limits={"content_types": list(spec.content_types)},
        )

    form = spec.content_forms[content_type]
    issues: list[ValidationIssue] = []

    def block(code: str, field: str, message: str, actual=None, limit=None) -> None:
        issues.append(
            ValidationIssue(
                code=code,
                severity="blocked",
                field=field,
                message=message,
                actual=actual,
                limit=limit,
            )
        )

    def warn(code: str, field: str, message: str, actual=None, limit=None) -> None:
        issues.append(
            ValidationIssue(
                code=code,
                severity="warn",
                field=field,
                message=message,
                actual=actual,
                limit=limit,
            )
        )

    title_text = title or ""
    body_text = body or ""
    tag_list = list(tags or [])
    ratio_list = list(media_ratios or [])
    count = media_count if media_count is not None else len(ratio_list)

    if form.title_required and not title_text.strip():
        block("title_required", "title", "缺少标题。", actual=0)
    if form.title_limit is not None:
        title_units = len(title_text.strip())
        if title_units > form.title_limit:
            block(
                "title_too_long",
                "title",
                f"标题 {title_units} 字，超过 {spec.name} 上限 {form.title_limit}。",
                actual=title_units,
                limit=form.title_limit,
            )
        elif title_units >= max(form.title_limit - 1, 1):
            warn(
                "title_near_limit",
                "title",
                f"标题已接近 {form.title_limit} 字上限。",
                actual=title_units,
                limit=form.title_limit,
            )

    body_units = _text_units(body_text.strip(), form.body_limit_kind)
    if form.body_min is not None and body_units < form.body_min:
        block(
            "body_too_short",
            "body",
            f"正文长度 {body_units}，少于最低要求 {form.body_min}。",
            actual=body_units,
            limit=form.body_min,
        )
    if form.body_limit is not None:
        if body_units > form.body_limit:
            block(
                "body_too_long",
                "body",
                f"正文 {body_units} 单位，超过 {spec.name} 上限 {form.body_limit}。",
                actual=body_units,
                limit=form.body_limit,
            )
        elif body_units >= max(int(form.body_limit * 0.9), 1):
            warn(
                "body_near_limit",
                "body",
                f"正文已接近 {form.body_limit} 上限。",
                actual=body_units,
                limit=form.body_limit,
            )

    if form.media_min is not None and count < form.media_min:
        block(
            "media_too_few",
            "media_count",
            f"需要至少 {form.media_min} 张图片/媒体，当前 {count}。",
            actual=count,
            limit=form.media_min,
        )
    if form.media_max is not None and count > form.media_max:
        block(
            "media_too_many",
            "media_count",
            f"最多 {form.media_max} 张图片/媒体，当前 {count}。",
            actual=count,
            limit=form.media_max,
        )
    if form.media_ratio:
        bad = [
            ratio
            for ratio in ratio_list
            if not any(_ratios_match(ratio, allowed) for allowed in form.media_ratio)
        ]
        if bad:
            block(
                "media_ratio_not_supported",
                "media_ratios",
                f"图片比例 {', '.join(bad)} 不在支持范围：{', '.join(form.media_ratio)}。",
                actual=", ".join(bad),
                limit=list(form.media_ratio),
            )

    if form.cover_required and not cover_ratio:
        block("cover_required", "cover_ratio", "缺少封面比例。", actual=None, limit=form.cover_ratio)
    elif cover_ratio and form.cover_ratio and not _ratios_match(cover_ratio, form.cover_ratio):
        block(
            "cover_ratio_not_supported",
            "cover_ratio",
            f"封面比例应为 {form.cover_ratio}，当前 {cover_ratio}。",
            actual=cover_ratio,
            limit=form.cover_ratio,
        )

    if form.tags_min is not None and len(tag_list) < form.tags_min:
        block(
            "tags_too_few",
            "tags",
            f"至少需要 {form.tags_min} 个标签，当前 {len(tag_list)}。",
            actual=len(tag_list),
            limit=form.tags_min,
        )
    if form.tags_max is not None and len(tag_list) > form.tags_max:
        block(
            "tags_too_many",
            "tags",
            f"最多 {form.tags_max} 个标签，当前 {len(tag_list)}。",
            actual=len(tag_list),
            limit=form.tags_max,
        )

    if form.summary_min is not None:
        summary_units = len((summary or "").strip())
        if summary_units < form.summary_min:
            block(
                "summary_too_short",
                "summary",
                f"摘要至少 {form.summary_min} 字，当前 {summary_units}。",
                actual=summary_units,
                limit=form.summary_min,
            )

    status: Literal["ok", "warn", "blocked"] = "ok"
    if any(item.severity == "blocked" for item in issues):
        status = "blocked"
    elif issues:
        status = "warn"

    limits = {
        "title_required": form.title_required,
        "title_limit": form.title_limit,
        "body_min": form.body_min,
        "body_limit": form.body_limit,
        "body_limit_kind": form.body_limit_kind,
        "body_format": form.body_format,
        "media_min": form.media_min,
        "media_max": form.media_max,
        "media_required": form.media_required,
        "media_ratio": form.media_ratio,
        "cover_required": form.cover_required,
        "cover_ratio": form.cover_ratio,
        "tags_min": form.tags_min,
        "tags_max": form.tags_max,
        "summary_min": form.summary_min,
        "notes": form.notes,
    }
    return ValidationResult(
        platform_id=spec.id,
        platform_name=spec.name,
        content_type=content_type,
        spec_version=version,
        status=status,
        issues=issues,
        limits=limits,
    )


CONSTRAINT_VALIDATOR = validate_content
