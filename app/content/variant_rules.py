"""T05 platform variant derivation, constraint checks and adaptation advice.

Everything in this module is pure and deterministic so the API, unit tests and
future quality gate reuse the same `platform_specs.validate_content` source of
truth. Only the optional LLM enhancement lives in `app.content.llm`.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from typing import Any, Sequence

from .platform_specs import (
    ContentFormSpec,
    PlatformSpec,
    ValidationIssue,
    ValidationResult,
    _text_units,
    get_platform_spec,
    get_platform_specs_document,
    validate_content,
)

CORE_PLATFORMS: tuple[str, ...] = ("xhs", "wechat_oa", "zhihu", "toutiao")
WORKBENCH_CONTENT_TYPES: tuple[str, ...] = ("article", "image_text", "short_post", "thread")
VOLATILE_OPTION_KEYS = frozenset({"derived_at", "derived_from_draft_version", "adaptation_notes"})


def choose_content_type(spec: PlatformSpec, preferred: str | None = None) -> str | None:
    """Pick the workbench-producible content form for a platform."""

    allowed = [item for item in spec.content_types if item in WORKBENCH_CONTENT_TYPES]
    if not allowed:
        return None
    if preferred and preferred in allowed:
        return preferred
    return allowed[0]


def content_type_label(content_type: str) -> str:
    document = get_platform_specs_document()
    for item in document.content_types:
        if item.id == content_type:
            return item.short_name or item.name
    return content_type


def format_display_label(spec: PlatformSpec, content_type: str) -> str:
    if spec.id == "wechat_oa":
        return "公众号 HTML"
    if spec.id == "xhs":
        return "小红书 3:4 图文"
    if spec.id == "zhihu":
        return "知乎 Markdown"
    if spec.id == "toutiao":
        return "头条图文"
    form = spec.content_forms.get(content_type)
    base = spec.short_name or spec.name or spec.id
    if form and form.body_format == "html":
        return base + " HTML"
    if content_type == "image_text" and form and form.cover_ratio:
        return base + " " + form.cover_ratio + " 图文"
    return base + " " + content_type_label(content_type)


def platform_format_hint(spec: PlatformSpec, content_type: str, form: ContentFormSpec | None) -> str:
    if spec.id == "wechat_oa":
        return "可导出 HTML"
    if spec.id == "xhs":
        return "3:4 卡片"
    if spec.id == "zhihu":
        return "长文原生"
    if spec.id == "toutiao":
        return "草稿优先"
    if form is None:
        return "不支持"
    return form.body_format.upper() + " 可导出"


def _load_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def normalize_options(raw: Any) -> dict[str, Any]:
    options = _load_dict(raw)
    cleaned: dict[str, Any] = {}
    for key, value in options.items():
        if not isinstance(key, str) or len(key) > 64:
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            cleaned[key] = value if not isinstance(value, str) else value.strip()[:4000]
        elif isinstance(value, list):
            cleaned[key] = [str(item)[:500] for item in value[:30]]
        elif isinstance(value, dict):
            cleaned[key] = {str(k)[:64]: str(v)[:500] for k, v in list(value.items())[:30]}
    return cleaned


def normalize_media_refs(raw: Any) -> list[dict[str, str]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = []
    if not isinstance(raw, list):
        return []
    refs: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, str):
            item = {"ref": item}
        if hasattr(item, "model_dump"):
            item = item.model_dump()
        if not isinstance(item, dict):
            continue
        ref = str(item.get("ref") or "").strip()[:600]
        if not ref:
            continue
        refs.append(
            {
                "ref": ref,
                "kind": str(item.get("kind") or "image")[:24],
                "ratio": str(item.get("ratio") or "").strip()[:16],
                "caption": str(item.get("caption") or "").strip()[:240],
            }
        )
    return refs[:30]


def compute_version_hash(
    *,
    platform: str,
    content_type: str,
    title: str,
    body_markdown: str,
    tags: Sequence[str],
    media_refs: Sequence[dict[str, Any]],
    options: dict[str, Any],
) -> str:
    stable_options = {
        key: value
        for key, value in (options or {}).items()
        if key not in VOLATILE_OPTION_KEYS
    }
    payload = {
        "platform": platform,
        "content_type": content_type,
        "title": (title or "").strip(),
        "body_markdown": body_markdown or "",
        "tags": list(tags or []),
        "media_refs": list(media_refs or []),
        "options": stable_options,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _fit_title(title: str, limit: int, platform_name: str) -> tuple[str, str]:
    title = (title or "").strip()
    if len(title) <= limit:
        return title, ""
    for sep in ("：", ":", "｜", "|", "——", "，", ",", " - "):
        if sep in title:
            tail = title.rsplit(sep, 1)[1].strip()
            if 1 <= len(tail) <= limit and tail != title:
                return (
                    tail,
                    f"原标题 {len(title)} 字超过{platform_name}上限 {limit}，已取分隔符后的核心句（{len(tail)} 字）。",
                )
    if limit <= 1:
        return title[:limit], f"原标题超过{platform_name}上限，已精简为 {limit} 字。"
    clipped = title[: limit - 1].rstrip() + "…"
    return (
        clipped,
        f"原标题 {len(title)} 字超过{platform_name}上限 {limit}，已自动精简为 {len(clipped)} 字，请确认语义。",
    )


def adapt_content_for_platform(
    spec: PlatformSpec,
    content_type: str,
    *,
    title: str,
    tags: Sequence[str],
    body: str,
) -> tuple[str, list[str], str, list[str]]:
    """Return (adapted_title, adapted_tags, adapted_body, notes)."""

    form = spec.content_forms[content_type]
    notes: list[str] = []
    adapted_title = (title or "").strip()
    if form.title_limit is not None and len(adapted_title) > form.title_limit:
        adapted_title, note = _fit_title(adapted_title, form.title_limit, spec.short_name)
        if note:
            notes.append(note)

    adapted_tags = [str(item).strip() for item in tags if str(item).strip()]
    if form.tags_max is not None and len(adapted_tags) > form.tags_max:
        dropped = len(adapted_tags) - form.tags_max
        adapted_tags = adapted_tags[: form.tags_max]
        notes.append(
            f"标签超过{spec.short_name}上限 {form.tags_max} 个，已保留前 {form.tags_max} 个并移除 {dropped} 个。"
        )

    adapted_body = (body or "").strip()
    if content_type == "image_text":
        converted = re.sub(r"(?m)^##\s+(.+?)\s*$", r"【\1】", adapted_body)
        if converted != adapted_body:
            adapted_body = converted
            notes.append("已将 Markdown 小标题改成【】分段，更贴近小红书/图集的阅读节奏。")
        adapted_body = re.sub(r"\n{3,}", "\n\n", adapted_body)
    elif content_type == "short_post":
        stripped = re.sub(r"(?m)^#{1,6}\s+", "", adapted_body)
        if stripped != adapted_body:
            adapted_body = stripped
            notes.append("短帖形态已去掉 Markdown 标题标记，保留纯文本节奏。")
        adapted_body = re.sub(r"\n{3,}", "\n\n", adapted_body)
    elif content_type == "article":
        notes.append("保留 Markdown 结构；公众号预览 / 导出时会自动转成 HTML。")

    return adapted_title, adapted_tags, adapted_body, notes


def _issue_for(
    issues: Sequence[ValidationIssue],
    fields: set[str],
    severity: str | None = None,
) -> ValidationIssue | None:
    for issue in issues:
        if issue.field in fields and (severity is None or issue.severity == severity):
            return issue
    return None


def _status_for(issues: Sequence[ValidationIssue], fields: set[str]) -> tuple[str, ValidationIssue | None]:
    blocked = _issue_for(issues, fields, "blocked")
    if blocked is not None:
        return "blocked", blocked
    warn = _issue_for(issues, fields, "warn")
    if warn is not None:
        return "warn", warn
    return "ok", None


def build_constraint_checks(
    spec: PlatformSpec | None,
    content_type: str,
    form: ContentFormSpec | None,
    validation: ValidationResult,
    *,
    title: str,
    body_markdown: str,
    tags: Sequence[str],
    media_refs: Sequence[dict[str, Any]],
    options: dict[str, Any],
) -> list[dict[str, Any]]:
    """Turn one ValidationResult into the right-column meter rows."""

    if spec is None or form is None:
        return [
            {
                "key": "format",
                "label": "平台格式",
                "status": "blocked",
                "display": content_type or "未知",
                "hint": "不支持",
                "message": validation.issues[0].message if validation.issues else "平台或内容形态不受支持。",
            }
        ]

    issues = validation.issues
    checks: list[dict[str, Any]] = []

    title_text = (title or "").strip()
    title_units = len(title_text)
    title_status, title_issue = _status_for(issues, {"title"})
    if form.title_limit is not None:
        title_display = f"{title_units} / {form.title_limit}"
    else:
        title_display = f"{title_units} 字（不限）"
    if title_issue is not None:
        if title_issue.code == "title_required":
            title_hint = "必填"
        elif title_issue.code == "title_too_long":
            title_hint = f"超出 {max(title_units - form.title_limit, 0)} 字"
        else:
            title_hint = "接近上限"
    else:
        title_hint = "通过" if form.title_limit is not None else "不限"
    checks.append(
        {
            "key": "title",
            "label": "标题字数",
            "status": title_status,
            "actual": title_units,
            "limit": form.title_limit,
            "display": title_display,
            "hint": title_hint,
            "message": title_issue.message if title_issue else "",
        }
    )

    body_units = _text_units((body_markdown or "").strip(), form.body_limit_kind)
    body_status, body_issue = _status_for(issues, {"body"})
    unit_suffix = " 字" if form.body_limit_kind == "characters" else " 单元"
    if form.body_limit is not None:
        body_display = f"{body_units:,} / {form.body_limit:,}{unit_suffix}"
    else:
        body_display = f"{body_units:,}{unit_suffix}（不限）"
    if body_issue is not None:
        if body_issue.code == "body_too_long":
            body_hint = f"超出 {max(body_units - form.body_limit, 0)}"
        elif body_issue.code == "body_too_short":
            body_hint = f"至少 {form.body_min}"
        else:
            body_hint = "接近上限"
    else:
        body_hint = "通过" if form.body_limit is not None else "不限"
    checks.append(
        {
            "key": "body",
            "label": "正文长度",
            "status": body_status,
            "actual": body_units,
            "limit": form.body_limit,
            "display": body_display,
            "hint": body_hint,
            "message": body_issue.message if body_issue else "",
        }
    )

    cover_ratio = str(options.get("cover_ratio") or "").strip()
    cover_status, cover_issue = _status_for(issues, {"cover_ratio"})
    if cover_issue is not None:
        cover_hint = "必填" if cover_issue.code == "cover_required" else f"应为 {form.cover_ratio}"
    elif form.cover_required:
        cover_hint = "已配"
    elif cover_ratio:
        cover_hint = "自定义"
    else:
        cover_hint = "可选"
    checks.append(
        {
            "key": "cover",
            "label": "封面比例",
            "status": cover_status,
            "actual": cover_ratio,
            "limit": form.cover_ratio,
            "display": cover_ratio or "未设置",
            "hint": cover_hint,
            "message": cover_issue.message if cover_issue else "",
        }
    )

    media_count = len(media_refs)
    media_status, media_issue = _status_for(issues, {"media_count", "media_ratios"})
    if media_issue is not None:
        if media_issue.code == "media_too_few":
            media_hint = f"至少 {form.media_min} 张"
        elif media_issue.code == "media_too_many":
            media_hint = f"最多 {form.media_max} 张"
        else:
            media_hint = "比例不符"
    else:
        media_hint = "正常" if media_count else ("至少 1 张" if form.media_required else "可插入")
    checks.append(
        {
            "key": "media",
            "label": "内嵌图片",
            "status": media_status,
            "actual": media_count,
            "limit": form.media_max if form.media_max is not None else form.media_min,
            "display": f"{media_count} 张",
            "hint": media_hint,
            "message": media_issue.message if media_issue else "",
        }
    )

    tag_count = len(list(tags or []))
    tags_status, tags_issue = _status_for(issues, {"tags"})
    if form.tags_max is not None:
        tags_display = f"{tag_count} / {form.tags_max}"
    else:
        tags_display = f"{tag_count} 个（不限）"
    if tags_issue is not None:
        if tags_issue.code == "tags_too_many":
            tags_hint = f"超出 {max(tag_count - form.tags_max, 0)} 个"
        else:
            tags_hint = f"至少 {form.tags_min} 个"
    else:
        tags_hint = "通过" if form.tags_max is not None else "不限"
    checks.append(
        {
            "key": "tags",
            "label": "标签数量",
            "status": tags_status,
            "actual": tag_count,
            "limit": form.tags_max,
            "display": tags_display,
            "hint": tags_hint,
            "message": tags_issue.message if tags_issue else "",
        }
    )

    format_issue = _issue_for(issues, {"content_type"})
    checks.append(
        {
            "key": "format",
            "label": "平台格式",
            "status": "blocked" if format_issue else "ok",
            "actual": content_type,
            "limit": None,
            "display": format_display_label(spec, content_type),
            "hint": "不支持" if format_issue else platform_format_hint(spec, content_type, form),
            "message": format_issue.message if format_issue else "",
        }
    )

    if form.summary_min is not None:
        summary_text = str(options.get("summary") or "").strip()
        summary_units = len(summary_text)
        summary_status, summary_issue = _status_for(issues, {"summary"})
        checks.append(
            {
                "key": "summary",
                "label": "摘要字数",
                "status": summary_status,
                "actual": summary_units,
                "limit": form.summary_min,
                "display": f"{summary_units} / {form.summary_min}",
                "hint": "通过" if summary_status == "ok" else f"至少 {form.summary_min} 字",
                "message": summary_issue.message if summary_issue else "",
            }
        )

    return checks


ISSUE_TITLES: dict[str, str] = {
    "unknown_platform": "未知平台",
    "content_type_not_supported": "内容形态不支持",
    "video_only_not_image_text_target": "视频平台不进入图文目标",
    "title_required": "缺少标题",
    "title_too_long": "标题超长",
    "title_near_limit": "标题接近上限",
    "body_too_short": "正文过短",
    "body_too_long": "正文超长",
    "body_near_limit": "正文接近上限",
    "media_too_few": "图片不足",
    "media_too_many": "图片过多",
    "media_ratio_not_supported": "图片比例不符",
    "cover_required": "缺少封面比例",
    "cover_ratio_not_supported": "封面比例不符",
    "tags_too_few": "标签不足",
    "tags_too_many": "标签过多",
    "summary_too_short": "摘要过短",
}


def _issue_detail(issue: ValidationIssue, form: ContentFormSpec | None) -> str:
    code = issue.code
    if code == "title_too_long" and isinstance(issue.actual, int) and isinstance(issue.limit, int):
        return f"标题已超 {max(issue.actual - issue.limit, 0)} 字。保留核心数字或冲突，去掉修饰语。"
    if code == "title_near_limit":
        return "标题已接近上限，再精简 1–2 字更稳妥。"
    if code == "title_required":
        return "先写一个能概括核心冲突的标题。"
    if code == "body_too_long" and isinstance(issue.actual, int) and isinstance(issue.limit, int):
        return f"超出 {max(issue.actual - issue.limit, 0)} 单位。删减重复铺垫，保留核心论点与证据。"
    if code == "body_too_short" and isinstance(issue.actual, int) and isinstance(issue.limit, int):
        return f"再补 {max(issue.limit - issue.actual, 20)} 字：加一个实测、案例或具体步骤。"
    if code == "body_near_limit":
        return "正文已接近上限，检查是否还有可压缩的铺垫。"
    if code == "media_too_few" and isinstance(issue.limit, int):
        return f"再补 {max(issue.limit - int(issue.actual or 0), 0)} 张图片；图集类建议用 3:4 卡片。"
    if code == "media_too_many" and isinstance(issue.limit, int):
        return f"删到 {issue.limit} 张以内，优先保留封面图与核心证据图。"
    if code == "media_ratio_not_supported":
        return f"把图片比例调整为 {issue.limit}（当前 {issue.actual}）。"
    if code == "cover_required":
        return "在「封面比例」里选择平台要求的比例。"
    if code == "cover_ratio_not_supported":
        return f"把封面比例改为 {issue.limit}（当前 {issue.actual}）。"
    if code == "tags_too_many" and isinstance(issue.limit, int):
        return f"删到 {issue.limit} 个以内，保留最相关的核心标签。"
    if code == "tags_too_few" and isinstance(issue.limit, int):
        return f"再补 {max(issue.limit - int(issue.actual or 0), 0)} 个与内容强相关的标签。"
    if code == "summary_too_short" and isinstance(issue.limit, int):
        return f"摘要至少写 {issue.limit} 字，补充核心结论与读者收益。"
    if code in {"video_only_not_image_text_target", "content_type_not_supported"}:
        return "该平台不适合图文产出；视频请交接 CreatorHub，或改用支持的平台。"
    return issue.message


def _platform_tips(
    spec: PlatformSpec,
    content_type: str,
    form: ContentFormSpec,
    *,
    title: str,
    body_markdown: str,
    tags: Sequence[str],
    media_refs: Sequence[dict[str, Any]],
) -> list[dict[str, str]]:
    tips: list[dict[str, str]] = []

    def tip(code: str, title_text: str, detail: str, field: str = "", severity: str = "tip") -> None:
        tips.append({"code": code, "severity": severity, "title": title_text, "detail": detail, "field": field})

    if spec.id == "xhs":
        tip("xhs_tone", "小红书语气", "第一人称、口语化、短句；开头两行先给结果或反差。", "tone")
        tip("xhs_structure", "图文结构", "封面与图片用 3:4；正文 ≤1000 字，可用【】小标题分段。", "body")
        tip("xhs_tags", "话题标签", "标签 ≤10 个，优先 3–5 个高相关话题。", "tags")
    elif spec.id == "wechat_oa":
        tip("wechat_structure", "公众号结构", "导语 + 3 个小标题 + 收束；段落短，每段只讲一件事。", "body")
        tip("wechat_format", "HTML 排版", "保留 Markdown 编辑，预览/导出会自动转成公众号 HTML；封面固定 2.35:1。", "format")
    elif spec.id == "zhihu":
        tip("zhihu_tone", "知乎语气", "结论先行，再给论证；语气专业克制，每节配可验证论据。", "tone")
        tip("zhihu_bind", "话题与问题", "绑定问题或话题；长文无硬上限，但避免流水账。", "body")
    elif spec.id == "toutiao":
        tip("toutiao_hook", "头条开头", "标题 ≤30 字，开头 3 行给信息增量；正文 ≤10000 字。", "title")
        tip("toutiao_media", "内嵌图", "内嵌图需平台上传 CDN；先保留本地 media_refs，导出发布包时一并处理。", "media")
    else:
        tip(
            "platform_form",
            spec.short_name + "约束",
            spec.constraint_summary or "按平台规格检查标题、正文、标签与图片数量。",
            "",
        )
        if form.notes:
            tip("platform_notes", "平台说明", "；".join(form.notes[:2]), "")

    if not list(tags or []):
        tip("tags_empty", "补充标签", "建议补充 3–5 个与内容强相关的标签，便于平台归类与推荐。", "tags")
    text = body_markdown or ""
    if "在这里写下展开内容" in text or "在这里展开这一节" in text:
        tip("placeholder_body", "替换模板占位", "正文里仍有模板占位句，换成真实内容后再标记就绪。", "body", "warn")
    if len(text.strip()) < 80 and form.body_min is None:
        tip("body_short", "内容偏薄", "当前正文较短，建议补一个实测、案例或具体步骤。", "body")
    if media_refs and form.media_ratio:
        bad_ratios = [
            str(item.get("ratio") or "")
            for item in media_refs
            if item.get("ratio") and str(item.get("ratio")) not in form.media_ratio
        ]
        if bad_ratios:
            tip("media_ratio_tip", "图片比例", f"图片比例建议统一为 {', '.join(form.media_ratio)}。", "media", "warn")

    return tips


def build_suggestions(
    spec: PlatformSpec | None,
    content_type: str,
    form: ContentFormSpec | None,
    validation: ValidationResult,
    *,
    title: str,
    body_markdown: str,
    tags: Sequence[str],
    media_refs: Sequence[dict[str, Any]],
    options: dict[str, Any],
) -> list[dict[str, Any]]:
    suggestions: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for issue in validation.issues:
        key = (issue.code, issue.field)
        if key in seen:
            continue
        seen.add(key)
        suggestions.append(
            {
                "code": issue.code,
                "severity": issue.severity,
                "title": ISSUE_TITLES.get(issue.code, "约束未通过"),
                "detail": _issue_detail(issue, form),
                "field": issue.field,
            }
        )
    if spec is not None and form is not None:
        for item in _platform_tips(
            spec,
            content_type,
            form,
            title=title,
            body_markdown=body_markdown,
            tags=tags,
            media_refs=media_refs,
        ):
            key = (item["code"], item.get("field", ""))
            if key in seen:
                continue
            seen.add(key)
            suggestions.append(item)
    return suggestions


def evaluate_variant(
    platform_id: str,
    content_type: str,
    *,
    title: str,
    body_markdown: str,
    tags: Sequence[str] | None = None,
    media_refs: Sequence[dict[str, Any]] | None = None,
    options: dict[str, Any] | None = None,
) -> tuple[ValidationResult, list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (validation, meter checks, adaptation suggestions)."""

    spec = get_platform_spec(platform_id)
    tag_list = [str(item).strip() for item in (tags or []) if str(item).strip()]
    ref_list = normalize_media_refs(media_refs or [])
    option_map = normalize_options(options or {})
    ratios = [str(item.get("ratio") or "") for item in ref_list if item.get("ratio")]
    cover_ratio = str(option_map.get("cover_ratio") or "").strip() or None
    summary = str(option_map.get("summary") or "").strip() or None

    validation = validate_content(
        platform_id,
        content_type,
        title=title or "",
        body=body_markdown or "",
        tags=tag_list,
        media_count=len(ref_list),
        media_ratios=ratios,
        cover_ratio=cover_ratio,
        summary=summary,
    )
    form = spec.content_forms.get(content_type) if spec is not None else None
    checks = build_constraint_checks(
        spec,
        content_type,
        form,
        validation,
        title=title or "",
        body_markdown=body_markdown or "",
        tags=tag_list,
        media_refs=ref_list,
        options=option_map,
    )
    suggestions = build_suggestions(
        spec,
        content_type,
        form,
        validation,
        title=title or "",
        body_markdown=body_markdown or "",
        tags=tag_list,
        media_refs=ref_list,
        options=option_map,
    )
    return validation, checks, suggestions


