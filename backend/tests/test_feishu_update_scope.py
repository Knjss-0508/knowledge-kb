"""PATCH 必须按最终业务范围检查接管，拒绝时保留原记录。"""

from copy import deepcopy
import unittest
from unittest.mock import patch

from app.models.feishu_knowledge import FeishuKnowledgeSource
from app.models.knowledge import (
    Knowledge,
    KnowledgeChangeLog,
    KnowledgeStatus,
    KnowledgeVectorTask,
)
from app.routes import knowledge as knowledge_routes
from backend.tests import test_feishu_routes as routes


class FeishuUpdateScopeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = routes.FeishuRouteTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.client, self.db = self.fixture.client, self.fixture.db
        source = self.fixture.source
        source.config = {**source.config, "takeover_enabled": True}
        self.db.commit()
        category_cache = patch(
            "app.routes.knowledge.cached_applicable_category_keys",
            return_value={"手机", "平板", "耳机", "洗衣机"},
        )
        category_cache.start()
        self.addCleanup(category_cache.stop)

    def local_item(self, *, business_type="self_operated", categories=None):
        item = Knowledge(
            id="A-local-scope",
            title="原始标题",
            subtitles=["原始问法"],
            content={"blocks": [{"type": "text", "value": "原始正文"}]},
            category_id="cat-qc-standard",
            knowledge_origin="business_accumulation",
            business_type=business_type,
            applicable_categories=["平板"] if categories is None else categories,
            applicable_brands=[],
            applicable_models=[],
            status=KnowledgeStatus.PUBLISHED,
            source="manual",
            created_by="tester",
        )
        self.db.add(item)
        self.db.commit()
        return item

    @staticmethod
    def snapshot(item):
        return deepcopy({
            column.key: getattr(item, column.key)
            for column in Knowledge.__table__.columns
        })

    def assert_scope_rejected(self, item, payload):
        knowledge_id = item.id
        before = self.snapshot(item)
        vector_count = self.db.query(KnowledgeVectorTask).count()
        log_count = self.db.query(KnowledgeChangeLog).count()
        response = self.client.patch(
            f"/api/v1/knowledge/{knowledge_id}", json=payload,
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["code"], "FEISHU_SCOPE_MANAGED")
        self.db.expire_all()
        self.assertEqual(self.snapshot(self.db.get(Knowledge, knowledge_id)), before)
        self.assertEqual(self.db.query(KnowledgeVectorTask).count(), vector_count)
        self.assertEqual(self.db.query(KnowledgeChangeLog).count(), log_count)

    def test_patch_cannot_move_published_item_into_taken_over_category(self):
        item = self.local_item()
        for categories in (["手机"], ["平板", "手机"]):
            with self.subTest(categories=categories):
                self.assert_scope_rejected(item, {
                    "title": "不能保存的标题",
                    "content": {"blocks": [{"type": "text", "value": "不能保存的正文"}]},
                    "applicable_categories": categories,
                })

    def test_patch_business_change_cannot_enter_taken_over_scope(self):
        item = self.local_item(business_type="aggregated", categories=["手机"])
        self.assert_scope_rejected(item, {
            "business_type": "self_operated",
            "applicable_categories": ["手机"],
            "applicable_brands": [],
            "applicable_models": [],
        })

    def test_patch_origin_and_category_change_checks_final_origin(self):
        item = self.local_item()
        with patch(
            "app.routes.knowledge.require_local_scope",
            wraps=knowledge_routes.require_local_scope,
        ) as require_scope:
            self.assert_scope_rejected(item, {
                "knowledge_origin": "headquarters_standard",
                "applicable_categories": ["手机"],
            })
        require_scope.assert_called_once_with(self.db, {
            "knowledge_origin": "headquarters_standard",
            "business_type": "self_operated",
            "applicable_categories": ["手机"],
        })

    def test_patch_checks_business_type_after_category_reconciliation(self):
        self.db.add(FeishuKnowledgeSource(
            id="fss-aggregated-scope",
            name="洗衣机接管来源",
            business_type="aggregated",
            product_name="洗衣机",
            config={
                "enabled": True,
                "takeover_enabled": True,
                "formal_url": "https://mock.feishu.cn/wiki/washer-formal",
            },
            updated_by="tester",
        ))
        self.db.commit()
        item = self.local_item()
        with patch(
            "app.routes.knowledge.require_local_scope",
            wraps=knowledge_routes.require_local_scope,
        ) as require_scope:
            self.assert_scope_rejected(item, {
                "business_type": "self_operated",
                "applicable_categories": ["洗衣机"],
                "applicable_brands": [],
                "applicable_models": [],
            })
        require_scope.assert_called_once_with(self.db, {
            "knowledge_origin": "business_accumulation",
            "business_type": "aggregated",
            "applicable_categories": ["洗衣机"],
        })

    def test_patch_cannot_enter_the_shared_aggregated_pool(self):
        self.db.add(FeishuKnowledgeSource(
            id="fss-aggregated-pool", name="聚合回收统一来源",
            business_type="aggregated", product_name="聚合回收",
            config={"enabled": True, "takeover_enabled": True,
                    "formal_url": "https://mock.feishu.cn/wiki/aggregated-formal"},
            updated_by="tester",
        ))
        self.db.commit()
        item = self.local_item()
        self.assert_scope_rejected(item, {
            "business_type": "self_operated", "applicable_categories": ["洗衣机"],
            "applicable_brands": [], "applicable_models": [],
        })

    def test_unmanaged_title_patch_keeps_existing_scope(self):
        item = self.local_item()
        with patch(
            "app.routes.knowledge.require_local_scope",
            wraps=knowledge_routes.require_local_scope,
        ) as require_scope:
            response = self.client.patch(
                f"/api/v1/knowledge/{item.id}", json={"title": "正常修改标题"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        require_scope.assert_called_once_with(self.db, {
            "knowledge_origin": "business_accumulation",
            "business_type": "self_operated",
            "applicable_categories": ["平板"],
        })
        self.db.expire_all()
        saved = self.db.get(Knowledge, item.id)
        self.assertEqual(saved.title, "正常修改标题")
        self.assertEqual(saved.applicable_categories, ["平板"])
        self.assertEqual(saved.status, KnowledgeStatus.PUBLISHED)
        self.assertIsNone(saved.feishu_source_id)

    def test_unmanaged_category_and_origin_change_remains_available(self):
        item = self.local_item()
        response = self.client.patch(f"/api/v1/knowledge/{item.id}", json={
            "knowledge_origin": "headquarters_standard",
            "applicable_categories": ["耳机"],
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.db.expire_all()
        saved = self.db.get(Knowledge, item.id)
        self.assertEqual(saved.knowledge_origin, "headquarters_standard")
        self.assertEqual(saved.business_type, "self_operated")
        self.assertEqual(saved.applicable_categories, ["耳机"])
        self.assertEqual(saved.status, KnowledgeStatus.PUBLISHED)
        self.assertIsNone(saved.feishu_source_id)

    def test_aggregated_category_does_not_route_to_self_operated_source(self):
        item = self.local_item(business_type="aggregated")
        response = self.client.patch(f"/api/v1/knowledge/{item.id}", json={
            "business_type": "aggregated",
            "applicable_categories": ["手机"],
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.db.expire_all()
        saved = self.db.get(Knowledge, item.id)
        self.assertEqual(saved.business_type, "aggregated")
        self.assertEqual(saved.applicable_categories, ["手机"])
        self.assertEqual(saved.status, KnowledgeStatus.PUBLISHED)
        self.assertIsNone(saved.feishu_source_id)
