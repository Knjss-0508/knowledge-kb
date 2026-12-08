"""统一维护的遗漏场景：运行实际服务路径，不把 Mock 当作真实飞书验收。"""

from pathlib import Path
import unittest
from unittest.mock import patch

from app.models.feishu_knowledge import FeishuKnowledgeDraft, FeishuKnowledgeSource, FeishuKnowledgeLink
from app.models.knowledge import Knowledge, KnowledgeMedia
from app.services import feishu_sync as sync
from app.services.feishu_matching import match_ingestion, queue_ingestion
from app.services.feishu_sheet import DRAFT_HEADERS, DRAFT_TECH_HEADERS, parse_draft_rows
from app.services.knowledge_governance import knowledge_version, require_local_scope
from fastapi import HTTPException
from backend.tests import test_feishu_workflow as workflow


class FeishuCompletionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = workflow.FeishuWorkflowTests()
        self.fixture.setUp()
        self.db, self.source, self.fake = self.fixture.db, self.fixture.source, self.fixture.fake

    def tearDown(self):
        self.fixture.tearDown()

    def manual(self, **overrides):
        fields = {
            "主标题": "飞书人工新建知识", "知识内容": "人工维护的业务内容",
            "知识分类": "质检标准", "知识来源": "业务沉淀", "变更类型": "新增",
            "适用范围": "通用", "适用类目": "手机", "使用对象": "答疑",
            "草稿状态": "待审核",
        }
        fields.update(overrides)
        headers = [*DRAFT_HEADERS, *DRAFT_TECH_HEADERS]
        self.fake.seed(("draft-token", "draft-sheet"), [headers, [fields.get(h, "") for h in headers]])

    def test_manual_draft_registered_with_readback_and_approval_roundtrip(self):
        self.manual()
        result = sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        self.assertEqual(result["counts"]["registered"], 1)
        draft = self.db.query(FeishuKnowledgeDraft).one()
        row = parse_draft_rows(self.fake.rows(("draft-token", "draft-sheet")))[0]
        self.assertEqual(row["草稿ID"], draft.id)
        self.assertEqual(row["知识关联键"], draft.correlation_key)
        self.assertEqual(draft.status, "awaiting_review")
        sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 1)
        rows = self.fake.rows(("draft-token", "draft-sheet"))
        rows[1][rows[0].index("草稿状态")] = "已审核"
        self.fake.seed(("draft-token", "draft-sheet"), rows)
        result = sync.poll_reviews(self.db, self.source, client=self.fake)
        self.assertEqual(result["counts"]["published"], 1)
        self.assertEqual(self.db.query(Knowledge).filter_by(feishu_record_key=draft.correlation_key).one().title, "飞书人工新建知识")

    def test_auto_identity_changes_require_human_reapproval(self):
        self.manual(草稿状态="已审核")
        result = sync.poll_reviews(self.db, self.source, client=self.fake)
        self.assertEqual(result["counts"]["published"], 0)
        row = parse_draft_rows(self.fake.rows(("draft-token", "draft-sheet")))[0]
        self.assertEqual(row["草稿状态"], "待审核")
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).one().status, "awaiting_review")

    def test_supplement_extends_original_rule_with_original_identity_and_full_body(self):
        self.fixture.import_formal()
        target = self.db.query(Knowledge).one()
        candidate = self.fixture.candidate()
        original_version = knowledge_version(target)
        merged = "机型即设备官方名称。核验时查看型号名称、验机工具与实物配置；不一致时不支持回收。"
        with patch("app.services.feishu_matching._compare", return_value={
            "relation": "supplement", "matched_ids": [target.id], "target_id": target.id,
            "reason": "原知识只有基础定义，候选补齐同一核验项的操作步骤。",
            "merged_content": merged, "merged_reply": "请按完整核验步骤处理。",
        }):
            match_ingestion(self.db, self.source, candidate.id)
        draft = self.db.query(FeishuKnowledgeDraft).one()
        self.assertEqual(draft.target_knowledge_id, target.id)
        self.assertEqual(draft.correlation_key, target.feishu_record_key)
        self.assertEqual(draft.base_version, original_version)
        self.assertEqual(draft.fields["知识内容"], merged)
        self.assertEqual(self.db.query(Knowledge).count(), 1)

    def test_manual_registration_recovers_lost_write_response(self):
        self.manual()
        original = self.fake.write_range
        def lose(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("写入成功后响应丢失")
        with patch.object(self.fake, "write_range", side_effect=lose):
            sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 1)
        self.assertEqual(len(parse_draft_rows(self.fake.rows(("draft-token", "draft-sheet")))), 1)

    def test_duplicate_unregistered_rows_are_blocked_without_writing(self):
        self.manual()
        rows = self.fake.rows(("draft-token", "draft-sheet"))
        rows.append(list(rows[1]))
        self.fake.seed(("draft-token", "draft-sheet"), rows)
        result = sync.poll_reviews(self.db, self.source, client=self.fake)
        self.assertEqual(result["counts"]["blocked"], 2)
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 0)
        self.assertEqual(self.fake.write_calls, [])

    def test_blank_change_type_recovers_after_its_default_write_response_is_lost(self):
        self.manual(变更类型="")
        original = self.fake.write_range
        def lose_default(*args, **kwargs):
            original(*args, **kwargs)
            if args[-1] == [["新增"]]:
                raise RuntimeError("默认类型已写入，响应丢失")
        with patch.object(self.fake, "write_range", side_effect=lose_default):
            first = sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        self.assertEqual(first["counts"]["blocked"], 1)
        result = sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        self.assertEqual(result["counts"]["registered"], 1)
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 1)
        self.assertFalse(self.db.query(FeishuKnowledgeDraft).one().feishu_draft_ref["manual_registration_pending"])

    def test_multiple_revision_targets_keep_all_proposals_for_feishu_resolution(self):
        self.fixture.import_formal()
        original = self.db.query(Knowledge).one()
        for number in range(12):
            self.db.add(Knowledge(
                id=f"A-multi-{number:02d}", title=f"相关知识 {number}", content=original.content,
                category_id=original.category_id, knowledge_origin=original.knowledge_origin,
                business_type=original.business_type, status=original.status,
                applicable_categories=["手机"], created_by="tester",
                feishu_source_id=self.source.id, feishu_record_key=f"multi-{number}",
                feishu_metadata=original.feishu_metadata,
            ))
        item = self.fixture.candidate()
        def propose(knowledge, rows):
            return {"relation": "update", "matched_ids": [rows[0]["id"]], "target_id": rows[0]["id"],
                    "reason": "需补充 " + rows[0]["id"], "merged_content": "完整合并正文"}
        with patch("app.services.feishu_matching._compare", side_effect=propose):
            match_ingestion(self.db, self.source, item.id)
        draft = self.db.query(FeishuKnowledgeDraft).one()
        comparison = item.review_metadata["feishu"]["comparison"]
        self.assertEqual(len(comparison), 2)
        self.assertIsNone(draft.target_knowledge_id)
        for result in comparison:
            self.assertIn(result["target_id"], draft.fields["原文快照"])
            self.assertIn(result["reason"], draft.fields["差异及处理说明"])
        self.assertIn("人工裁决", draft.fields["差异及处理说明"])

    def test_manual_update_uses_key_and_preserves_original_id(self):
        self.fixture.import_formal()
        target = self.db.query(Knowledge).one()
        self.manual(变更类型="修改", 知识关联键=target.feishu_record_key, 基准版本=knowledge_version(target))
        sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        draft = self.db.query(FeishuKnowledgeDraft).one()
        self.assertEqual(draft.target_knowledge_id, target.id)

    def test_cross_source_update_routes_to_owner_draft_box(self):
        self.fixture.import_formal()
        target = self.db.query(Knowledge).one()
        owner = FeishuKnowledgeSource(
            id="fs-owner", name="共享知识所有者", business_type=self.source.business_type,
            product_name="平板", updated_by="tester", config={
                **self.source.config, "enabled": True, "baseline_confirmed_at": "test",
                "last_pull_complete": True,
            },
        )
        self.db.add(owner)
        target.feishu_source_id = owner.id
        target.applicable_categories = ["手机", "平板"]
        item = self.fixture.candidate()
        with patch("app.services.feishu_matching._compare", return_value={
            "relation": "update", "matched_ids": [target.id], "target_id": target.id,
            "reason": "共享知识新增处理条件", "merged_content": "保留原知识并增加条件",
        }):
            match_ingestion(self.db, self.source, item.id)
        draft = self.db.query(FeishuKnowledgeDraft).one()
        self.assertEqual(draft.source_id, owner.id)
        self.assertEqual(draft.target_knowledge_id, target.id)

    def test_missing_category_cannot_bypass_feishu_takeover(self):
        item = self.fixture.candidate()
        payload = dict(item.candidate_payload)
        payload["knowledge"] = {**payload["knowledge"], "applicable_categories": []}
        item.candidate_payload = payload
        self.assertTrue(queue_ingestion(self.db, item))
        self.assertEqual(item.review_metadata["feishu"]["status"], "scope_hold")
        with self.assertRaises(HTTPException):
            require_local_scope(self.db, payload["knowledge"])

    def test_standard_dispute_reaches_feishu_but_evidence_risk_still_blocks(self):
        self.fixture.import_formal()
        target = self.db.query(Knowledge).one()
        item = self.fixture.candidate()
        item.candidate_payload = {
            **item.candidate_payload,
            "model_review": {**item.candidate_payload["model_review"],
                             "standard_consistency": "inconsistent", "risk_flags": ["standard_conflict"]},
        }
        with patch("app.services.feishu_matching._compare", return_value={
            "relation": "conflict", "matched_ids": [target.id], "reason": "业务证据与总部标准冲突",
        }):
            match_ingestion(self.db, self.source, item.id)
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 1)
        self.assertIn("争议", self.db.query(FeishuKnowledgeDraft).one().fields["差异及处理说明"])

    def test_local_media_exports_stable_links_and_returns_without_losing_identity(self):
        self.fixture.import_formal()
        target = self.db.query(Knowledge).one()
        target.content = {"blocks": [{"type": "image", "media_id": "media-local", "alt": "原图说明"}]}
        self.db.add(KnowledgeMedia(
            id="media-local", knowledge_id=target.id, media_type="image", filename="local.png",
            original_name="local.png", file_path="local.png", mime_type="image/png",
        ))
        self.db.flush()
        from app.services.feishu_media import export_content, restore_media
        from app.core.config import settings
        with patch.object(settings, "FEISHU_MEDIA_BASE_URL", "https://kb.example.com"):
            text = export_content(self.db, target.content, knowledge_id=target.id)
            self.assertIn("[img:https://kb.example.com/uploads/local.png]", text)
            restored = restore_media(self.db, sync._content_from_text(text), target)
            self.assertEqual(restored["blocks"][0]["media_id"], "media-local")
            self.assertEqual(restored["blocks"][0]["alt"], "原图说明")

    def test_cdn_media_import_and_export_without_local_media_base_url(self):
        from app.core.config import settings
        from app.services.feishu_media import export_content

        image_url = "https://cdn.example.com/photos/check.png?version=2"
        video_url = "https://cdn.example.com/videos/check.mp4"
        text = f"检查示例\n[img:{image_url}]\n操作视频\n[video:{video_url}]"
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        rows[1][rows[0].index("知识内容")] = text
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        with patch.object(settings, "FEISHU_MEDIA_BASE_URL", ""):
            result = self.fixture.import_formal()
            self.assertEqual(result["errors"], [])
            item = self.db.query(Knowledge).one()
            media = [b for b in item.content["blocks"] if b["type"] in {"image", "video"}]
            self.assertEqual([b["type"] for b in media], ["image", "video"])
            self.assertEqual([b["external_url"] for b in media], [image_url, video_url])
            exported = export_content(self.db, item.content, knowledge_id=item.id)
            self.assertIn(f"[img:{image_url}]", exported)
            self.assertIn(f"[video:{video_url}]", exported)
            self.assertEqual(self.db.query(KnowledgeMedia).count(), 0)

    def test_evidence_conflict_does_not_get_waived_as_standard_dispute(self):
        self.fixture.import_formal()
        item = self.fixture.candidate()
        item.candidate_payload = {
            **item.candidate_payload,
            "model_review": {**item.candidate_payload["model_review"], "standard_consistency": "inconsistent",
                             "content_consistency": "inconsistent", "evidence_sufficiency": "insufficient"},
        }
        with patch("app.services.feishu_matching._compare") as compare:
            match_ingestion(self.db, self.source, item.id)
        compare.assert_not_called()
        self.assertEqual(item.status, "feishu_quality_hold")
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 0)

    def test_revision_for_standard_only_can_be_sent_as_dispute(self):
        self.fixture.import_formal()
        target = self.db.query(Knowledge).one()
        item = self.fixture.candidate()
        item.candidate_payload = {
            **item.candidate_payload,
            "model_review": {**item.candidate_payload["model_review"], "standard_consistency": "inconsistent",
                             "content_consistency": "consistent", "suggested_action": "return_for_revision"},
        }
        with patch("app.services.feishu_matching._compare", return_value={
            "relation": "conflict", "matched_ids": [target.id], "reason": "来源证据充分，但与旧标准不一致",
        }):
            match_ingestion(self.db, self.source, item.id)
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 1)

    def test_deleted_formal_row_stops_retrieval_and_return_reuses_id(self):
        self.fixture.import_formal()
        target = self.db.query(Knowledge).one()
        original_id = target.id
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        self.fake.seed(("formal-token", "formal-sheet"), rows[:1])
        result = self.fixture.import_formal()
        self.assertEqual(result["counts"]["missing"], 1)
        self.assertEqual(target.status.value, "deprecated")
        self.assertTrue(target.feishu_metadata["remote_missing"])
        self.assertEqual(self.db.query(FeishuKnowledgeLink).one().status, "missing_formal")
        self.assertFalse(self.source.config["last_pull_complete"])
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        self.fixture.import_formal()
        self.assertEqual(self.db.query(Knowledge).one().id, original_id)
        self.assertEqual(target.status.value, "published")
        self.assertFalse(target.feishu_metadata["remote_missing"])
        self.assertEqual(self.db.query(FeishuKnowledgeLink).one().status, "active")

    def test_returned_draft_is_not_published_and_can_be_reapproved(self):
        draft = self.fixture.safety.create()
        sync.deliver_draft(self.db, draft, client=self.fake)
        rows = self.fake.rows(("draft-token", "draft-sheet"))
        rows[1][rows[0].index("草稿状态")] = "已退回"
        rows[1][rows[0].index("审核意见")] = "请修订"
        self.fake.seed(("draft-token", "draft-sheet"), rows)
        sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        self.assertEqual(draft.status, "rejected")
        self.assertIsNone(draft.approval_snapshot)
        rows[1][rows[0].index("草稿状态")] = "已审核"
        self.fake.seed(("draft-token", "draft-sheet"), rows)
        result = sync.poll_reviews(self.db, self.source, client=self.fake)
        self.assertEqual(result["counts"]["published"], 1)

    def test_deleted_approved_draft_is_reported_and_not_published(self):
        draft = self.fixture.safety.create()
        sync.deliver_draft(self.db, draft, client=self.fake)
        rows = self.fake.rows(("draft-token", "draft-sheet"))
        rows[1][rows[0].index("草稿状态")] = "已审核"
        self.fake.seed(("draft-token", "draft-sheet"), rows)
        sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        self.fake.seed(("draft-token", "draft-sheet"), rows[:1])
        sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        self.assertEqual(draft.status, "blocked_missing_draft")
        self.assertIsNone(draft.approval_snapshot)

    def test_manual_update_never_infers_target_from_title(self):
        self.fixture.import_formal()
        self.manual(变更类型="修改")
        result = sync.poll_reviews(self.db, self.source, client=self.fake)
        self.assertEqual(result["counts"]["blocked"], 1)
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 0)

    def test_baseline_media_links_roundtrip_keeps_original_local_asset(self):
        self.fixture.import_formal()
        target = self.db.query(Knowledge).one()
        target.feishu_source_id, target.feishu_record_key = None, None
        target.feishu_metadata, target.source_fields = {}, {}
        target.content = {"blocks": [{"type": "image", "media_id": "local.png", "caption": "保留说明"}]}
        self.db.add(KnowledgeMedia(
            id="media-baseline", knowledge_id=target.id, media_type="image", filename="local.png",
            original_name="local.png", file_path="local.png", mime_type="image/png",
        ))
        self.db.flush()
        from app.services.feishu_baseline import preview_baseline, apply_baseline
        from app.core.config import settings
        raw = self.fake.rows(("formal-token", "formal-sheet"))
        self.fake.seed(("formal-token", "formal-sheet"), raw[:1])
        with patch.object(settings, "FEISHU_MEDIA_BASE_URL", "https://kb.example.com"):
            plan = preview_baseline(self.db, self.source, client=self.fake)
            self.assertTrue(plan["ready"], plan["blockers"])
            apply_baseline(self.db, self.source, {"manifest": plan, "digest": plan["digest"], "actor": "tester"}, client=self.fake)
        self.assertEqual(self.db.query(Knowledge).count(), 1)
        self.assertEqual(target.content["blocks"][0]["media_id"], "local.png")
        self.assertEqual(target.content["blocks"][0]["caption"], "保留说明")


