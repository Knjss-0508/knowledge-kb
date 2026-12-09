"""从现有 HTTP 入口验证统一流程，模型与 Embedding 明确使用测试桩。"""

import unittest
from unittest.mock import patch

from app.core.integration_auth import require_integration_key
from app.main import app
from app.models.feishu_knowledge import FeishuKnowledgeDraft, FeishuKnowledgeSource, FeishuSyncTask
from app.models.integration import IntegrationIngestion
from app.models.knowledge import Knowledge, KnowledgeStatus
from app.services.feishu_mock import get_mock_client
from backend.tests import test_feishu_flow_e2e as flow


class FeishuRouteTests(unittest.TestCase):
    def setUp(self):
        self.fixture = flow.FeishuFullFlowTests()
        self.fixture.setUp()
        self.client, self.db = self.fixture.client, self.fixture.db
        app.dependency_overrides[require_integration_key] = lambda: None
        result = self.client.put("/api/v1/feishu-knowledge/sources/new", json=flow.SOURCE_BODY)
        self.assertEqual(result.status_code, 200, result.text)
        self.source_id = result.json()["id"]
        self.source = self.db.get(FeishuKnowledgeSource, self.source_id)
        self.client.post("/api/v1/feishu-knowledge/mock:seed")
        self.client.post(f"/api/v1/feishu-knowledge/sources/{self.source_id}/sync")
        self.fixture.drain()
        result = self.client.post(f"/api/v1/feishu-knowledge/sources/{self.source_id}/verify")
        self.assertEqual(result.status_code, 200, result.text)

    def tearDown(self):
        self.fixture.tearDown()

    def test_source_fields_include_technical_columns_separately(self):
        response = self.client.get("/api/v1/feishu-knowledge/sources")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data.get("formal_tech_fields"), ["知识关联键"])
        self.assertEqual(data.get("draft_tech_fields"), ["知识关联键", "基准版本"])
        self.assertEqual(len(data["formal_fields"]), 16)
        self.assertEqual(len(data["draft_fields"]), 19)
        self.assertNotIn("知识关联键", data["formal_fields"])
        self.assertNotIn("基准版本", data["draft_fields"])

    def test_existing_source_can_only_add_archive_after_disabled_and_drained(self):
        endpoint = f"/api/v1/feishu-knowledge/sources/{self.source_id}"
        expanded = {**flow.SOURCE_BODY, "inactive_sheet": "已禁用"}
        result = self.client.put(endpoint, json=expanded)
        self.assertEqual(result.status_code, 409, result.text)
        disabled = {**flow.SOURCE_BODY, "enabled": False, "publish_enabled": False, "takeover_enabled": False}
        self.assertEqual(self.client.put(endpoint, json=disabled).status_code, 200)
        expanded = {**disabled, "inactive_sheet": "已禁用"}
        result = self.client.put(endpoint, json=expanded)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn("verified_at", result.json())
        self.assertNotIn("baseline_confirmed_at", result.json())
        self.assertNotIn("last_pull_complete", result.json())
        self.assertIn("标准内容", result.json()["formal_bindings"])
        self.assertEqual(self.db.query(Knowledge).filter_by(feishu_source_id=self.source_id).count(), 2)
        renamed = self.client.put(endpoint, json={**expanded, "inactive_sheet": "另一张表"})
        self.assertEqual(renamed.status_code, 409, renamed.text)
        removed = self.client.put(endpoint, json={**expanded, "inactive_sheet": ""})
        self.assertEqual(removed.status_code, 409, removed.text)
        verified = self.client.post(endpoint + "/verify")
        self.assertEqual(verified.status_code, 200, verified.text)
        self.assertEqual({s["name"] for s in verified.json()["formal_sheets"]},
                         {"标准内容", "已禁用"})
        self.assertFalse(verified.json()["write_verified"])
        enabled = {**expanded, "enabled": True}
        self.assertEqual(self.client.put(endpoint, json=enabled).status_code, 200)
        preview = self.client.get(endpoint + "/baseline")
        self.assertTrue(preview.json()["ready"], preview.text)
        result = self.client.post(endpoint + "/baseline", json={"digest": preview.json()["digest"]})
        self.assertEqual(result.status_code, 200, result.text)
        self.fixture.drain()
        self.db.refresh(self.source)
        self.assertEqual(self.source.config["baseline_status"], "complete")
        self.assertTrue(self.source.config["last_pull_complete"])

    def test_existing_source_expansion_rejects_inflight_task_without_losing_binding(self):
        endpoint = f"/api/v1/feishu-knowledge/sources/{self.source_id}"
        disabled = {**flow.SOURCE_BODY, "enabled": False, "publish_enabled": False}
        self.assertEqual(self.client.put(endpoint, json=disabled).status_code, 200)
        from app.services.feishu_tasks import enqueue_task
        enqueue_task(self.db, self.source_id, "pull", "in-flight-expansion")
        self.db.commit()
        result = self.client.put(endpoint, json={**disabled, "inactive_sheet": "已禁用"})
        self.assertEqual(result.status_code, 409, result.text)
        self.assertIn("在途", result.text)
        self.db.refresh(self.source)
        self.assertFalse(self.source.config.get("inactive_sheet"))
        self.assertTrue(self.source.config.get("verified_at"))

    def test_new_source_defaults_to_main_and_rejects_extra_business_destination(self):
        body = {k: v for k, v in flow.SOURCE_BODY.items() if k != "formal_sheet"}
        body.update(name="聚合回收", business_type="aggregated", product_name="聚合回收")
        rejected = self.client.put("/api/v1/feishu-knowledge/sources/new",
                                   json={**body, "nonstandard_sheet": "非标准内容"})
        self.assertEqual(rejected.status_code, 409, rejected.text)
        result = self.client.put("/api/v1/feishu-knowledge/sources/new", json=body)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["formal_sheet"], "知识库主表")
        self.assertFalse(result.json()["nonstandard_sheet"])
        fake = get_mock_client()
        token, sheet, _ = fake.resolve_wiki_sheet(flow.FORMAL_URL, "知识库主表")
        before = len(fake.books[(token, sheet)])
        seeded = self.client.post("/api/v1/feishu-knowledge/mock:seed",
                                   params={"source_id": result.json()["id"]})
        self.assertEqual(seeded.status_code, 200, seeded.text)
        self.assertEqual(seeded.json()["sheet_id"], sheet)
        self.assertEqual(len(fake.books[(token, sheet)]), before + 1)

    def test_existing_source_cannot_add_nonstandard_destination_even_when_disabled(self):
        endpoint = f"/api/v1/feishu-knowledge/sources/{self.source_id}"
        disabled = {**flow.SOURCE_BODY, "enabled": False, "publish_enabled": False}
        self.assertEqual(self.client.put(endpoint, json=disabled).status_code, 200)
        result = self.client.put(endpoint, json={**disabled, "nonstandard_sheet": "非标准内容"})
        self.assertEqual(result.status_code, 409, result.text)
        self.assertIn("统一写入", result.text)
        self.db.refresh(self.source)
        self.assertFalse(self.source.config.get("nonstandard_sheet"))

    def test_main_rename_preserves_same_physical_sheet_and_requires_new_baseline(self):
        endpoint = f"/api/v1/feishu-knowledge/sources/{self.source_id}"
        renamed = {**flow.SOURCE_BODY, "formal_sheet": "知识库主表"}
        self.assertEqual(self.client.put(endpoint, json=renamed).status_code, 409)
        disabled = {**flow.SOURCE_BODY, "enabled": False, "publish_enabled": False}
        self.assertEqual(self.client.put(endpoint, json=disabled).status_code, 200)
        renamed = {**disabled, "formal_sheet": "知识库主表"}
        wrong_sheet = self.client.put(endpoint, json=renamed)
        self.assertEqual(wrong_sheet.status_code, 409, wrong_sheet.text)
        self.assertIn("物理 Sheet", wrong_sheet.text)
        fake = get_mock_client()
        binding = self.source.config["formal_bindings"]["标准内容"]
        original = fake.resolve_wiki_sheet

        def resolve(url, name):
            if url == flow.FORMAL_URL and name == "知识库主表":
                return binding["token"], binding["sheet_id"], {}
            return original(url, name)

        item_ids = {item.id for item in self.db.query(Knowledge).all()}
        with patch.object(fake, "resolve_wiki_sheet", side_effect=resolve):
            result = self.client.put(endpoint, json=renamed)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["formal_bindings"]["知识库主表"], binding)
            self.assertNotIn("标准内容", result.json()["formal_bindings"])
            self.assertNotIn("verified_at", result.json())
            self.assertNotIn("baseline_status", result.json())
            verified = self.client.post(endpoint + "/verify")
            self.assertEqual(verified.status_code, 200, verified.text)
            enabled = {**renamed, "enabled": True}
            self.assertEqual(self.client.put(endpoint, json=enabled).status_code, 200)
            preview = self.client.get(endpoint + "/baseline")
            self.assertTrue(preview.json()["ready"], preview.text)
            result = self.client.post(endpoint + "/baseline", json={"digest": preview.json()["digest"]})
            self.assertEqual(result.status_code, 200, result.text)
            self.fixture.drain()
        self.db.refresh(self.source)
        self.assertEqual(self.source.config["baseline_status"], "complete")
        self.assertEqual({item.id for item in self.db.query(Knowledge).all()}, item_ids)
        self.assertTrue(all(item.feishu_metadata["formal_sheet"] == "知识库主表"
                            for item in self.db.query(Knowledge).all()))

    def test_main_rename_blocks_unfinished_publish_intent(self):
        endpoint = f"/api/v1/feishu-knowledge/sources/{self.source_id}"
        disabled = {**flow.SOURCE_BODY, "enabled": False, "publish_enabled": False}
        self.assertEqual(self.client.put(endpoint, json=disabled).status_code, 200)
        self.db.add(FeishuKnowledgeDraft(
            id="D-unfinished", source_id=self.source_id, correlation_key="K-unfinished",
            request_key="unfinished-rename", change_type="create", fields={},
            status="blocked_publish", created_by="tester",
            feishu_draft_ref={"publish_intent": {"formal_sheet": "标准内容", "approval_hash": "partial"}},
        ))
        self.db.commit()
        result = self.client.put(endpoint, json={**disabled, "formal_sheet": "知识库主表"})
        self.assertEqual(result.status_code, 409, result.text)
        self.assertIn("未完成的发布意图", result.text)
        self.db.refresh(self.source)
        self.assertEqual(self.source.config["formal_sheet"], "标准内容")
        self.assertIn("标准内容", self.source.config["formal_bindings"])

    def test_verified_empty_source_cannot_rename_and_replace_workbook_together(self):
        body = {**flow.SOURCE_BODY, "enabled": False, "publish_enabled": False,
                "formal_url": "https://mock.feishu.cn/wiki/empty-formal"}
        saved = self.client.put("/api/v1/feishu-knowledge/sources/new", json=body)
        self.assertEqual(saved.status_code, 200, saved.text)
        endpoint = f"/api/v1/feishu-knowledge/sources/{saved.json()['id']}"
        verified = self.client.post(endpoint + "/verify")
        self.assertEqual(verified.status_code, 200, verified.text)
        self.assertEqual(self.db.query(Knowledge).filter_by(feishu_source_id=saved.json()["id"]).count(), 0)
        result = self.client.put(endpoint, json={
            **body, "formal_sheet": "知识库主表", "formal_url": flow.FORMAL_URL,
        })
        self.assertEqual(result.status_code, 409, result.text)
        self.assertIn("不能同时更换", result.text)

    def test_legacy_binding_can_only_be_removed_after_rows_are_moved(self):
        endpoint = f"/api/v1/feishu-knowledge/sources/{self.source_id}"
        fake = get_mock_client()
        token, sheet, _ = fake.resolve_wiki_sheet(flow.FORMAL_URL, "非标准内容")
        self.source.config = {**self.source.config, "nonstandard_sheet": "非标准内容",
                              "formal_bindings": {**self.source.config["formal_bindings"],
                                                  "非标准内容": {"token": token, "sheet_id": sheet}}}
        legacy = {**flow.SOURCE_BODY, "nonstandard_sheet": "非标准内容",
                  "enabled": False, "publish_enabled": False}
        self.db.commit()
        self.assertEqual(self.client.put(endpoint, json=legacy).status_code, 200)
        row = fake._demo_formal_row()
        headers = fake.books[(token, sheet)][0]
        row[headers.index("主标题")] = "历史业务知识"
        row[headers.index("知识关联键")] = "K-legacy"
        fake.books[(token, sheet)].append(row)
        from app.services.feishu_sync import import_formal
        self.assertFalse(import_formal(self.db, self.source, client=fake)["errors"])
        self.db.commit()
        removed = {**legacy, "nonstandard_sheet": ""}
        result = self.client.put(endpoint, json=removed)
        self.assertEqual(result.status_code, 409, result.text)
        self.assertIn("仍有知识", result.text)
        moved = fake.books[(token, sheet)].pop()
        result = self.client.put(endpoint, json=removed)
        self.assertEqual(result.status_code, 409, result.text)
        self.assertIn("完整身份", result.text)
        main_binding = self.source.config["formal_bindings"]["标准内容"]
        fake.books[(main_binding["token"], main_binding["sheet_id"])].append(moved)
        result = self.client.put(endpoint, json=removed)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertFalse(result.json()["nonstandard_sheet"])
        self.assertNotIn("非标准内容", result.json()["formal_bindings"])
        self.assertNotIn("baseline_status", result.json())
        self.assertEqual(self.db.query(Knowledge).count(), 3)

    def test_aggregated_pool_is_one_source_for_all_categories(self):
        body = {**flow.SOURCE_BODY, "name": "聚合回收统一来源",
                "business_type": "aggregated", "product_name": "聚合回收"}
        result = self.client.put("/api/v1/feishu-knowledge/sources/new", json=body)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["product_name"], "聚合回收")
        self.assertEqual(self.db.query(FeishuKnowledgeSource).count(), 2)
        duplicate = self.client.put("/api/v1/feishu-knowledge/sources/new", json=body)
        self.assertEqual(duplicate.status_code, 409, duplicate.text)
        per_category = self.client.put("/api/v1/feishu-knowledge/sources/new",
                                       json={**body, "product_name": "洗衣机"})
        self.assertEqual(per_category.status_code, 422, per_category.text)

    def test_verify_formal_sheet_without_category_uses_source_without_writes(self):
        fake = get_mock_client()
        token, sheet, _ = fake.resolve_wiki_sheet(flow.FORMAL_URL, "标准内容")
        rows = fake.books[(token, sheet)]
        index = rows[0].index("适用类目")
        for row in rows:
            row.pop(index)
        before = [list(row) for row in rows]
        response = self.client.post(f"/api/v1/feishu-knowledge/sources/{self.source_id}/verify")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["read_verified"])
        self.assertFalse(response.json()["write_verified"])
        self.assertEqual(fake.books[(token, sheet)], before)

    def test_verify_both_category_sheets_without_category_columns(self):
        fake = get_mock_client()
        before = {}
        for url, title in [(flow.FORMAL_URL, "标准内容"), (flow.DRAFT_URL, "Sheet1")]:
            token, sheet, _ = fake.resolve_wiki_sheet(url, title)
            rows = fake.books[(token, sheet)]
            index = rows[0].index("适用类目")
            for row in rows:
                row.pop(index)
            before[(token, sheet)] = [list(row) for row in rows]
        response = self.client.post(f"/api/v1/feishu-knowledge/sources/{self.source_id}/verify")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["read_verified"])
        for key, values in before.items():
            self.assertEqual(fake.books[key], values)

    def test_replace_source_retains_old_binding_and_records(self):
        endpoint = f"/api/v1/feishu-knowledge/sources/{self.source_id}"
        replacement = {**flow.SOURCE_BODY, "name": "手机真实来源",
                       "formal_url": "https://example.feishu.cn/wiki/formal"}
        before = self.db.query(Knowledge).filter_by(feishu_source_id=self.source_id).count()
        self.assertGreater(before, 0)
        blocked = self.client.put(endpoint, json=replacement)
        self.assertEqual(blocked.status_code, 409)
        disabled = self.client.put(endpoint, json={**flow.SOURCE_BODY, "enabled": False, "publish_enabled": False})
        self.assertEqual(disabled.status_code, 200, disabled.text)
        created = self.client.put("/api/v1/feishu-knowledge/sources/new", json={**replacement, "publish_enabled": False})
        self.assertEqual(created.status_code, 200, created.text)
        self.assertNotEqual(created.json()["id"], self.source_id)
        self.assertEqual(self.db.query(Knowledge).filter_by(feishu_source_id=self.source_id).count(), before)
        self.db.refresh(self.source)
        self.assertEqual(self.source.config["formal_url"], flow.FORMAL_URL)

    def takeover(self):
        endpoint = f"/api/v1/feishu-knowledge/sources/{self.source_id}/baseline"
        preview = self.client.get(endpoint)
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertTrue(preview.json()["ready"], preview.text)
        self.assertEqual(self.client.post(endpoint, json={"digest": preview.json()["digest"]}).status_code, 200)
        self.fixture.drain()
        result = self.client.put(
            f"/api/v1/feishu-knowledge/sources/{self.source_id}",
            json={**flow.SOURCE_BODY, "takeover_enabled": True},
        )
        self.assertEqual(result.status_code, 200, result.text)

    def candidate(self):
        return {
            "event_id": "route-event", "idempotency_key": "route-request",
            "source": {"system": "answer-hub-test", "conversation_id": "route-conversation"},
            "processing": {"summary_version": "v1", "label_model": "test",
                           "plugin_name": "test", "plugin_version": "v1"},
            "selection": {"eligible": True, "confidence": 0.99},
            "knowledge": {
                "title": "HTTP 入口新业务知识", "content": "这是一个新业务条件对应的完整说明。",
                "recommended_reply": "按该条件处理。", "evidence_excerpt": "来源答疑已经说明该业务条件。",
                "knowledge_origin": "business_accumulation", "business_type": "self_operated",
                "category_id": "cat-qc-standard", "applicable_categories": ["手机"],
            },
            "model_review": {
                "knowledge_value": "worthy", "suggested_action": "submit_for_human_review",
                "confidence": 0.99, "evidence_sufficiency": "sufficient", "error_type": "none",
            },
        }

    def test_takeover_requires_complete_baseline_and_digest_rejects_changes(self):
        endpoint = f"/api/v1/feishu-knowledge/sources/{self.source_id}"
        response = self.client.put(endpoint, json={**flow.SOURCE_BODY, "takeover_enabled": True})
        self.assertEqual(response.status_code, 409)
        preview = self.client.get(endpoint + "/baseline").json()
        self.source.config = {**self.source.config, "draft_sheet": "改过的工作表"}
        self.db.commit()
        response = self.client.post(endpoint + "/baseline", json={"digest": preview["digest"]})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.db.query(FeishuSyncTask).filter_by(task_type="baseline").count(), 0)

    def test_takeover_rechecks_new_effective_records_after_baseline_completed(self):
        self.takeover()
        endpoint = f"/api/v1/feishu-knowledge/sources/{self.source_id}"
        self.assertEqual(self.client.put(endpoint, json=flow.SOURCE_BODY).status_code, 200)
        late = Knowledge(
            id="A-late", title="初始化完成后新增", content={"blocks": [{"type": "text", "value": "有效正文"}]},
            category_id="cat-qc-standard", knowledge_origin="business_accumulation",
            business_type="self_operated", applicable_categories=["手机"],
            status=KnowledgeStatus.PUBLISHED, created_by="tester",
        )
        self.db.add(late)
        self.db.commit()
        response = self.client.put(endpoint, json={**flow.SOURCE_BODY, "takeover_enabled": True})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("重新预览", response.text)
        self.db.refresh(self.source)
        self.assertFalse(self.source.config["takeover_enabled"])
        self.assertIsNone(self.db.get(Knowledge, late.id).feishu_source_id)

    def test_takeover_rechecks_current_index_and_complete_pull(self):
        self.takeover()
        endpoint = f"/api/v1/feishu-knowledge/sources/{self.source_id}"
        self.assertEqual(self.client.put(endpoint, json=flow.SOURCE_BODY).status_code, 200)
        self.source.config = {**self.source.config, "last_pull_complete": False}
        self.db.commit()
        response = self.client.put(endpoint, json={**flow.SOURCE_BODY, "takeover_enabled": True})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("完整回流", response.text)
        self.source.config = {**self.source.config, "last_pull_complete": True}
        from app.models.knowledge import KnowledgeVectorTask
        self.db.query(KnowledgeVectorTask).update({"status": "queued"})
        self.db.commit()
        response = self.client.put(endpoint, json={**flow.SOURCE_BODY, "takeover_enabled": True})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("索引", response.text)

    def test_legacy_direct_ingestion_routes_to_feishu_once_without_local_review(self):
        self.takeover()
        before = self.db.query(Knowledge).count()
        endpoint = "/api/v1/integration/knowledge-candidates:batch"
        response = self.client.post(endpoint, json={"items": [self.candidate()]})
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["results"][0]["error_code"], "FEISHU_ROUTED")
        again = self.client.post(endpoint, json={"items": [self.candidate()]})
        self.assertEqual(again.status_code, 202, again.text)
        with patch("app.services.feishu_matching._compare", return_value={
            "relation": "new", "matched_ids": [], "reason": "新增业务条件",
        }):
            self.fixture.drain()
        self.assertEqual(self.db.query(Knowledge).count(), before)
        self.assertEqual(self.db.query(Knowledge).filter_by(status=KnowledgeStatus.REVIEW).count(), 0)
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 1)
        ingestion = self.db.query(IntegrationIngestion).one()
        self.assertIsNone(ingestion.knowledge_id)
        draft = self.db.query(FeishuKnowledgeDraft).one()
        self.assertEqual(draft.status, "awaiting_review")
        old = self.client.post("/api/v1/integration/candidate-reviews:batch-submit",
                               json={"ingestion_ids": [ingestion.id]})
        self.assertEqual(old.status_code, 200, old.text)
        self.assertEqual(old.json()["results"][0]["error_code"], "FEISHU_ROUTED")
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 1)

    def test_old_manual_candidate_cannot_bypass_takeover(self):
        self.takeover()
        result = self.client.post("/api/v1/knowledge/candidates", json={
            k: v for k, v in self.candidate()["knowledge"].items()
            if k not in {"recommended_reply", "evidence_excerpt"}
        })
        self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(result.json()["detail"]["code"], "FEISHU_SCOPE_MANAGED")

    def test_pending_transfer_keeps_id_and_has_only_feishu_approval(self):
        item = Knowledge(id="A-pending", title="历史待审核知识",
                         content={"blocks": [{"type": "text", "value": "原待审核正文"}]},
                         category_id="cat-qc-standard", knowledge_origin="business_accumulation",
                         business_type="self_operated", applicable_categories=["手机"],
                         status=KnowledgeStatus.REVIEW, created_by="tester")
        self.db.add(item)
        self.db.commit()
        endpoint = f"/api/v1/feishu-knowledge/sources/{self.source_id}/pending:transfer"
        first = self.client.post(endpoint, json={"knowledge_ids": [item.id]})
        self.assertEqual(first.status_code, 200, first.text)
        second = self.client.post(endpoint, json={"knowledge_ids": [item.id]})
        self.assertEqual(first.json()["draft_ids"], second.json()["draft_ids"])
        self.fixture.drain()
        draft_id = first.json()["draft_ids"][0]
        self.assertEqual(self.db.get(Knowledge, item.id).status, KnowledgeStatus.REVIEW)
        edit = self.client.post(f"/api/v1/knowledge/{item.id}/approve", json={})
        self.assertEqual(edit.status_code, 409, edit.text)
        before = self.db.query(Knowledge).count()
        approved = self.client.post(f"/api/v1/feishu-knowledge/drafts/{draft_id}/mock-approve")
        self.assertEqual(approved.status_code, 200, approved.text)
        self.fixture.drain()
        self.assertEqual(self.db.query(Knowledge).count(), before)
        item = self.db.get(Knowledge, "A-pending")
        self.assertEqual(item.status, KnowledgeStatus.PUBLISHED)
        self.assertEqual(item.feishu_source_id, self.source_id)
        self.assertNotIn("pending_transfer_draft_id", item.feishu_metadata)
        self.assertEqual(self.db.get(FeishuKnowledgeDraft, draft_id).status, "synced")

    def test_offline_snapshot_cannot_write(self):
        response = self.client.post(
            f"/api/v1/feishu-knowledge/sources/{self.source_id}/snapshot",
            data={"confirmed_digest": "a" * 64},
            files={"file": ("snapshot.xlsx", b"unused", "application/octet-stream")},
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["code"], "FEISHU_SNAPSHOT_READ_ONLY")

    def test_takeover_routes_old_backlog_and_blocks_local_human_edits(self):
        queued = self.client.post("/api/v1/integration/knowledge-review-candidates:batch",
                                  json={"items": [self.candidate()]})
        self.assertEqual(queued.status_code, 202, queued.text)
        ingestion = self.db.query(IntegrationIngestion).one()
        self.assertFalse(ingestion.status.startswith("feishu_"))
        self.takeover()
        self.db.refresh(ingestion)
        self.assertEqual(ingestion.status, "feishu_matching")
        result = self.client.patch(f"/api/v1/integration/candidate-reviews/{ingestion.id}",
                                   json={"knowledge_value": "worthy"})
        self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(result.json()["detail"]["code"], "FEISHU_CANDIDATE_MANAGED")
        batch = self.client.post("/api/v1/integration/candidate-reviews:batch-annotate",
                                 json={"ingestion_ids": [ingestion.id], "knowledge_value": "worthy"})
        self.assertEqual(batch.status_code, 200, batch.text)
        self.assertEqual(batch.json()["results"][0]["error_code"], "FEISHU_CANDIDATE_MANAGED")
