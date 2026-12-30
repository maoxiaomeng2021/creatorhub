"""TAS-258 CreatorHub 挂接回归测试（标准库 unittest，无需 pytest）.

覆盖：
- 内容表合并与 PublishTask 向后兼容扩展
- 真实 Connector 读取 MatrixGroup / DouyinAccount / AccountRiskState
- 审核锁定 → 带入矩阵群发（预检 + submit_once 幂等 + task_queue）
- 修改内容使审核失效后拒绝发布
- 文章平台人工交接落 distribution_plan
- 既有发布链与 risk.preflight 仍生效
"""
from __future__ import annotations

from datetime import datetime, timedelta
import tempfile
from pathlib import Path
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import SQLModel, select

from app import db, runtime
from app.api import content_studio, matrix, publishing
from app.content.creatorhub_connector import CreatorHubConnector, build_creatorhub_connector
from app.models import (
    AccountRiskState,
    ContentAsset,
    ContentBrief,
    ContentDistributionPlan,
    ContentDraft,
    ContentMaterial,
    ContentProject,
    ContentQualityRun,
    ContentReview,
    ContentVariant,
    DouyinAccount,
    MatrixGroup,
    PublishTask,
    TaskSubmission,
)
from app.risk import OperationKind, RiskController
from app.submissions import submit_once


class ContentStudioIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="tas258-")
        self.tmp_path = Path(self._tmp.name)
        db.init_db(str(self.tmp_path / "creatorhub-test.db"))
        self.app = FastAPI()
        self.app.include_router(content_studio.router)
        self.app.include_router(matrix.router)
        self.app.include_router(publishing.router)
        self.client = TestClient(self.app)
        self.image_path = self.tmp_path / "cover-3x4.png"
        Image.new("RGB", (1080, 1440), (94, 142, 190)).save(self.image_path)

    def tearDown(self):
        try:
            self.client.close()
        except Exception:
            pass
        if db._engine is not None:
            db._engine.dispose()
        self._tmp.cleanup()

    # ── helpers ──────────────────────────────────────────────
    def _seed_account(self, platform="xhs", name="测试号", group="测试组", role="publish", risk_level=0, cooldown_hours=0):
        with db.get_session() as session:
            if not session.exec(select(MatrixGroup).where(MatrixGroup.name == group)).first():
                session.add(MatrixGroup(name=group, color="blue", description="TAS-258 test group"))
            account = DouyinAccount(
                platform=platform, nickname=name, alias=name, group_name=group,
                status="active", account_role=role,
                creator_storage_state="{}", storage_state="{}", cookie="test-cookie",
            )
            session.add(account)
            session.commit()
            session.refresh(account)
            state = AccountRiskState(
                account_id=account.id, risk_level=risk_level,
                cooldown_until=(datetime.utcnow() + timedelta(hours=cooldown_hours)) if cooldown_hours > 0 else None,
                manual_review_required=risk_level >= 2,
                last_risk_reason="测试风控" if risk_level else "",
            )
            session.add(state)
            session.commit()
            return account.id

    def _create_project(self, title="TAS-258 联调", platforms=None):
        response = self.client.post("/api/content-studio/projects", json={
            "title": title, "goal": "验证 CreatorHub 挂接",
            "platforms": platforms or ["xhs", "wechat_oa", "zhihu", "toutiao"],
        })
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["project"]["id"]

    def _prepare_locked_xhs(self, project_id):
        self.client.put(f"/api/content-studio/projects/{project_id}/brief", json={
            "target_audience": "内容创作者", "article_goal": "验证挂接",
            "core_argument": "复用 CreatorHub 现有发布链路", "content_pillars": ["AI 工具"],
            "key_points": ["预检", "幂等", "队列", "风控"],
        })
        self.client.put(f"/api/content-studio/projects/{project_id}/draft", json={
            "title": "TAS-258 挂接实测", "body_markdown": "母稿正文。\n\n## 小节\n内容。", "tags": ["CreatorHub", "图文工作台"],
        })
        response = self.client.post(f"/api/content-studio/projects/{project_id}/variants", json={"platform": "xhs", "derive_from_draft": True})
        self.assertEqual(response.status_code, 201, response.text)
        variant_id = response.json()["variant"]["id"]
        response = self.client.patch(f"/api/content-studio/projects/{project_id}/variants/{variant_id}", json={
            "title": "TAS-258 挂接实测", "body_markdown": "小红书正文" * 30, "tags": ["CreatorHub", "图文工作台"],
            "media_refs": [{"ref": str(self.image_path), "kind": "image", "ratio": "3:4"}],
        })
        self.assertEqual(response.status_code, 200, response.text)
        version_hash = response.json()["variant"]["version_hash"]
        response = self.client.post(f"/api/content-studio/projects/{project_id}/review/approve", json={"approved_by": "unittest"})
        self.assertEqual(response.status_code, 200, response.text)
        return variant_id, version_hash

    # ── tests ────────────────────────────────────────────────
    def test_01_content_tables_and_publish_task_extension(self):
        names = set(SQLModel.metadata.tables.keys())
        for table in (
            "content_project", "content_brief", "content_outline_item", "content_material",
            "content_draft", "content_draft_version", "content_variant", "content_asset",
            "content_quality_run", "content_review", "distribution_plan", "content_activity", "content_profile",
        ):
            self.assertIn(table, names)
        columns = {c.name for c in PublishTask.__table__.columns}
        for column in ("content_project_id", "content_variant_id", "content_version_hash", "body_format", "delivery_mode", "content_options_json"):
            self.assertIn(column, columns)

    def test_02_connector_reads_real_accounts_groups_and_risk(self):
        account_id = self._seed_account(risk_level=2, cooldown_hours=2)
        accounts = self.client.get("/api/content-studio/connector/accounts").json()
        self.assertTrue(accounts["connected"])
        self.assertEqual(accounts["count"], 1)
        item = accounts["items"][0]
        self.assertEqual(item["id"], account_id)
        self.assertEqual(item["platform"], "xhs")
        self.assertEqual(item["group_name"], "测试组")
        self.assertEqual(item["risk_state"], "risk")
        groups = self.client.get("/api/content-studio/connector/groups").json()
        self.assertEqual(groups["items"][0]["name"], "测试组")
        self.assertEqual(groups["items"][0]["account_count"], 1)
        risk = self.client.get("/api/content-studio/connector/risk").json()
        self.assertEqual(risk["items"][0]["state"], "risk")
        status = self.client.get("/api/content-studio/connector/status").json()
        self.assertEqual(status["mode"], "creatorhub")
        self.assertTrue(status["connected"])
        self.assertEqual({entry["key"] for entry in status["entries"]}, {"accounts", "risk", "queue", "publish", "handoff"})

    def test_03_review_lock_push_is_idempotent_and_records_content_metadata(self):
        account_id = self._seed_account()
        project_id = self._create_project()
        variant_id, version_hash = self._prepare_locked_xhs(project_id)

        headers = {"Idempotency-Key": "tas258-unittest-0001"}
        first = self.client.post(f"/api/content-studio/projects/{project_id}/push", json={"platform": "xhs", "account_ids": [account_id]}, headers=headers)
        self.assertEqual(first.status_code, 200, first.text)
        body = first.json()
        self.assertEqual(body["created_count"], 1)
        self.assertFalse(body["replayed"])
        self.assertEqual(body["status"], "queued")
        self.assertEqual(body["delivery_mode"], "creatorhub_auto_publish")
        self.assertEqual(body["tasks"][0]["platform"], "xhs")
        self.assertEqual(body["tasks"][0]["content_project_id"], project_id)
        self.assertEqual(body["tasks"][0]["content_variant_id"], variant_id)
        self.assertEqual(body["tasks"][0]["content_version_hash"], version_hash)
        self.assertEqual(body["tasks"][0]["body_format"], "markdown")
        self.assertEqual(body["tasks"][0]["delivery_mode"], "creatorhub_auto_publish")
        self.assertEqual(body["tasks"][0]["status"], "pending")

        second = self.client.post(f"/api/content-studio/projects/{project_id}/push", json={"platform": "xhs", "account_ids": [account_id]}, headers=headers)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertTrue(second.json()["replayed"])
        self.assertEqual(second.json()["tasks"][0]["id"], body["tasks"][0]["id"])

        with db.get_session() as session:
            tasks = session.exec(select(PublishTask)).all()
            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0].content_project_id, project_id)
            self.assertEqual(tasks[0].content_variant_id, variant_id)
            self.assertEqual(tasks[0].content_version_hash, version_hash)
            self.assertEqual(tasks[0].body_format, "markdown")
            self.assertEqual(tasks[0].delivery_mode, "creatorhub_auto_publish")
            self.assertIn("content_project_id", tasks[0].content_options_json)
            receipts = session.exec(select(TaskSubmission).where(TaskSubmission.scope == "content-studio-publish")).all()
            self.assertEqual(len(receipts), 1)
            plan = session.exec(select(ContentDistributionPlan).where(ContentDistributionPlan.project_id == project_id)).first()
            self.assertIsNotNone(plan)
            self.assertEqual(plan.status, "queued")
            self.assertEqual(plan.version_hash, version_hash)

    def test_04_edit_invalidates_review_and_blocks_push(self):
        account_id = self._seed_account()
        project_id = self._create_project()
        variant_id, _version_hash = self._prepare_locked_xhs(project_id)
        before = self.client.get(f"/api/content-studio/projects/{project_id}/reviews").json()
        self.assertTrue(before["reviews_current"])
        edit = self.client.patch(f"/api/content-studio/projects/{project_id}/variants/{variant_id}", json={"body_markdown": "修改后的正文"})
        self.assertEqual(edit.status_code, 200)
        after = self.client.get(f"/api/content-studio/projects/{project_id}/reviews").json()
        self.assertFalse(after["reviews_current"])
        self.assertEqual(after["items"][0]["status"], "invalidated")
        blocked = self.client.post(f"/api/content-studio/projects/{project_id}/push", json={"platform": "xhs", "account_ids": [account_id]})
        self.assertEqual(blocked.status_code, 409, blocked.text)
        with db.get_session() as session:
            self.assertEqual(len(session.exec(select(PublishTask)).all()), 0)

    def test_05_manual_handoff_for_article_platform(self):
        project_id = self._create_project(title="公众号人工交接")
        self.client.put(f"/api/content-studio/projects/{project_id}/draft", json={
            "title": "公众号长文", "body_markdown": "## 开头\n正文内容。", "tags": ["公众号"],
        })
        response = self.client.post(f"/api/content-studio/projects/{project_id}/variants", json={"platform": "wechat_oa", "derive_from_draft": True})
        self.assertEqual(response.status_code, 201, response.text)
        variant_id = response.json()["variant"]["id"]
        approve = self.client.post(f"/api/content-studio/projects/{project_id}/review/approve", json={"approved_by": "unittest"})
        self.assertEqual(approve.status_code, 200, approve.text)
        handoff = self.client.post(f"/api/content-studio/projects/{project_id}/manual-handoff", json={"platform": "wechat_oa", "account_hint": "主号"})
        self.assertEqual(handoff.status_code, 200, handoff.text)
        data = handoff.json()
        self.assertEqual(data["status"], "handoff_ready")
        self.assertTrue(data["receipt_id"].startswith("handoff_"))
        self.assertEqual(data["manifest"]["platform"], "wechat_oa")
        self.assertEqual(data["manifest"]["title"], "公众号长文")
        self.assertEqual(data["manifest"]["content_variant_id"], variant_id)
        with db.get_session() as session:
            plan = session.exec(select(ContentDistributionPlan).where(ContentDistributionPlan.platform == "wechat_oa")).first()
            self.assertEqual(plan.mode, "manual")
            self.assertEqual(plan.channel, "manual_handoff")
            self.assertEqual(plan.status, "handoff_ready")

    def test_06_existing_publish_chain_and_risk_control_still_work(self):
        account_id = self._seed_account()
        # 旧发布请求不携带任何内容字段，仍可正常创建任务（向后兼容）
        legacy = self.client.post("/api/publish", json={
            "account_id": account_id, "media_type": "images", "title": "旧发布链路", "desc": "旧正文",
            "media_paths": [str(self.image_path)], "publish_action": "draft", "save_as_draft": True,
        })
        self.assertEqual(legacy.status_code, 200, legacy.text)
        legacy_task = legacy.json()
        self.assertIsNone(legacy_task["content_project_id"])
        self.assertEqual(legacy_task["body_format"], "plain")
        self.assertEqual(legacy_task["delivery_mode"], "")

        # 既有矩阵批量发布接口与 submit_once 幂等未受扩展影响
        matrix_payload = {
            "account_ids": [account_id], "media_type": "images", "media_paths": [str(self.image_path)],
            "title": "矩阵旧链路", "desc": "旧矩阵正文", "publish_action": "draft", "save_as_draft": True,
            "require_all": True,
        }
        headers = {"Idempotency-Key": "tas258-matrix-legacy-0001"}
        m1 = self.client.post("/api/matrix/publish-batch", json=matrix_payload, headers=headers)
        self.assertEqual(m1.status_code, 200, m1.text)
        m2 = self.client.post("/api/matrix/publish-batch", json=matrix_payload, headers=headers)
        self.assertEqual(m2.status_code, 200, m2.text)
        self.assertTrue(m2.json()["replayed"])
        with db.get_session() as session:
            tasks = session.exec(select(PublishTask).where(PublishTask.title == "矩阵旧链路")).all()
            self.assertEqual(len(tasks), 1)
            self.assertIsNone(tasks[0].content_project_id)

        # 风控仍由 RiskController.preflight 在发布执行前拦截
        with db.get_session() as session:
            state = session.get(AccountRiskState, account_id)
            state.risk_level = 2
            state.manual_review_required = True
            state.cooldown_until = datetime.utcnow() + timedelta(hours=1)
            state.last_risk_reason = "单元测试风控"
            session.add(state)
            session.commit()
        decision = RiskController(runtime.cfg).preflight(account_id, OperationKind.PUBLISH)
        self.assertFalse(decision.allowed)
        self.assertTrue(decision.reason)

    def test_07_creatorhub_connector_class_replaces_mock(self):
        account_id = self._seed_account()
        connector = build_creatorhub_connector()
        self.assertIsInstance(connector, CreatorHubConnector)
        self.assertEqual(connector.mode, "creatorhub")
        self.assertTrue(connector.connected)
        profiles = connector.list_profiles()
        self.assertEqual(profiles[0]["group_name"], "测试组")
        self.assertEqual(profiles[0]["account_count"], 1)
        accounts = connector.list_accounts(group="测试组", platform="xhs")
        self.assertEqual(accounts[0]["id"], account_id)
        self.assertEqual(connector.list_risk_states()[0]["state"], "normal")
        project_id = self._create_project(title="Connector 类联调")
        variant_id, version_hash = self._prepare_locked_xhs(project_id)
        result = connector.push_publish_preset({
            "schema_version": "creatorhub:publish-preset/v1",
            "content_project_id": project_id,
            "content_variant_id": variant_id,
            "content_version_hash": version_hash,
            "accountIds": [account_id],
            "media_paths": [str(self.image_path)],
            "title": "Connector 真实调用",
            "desc": "通过真实 Connector 带入矩阵群发",
        })
        self.assertTrue(result["ok"])
        self.assertEqual(result["created_count"], 1)
        self.assertEqual(result["connector"]["mode"], "creatorhub")
        self.assertIn("push_publish_preset", [call["method"] for call in connector.calls])



if __name__ == "__main__":
    unittest.main()