def _render_inline(text: str) -> str:
    safe = html.escape(text, quote=True)
    safe = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", safe)
    safe = re.sub(r"`([^`]+)`", r"<code>\1</code>", safe)
    safe = re.sub(
        r"\[([^\]]+)\]\((https?://[^\s)]+)\)",
        r'<a href="\2" rel="noreferrer" target="_blank">\1</a>',
        safe,
    )
    return safe


def render_body_html(body_markdown: str) -> str:
    """Small, safe Markdown-to-HTML converter for the WeChat preview slot."""

    text = (body_markdown or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    parts: list[str] = []
    list_tag = ""

    def close_list() -> None:
        nonlocal list_tag
        if list_tag:
            parts.append("</" + list_tag + ">")
            list_tag = ""

    for line in lines:
        stripped = line.strip()
        if not stripped:
            close_list()
            continue
        if stripped.startswith("### "):
            close_list()
            parts.append("<h3>" + _render_inline(stripped[4:]) + "</h3>")
        elif stripped.startswith("## "):
            close_list()
            parts.append("<h2>" + _render_inline(stripped[3:]) + "</h2>")
        elif stripped.startswith("# "):
            close_list()
            parts.append("<h1>" + _render_inline(stripped[2:]) + "</h1>")
        elif stripped.startswith("> "):
            close_list()
            parts.append("<blockquote>" + _render_inline(stripped[2:]) + "</blockquote>")
        elif re.match(r"^[-*]\s+", stripped):
            if list_tag != "ul":
                close_list()
                parts.append("<ul>")
                list_tag = "ul"
            parts.append("<li>" + _render_inline(re.sub(r"^[-*]\s+", "", stripped)) + "</li>")
        elif re.match(r"^\d+[.)]\s+", stripped):
            if list_tag != "ol":
                close_list()
                parts.append("<ol>")
                list_tag = "ol"
            parts.append("<li>" + _render_inline(re.sub(r"^\d+[.)]\s+", "", stripped)) + "</li>")
        else:
            close_list()
            parts.append("<p>" + _render_inline(stripped) + "</p>")
    close_list()
    return "\n".join(parts)
