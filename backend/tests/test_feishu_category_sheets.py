"""草稿与正式库按品类分表，无需适用类目列，仍按稳定身份读写。"""

import copy
import unittest
from unittest.mock import patch

from app.models.feishu_knowledge import FeishuKnowledgeDraft, FeishuKnowledgeSource, FeishuSyncTask
from app.models.integration import IntegrationIngestion
from app.models.knowledge import Knowledge
from app.services import feishu_sync as sync
from app.services.feishu_baseline import apply_baseline, preview_baseline
from app.services.feishu_matching import match_ingestion, queue_ingestion
from app.services.feishu_sheet import FeishuSheetError, parse_draft_rows, parse_formal_rows
from app.services.feishu_tasks import _backfill
from backend.tests import test_feishu_workflow as workflow


class FeishuCategorySheetTests(unittest.TestCase):
    def setUp(self):
        self.fixture = workflow.FeishuWorkflowTests()
        self.fixture.setUp()
        self.db, self.source, self.fake = self.fixture.db, self.fixture.source, self.fixture.fake
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        category_index = rows[0].index("适用类目")
        for row in rows:
            row.pop(category_index)
            row.insert(-1, "")
        rows[0].append("其他系统字段")
        rows[1].append("保留原值")
        self.fake.seed(("formal-token", "formal-sheet"), rows)

    def tearDown(self):
        self.fixture.tearDown()

    def parsed(self):
        return parse_formal_rows(
            self.fake.rows(("formal-token", "formal-sheet")), product_name=self.source.product_name,
        )

    def category_draft_sheet(self):
        rows = self.fake.rows(("draft-token", "draft-sheet"))
        index = rows[0].index("适用类目")
        for row in rows:
            row.pop(index)
        self.fake.seed(("draft-token", "draft-sheet"), rows)
        return rows

    def test_draft_parser_only_derives_category_when_column_is_absent(self):
        rows = self.category_draft_sheet()
        draft = self.fixture.safety.create()
        rows.append([draft.fields.get(h, "") for h in rows[0]])
        with self.assertRaises(FeishuSheetError):
            parse_draft_rows(rows)
        parsed = parse_draft_rows(rows, product_name="手机")
        self.assertEqual(parsed[0]["适用类目"], "手机")
        for value in ("", "笔记本"):
            with self.subTest(category=value):
                explicit = [rows[0] + ["适用类目"], rows[1] + [value]]
                self.assertEqual(parse_draft_rows(explicit, product_name="手机")[0]["适用类目"], value)
        with self.assertRaises(FeishuSheetError):
            parse_draft_rows([explicit[0] + ["适用类目"]], product_name="手机")

    def test_generated_draft_and_revision_roundtrip_without_category_columns(self):
        self.category_draft_sheet()
        self.fixture.import_formal()
        target = self.db.query(Knowledge).one()
        draft = self.fixture.safety.create(target)
        result = self.fixture.safety.approve(draft, 知识内容="无类目列的人工批准正文")
        self.assertEqual(result["counts"]["published"], 1, result)
        self.assertEqual(self.db.get(Knowledge, target.id).applicable_categories, ["手机"])
        self.assertEqual(self.parsed()[0]["知识内容"], "无类目列的人工批准正文")
        draft = self.fixture.safety.create(主标题="新的手机知识")
        result = self.fixture.safety.approve(draft)
        self.assertEqual(result["counts"]["published"], 1, result)
        self.assertEqual(self.db.query(Knowledge).count(), 2)
        self.assertTrue(next(r for r in self.parsed() if r["知识关联键"] == draft.correlation_key)["答疑中台知识ID"])
        self.assertNotIn("适用类目", self.fake.rows(("draft-token", "draft-sheet"))[0])
        self.assertNotIn("适用类目", self.fake.rows(("formal-token", "formal-sheet"))[0])

    def test_manual_draft_registration_and_approval_without_category_columns(self):
        rows = self.category_draft_sheet()
        fields = {"主标题": "人工手机知识", "知识内容": "人工新增正文", "变更类型": "新增",
                  "草稿状态": "待审核", "知识分类": "质检标准", "知识来源": "业务沉淀",
                  "使用对象": "答疑", "适用范围": "通用"}
        rows.append([fields.get(h, "") for h in rows[0]])
        self.fake.seed(("draft-token", "draft-sheet"), rows)
        result = sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        self.assertEqual(result["counts"]["registered"], 1, result)
        draft = self.db.query(FeishuKnowledgeDraft).one()
        self.assertEqual(draft.fields["适用类目"], "手机")
        rows = self.fake.rows(("draft-token", "draft-sheet"))
        rows[1][rows[0].index("草稿状态")] = "已审核"
        self.fake.seed(("draft-token", "draft-sheet"), rows)
        result = sync.poll_reviews(self.db, self.source, client=self.fake)
        self.assertEqual(result["counts"]["published"], 1, result)
        knowledge = self.db.query(Knowledge).filter_by(feishu_record_key=draft.correlation_key).one()
        self.assertEqual(knowledge.applicable_categories, ["手机"])

    def test_delivery_cannot_drop_other_categories_when_draft_has_no_category_column(self):
        before = self.category_draft_sheet()
        for category in ("笔记本", "手机；平板"):
            with self.subTest(category=category):
                draft = self.fixture.safety.create(适用类目=category)
                with self.assertRaises(sync.FeishuSyncError):
                    sync.deliver_draft(self.db, draft, client=self.fake)
                self.assertEqual(self.fake.rows(("draft-token", "draft-sheet")), before)
        self.assertEqual(self.fake.write_calls, [])

    def test_removing_category_column_does_not_shrink_existing_shared_draft_scope(self):
        draft = self.fixture.safety.create(适用类目="手机；平板")
        sync.deliver_draft(self.db, draft, client=self.fake)
        rows = self.category_draft_sheet()
        rows[1][rows[0].index("草稿状态")] = "已审核"
        self.fake.seed(("draft-token", "draft-sheet"), rows)
        result = sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        self.assertEqual(result["counts"]["published"], 0)
        self.assertEqual(draft.status, "blocked_identity")
        self.assertIsNone(draft.approval_snapshot)
        self.assertFalse(self.db.query(FeishuSyncTask).filter_by(task_type="publish").count())
        self.assertEqual(draft.fields["适用类目"], "手机；平板")

    def test_source_supplies_category_when_new_draft_payload_omits_it(self):
        self.category_draft_sheet()
        draft = sync.create_draft(
            self.db, self.source, fields={"主标题": "来自手机来源", "知识内容": "业务正文",
                "知识分类": "质检标准", "知识来源": "业务沉淀", "适用范围": "通用", "使用对象": "答疑"},
            change_type="新增", target_knowledge_id=None, base_version="", actor="tester",
        )
        self.assertEqual(draft.fields["适用类目"], "手机")
        result = self.fixture.safety.approve(draft)
        self.assertEqual(result["counts"]["published"], 1, result)
        knowledge = self.db.query(Knowledge).filter_by(feishu_record_key=draft.correlation_key).one()
        self.assertEqual(knowledge.applicable_categories, ["手机"])

    def test_business_candidates_are_delivered_to_their_own_category_sheets(self):
        self.category_draft_sheet()
        self.fixture.import_formal()
        phone = self.fixture.candidate()
        tablet_source = FeishuKnowledgeSource(
            id="fss-tablet", name="平板来源", business_type="self_operated", product_name="平板",
            updated_by="tester", config={**self.source.config,
                "draft_url": "https://x.feishu.cn/wiki/tablet-draft",
                "formal_url": "https://x.feishu.cn/wiki/tablet-formal"},
        )
        self.db.add(tablet_source)
        self.fake.urls[tablet_source.config["draft_url"]] = ("tablet-draft-token", "tablet-draft-sheet")
        self.fake.urls[tablet_source.config["formal_url"]] = ("tablet-formal-token", "tablet-formal-sheet")
        self.fake.seed(("tablet-draft-token", "tablet-draft-sheet"), self.fake.rows(("draft-token", "draft-sheet"))[:1])
        self.fake.seed(("tablet-formal-token", "tablet-formal-sheet"), self.fake.rows(("formal-token", "formal-sheet"))[:1])
        payload = copy.deepcopy(phone.candidate_payload)
        payload["knowledge"].update({"title": "平板候选", "applicable_categories": ["平板"]})
        tablet = IntegrationIngestion(
            id="ing-tablet", event_id="evt-tablet", idempotency_key="request-tablet",
            source_system="answer-hub", source_conversation_id="tablet-conversation",
            status="candidate_pending", review_status="pending", candidate_payload=payload,
            review_metadata=copy.deepcopy(phone.review_metadata),
        )
        self.db.add(tablet)
        self.db.flush()
        self.assertTrue(queue_ingestion(self.db, phone))
        self.assertTrue(queue_ingestion(self.db, tablet))
        self.assertEqual(phone.review_metadata["feishu"]["source_ids"], [self.source.id])
        self.assertEqual(tablet.review_metadata["feishu"]["source_ids"], [tablet_source.id])
        with patch("app.services.feishu_matching._compare", return_value={
            "relation": "new", "matched_ids": [], "reason": "该品类新增知识",
        }):
            match_ingestion(self.db, self.source, phone.id)
            match_ingestion(self.db, tablet_source, tablet.id)
        for source, key in [(self.source, ("draft-token", "draft-sheet")),
                            (tablet_source, ("tablet-draft-token", "tablet-draft-sheet"))]:
            draft = self.db.query(FeishuKnowledgeDraft).filter_by(source_id=source.id).one()
            sync.deliver_draft(self.db, draft, client=self.fake)
            remote = parse_draft_rows(self.fake.rows(key), product_name=source.product_name)
            self.assertEqual(len(remote), 1)
            self.assertEqual(remote[0]["草稿ID"], draft.id)
            self.assertEqual(remote[0]["适用类目"], source.product_name)
            self.assertNotIn("适用类目", self.fake.rows(key)[0])

    def test_missing_category_requires_explicit_source_and_keeps_other_fields(self):
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        with self.assertRaises(FeishuSheetError):
            parse_formal_rows(rows)
        fields = self.parsed()[0]
        self.assertEqual(fields["适用类目"], "手机")
        self.assertEqual(fields["来源版本"], "v1")
        self.assertEqual(fields["使用对象"], "答疑和百晓生共用")

    def test_import_backfill_and_repeat_without_changing_headers(self):
        before = self.fake.rows(("formal-token", "formal-sheet"))
        dry = sync.import_formal(self.db, self.source, client=self.fake, dry_run=True)
        self.assertEqual(dry["counts"]["created"], 1)
        self.assertEqual(self.fake.write_calls, [])
        result = self.fixture.import_formal()
        self.assertEqual(result["counts"]["created"], 1, result)
        item = self.db.query(Knowledge).one()
        self.assertEqual(item.applicable_categories, ["手机"])
        self.assertEqual(self.parsed()[0]["答疑中台知识ID"], item.id)
        self.assertEqual(self.fixture.import_formal()["counts"]["unchanged"], 1)
        after = self.fake.rows(("formal-token", "formal-sheet"))
        self.assertEqual(after[0], before[0])
        self.assertEqual(after[1][-1], "保留原值")
        after[1][after[0].index("答疑中台知识ID")] = ""
        self.fake.seed(("formal-token", "formal-sheet"), after)
        task = self.db.query(FeishuSyncTask).filter_by(task_type="backfill").one()
        _backfill(self.db, self.source, task, self.fake)
        self.assertEqual(self.parsed()[0]["答疑中台知识ID"], item.id)

    def test_publish_new_and_revision_preserve_ids_and_foreign_columns(self):
        result = self.fixture.import_formal()
        self.assertEqual(result["counts"]["created"], 1, result)
        item = self.db.query(Knowledge).one()
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        rows[1][0] = "BXS-preserved"
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        revision = self.fixture.safety.create(item)
        result = self.fixture.safety.approve(revision, 知识内容="人工批准的修订正文")
        self.assertEqual(result["counts"]["published"], 1, result)
        fields = self.parsed()[0]
        self.assertEqual(fields["百晓生知识ID"], "BXS-preserved")
        self.assertEqual(fields["答疑中台知识ID"], item.id)
        self.assertEqual(fields["知识内容"], "人工批准的修订正文")
        self.assertEqual(self.fake.rows(("formal-token", "formal-sheet"))[1][-1], "保留原值")
        draft = self.fixture.safety.create(主标题="新增独立知识")
        result = self.fixture.safety.approve(draft)
        self.assertEqual(result["counts"]["published"], 1, result)
        self.assertEqual(self.db.query(Knowledge).count(), 2)
        self.assertTrue(next(r for r in self.parsed() if r["知识关联键"] == draft.correlation_key)["答疑中台知识ID"])

    def test_cross_category_draft_blocked_before_writing_formal_table(self):
        before = self.fake.rows(("formal-token", "formal-sheet"))
        draft = self.fixture.safety.create(适用类目="手机；平板")
        result = self.fixture.safety.approve(draft)
        self.assertEqual(result["counts"]["published"], 0, result)
        self.assertIn("适用类目", draft.note)
        self.assertEqual(self.fake.rows(("formal-token", "formal-sheet")), before)
        self.assertFalse(any(call[0] == "formal-token" for call in self.fake.write_calls))

    def test_existing_blank_wrong_or_duplicate_category_is_not_inferred(self):
        before = self.fake.rows(("formal-token", "formal-sheet"))
        for value in ("", "笔记本"):
            with self.subTest(category=value):
                rows = [list(row) for row in before]
                rows[0].append("适用类目")
                rows[1].append(value)
                self.fake.seed(("formal-token", "formal-sheet"), rows)
                result = sync.import_formal(self.db, self.source, client=self.fake, dry_run=True)
                self.assertEqual(result["counts"]["blocked"], 1)
                self.assertEqual(self.parsed()[0]["适用类目"], value)
        rows[0].append("适用类目")
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        with self.assertRaises(FeishuSheetError):
            self.parsed()
        self.assertEqual(self.fake.write_calls, [])

    def test_baseline_preview_and_apply_use_bound_category(self):
        item = Knowledge(
            id="A-existing", title="中台存量", content={"blocks": [{"type": "text", "value": "存量正文"}]},
            category_id="cat-qc-standard", knowledge_origin="business_accumulation",
            business_type="self_operated", applicable_categories=["手机"],
            status="published", created_by="tester",
        )
        self.db.add(item)
        self.db.commit()
        plan = preview_baseline(self.db, self.source, client=self.fake)
        self.assertTrue(plan["ready"], plan)
        self.assertEqual(plan["formal"][0]["适用类目"], "手机")
        apply_baseline(
            self.db, self.source, {"manifest": plan, "digest": plan["digest"], "actor": "tester"},
            client=self.fake,
        )
        fields = next(r for r in self.parsed() if r["答疑中台知识ID"] == item.id)
        self.assertEqual(fields["适用类目"], "手机")
        self.assertEqual(fields["知识内容"], "存量正文")
