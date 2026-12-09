"""飞书统一知识库完整流程（Mock 后端 + HTTP 接口 + 页面）端到端测试。"""

import unittest
from itertools import count
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.database import Base, get_db
from app.main import app
from app.models.knowledge import Category, Knowledge, KnowledgeVectorTask
from app.models.feishu_knowledge import FeishuSyncTask
from app.services.feishu_tasks import process_next_task
from datetime import datetime
from app.routes.auth import get_current_user
from app.services.feishu_mock import get_mock_client


FORMAL_URL = "https://mock.feishu.cn/wiki/formal"
DRAFT_URL = "https://mock.feishu.cn/wiki/draft"
SOURCE_BODY = {
    "name": "手机知识库（Mock）",
    "business_type": "self_operated",
    "product_name": "手机",
    "draft_url": DRAFT_URL,
    "draft_sheet": "Sheet1",
    "formal_url": FORMAL_URL,
    "formal_sheet": "标准内容",
    "active_status": "生效中",
    "inactive_status": "已停用",
    "pending_status": "待审核",
    "approval_status": "已审核",
    "publish_enabled": True,
}


class FeishuFullFlowTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()
        self.db.add(Category(id="cat-qc-standard", name="质检标准", level=1))
        self.db.commit()

        def override_db():
            try:
                yield self.db
            finally:
                pass

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            role="super_admin", username="tester", id="user-1"
        )
        self.client = TestClient(app)
        get_mock_client().reset()
        self.mock_patch = mock.patch.object(settings, "FEISHU_MOCK_ENABLED", True)
        self.mock_patch.start()
        self.ids = iter(f"A-{index:05d}" for index in range(1, 100))
        self.id_patch = mock.patch(
            "app.routes.knowledge._generate_knowledge_id",
            side_effect=lambda _db: next(self.ids),
        )
        self.id_patch.start()
        counters = {"D": count(1), "K": count(1)}
        self.number_patcher = mock.patch(
            "app.services.feishu_identifiers._next_number",
            side_effect=lambda _db, prefix: next(counters[prefix]),
        )
        self.number_patcher.start()
        self.addCleanup(self.number_patcher.stop)

    def tearDown(self):
        self.number_patcher.stop()
        self.id_patch.stop()
        self.mock_patch.stop()
        app.dependency_overrides.clear()
        get_mock_client().reset()
        self.db.close()

    def test_page_is_served(self):
        response = self.client.get("/feishu-knowledge")
        self.assertEqual(response.status_code, 200)
        self.assertIn("飞书统一知识库", response.text)

    def test_full_mock_flow(self):
        saved = self.client.put("/api/v1/feishu-knowledge/sources/new", json=SOURCE_BODY)
        self.assertEqual(saved.status_code, 200, saved.text)
        source_id = saved.json()["id"]

        sources = self.client.get("/api/v1/feishu-knowledge/sources").json()
        self.assertTrue(sources["mock_enabled"])

        seeded = self.client.post("/api/v1/feishu-knowledge/mock:seed")
        self.assertEqual(seeded.status_code, 200, seeded.text)

        dry = self.client.post(
            f"/api/v1/feishu-knowledge/sources/{source_id}/sync?dry_run=true"
        )
        self.assertEqual(dry.status_code, 200, dry.text)
        self.assertEqual(dry.json()["counts"]["created"], 2)
        self.assertEqual(self.db.query(Knowledge).count(), 0)

        synced = self.client.post(
            f"/api/v1/feishu-knowledge/sources/{source_id}/sync"
        )
        self.assertEqual(synced.status_code, 200, synced.text)
        self.assertTrue(synced.json()["queued"])
        self.drain()
        self.assertEqual(self.db.query(Knowledge).count(), 2)
        # 再跑一次幂等
        again = self.client.post(
            f"/api/v1/feishu-knowledge/sources/{source_id}/sync"
        )
        self.drain()
        self.assertEqual(self.db.query(Knowledge).count(), 2)

        draft_payload = {
            "source_id": source_id,
            "change_type": "新增",
            "correlation_key": None,
            "base_version": "",
            "fields": {
                "主标题": "新沉淀知识（Mock）",
                "副标题": "怎么判断",
                "知识内容": "这是业务沉淀正文。",
                "推荐回复": "",
                "知识分类": "质检标准",
                "知识来源": "业务沉淀",
                "适用范围": "通用",
                "适用类目": "手机",
                "变更类型": "新增",
                "差异及处理说明": "新增知识点",
            },
            "deliver": True,
        }
        created = self.client.post("/api/v1/feishu-knowledge/drafts", json=draft_payload)
        self.assertEqual(created.status_code, 201, created.text)
        draft = created.json()["draft"]
        self.assertEqual(draft["status"], "pending_delivery")
        self.drain()
        self.assertRegex(draft["correlation_key"], r"^K-\d{5}$")
        self.assertRegex(draft["id"], r"^D-\d{5}$")

        approved = self.client.post(
            f"/api/v1/feishu-knowledge/drafts/{draft['id']}/mock-approve"
        )
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertTrue(approved.json()["queued"])
        self.drain()
        from app.models.feishu_knowledge import FeishuKnowledgeDraft
        self.assertEqual(self.db.get(FeishuKnowledgeDraft, draft["id"]).status, "synced")

        created_knowledge = (
            self.db.query(Knowledge)
            .filter(Knowledge.title == "新沉淀知识（Mock）")
            .one()
        )
        self.assertEqual(created_knowledge.status.value, "published")
        self.assertEqual(created_knowledge.feishu_source_id, source_id)
        self.assertIsNotNone(created_knowledge.feishu_record_key)

        links = self.client.get(
            f"/api/v1/feishu-knowledge/links?source_id={source_id}"
        ).json()["items"]
        self.assertGreaterEqual(len(links), 3)
        runs = self.client.get(
            f"/api/v1/feishu-knowledge/sources/{source_id}/runs"
        ).json()["items"]
        self.assertGreaterEqual(len(runs), 2)

    def test_default_main_sheet_publishes_both_origins_and_backfills_ids(self):
        body = {k: v for k, v in SOURCE_BODY.items() if k != "formal_sheet"}
        saved = self.client.put("/api/v1/feishu-knowledge/sources/new", json=body)
        self.assertEqual(saved.status_code, 200, saved.text)
        source_id = saved.json()["id"]
        self.assertEqual(saved.json()["formal_sheet"], "知识库主表")
        synced = self.client.post(f"/api/v1/feishu-knowledge/sources/{source_id}/sync")
        self.assertEqual(synced.status_code, 200, synced.text)
        self.drain()
        from app.models.feishu_knowledge import FeishuKnowledgeDraft
        from app.services.feishu_sheet import parse_formal_rows
        fake = get_mock_client()
        for origin in ("总部标准", "业务沉淀"):
            with self.subTest(origin=origin):
                title = f"{origin}统一主表验收"
                created = self.client.post("/api/v1/feishu-knowledge/drafts", json={
                    "source_id": source_id, "change_type": "新增", "deliver": True,
                    "fields": {
                        "主标题": title, "副标题": "统一主表问法",
                        "知识内容": f"{origin}独立正文。", "推荐回复": "",
                        "知识分类": "质检标准", "知识来源": origin,
                        "适用范围": "通用", "适用类目": "手机",
                        "变更类型": "新增", "差异及处理说明": "新增知识点",
                    },
                })
                self.assertEqual(created.status_code, 201, created.text)
                draft_id = created.json()["draft"]["id"]
                self.drain()
                self.assertEqual(self.db.get(FeishuKnowledgeDraft, draft_id).status, "awaiting_review")
                approved = self.client.post(f"/api/v1/feishu-knowledge/drafts/{draft_id}/mock-approve")
                self.assertEqual(approved.status_code, 200, approved.text)
                self.drain()
                draft = self.db.get(FeishuKnowledgeDraft, draft_id)
                self.assertEqual(draft.status, "synced")
                item = self.db.query(Knowledge).filter_by(title=title).one()
                self.assertEqual(item.feishu_metadata["formal_sheet"], "知识库主表")
                token, sheet, _ = fake.resolve_wiki_sheet(FORMAL_URL, "知识库主表")
                rows = parse_formal_rows(fake.books[(token, sheet)], product_name="手机")
                row = next(row for row in rows if row["主标题"] == title)
                self.assertEqual(row["知识来源"], origin)
                self.assertEqual(row["答疑中台知识ID"], item.id)
                self.assertEqual(row["知识关联键"], draft.correlation_key)
        self.assertEqual(self.db.query(Knowledge).count(), 3)
        self.assertEqual(len(fake.books), 2)

    def drain(self):
        # 本用例验证飞书持久任务闭环；Embedding 使用明确的完成桩，质量另测。
        self.db.commit()
        for _ in range(40):
            self.db.expire_all()
            self.db.query(KnowledgeVectorTask).update({"status": "completed"})
            self.db.query(FeishuSyncTask).filter(FeishuSyncTask.status == "retry").update({"next_attempt_at": datetime.utcnow()})
            self.db.commit()
            if not process_next_task(session_factory=self.Session, client=get_mock_client()):
                break
        self.db.expire_all()
        failed = self.db.query(FeishuSyncTask).filter(FeishuSyncTask.status == "failed").all()
        self.assertEqual([(t.task_type, t.last_error) for t in failed], [])


if __name__ == "__main__":
    unittest.main()