def test_gui_revision04_keeps_native_workspace_and_sidebar_flow():
    text = (Path(__file__).resolve().parents[2] / "frontend/index.html").read_text(encoding="utf-8")
    page = text.split('<div class="mn', 1)[1]
    knowledge = page.split('v-if="view===\'knowledge\'"', 1)[1].split('v-if="view===\'feishuDrafts\'"', 1)[0]
    assert "知识工作区" in knowledge
    assert "飞书来源：" not in knowledge
    assert 'margin-left:auto">飞书统一知识库' not in knowledge
    assert 'title="草稿跟踪"' in text
    assert 'title="同步记录"' in text
    assert 'title="飞书知识库接入"' in text


class FeishuCompletionRouteTests(unittest.TestCase):
    def setUp(self):
        from backend.tests.test_feishu_routes import FeishuRouteTests
        self.fixture = FeishuRouteTests()
        self.fixture.setUp()
        self.client, self.db = self.fixture.client, self.fixture.db

    def tearDown(self):
        self.fixture.tearDown()

    def test_summary_is_full_count_not_current_page_length(self):
        from app.models.feishu_knowledge import FeishuSyncTask
        from app.services.feishu_tasks import enqueue_task
        for number in range(55):
            task = enqueue_task(self.db, self.fixture.source_id, "poll", "pagination-" + str(number))
            task.status = "failed" if number < 3 else "success"
            task.attempt_count = 1
            task.last_error = "测试错误" if number < 3 else ""
        self.db.commit()
        summary = self.client.get("/api/v1/feishu-knowledge/summary").json()
        self.assertEqual(summary["task_errors"], 3)
        endpoint = f"/api/v1/feishu-knowledge/sources/{self.fixture.source_id}/tasks"
        first = self.client.get(endpoint + "?limit=20&page=1").json()
        second = self.client.get(endpoint + "?limit=20&page=2").json()
        self.assertGreaterEqual(first["total"], 55)
        self.assertEqual(len(first["items"]), 20)
        self.assertFalse({i["id"] for i in first["items"]} & {i["id"] for i in second["items"]})
        failures = self.client.get(endpoint + "?task_status=failed").json()
        self.assertEqual(failures["total"], 3)

    def test_formal_only_excludes_local_review_and_draft(self):
        from app.models.knowledge import KnowledgeStatus
        for status in [KnowledgeStatus.DRAFT, KnowledgeStatus.REVIEW]:
            self.db.add(Knowledge(
                id="A-" + status.value, title="本地未审批记录", status=status, knowledge_origin="business_accumulation",
                business_type="self_operated", category_id="cat-qc-standard", created_by="tester",
                content={"blocks": [{"type": "text", "value": "正文"}]},
            ))
        self.db.commit()
        response = self.client.get("/api/v1/knowledge?formal_only=true")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(all(row["status"] in {"published", "deprecated"} for row in response.json()))
        self.assertEqual(int(response.headers["X-Total-Count"]), self.client.get("/api/v1/feishu-knowledge/summary").json()["formal_total"])

    def test_poll_registration_errors_are_visible_in_run_history(self):
        from app.services.feishu_mock import get_mock_client
        from app.services.feishu_tasks import enqueue_task, execute_task
        from app.services.feishu_sync import _draft_sheet, _read_rows
        source = self.fixture.source
        client = get_mock_client()
        token, sheet, _ = _draft_sheet(client, source)
        raw = _read_rows(client, token, sheet)
        fields = {"主标题": "缺少目标的人工修订", "变更类型": "修改", "草稿状态": "待审核"}
        client.append_row(token, sheet, [fields.get(h, "") for h in raw[0]])
        task = enqueue_task(self.db, source.id, "poll", "registration-errors")
        execute_task(self.db, task, client=client)
        self.db.commit()
        runs = self.client.get(f"/api/v1/feishu-knowledge/sources/{source.id}/runs").json()
        partial = [row for row in runs["items"] if row["mode"] == "poll_reviews" and row["status"] == "partial"]
        self.assertTrue(partial)
        self.assertIn("关联键", partial[0]["error_summary"])
