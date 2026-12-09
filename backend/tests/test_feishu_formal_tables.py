"""草稿集中审核，两类正文共用主表，历史表仅对账；所有外部读写均为隔离假表。"""

from io import BytesIO
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from openpyxl import Workbook
from pydantic import ValidationError

from app.core.config import settings
from app.models.feishu_knowledge import FeishuKnowledgeDraft, FeishuSyncTask
from app.models.knowledge import Knowledge, KnowledgeStatus
from app.schemas.feishu_knowledge import FeishuSourceWrite
from app.services import feishu_sync as sync
from app.services.feishu_baseline import preview_baseline, apply_baseline
from app.services.feishu_formal_tables import read_formal_tables, table_rows
from app.services.feishu_knowledge import read_formal_workbook, plan_snapshot
from app.services.feishu_matching import match_ingestion
from app.services.feishu_sheet import FeishuSheetError, parse_formal_rows
from app.services.feishu_tasks import _backfill, execute_task, TaskWaiting
from app.services.knowledge_governance import feishu_response
from backend.tests import test_feishu_workflow as workflow


class FeishuFormalTablesTests(unittest.TestCase):
    def setUp(self):
        self.fixture = workflow.FeishuWorkflowTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.db, self.source, self.fake = self.fixture.db, self.fixture.source, self.fixture.fake
        self.source.config = {**self.source.config, "formal_sheet": "知识库主表", "nonstandard_sheet": "非标准内容", "inactive_sheet": "已禁用"}
        self.sheet_ids = {"知识库主表": "formal-sheet", "非标准内容": "business-sheet", "已禁用": "inactive-sheet"}
        original_resolve = self.fake.resolve_wiki_sheet

        def resolve(url, name):
            if url == self.source.config["formal_url"]:
                return "formal-token", self.sheet_ids[name], {}
            return original_resolve(url, name)

        self.fake.resolve_wiki_sheet = resolve
        headers = self.fake.rows(("formal-token", "formal-sheet"))[0]
        for sheet in ("business-sheet", "inactive-sheet"):
            self.fake.seed(("formal-token", sheet), [headers])
        self.auxiliary = {
            ("formal-token", "model-config"): [["型号", "该品类专属配置"], ["example", "专用同步维护"]],
            ("formal-token", "brand-ids"): [["品牌ID", "品牌名称"], ["001", "品牌"]],
            ("formal-token", "category-special"): [["品类专属说明"], ["保留原值"]],
        }
        for key, rows in self.auxiliary.items():
            self.fake.seed(key, rows)

    def rows(self, name):
        return parse_formal_rows(self.fake.rows(("formal-token", self.sheet_ids[name])), product_name="手机")

    def seed_business(self):
        raw = self.fake.rows(("formal-token", "formal-sheet"))
        fields = dict(zip(raw[0], raw[1]))
        fields.update({"主标题": "正式业务知识", "知识来源": "业务沉淀",
                       "百晓生知识ID": "B-business", "知识关联键": "K-business"})
        self.fake.seed(("formal-token", "business-sheet"), [raw[0], [fields.get(h, "") for h in raw[0]]])

    def test_one_draft_sheet_publishes_both_origins_to_main_and_keeps_auxiliary(self):
        before = self.fake.rows(("formal-token", "formal-sheet"))
        business = self.fixture.safety.create(主标题="业务新增")
        standard = self.fixture.safety.create(主标题="标准新增", 知识来源="总部标准")
        for draft in (business, standard):
            sync.deliver_draft(self.db, draft, client=self.fake)
        self.assertEqual(len(self.fake.rows(("draft-token", "draft-sheet"))), 3)
        self.assertEqual(self.fake.rows(("formal-token", "formal-sheet")), before)
        self.assertEqual(self.rows("非标准内容"), [])
        for draft in (business, standard):
            result = self.fixture.safety.approve(draft)
            self.assertEqual(result["counts"]["published"], 1, result)
        self.assertEqual(self.rows("非标准内容"), [])
        rows = {r["主标题"]: r for r in self.rows("知识库主表")}
        for title, origin in (("业务新增", "业务沉淀"), ("标准新增", "总部标准")):
            self.assertEqual(rows[title]["知识来源"], origin)
            self.assertTrue(rows[title]["答疑中台知识ID"])
        self.assertEqual(self.db.query(Knowledge).count(), 2)
        for key, rows in self.auxiliary.items():
            self.assertEqual(self.fake.rows(key), rows)
        self.assertTrue(all(call[1] not in {"model-config", "brand-ids", "category-special"}
                            for call in self.fake.write_calls))

    def test_approved_origin_changes_field_without_changing_main_destination(self):
        draft = self.fixture.safety.create(主标题="人工确认标准")
        result = self.fixture.safety.approve(draft, 知识来源="总部标准")
        self.assertEqual(result["counts"]["published"], 1, result)
        self.assertEqual(draft.fields["知识来源"], "业务沉淀")
        self.assertIn(draft.correlation_key, [r["知识关联键"] for r in self.rows("知识库主表")])
        self.assertEqual(self.rows("知识库主表")[-1]["知识来源"], "总部标准")
        self.assertEqual(self.rows("非标准内容"), [])

    def test_revision_stays_in_original_sheet_even_when_origin_is_business(self):
        self.fixture.import_formal()
        target = self.db.query(Knowledge).one()
        key, item_id = target.feishu_record_key, target.id
        draft = self.fixture.safety.create(target)
        result = self.fixture.safety.approve(draft, 知识内容="人工修订正文")
        self.assertEqual(result["counts"]["published"], 1, result)
        row = self.rows("知识库主表")[0]
        self.assertEqual((row["知识关联键"], row["答疑中台知识ID"]), (key, item_id))
        self.assertEqual(row["知识内容"], "人工修订正文")
        self.assertEqual(self.rows("非标准内容"), [])

    def test_import_and_matching_include_both_sheets_without_false_missing(self):
        self.seed_business()
        result = self.fixture.import_formal()
        self.assertEqual(result["counts"]["created"], 2, result)
        self.assertFalse(result["errors"])
        self.assertEqual(self.fixture.import_formal()["counts"]["unchanged"], 2)
        candidate = self.fixture.candidate()
        target = self.db.query(Knowledge).filter_by(title="正式业务知识").one()
        with patch("app.services.feishu_matching._compare", return_value={
            "relation": "covered", "matched_ids": [target.id], "reason": "业务库已完整覆盖",
        }) as compare:
            match_ingestion(self.db, self.source, candidate.id)
        self.assertEqual({row["origin"] for row in compare.call_args.args[1]},
                         {"headquarters_standard", "business_accumulation"})
        self.assertEqual(candidate.review_metadata["feishu"]["status"], "covered")
        self.assertEqual(feishu_response(target)["formal_sheet"], "非标准内容")
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 0)
        self.assertTrue(self.source.config["last_pull_complete"])

    def test_legacy_revision_is_blocked_until_original_record_moves_to_main(self):
        self.seed_business()
        self.assertFalse(self.fixture.import_formal()["errors"])
        target = self.db.query(Knowledge).filter_by(title="正式业务知识").one()
        draft = self.fixture.safety.create(target)
        self.fake.write_calls.clear()
        result = self.fixture.safety.approve(draft)
        self.assertEqual(result["counts"]["published"], 0, result)
        self.assertIn("历史正文表", "；".join(result["errors"]))
        self.assertFalse(any(call[0] == "formal-token" for call in self.fake.write_calls))
        self.assertEqual(self.rows("非标准内容")[0]["答疑中台知识ID"], target.id)
        self.assertEqual(self.db.query(Knowledge).count(), 2)

    def test_revision_and_backfill_relocate_after_human_moves_and_sorts_rows(self):
        self.seed_business()
        self.assertFalse(self.fixture.import_formal()["errors"])
        target = self.db.query(Knowledge).filter_by(title="正式业务知识").one()
        draft = self.fixture.safety.create(target)
        raw = self.fake.rows(("formal-token", "business-sheet"))
        row = raw.pop()
        row[raw[0].index("答疑中台知识ID")] = ""
        standard = self.fake.rows(("formal-token", "formal-sheet"))
        standard.insert(1, row)
        self.fake.seed(("formal-token", "formal-sheet"), standard)
        self.fake.seed(("formal-token", "business-sheet"), raw)
        task = self.db.query(FeishuSyncTask).filter_by(task_type="backfill", target_key=target.feishu_record_key).one()
        _backfill(self.db, self.source, task, self.fake)
        result = self.fixture.safety.approve(draft)
        self.assertEqual(result["counts"]["published"], 1, result)
        self.assertEqual(target.feishu_metadata["formal_sheet"], "知识库主表")
        self.assertEqual(self.rows("非标准内容"), [])
        self.assertEqual(self.db.query(Knowledge).count(), 2)

    def test_duplicate_keys_and_ids_across_sheets_stop_before_any_write(self):
        for field in ("知识关联键", "答疑中台知识ID", "百晓生知识ID"):
            with self.subTest(field=field):
                raw = self.fake.rows(("formal-token", "formal-sheet"))
                raw[1][raw[0].index(field)] = "duplicate"
                self.fake.seed(("formal-token", "formal-sheet"), raw)
                self.fake.seed(("formal-token", "business-sheet"), raw)
                with self.assertRaises(sync.FeishuSyncError):
                    self.fixture.import_formal()
                self.assertFalse(self.source.config["last_pull_complete"])
                self.assertEqual(self.fake.write_calls, [])
                self.assertEqual(self.db.query(Knowledge).count(), 0)
                raw[1][raw[0].index(field)] = ""
                self.fake.seed(("formal-token", "formal-sheet"), raw)

    def test_verified_physical_sheet_cannot_be_silently_rebound(self):
        self.source.config = {**self.source.config, "formal_bindings": {
            name: {"token": "formal-token", "sheet_id": sheet_id}
            for name, sheet_id in self.sheet_ids.items()
        }}
        self.sheet_ids["非标准内容"] = "replacement-sheet"
        with self.assertRaisesRegex(sync.FeishuSyncError, "绑定发生变化"):
            read_formal_tables(self.fake, self.source)
        self.assertEqual(self.fake.write_calls, [])

    def test_unreadable_or_truncated_sheet_never_triggers_missing_deprecation(self):
        self.fixture.import_formal()
        target = self.db.query(Knowledge).one()
        self.fake.write_calls.clear()
        self.source.config = {**self.source.config, "last_pull_complete": True}
        with patch.object(self.fake, "read_range", side_effect=RuntimeError("模拟非标准表读取失败")):
            with self.assertRaises(RuntimeError):
                self.fixture.import_formal()
        self.assertEqual(target.status, KnowledgeStatus.PUBLISHED)
        self.assertFalse(self.source.config["last_pull_complete"])
        self.assertEqual(self.fake.write_calls, [])
        self.seed_business()
        with patch.object(settings, "FEISHU_SYNC_MAX_ROWS", 1):
            with self.assertRaises(sync.FeishuSyncError):
                self.fixture.import_formal()
        self.assertEqual(target.status, KnowledgeStatus.PUBLISHED)

    def test_manual_move_to_inactive_sheet_updates_same_identity_and_stops_recall(self):
        self.fixture.import_formal()
        target = self.db.query(Knowledge).one()
        raw = self.fake.rows(("formal-token", "formal-sheet"))
        row = raw.pop()
        row[raw[0].index("生效状态")] = "已停用"
        row[raw[0].index("失效原因")] = "标准变更"
        self.fake.seed(("formal-token", "formal-sheet"), raw)
        self.fake.seed(("formal-token", "inactive-sheet"), [raw[0], row])
        result = self.fixture.import_formal()
        self.assertFalse(result["errors"], result)
        self.assertEqual(self.db.query(Knowledge).count(), 1)
        self.assertEqual(target.status, KnowledgeStatus.DEPRECATED)
        self.assertEqual(target.feishu_metadata["formal_sheet"], "已禁用")
        self.assertFalse(target.feishu_metadata["remote_missing"])
        row[raw[0].index("生效状态")] = "生效中"
        self.fake.seed(("formal-token", "inactive-sheet"), [raw[0], row])
        with self.assertRaises(sync.FeishuSyncError):
            self.fixture.import_formal()

    def test_baseline_routes_append_and_checks_all_sheets_on_retry(self):
        local = Knowledge(
            id="A-local", title="存量沉淀", content={"blocks": [{"type": "text", "value": "完整正文"}]},
            knowledge_origin="business_accumulation", category_id="cat-qc-standard",
            business_type="self_operated", applicable_categories=["手机"],
            status=KnowledgeStatus.PUBLISHED, created_by="tester",
        )
        self.db.add(local)
        self.db.flush()
        manifest = preview_baseline(self.db, self.source, client=self.fake)
        self.assertTrue(manifest["ready"], manifest)
        self.assertEqual(manifest["records"][0]["sheet"], "知识库主表")
        payload = {"manifest": manifest, "digest": manifest["digest"], "actor": "tester"}
        apply_baseline(self.db, self.source, payload, client=self.fake)
        self.assertEqual(self.rows("知识库主表")[-1]["答疑中台知识ID"], local.id)
        self.assertEqual(self.rows("非标准内容"), [])
        self.assertEqual(local.feishu_metadata["formal_sheet"], "知识库主表")
        self.assertFalse(local.feishu_metadata["remote_missing"])

    def test_confirmed_baseline_rejects_drift_in_other_sheet_before_writes(self):
        manifest = preview_baseline(self.db, self.source, client=self.fake)
        self.seed_business()
        with self.assertRaisesRegex(ValueError, "确认后正式库发生变化"):
            apply_baseline(self.db, self.source,
                           {"manifest": manifest, "digest": manifest["digest"], "actor": "tester"}, client=self.fake)
        self.assertEqual(self.fake.write_calls, [])

    def test_async_publish_intent_retry_uses_one_formal_record_and_one_draft_sheet(self):
        draft = self.fixture.safety.create()
        sync.deliver_draft(self.db, draft, client=self.fake)
        raw = self.fake.rows(("draft-token", "draft-sheet"))
        raw[1][raw[0].index("草稿状态")] = "已审核"
        self.fake.seed(("draft-token", "draft-sheet"), raw)
        sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        task = self.db.query(FeishuSyncTask).filter_by(task_type="publish").one()
        with self.assertRaises(TaskWaiting):
            execute_task(self.db, task, client=self.fake)
        execute_task(self.db, task, client=self.fake)
        execute_task(self.db, task, client=self.fake)
        self.assertEqual(len(self.rows("知识库主表")), 2)
        self.assertEqual(self.rows("非标准内容"), [])
        pull = self.db.query(FeishuSyncTask).filter_by(task_type="pull", draft_id=draft.id).one()
        execute_task(self.db, pull, client=self.fake)
        item = self.db.query(Knowledge).filter_by(feishu_record_key=draft.correlation_key).one()
        self.assertEqual(item.feishu_metadata["formal_sheet"], "知识库主表")

    def test_partial_publish_cannot_resume_in_a_different_sheet(self):
        draft = self.fixture.safety.create()
        sync.deliver_draft(self.db, draft, client=self.fake)
        raw = self.fake.rows(("draft-token", "draft-sheet"))
        raw[1][raw[0].index("草稿状态")] = "已审核"
        self.fake.seed(("draft-token", "draft-sheet"), raw)
        sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)
        sync._publish_to_formal(self.db, self.source, draft, client=self.fake, actor="tester", prepare_only=True)
        sync._publish_to_formal(self.db, self.source, draft, client=self.fake, actor="tester", defer_sync=True)
        business = self.fake.rows(("formal-token", "business-sheet"))
        standard = self.fake.rows(("formal-token", "formal-sheet"))
        business.append(standard.pop())
        self.fake.seed(("formal-token", "formal-sheet"), standard)
        self.fake.seed(("formal-token", "business-sheet"), business)
        self.fake.write_calls.clear()
        with self.assertRaisesRegex(sync.FeishuSyncError, "历史正文表"):
            sync._publish_to_formal(self.db, self.source, draft, client=self.fake, actor="tester", defer_sync=True)
        self.assertEqual(self.fake.write_calls, [])

    def test_offline_workbook_reads_only_bound_body_sheets_and_keeps_sheet_names(self):
        self.seed_business()
        book = Workbook()
        book.remove(book.active)
        for name, sheet_id in self.sheet_ids.items():
            sheet = book.create_sheet(name)
            for row in self.fake.rows(("formal-token", sheet_id)):
                sheet.append(row)
        book.create_sheet("个性化配置信息").append(["型号", "该品类专属字段"])
        stream = BytesIO()
        book.save(stream)
        rows = read_formal_workbook(stream.getvalue(), "知识库主表", product_name="手机",
                                    extra_sheet_names=["非标准内容", "已禁用"])
        self.assertEqual({r["_sheet"] for r in rows}, {"知识库主表", "非标准内容"})
        with self.assertRaises(HTTPException):
            read_formal_workbook(stream.getvalue(), "知识库主表", extra_sheet_names=["不存在"])
        rows[0]["知识关联键"] = rows[1]["知识关联键"]
        with self.assertRaises(HTTPException):
            plan_snapshot(self.db, self.source, rows)

    def test_all_twelve_categories_keep_their_own_configuration_fields(self):
        products = ["手机", "平板电脑", "耳机/耳麦", "笔记本", "游戏机", "游戏卡带",
                    "单电/微单机身", "单反机身", "相机镜头", "手写笔", "学习机", "智能手表"]
        for product in products:
            with self.subTest(product=product):
                self.source.product_name = product
                raw = self.fake.rows(("formal-token", "formal-sheet"))
                raw[1][raw[0].index("适用类目")] = product
                self.fake.seed(("formal-token", "formal-sheet"), raw)
                self.fake.seed(("formal-token", "model-config"), [[product + "专属字段"], ["原配置"]])
                before = self.fake.rows(("formal-token", "model-config"))
                self.assertEqual(len(table_rows(read_formal_tables(self.fake, self.source))), 1)
                self.assertEqual(self.fake.rows(("formal-token", "model-config")), before)
        self.assertEqual(self.fake.write_calls, [])


class FeishuFormalSheetSchemaTests(unittest.TestCase):
    def test_default_main_sheet_unifies_both_knowledge_origins(self):
        body = dict(name="手机来源", business_type="self_operated", product_name="手机",
                    draft_url="https://x.feishu.cn/wiki/draft", formal_url="https://x.feishu.cn/wiki/formal")
        source = FeishuSourceWrite(**body)
        self.assertEqual(source.formal_sheet, "知识库主表")
        self.assertEqual(source.nonstandard_sheet, "")

    def test_duplicate_and_auxiliary_destinations_are_rejected(self):
        body = dict(name="手机来源", business_type="self_operated", product_name="手机",
                    draft_url="https://x.feishu.cn/wiki/draft", formal_url="https://x.feishu.cn/wiki/formal")
        for fields in ({"nonstandard_sheet": "知识库主表"}, {"formal_sheet": "个性化配置信息"},
                       {"nonstandard_sheet": "品牌ID"}, {"inactive_sheet": "变更记录"}):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                FeishuSourceWrite(**body, **fields)
