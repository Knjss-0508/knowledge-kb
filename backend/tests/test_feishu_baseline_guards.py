"""初始化与接管必须完整保留范围，并覆盖确认清单后的业务增量。"""

import unittest

from app.models.feishu_knowledge import FeishuKnowledgeSource, FeishuSyncTask
from app.models.knowledge import Knowledge, KnowledgeStatus, KnowledgeVectorTask
from app.services import feishu_baseline as baseline, feishu_sync as sync
from app.services.feishu_tasks import TaskWaiting, _backfill
from app.services.knowledge_governance import knowledge_version
from backend.tests import test_feishu_workflow as workflow


class FeishuBaselineGuardTests(unittest.TestCase):
    def setUp(self):
        self.fixture = workflow.FeishuWorkflowTests()
        self.fixture.setUp()
        self.db, self.source, self.fake = self.fixture.db, self.fixture.source, self.fixture.fake

    def tearDown(self):
        self.fixture.tearDown()

    def local_item(self, *, categories=None, item_id="A-local", status=KnowledgeStatus.PUBLISHED):
        item = Knowledge(
            id=item_id, title="存量业务知识 " + item_id,
            content={"blocks": [{"type": "text", "value": "完整业务正文"}]},
            knowledge_origin="business_accumulation", category_id="cat-qc-standard",
            business_type="self_operated", applicable_categories=["手机"] if categories is None else categories,
            status=status, created_by="tester",
        )
        self.db.add(item)
        self.db.flush()
        return item

    def remove_category(self):
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        index = rows[0].index("适用类目")
        for row in rows:
            row.pop(index)
        self.fake.seed(("formal-token", "formal-sheet"), rows)

    def plan(self):
        return baseline.preview_baseline(self.db, self.source, client=self.fake)

    def payload(self):
        plan = self.plan()
        self.assertTrue(plan["ready"], plan["blockers"])
        return {"manifest": plan, "digest": plan["digest"], "actor": "tester"}

    def finish_dependencies(self):
        for task in self.db.query(FeishuSyncTask).filter_by(task_type="backfill").filter(
            FeishuSyncTask.status != "success",
        ).all():
            _backfill(self.db, self.db.get(FeishuKnowledgeSource, task.source_id), task, self.fake)
        self.db.query(KnowledgeVectorTask).update({"status": "completed"})
        self.db.flush()

    def test_cross_category_baseline_roundtrip_keeps_all_categories(self):
        item = self.local_item(categories=["手机", "平板"])
        payload = self.payload()
        record = next(r for r in payload["manifest"]["records"] if r["id"] == item.id)
        self.assertEqual(record["fields"]["适用类目"], "手机\n平板")
        baseline.apply_baseline(self.db, self.source, payload, client=self.fake)
        self.finish_dependencies()
        baseline.finalize_baseline(self.db, self.source, payload)
        self.assertEqual(item.applicable_categories, ["手机", "平板"])
        self.assertEqual(self.source.config["baseline_status"], "complete")

    def test_category_table_blocks_cross_category_baseline_before_writes(self):
        self.remove_category()
        item = self.local_item(categories=["手机", "平板"])
        plan = self.plan()
        self.assertFalse(plan["ready"])
        self.assertIn("跨品类", "；".join(plan["blockers"]))
        with self.assertRaises(ValueError):
            baseline.apply_baseline(
                self.db, self.source, {"manifest": plan, "digest": plan["digest"], "actor": "tester"},
                client=self.fake,
            )
        self.assertEqual(item.applicable_categories, ["手机", "平板"])
        self.assertEqual(self.fake.write_calls, [])

    def test_universal_scope_requires_explicit_reconciliation_with_or_without_column(self):
        item = self.local_item(categories=[])
        for has_column in (True, False):
            with self.subTest(has_column=has_column):
                if not has_column:
                    self.remove_category()
                plan = self.plan()
                self.assertFalse(plan["ready"])
                self.assertIn("通用", "；".join(plan["blockers"]))
                record = next(r for r in plan["records"] if r["id"] == item.id)
                self.assertEqual(record["fields"]["适用类目"], "")
        self.assertEqual(item.applicable_categories, [])
        self.assertEqual(self.fake.write_calls, [])

    def test_category_column_removed_after_confirmation_stops_cross_category_export(self):
        item = self.local_item(categories=["手机", "平板"])
        payload = self.payload()
        self.remove_category()
        with self.assertRaises(ValueError):
            baseline.apply_baseline(self.db, self.source, payload, client=self.fake)
        self.assertIsNone(item.feishu_source_id)
        self.assertEqual(self.fake.write_calls, [])

    def test_import_cannot_implicitly_shrink_bound_or_unbound_scope(self):
        self.fixture.import_formal()
        item = self.db.query(Knowledge).one()
        for bound in (True, False):
            for categories in (["手机", "平板"], []):
                with self.subTest(bound=bound, categories=categories):
                    item.applicable_categories = categories
                    item.feishu_source_id = self.source.id if bound else None
                    self.db.flush()
                    before = knowledge_version(item)
                    rows = self.fake.rows(("formal-token", "formal-sheet"))
                    if "适用类目" in rows[0]:
                        self.remove_category()
                    self.fake.write_calls.clear()
                    for dry_run in (True, False):
                        result = sync.import_formal(self.db, self.source, client=self.fake, dry_run=dry_run)
                        self.assertEqual(result["counts"]["blocked"], 1, result)
                        self.assertIn("不能缩小", "；".join(result["errors"]))
                    self.assertEqual(knowledge_version(item), before)
                    self.assertEqual(self.fake.write_calls, [])

    def test_new_local_published_record_after_confirmation_stops_before_remote_write(self):
        self.local_item()
        payload = self.payload()
        late = self.local_item(item_id="A-late")
        with self.assertRaisesRegex(ValueError, "新增了有效知识"):
            baseline.apply_baseline(self.db, self.source, payload, client=self.fake)
        self.assertIsNone(late.feishu_source_id)
        self.assertEqual(self.fake.write_calls, [])

    def test_new_local_published_record_before_finalize_prevents_completion(self):
        self.local_item()
        payload = self.payload()
        baseline.apply_baseline(self.db, self.source, payload, client=self.fake)
        self.finish_dependencies()
        self.local_item(item_id="A-late")
        with self.assertRaisesRegex(ValueError, "新增了有效知识"):
            baseline.finalize_baseline(self.db, self.source, payload)
        self.assertFalse(self.source.config.get("baseline_confirmed_at"))

    def test_imported_remote_rows_and_binding_versions_do_not_count_as_local_drift(self):
        local = self.local_item()
        payload = self.payload()
        baseline.apply_baseline(self.db, self.source, payload, client=self.fake)
        self.assertEqual(self.db.query(Knowledge).count(), 2)
        self.assertNotEqual(knowledge_version(local), payload["manifest"]["records"][0]["version"])
        self.finish_dependencies()
        baseline.finalize_baseline(self.db, self.source, payload)
        baseline.require_baseline_ready(self.db, self.source)

    def test_shared_owner_requires_completed_baseline_and_complete_pull(self):
        self.fixture.import_formal()
        item = self.db.query(Knowledge).one()
        owner = FeishuKnowledgeSource(
            id="fss-owner", name="共享所属来源", business_type="self_operated", product_name="平板",
            config={"enabled": True, "last_pull_complete": True}, updated_by="tester",
        )
        self.db.add(owner)
        item.applicable_categories = ["手机", "平板"]
        item.feishu_source_id = owner.id
        self.db.flush()
        from app.routes.knowledge import _enqueue_manual_vectorization
        _enqueue_manual_vectorization(self.db, item, requested_by="tester", allow_duplicate_review=True)
        self.finish_dependencies()
        with self.assertRaisesRegex(TaskWaiting, "共享知识"):
            baseline.require_baseline_ready(self.db, self.source)
        owner.config = {**owner.config, "baseline_confirmed_at": "test", "baseline_status": "complete"}
        baseline.require_baseline_ready(self.db, self.source)
        owner.config = {**owner.config, "last_pull_complete": False}
        with self.assertRaises(TaskWaiting):
            baseline.require_baseline_ready(self.db, self.source)

    def test_new_pending_record_does_not_block_effective_baseline(self):
        payload = self.payload()
        self.local_item(item_id="A-pending", status=KnowledgeStatus.REVIEW)
        baseline.apply_baseline(self.db, self.source, payload, client=self.fake)
        self.finish_dependencies()
        baseline.finalize_baseline(self.db, self.source, payload)
        self.assertEqual(self.db.get(Knowledge, "A-pending").status, KnowledgeStatus.REVIEW)

    def test_shared_owners_finalize_without_circular_baseline_wait(self):
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        rows[1][rows[0].index("适用类目")] = "手机\n平板"
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        self.fixture.import_formal()
        tablet = FeishuKnowledgeSource(
            id="fss-tablet", name="平板所属来源", business_type="self_operated", product_name="平板",
            config={**self.source.config, "formal_url": "https://x.feishu.cn/wiki/tablet-formal"},
            updated_by="tester",
        )
        self.db.add(tablet)
        self.db.flush()
        self.fake.urls[tablet.config["formal_url"]] = ("tablet-token", "tablet-sheet")
        rows[1][rows[0].index("主标题")] = "平板来源共享知识"
        self.fake.seed(("tablet-token", "tablet-sheet"), rows)
        self.assertFalse(sync.import_formal(self.db, tablet, client=self.fake)["errors"])
        plans = {}
        for source in (self.source, tablet):
            plan = baseline.preview_baseline(self.db, source, client=self.fake)
            self.assertTrue(plan["ready"], plan["blockers"])
            plans[source.id] = {"manifest": plan, "digest": plan["digest"], "actor": "tester"}
            baseline.apply_baseline(self.db, source, plans[source.id], client=self.fake)
        self.finish_dependencies()
        baseline.finalize_baseline(self.db, self.source, plans[self.source.id])
        with self.assertRaisesRegex(TaskWaiting, "所属来源尚未完成初始化"):
            baseline.require_baseline_ready(self.db, self.source)
        baseline.finalize_baseline(self.db, tablet, plans[tablet.id])
        for source in (self.source, tablet):
            self.assertEqual(source.config["baseline_status"], "complete")
            baseline.require_baseline_ready(self.db, source)

    def test_confirmed_inactive_formal_row_can_finish_baseline(self):
        self.fixture.import_formal()
        item = self.db.query(Knowledge).one()
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        rows[1][rows[0].index("生效状态")] = "已停用"
        rows[1][rows[0].index("失效原因")] = "标准更新确认停用"
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        payload = self.payload()
        baseline.apply_baseline(self.db, self.source, payload, client=self.fake)
        self.assertEqual(item.status, KnowledgeStatus.DEPRECATED)
        self.assertTrue(self.source.config["last_pull_complete"])
        self.finish_dependencies()
        baseline.finalize_baseline(self.db, self.source, payload)
        self.assertEqual(self.source.config["baseline_status"], "complete")

    def test_unconfirmed_local_deprecation_still_requires_reconciliation(self):
        item = self.local_item()
        payload = self.payload()
        item.status = KnowledgeStatus.DEPRECATED
        self.db.flush()
        with self.assertRaisesRegex(ValueError, "状态或范围变化"):
            baseline.apply_baseline(self.db, self.source, payload, client=self.fake)
        self.assertEqual(self.fake.write_calls, [])
