"""CreatorHub 真实 Connector（TAS-258 替换独立版 Mock Connector）.

与独立版 app/content/creatorhub_connector.py 的契约保持一致，但不再返回
Mock 回执：账号与风控直接读取 CreatorHub 的 DouyinAccount / MatrixGroup /
AccountRiskState，发布预设走既有 matrix._create_matrix_tasks + submit_once
（预检、幂等、队列、风控全部保持有效），人工交接写入 distribution_plan。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from sqlmodel import select

from app.db import get_session
from app.models import AccountWork, CommentRecord, ContentRecord, ContentVariant, DouyinAccount, MatrixGroup, PublishTask

CONNECTOR_CONTRACT_VERSION = "creatorhub-connector/v1"


class CreatorHubConnector:
    """Local control-plane adapter consumed by Content Studio and future T12 adapters."""

    mode = "creatorhub"
    connected = True
    contract_version = CONNECTOR_CONTRACT_VERSION

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    # ── status ─────────────────────────────────────────────
    def status(self) -> dict[str, Any]:
        from app.api import content_studio as cs
        self.calls.append({"method": "status"})
        return cs._connector_status_payload()

    def status_entries(self) -> list[dict[str, Any]]:
        return list(self.status().get("entries") or [])

    # ── profiles / accounts / risk ─────────────────────────
    def list_profiles(self) -> list[dict[str, Any]]:
        from app.api import content_studio as cs
        from app.api import matrix as matrix_api
        self.calls.append({"method": "list_profiles"})
        with get_session() as session:
            accounts = cs._list_connector_accounts(session)
            rows = session.exec(select(MatrixGroup).order_by(MatrixGroup.sort_order, MatrixGroup.id)).all()
            profiles: list[dict[str, Any]] = []
            for group in rows:
                members = [a for a in accounts if a["group_name"] == group.name]
                profiles.append({
                    "id": group.id,
                    "name": group.name,
                    "group_name": group.name,
                    "description": group.description,
                    "color": group.color,
                    "platforms": sorted({a["platform"] for a in members}),
                    "account_count": len(members),
                    "connected": True,
                    "mock": False,
                })
            if not profiles and accounts:
                names = sorted({a["group_name"] for a in accounts if a["group_name"]})
                for name in names:
                    members = [a for a in accounts if a["group_name"] == name]
                    profiles.append({
                        "id": name, "name": name, "group_name": name, "description": "",
                        "color": "slate", "platforms": sorted({a["platform"] for a in members}),
                        "account_count": len(members), "connected": True, "mock": False,
                    })
            return profiles

    def list_accounts(self, group: str | None = None, platform: str | None = None) -> list[dict[str, Any]]:
        from app.api import content_studio as cs
        self.calls.append({"method": "list_accounts", "group": group or "", "platform": platform or ""})
        with get_session() as session:
            return cs._list_connector_accounts(session, group=group or "", platform=platform or "")

    def list_risk_states(self) -> list[dict[str, Any]]:
        from app.api import content_studio as cs
        self.calls.append({"method": "list_risk_states"})
        with get_session() as session:
            return cs._list_connector_risk(session)

    # ── collected articles / metrics / comment insights ─────
    def list_collected_articles(self, limit: int = 50) -> list[dict[str, Any]]:
        self.calls.append({"method": "list_collected_articles"})
        with get_session() as session:
            works = session.exec(select(AccountWork).order_by(AccountWork.id.desc()).limit(limit)).all()
            return [
                {
                    "id": work.item_id or f"work-{work.id}", "work_id": work.id, "platform": work.platform,
                    "title": (work.desc or "")[:160], "published_at": work.create_time,
                    "metrics": {"views": work.play_count, "likes": work.like_count, "comments": work.comment_count, "collects": work.collect_count},
                    "url": f"/api/account-works/{work.id}" if work.id else "",
                    "connected": True, "mock": False,
                }
                for work in works
            ]

    def get_article_metrics(self, article_id: str) -> dict[str, Any]:
        self.calls.append({"method": "get_article_metrics", "article_id": article_id})
        with get_session() as session:
            work = session.exec(select(AccountWork).where(AccountWork.item_id == article_id)).first()
            if not work and str(article_id).isdigit():
                work = session.get(AccountWork, int(article_id))
            if not work:
                return {"article_id": article_id, "platform": "", "metrics": {"views": 0, "likes": 0, "comments": 0, "collects": 0}, "source": "creatorhub", "connected": True, "found": False}
            return {
                "article_id": article_id, "platform": work.platform,
                "metrics": {"views": work.play_count, "likes": work.like_count, "comments": work.comment_count, "collects": work.collect_count},
                "source": "creatorhub", "connected": True, "found": True, "url": f"/api/account-works/{work.id}",
            }

    def get_comment_insights(self, article_id: str) -> dict[str, Any]:
        self.calls.append({"method": "get_comment_insights", "article_id": article_id})
        with get_session() as session:
            work = session.exec(select(AccountWork).where(AccountWork.item_id == article_id)).first()
            aweme_id = work.item_id if work else article_id
            rows = session.exec(select(CommentRecord).where(CommentRecord.aweme_id == aweme_id).limit(200)).all()
            return {
                "article_id": article_id, "sample_size": len(rows),
                "themes": [], "actionable_ideas": [],
                "source": "creatorhub", "connected": True, "mock": False,
            }

    # ── publish preset / manual handoff ─────────────────────
    def push_publish_preset(self, preset: Mapping[str, Any], *, request: Any = None) -> dict[str, Any]:
        from app.api import content_studio as cs
        from app.content import platform_specs as ps
        self.calls.append({"method": "push_publish_preset", "payload": dict(preset)})
        data = dict(preset)
        with get_session() as session:
            project = cs._require_project(session, int(data.get("content_project_id") or 0))
            variant = cs._require_variant(session, project.id, int(data.get("content_variant_id") or 0))
            if data.get("content_version_hash") and data["content_version_hash"] != variant.version_hash:
                raise ValueError("publish_preset 版本哈希与当前平台版本不一致，请重新生成")
            review, _version_no = cs._assert_review_current(session, project, variant)
            spec = ps.get_platform_spec(variant.platform)
            delivery_mode = str(data.get("delivery_mode") or (spec.distribution_mode.value if spec else "manual_handoff"))
            if delivery_mode == "manual_handoff":
                return cs._open_manual_handoff(session, project, variant, review)
            account_ids = [int(a) for a in (data.get("accountIds") or data.get("account_ids") or []) if str(a).isdigit()]
            media_paths = data.get("media_paths") if isinstance(data.get("media_paths"), list) else None
            cover_path = str(data.get("cover_path") or "")
            if media_paths is not None or cover_path:
                preset_for_push = dict(data)
                preset_for_push["media_paths"] = media_paths
                preset_for_push["cover_path"] = cover_path
            else:
                preset_for_push = dict(data)
            publish_action = data.get("publish_action")
            save_as_draft = data.get("save_as_draft")
            if delivery_mode == "creatorhub_draft":
                save_as_draft = True
            return cs._submit_matrix_push(
                session, request, project, variant, review, preset_for_push,
                account_ids=account_ids, delivery_mode=delivery_mode,
                publish_action=publish_action if publish_action in {"publish", "draft"} else None,
                save_as_draft=bool(save_as_draft) if save_as_draft is not None else None,
                visibility=str(data.get("visibility") or "public"),
                media_type=str(data.get("media_type") or "images"),
                stagger_minutes=int(data.get("stagger_minutes") or 0),
                scheduled_at=data.get("scheduled_at"),
            )

    def open_manual_handoff(self, pkg: Mapping[str, Any]) -> dict[str, Any]:
        from app.api import content_studio as cs
        self.calls.append({"method": "open_manual_handoff", "payload": dict(pkg)})
        data = dict(pkg)
        with get_session() as session:
            project = cs._require_project(session, int(data.get("content_project_id") or 0))
            variant_ids = data.get("content_variant_id")
            if variant_ids:
                variant = cs._require_variant(session, project.id, int(variant_ids))
            else:
                platform = str(data.get("platform") or "")
                variants = session.exec(select(ContentVariant).where(
                    ContentVariant.project_id == project.id,
                    ContentVariant.platform == platform,
                )).all()
                if not variants:
                    raise ValueError("没有找到对应平台内容")
                variant = variants[0]
            review, _version_no = cs._assert_review_current(session, project, variant)
            return cs._open_manual_handoff(
                session, project, variant, review,
                account_hint=str(data.get("account_hint") or ""),
                note=str(data.get("note") or ""),
            )


def build_creatorhub_connector() -> CreatorHubConnector:
    return CreatorHubConnector()
