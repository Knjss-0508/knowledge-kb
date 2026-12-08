"""统一接管、任务恢复、全量匹配与循环计划的行为回归。"""

import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from backend.tests.test_feishu_safety import FeishuSafetyTests
from app.models.feishu_knowledge import FeishuKnowledgeDraft, FeishuSyncTask
from app.models.integration import IntegrationIngestion
from app.models.knowledge import Knowledge, KnowledgeStatus, KnowledgeVectorTask
from app.services import feishu_sync as sync
from app.services.feishu_tasks import enqueue_task, process_next_task
from app.services.feishu_baseline import preview_baseline, apply_baseline
from app.services.feishu_matching import match_ingestion, queue_ingestion
from app.services.feishu_schedule import next_run
from app.services.knowledge_governance import answer_visible_clause, require_local_knowledge
from app.services.feishu_sheet import parse_formal_rows, encode_scope, decode_scope
from fastapi import HTTPException


class FeishuWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.safety = FeishuSafetyTests()
        self.safety.setUp()
        self.db, self.source, self.fake = self.safety.db, self.safety.source, self.safety.fake
        self.source.config = {**self.source.config, "enabled": True, "publish_enabled": True}

    def tearDown(self):
        self.safety.tearDown()

    def import_formal(self):
        return sync.import_formal(self.db, self.source, client=self.fake, actor="tester")

    def candidate(self):
        item = IntegrationIngestion(
            id="ing-test", event_id="evt-test", idempotency_key="request-test", source_system="answer-hub",
            source_conversation_id="conversation", status="candidate_pending", review_status="pending",
            candidate_payload={"knowledge": {
                "title": "新增业务知识", "content": {"blocks": [{"type": "text", "value": "候选正文"}]},
                "recommended_reply": "建议回复", "evidence_excerpt": "业务来源证据",
                "knowledge_origin": "business_accumulation", "business_type": "self_operated",
                "category_id": "cat-qc-standard", "applicable_categories": ["手机"],
            }, "selection": {"upstream_eligible": True}, "model_review": {
                "knowledge_value": "worthy", "suggested_action": "submit_for_human_review",
                "confidence": 1, "evidence_sufficiency": "sufficient", "error_type": "none",
            }},
            review_metadata={"model_annotation": {"status": "completed", "draft_version": 1}},
        )
        self.db.add(item)
        self.source.config = {**self.source.config, "takeover_enabled": True,
                              "baseline_confirmed_at": "test", "last_pull_complete": True}
        self.db.flush()
        return item

    def test_assign_key_response_loss_does_not_duplicate_middle_record(self):
        original = self.fake.write_range
        def lose_response(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("模拟补键成功后响应丢失")
        with patch.object(self.fake, "write_range", side_effect=lose_response):
            self.assertEqual(self.import_formal()["counts"]["blocked"], 1)
        self.assertEqual(self.db.query(Knowledge).count(), 0)
        self.assertEqual(self.import_formal()["counts"]["created"], 1)
        self.assertEqual(self.import_formal()["counts"]["unchanged"], 1)
        self.assertEqual(self.db.query(Knowledge).count(), 1)

    def test_delivery_response_loss_reuses_same_remote_draft(self):
        draft = self.safety.create()
        original = self.fake.append_row
        def lose(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("模拟投递成功后响应丢失")
        with patch.object(self.fake, "append_row", side_effect=lose):
            with self.assertRaises(RuntimeError):
                sync.deliver_draft(self.db, draft, client=self.fake)
        sync.deliver_draft(self.db, draft, client=self.fake)
        self.assertEqual(len(self.fake.rows(("draft-token", "draft-sheet"))), 2)

    def test_backfill_uses_relocated_key_after_sort(self):
        self.import_formal()
        item = self.db.query(Knowledge).one()
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        other = list(rows[1])
        other[0], other[1], other[-1] = "BXS-other", "A-other", "K-other"
        rows[1][1] = ""
        self.fake.seed(("formal-token", "formal-sheet"), [rows[0], other, rows[1]])
        from app.services.feishu_tasks import _backfill
        task = self.db.query(FeishuSyncTask).filter_by(task_type="backfill").one()
        _backfill(self.db, self.source, task, self.fake)
        after = parse_formal_rows(self.fake.rows(("formal-token", "formal-sheet")))
        self.assertEqual(after[0]["答疑中台知识ID"], "A-other")
        self.assertEqual(after[1]["答疑中台知识ID"], item.id)
        self.assertEqual(after[0]["百晓生知识ID"], "BXS-other")

    def test_audience_filter_hides_baixiaosheng_only(self):
        self.import_formal()
        item = self.db.query(Knowledge).one()
        item.feishu_metadata = {**item.feishu_metadata, "audience": "baixiaosheng"}
        self.db.flush()
        self.assertEqual(self.db.query(Knowledge).filter(answer_visible_clause()).count(), 0)
        item.feishu_metadata = {**item.feishu_metadata, "audience": "both"}
        self.db.flush()
        self.assertEqual(self.db.query(Knowledge).filter(answer_visible_clause()).count(), 1)

    def test_durable_lease_recovers_after_restart(self):
        task = enqueue_task(self.db, self.source.id, "pull", "restart")
        task.status, task.lease_expires_at = "running", datetime.utcnow() - timedelta(seconds=1)
        self.db.commit()
        self.assertTrue(process_next_task(session_factory=self.safety.fixture.Session, client=self.fake))
        self.db.expire_all()
        self.assertEqual(self.db.get(FeishuSyncTask, task.id).status, "success")
        self.assertEqual(self.db.query(Knowledge).count(), 1)

    def test_full_library_match_covers_headquarters_without_human_review(self):
        self.import_formal()
        item = self.candidate()
        target = self.db.query(Knowledge).one()
        with patch("app.services.feishu_matching._compare", return_value={
            "relation": "covered", "matched_ids": [target.id], "reason": "条件、正文完全覆盖",
        }) as compare:
            match_ingestion(self.db, self.source, item.id)
        self.assertEqual(compare.call_args.args[1][0]["origin"], "headquarters_standard")
        self.assertEqual(item.review_metadata["feishu"]["status"], "covered")
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 0)
        self.assertIsNone(item.knowledge_id)

    def test_new_candidate_queues_one_feishu_draft_and_no_local_review_knowledge(self):
        self.import_formal()
        item = self.candidate()
        with patch("app.services.feishu_matching._compare", return_value={
            "relation": "new", "matched_ids": [], "reason": "确有新增条件",
        }):
            match_ingestion(self.db, self.source, item.id)
            match_ingestion(self.db, self.source, item.id)
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 1)
        self.assertEqual(self.db.query(Knowledge).filter_by(status=KnowledgeStatus.REVIEW).count(), 0)
        self.assertEqual(self.db.query(FeishuSyncTask).filter_by(task_type="deliver").count(), 1)

    def test_match_blocks_uninitialized_library(self):
        item = self.candidate()
        self.source.config = {**self.source.config, "baseline_confirmed_at": None}
        with self.assertRaisesRegex(ValueError, "基线"):
            match_ingestion(self.db, self.source, item.id)
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 0)

    def test_model_cannot_invent_target_id(self):
        self.import_formal()
        item = self.candidate()
        with patch("app.services.feishu_matching._compare", return_value={
            "relation": "covered", "matched_ids": ["A-invented"], "reason": "伪造",
        }):
            with self.assertRaisesRegex(ValueError, "目标 ID"):
                match_ingestion(self.db, self.source, item.id)

    def test_baseline_includes_unchanged_effective_and_lists_pending(self):
        self.import_formal()
        item = self.db.query(Knowledge).one()
        pending = Knowledge(id="A-pending", title="尚未审批", content={"blocks": [{"type": "text", "value": "正文"}]},
                            category_id=item.category_id, knowledge_origin="business_accumulation",
                            business_type=self.source.business_type, status=KnowledgeStatus.REVIEW,
                            applicable_categories=["手机"], created_by="tester")
        self.db.add(pending)
        self.db.flush()
        plan = preview_baseline(self.db, self.source, client=self.fake)
        self.assertTrue(plan["ready"])
        self.assertEqual(plan["records"][0]["id"], item.id)
        self.assertEqual(plan["pending"][0]["id"], pending.id)

    def test_scope_roundtrip_keeps_model_scene_and_structured_brand(self):
        value = encode_scope([{"id": 1, "name": "品牌"}], ["机型 A"], ["回收场景"])
        self.assertEqual(decode_scope(value), ([{"id": 1, "name": "品牌"}], ["机型 A"], ["回收场景"]))

    def test_monthly_clamps_date_and_schedule_uses_beijing_time(self):
        self.assertEqual(next_run({"frequency": "monthly", "monthday": 31, "time": "22:00"},
                                  datetime(2027, 2, 1)), datetime(2027, 2, 28, 14))
        self.assertEqual(next_run({"frequency": "weekly", "weekday": 2, "time": "22:00"},
                                  datetime(2026, 12, 8, 13)), datetime(2026, 12, 8, 14))

    def test_managed_local_edit_is_blocked(self):
        self.import_formal()
        with self.assertRaises(HTTPException) as error:
            require_local_knowledge(self.db.query(Knowledge).one())
        self.assertEqual(error.exception.status_code, 409)

    def test_partial_publish_response_loss_recovers_from_saved_intent(self):
        self.import_formal()
        item = self.db.query(Knowledge).one()
        draft = self.safety.create(item, 主标题="批准的新标题", 知识内容="批准的新正文")
        sync.deliver_draft(self.db, draft, client=self.fake)
        rows = self.fake.rows(("draft-token", "draft-sheet"))
        rows[1][rows[0].index("草稿状态")] = "已审核"
        self.fake.seed(("draft-token", "draft-sheet"), rows)
        sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        sync._publish_to_formal(self.db, self.source, draft, client=self.fake, actor="tester", prepare_only=True)
        self.db.commit()
        original = self.fake.write_range
        def lose(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("单元格成功后响应丢失")
        with patch.object(self.fake, "write_range", side_effect=lose):
            with self.assertRaises(RuntimeError):
                sync._publish_to_formal(self.db, self.source, draft, client=self.fake, actor="tester")
        sync._publish_to_formal(self.db, self.source, draft, client=self.fake, actor="tester")
        after = parse_formal_rows(self.fake.rows(("formal-token", "formal-sheet")))
        self.assertEqual(len(after), 1)
        self.assertEqual(after[0]["主标题"], "批准的新标题")
        self.assertEqual(after[0]["知识内容"], "批准的新正文")
        self.assertEqual(self.db.query(Knowledge).count(), 1)

    def test_invalid_approved_category_never_reaches_formal_sheet(self):
        draft = self.safety.create()
        self.safety.approve(draft, 知识分类="不存在的分类")
        self.assertEqual(draft.status, "publish_failed")
        rows = parse_formal_rows(self.fake.rows(("formal-token", "formal-sheet")))
        self.assertFalse(any(r["知识关联键"] == draft.correlation_key for r in rows))

    def test_baseline_blocks_local_media_and_keeps_original(self):
        self.import_formal()
        item = self.db.query(Knowledge).one()
        item.feishu_source_id = None
        item.feishu_record_key = None
        item.content = {"blocks": [{"type": "image", "media_id": "local.png"}]}
        self.db.flush()
        plan = preview_baseline(self.db, self.source, client=self.fake)
        self.assertFalse(plan["ready"])
        self.assertIn("媒体", "；".join(plan["blockers"]))
        self.assertEqual(item.content["blocks"][0]["media_id"], "local.png")

    def test_match_cannot_discard_answer_need_covered_by_other_audience(self):
        self.import_formal()
        target = self.db.query(Knowledge).one()
        target.feishu_metadata = {**target.feishu_metadata, "audience": "baixiaosheng"}
        item = self.candidate()
        with patch("app.services.feishu_matching._compare", return_value={
            "relation": "covered", "matched_ids": [target.id], "reason": "内容覆盖",
        }):
            match_ingestion(self.db, self.source, item.id)
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 1)

    def test_index_wait_does_not_exhaust_failure_retry_budget(self):
        from app.services.feishu_tasks import TaskWaiting
        task = enqueue_task(self.db, self.source.id, "poll", "waiting")
        self.db.commit()
        with patch("app.services.feishu_tasks.execute_task", side_effect=TaskWaiting("等待依赖", seconds=0)):
            for _ in range(8):
                process_next_task(session_factory=self.safety.fixture.Session, client=self.fake)
        self.db.expire_all()
        task = self.db.get(FeishuSyncTask, task.id)
        self.assertEqual(task.status, "retry")
        self.assertEqual(task.attempt_count, 0)

    def test_failed_partial_publication_is_not_imported(self):
        self.import_formal()
        item = self.db.query(Knowledge).one()
        original_title = item.title
        draft = self.safety.create(item, 主标题="写到一半的标题", 知识内容="尚未写入的正文")
        sync.deliver_draft(self.db, draft, client=self.fake)
        rows = self.fake.rows(("draft-token", "draft-sheet"))
        rows[1][rows[0].index("草稿状态")] = "已审核"
        self.fake.seed(("draft-token", "draft-sheet"), rows)
        sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        sync._publish_to_formal(self.db, self.source, draft, client=self.fake, actor="tester", prepare_only=True)
        self.db.commit()
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        rows[1][rows[0].index("主标题")] = "写到一半的标题"
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        draft.status = "publish_failed"
        self.assertEqual(self.import_formal()["counts"]["blocked"], 1)
        self.assertEqual(item.title, original_title)

    def test_baseline_rejects_formal_mutation_after_confirmation(self):
        self.import_formal()
        plan = preview_baseline(self.db, self.source, client=self.fake)
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        rows[1][rows[0].index("知识内容")] = "确认后被外部更改"
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        with self.assertRaisesRegex(ValueError, "重新预览"):
            apply_baseline(self.db, self.source, {"manifest": plan, "digest": plan["digest"], "actor": "tester"}, client=self.fake)

    def test_baseline_append_response_loss_resumes_without_duplicate(self):
        self.import_formal()
        item = self.db.query(Knowledge).one()
        item.feishu_source_id, item.feishu_record_key, item.feishu_metadata = None, None, {}
        self.fake.seed(("formal-token", "formal-sheet"), self.fake.rows(("formal-token", "formal-sheet"))[:1])
        self.db.flush()
        plan = preview_baseline(self.db, self.source, client=self.fake)
        payload = {"manifest": plan, "digest": plan["digest"], "actor": "tester"}
        original = self.fake.append_row
        def lose(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("初始化新增成功但响应丢失")
        with patch.object(self.fake, "append_row", side_effect=lose):
            with self.assertRaises(RuntimeError):
                apply_baseline(self.db, self.source, payload, client=self.fake)
        apply_baseline(self.db, self.source, payload, client=self.fake)
        self.assertEqual(len(self.fake.rows(("formal-token", "formal-sheet"))), 2)
        self.assertEqual(self.db.query(Knowledge).count(), 1)
        self.assertEqual(item.feishu_source_id, self.source.id)

    def test_schedule_catches_up_once_and_polls_only_verified_enabled_sources(self):
        from app.models.feishu_knowledge import FeishuSyncSchedule, FeishuKnowledgeSource
        from app.services.feishu_schedule import schedule_due
        now = datetime(2026, 12, 8, 14)
        self.source.config = {
            **self.source.config, "verified_at": "test", "takeover_enabled": True,
            "baseline_status": "complete", "baseline_confirmed_at": "test",
        }
        self.db.add(FeishuKnowledgeSource(
            id="disabled", name="未启用", business_type="aggregated", product_name="手机",
            config={"enabled": False, "verified_at": "test"}, updated_by="tester",
        ))
        self.db.add(FeishuSyncSchedule(id="shared", config={"enabled": True, "frequency": "daily", "time": "22:00"},
                                     next_run_at=now - timedelta(days=5), updated_by="tester"))
        self.db.flush()
        schedule_due(self.db, now=now)
        schedule_due(self.db, now=now)
        self.assertEqual(self.db.query(FeishuSyncTask).filter_by(task_type="pull").count(), 1)
        self.assertEqual(self.db.query(FeishuSyncTask).filter_by(task_type="poll").count(), 1)
        self.assertEqual(self.db.query(FeishuSyncTask).filter_by(source_id="disabled").count(), 0)
        self.assertGreater(self.db.get(FeishuSyncSchedule, "shared").next_run_at, now)

    def test_matching_resumes_after_committed_chunk_without_repeating_model_call(self):
        from app.services.feishu_tasks import TaskWaiting
        self.import_formal()
        original = self.db.query(Knowledge).one()
        for index in range(12):
            self.db.add(Knowledge(
                id=f"A-chunk-{index}", title=f"分组知识 {index}", content={"blocks": [{"type": "text", "value": "正文"}]},
                category_id=original.category_id, knowledge_origin="business_accumulation",
                business_type=self.source.business_type, applicable_categories=["手机"],
                status=KnowledgeStatus.PUBLISHED, feishu_source_id=self.source.id,
                feishu_record_key=f"K-chunk-{index}", feishu_metadata={"audience": "answer"},
                created_by="tester",
            ))
        item = self.candidate()
        self.db.flush()
        with patch("app.services.feishu_matching._compare", return_value={
            "relation": "new", "matched_ids": [], "reason": "新条件",
        }) as compare:
            with self.assertRaises(TaskWaiting):
                match_ingestion(self.db, self.source, item.id, max_chunks=1)
            self.db.commit()
            self.assertEqual(item.review_metadata["feishu"]["matched_rows"], 12)
            match_ingestion(self.db, self.source, item.id, max_chunks=1)
        self.assertEqual(compare.call_count, 2)
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 1)

    def test_export_keeps_technical_identity_and_escapes_formula_text(self):
        from io import BytesIO
        from openpyxl import load_workbook
        from app.services.feishu_knowledge import export_draft
        draft = self.safety.create(知识内容="=这段正文是文本")
        book = load_workbook(BytesIO(export_draft(draft)), data_only=False)
        values = list(book.active.values)
        fields = dict(zip(values[0], values[1]))
        self.assertEqual(fields["知识关联键"], draft.correlation_key)
        self.assertEqual(fields["基准版本"], None)
        self.assertEqual(book.active["F2"].data_type, "s")
        self.assertEqual(fields["知识内容"], "=这段正文是文本")
        book.close()

    def test_publish_rechecks_draft_identity_after_approval_capture(self):
        draft = self.safety.create()
        sync.deliver_draft(self.db, draft, client=self.fake)
        rows = self.fake.rows(("draft-token", "draft-sheet"))
        rows[1][rows[0].index("草稿状态")] = "已审核"
        self.fake.seed(("draft-token", "draft-sheet"), rows)
        sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        for kind in ("changed_key", "duplicate_id"):
            changed = [list(row) for row in rows]
            if kind == "changed_key":
                changed[1][changed[0].index("知识关联键")] = "K-other"
            else:
                changed.append(list(changed[1]))
            self.fake.seed(("draft-token", "draft-sheet"), changed)
            with self.assertRaises(sync.FeishuSyncError):
                sync._publish_to_formal(self.db, self.source, draft, client=self.fake, actor="tester")
        formal = parse_formal_rows(self.fake.rows(("formal-token", "formal-sheet")))
        self.assertFalse(any(r["知识关联键"] == draft.correlation_key for r in formal))

    def test_confirmed_baseline_cannot_move_to_another_source_binding(self):
        self.import_formal()
        plan = preview_baseline(self.db, self.source, client=self.fake)
        self.source.config = {**self.source.config, "formal_sheet": "另一个工作表"}
        with self.assertRaisesRegex(ValueError, "来源绑定"):
            apply_baseline(self.db, self.source,
                           {"manifest": plan, "digest": plan["digest"], "actor": "tester"}, client=self.fake)
