"""聚合品类共用普通 Sheets，实际品类由“适用范围”往返保存。"""

from copy import deepcopy
from io import BytesIO
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from openpyxl import Workbook

from app.models.feishu_knowledge import FeishuKnowledgeDraft
from app.models.integration import IntegrationIngestion
from app.models.knowledge import Knowledge, KnowledgeStatus
from app.schemas.feishu_knowledge import FeishuSourceWrite
from app.services import feishu_sync as sync
from app.services.feishu_baseline import apply_baseline, preview_baseline
from app.services.feishu_matching import match_ingestion, queue_ingestion, sources_for_knowledge
from app.services.feishu_scope import category_names
from app.services.feishu_knowledge import plan_snapshot, read_formal_workbook
from app.services.feishu_sheet import (
    DRAFT_HEADERS, DRAFT_TECH_HEADERS, FORMAL_HEADERS, FeishuSheetError,
    decode_source_scope, encode_scope, parse_draft_rows, parse_formal_rows,
)
from app.services.knowledge_governance import knowledge_version, require_local_scope
from backend.tests import test_feishu_workflow as workflow


FORMAL_KEY = ("formal-token", "formal-sheet")
DRAFT_KEY = ("draft-token", "draft-sheet")


class FeishuAggregatedSheetTests(unittest.TestCase):
    def setUp(self):
        self.fixture = workflow.FeishuWorkflowTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.db, self.source, self.fake = self.fixture.db, self.fixture.source, self.fixture.fake
        self.source.business_type, self.source.product_name = "aggregated", "聚合回收"
        self.template = self.fixture.candidate()
        self.template.candidate_payload = deepcopy(self.template.candidate_payload)
        self.template.candidate_payload["knowledge"].update(
            business_type="aggregated", applicable_categories=["洗衣机"],
        )
        self.formal_headers = [h for h in [*FORMAL_HEADERS, "知识关联键"] if h != "适用类目"]
        self.draft_headers = [h for h in [*DRAFT_HEADERS, *DRAFT_TECH_HEADERS] if h != "适用类目"]
        self.fake.seed(FORMAL_KEY, [self.formal_headers])
        self.fake.seed(DRAFT_KEY, [self.draft_headers])
        self.db.flush()

    def candidate(self, category, identity):
        item = IntegrationIngestion(
            id=identity, event_id=identity, idempotency_key=identity,
            source_system="answer-hub", source_conversation_id=identity,
            status="candidate_pending", review_status="pending",
            candidate_payload=deepcopy(self.template.candidate_payload),
            review_metadata=deepcopy(self.template.review_metadata),
        )
        item.candidate_payload["knowledge"].update(
            title=category + "新知识", applicable_categories=[category],
        )
        self.db.add(item)
        self.db.flush()
        return item

    def formal(self, category, title=None, **updates):
        fields = {
            "主标题": title or category + "知识", "知识内容": category + "检测方法",
            "适用范围": category, "知识来源": "总部标准", "知识分类": "质检标准",
            "生效状态": "生效中", "使用对象": "答疑", "来源版本": "v1",
            **updates,
        }
        rows = self.fake.rows(FORMAL_KEY)
        rows.append([fields.get(h, "") for h in rows[0]])
        self.fake.seed(FORMAL_KEY, rows)

    def parsed(self):
        return parse_formal_rows(self.fake.rows(FORMAL_KEY), product_name="聚合回收")

    def approve(self, draft, **edits):
        sync.deliver_draft(self.db, draft, client=self.fake)
        rows = self.fake.rows(DRAFT_KEY)
        row = next(r for r in rows[1:] if r[rows[0].index("草稿ID")] == draft.id)
        for name, value in {**edits, "草稿状态": "已审核"}.items():
            row[rows[0].index(name)] = value
        self.fake.seed(DRAFT_KEY, rows)
        result = sync.poll_reviews(self.db, self.source, client=self.fake)
        self.assertEqual(result["counts"]["published"], 1, result)

    def test_plain_scope_is_categories_instead_of_brands(self):
        self.formal("洗衣机、冰箱；空调")
        row = self.parsed()[0]
        self.assertEqual(row["适用类目"], "洗衣机\n冰箱\n空调")
        self.assertEqual(decode_source_scope(row["适用范围"], product_name="聚合回收"), ([], [], []))
        result = sync.import_formal(self.db, self.source, client=self.fake)
        self.assertEqual(result["counts"]["created"], 1, result)
        item = self.db.query(Knowledge).one()
        self.assertEqual(item.applicable_categories, ["洗衣机", "冰箱", "空调"])
        self.assertEqual(item.applicable_brands, [])
        self.assertNotIn("适用类目", self.fake.rows(FORMAL_KEY)[0])

    def test_structured_scope_keeps_category_brand_model_and_scene(self):
        scope = encode_scope(["美的"], ["M-1"], ["上门"], categories=["洗衣机", "冰箱"])
        self.formal(scope)
        result = sync.import_formal(self.db, self.source, client=self.fake)
        self.assertEqual(result["counts"]["created"], 1, result)
        item = self.db.query(Knowledge).one()
        self.assertEqual(item.applicable_categories, ["洗衣机", "冰箱"])
        self.assertEqual(item.applicable_brands, ["美的"])
        self.assertEqual(item.applicable_models, ["M-1"])
        self.assertEqual(item.applicable_scenes, ["上门"])

    def test_ambiguous_or_self_operated_scope_is_rejected_without_writes(self):
        for scope in ("", "通用", "聚合回收", "手机", "洗衣机、手机",
                      '{"品牌":["美的"],"机型":[],"场景":[]}', '{"品类":[]}'):
            with self.subTest(scope=scope):
                self.fake.seed(FORMAL_KEY, [self.formal_headers])
                self.formal(scope)
                before = self.fake.rows(FORMAL_KEY)
                with self.assertRaises(sync.FeishuSyncError):
                    sync.import_formal(self.db, self.source, client=self.fake)
                self.assertEqual(self.fake.rows(FORMAL_KEY), before)
        self.assertEqual(self.fake.write_calls, [])
        self.assertEqual(self.db.query(Knowledge).count(), 0)

    def test_legacy_category_column_must_agree_with_actual_scope(self):
        self.formal("洗衣机")
        rows = self.fake.rows(FORMAL_KEY)
        rows[0].append("适用类目")
        rows[1].append("冰箱")
        with self.assertRaises(FeishuSheetError):
            parse_formal_rows(rows, product_name="聚合回收")
        rows[1][-1] = "洗衣机"
        self.assertEqual(parse_formal_rows(rows, product_name="聚合回收")[0]["适用类目"], "洗衣机")

    def test_two_categories_route_to_one_source_and_self_operated_stays_out(self):
        for category in ("洗衣机", "冰箱"):
            item = self.candidate(category, "route-" + category)
            self.assertTrue(queue_ingestion(self.db, item))
            self.assertEqual(item.review_metadata["feishu"]["source_ids"], [self.source.id])
            with self.assertRaises(HTTPException):
                require_local_scope(self.db, item.candidate_payload["knowledge"])
        for category in ("手机", "平板电脑", "耳机/耳麦", "笔记本", "游戏机", "游戏卡带",
                         "单电/微单机身", "单反机身", "相机镜头", "手写笔", "学习机", "智能手表"):
            with self.subTest(category=category):
                self.assertFalse(sources_for_knowledge(self.db, {
                    "business_type": "aggregated", "applicable_categories": [category],
                }))
        self.source.config = {**self.source.config, "takeover_enabled": False}
        require_local_scope(self.db, {"business_type": "aggregated", "applicable_categories": ["洗衣机"]})

    def test_category_ids_resolve_from_local_cache_for_routing_and_export(self):
        snapshot = {"applicable_categories": [
            {"categoryId": "201", "categoryName": "洗衣机"},
            {"categoryId": "202", "categoryName": "冰箱"},
            {"categoryId": "101", "categoryName": "手机"},
        ]}
        with patch("app.routes.manhattan._read_cache", return_value=snapshot):
            item = self.candidate("201", "id-candidate")
            self.assertTrue(queue_ingestion(self.db, item))
            match_ingestion(self.db, self.source, item.id)
            draft = self.db.query(FeishuKnowledgeDraft).one()
            self.assertEqual(draft.fields["适用范围"], "洗衣机")
            self.assertEqual(draft.fields["适用类目"], "洗衣机")
            self.assertEqual(category_names(["201", "202"]), ["洗衣机", "冰箱"])
            self.assertFalse(sources_for_knowledge(self.db, {
                "business_type": "aggregated", "applicable_categories": ["101"],
            }))

    def test_id_candidate_matches_existing_category_name_without_duplicate_draft(self):
        self.formal("洗衣机")
        sync.import_formal(self.db, self.source, client=self.fake)
        target = self.db.query(Knowledge).one()
        snapshot = {"applicable_categories": [{"categoryId": "201", "categoryName": "洗衣机"}]}
        item = self.candidate("201", "id-existing-candidate")
        with patch("app.routes.manhattan._read_cache", return_value=snapshot), patch(
            "app.services.feishu_matching._compare", return_value={
                "relation": "covered", "matched_ids": [target.id], "reason": "适用品类与正文均覆盖",
            },
        ):
            match_ingestion(self.db, self.source, item.id)
        self.assertEqual(item.review_metadata["feishu"]["status"], "covered")
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 0)

    def test_missing_and_unresolved_categories_hold_instead_of_guessing(self):
        with patch("app.routes.manhattan._read_cache", return_value={}):
            for categories in ([], ["999999"], ["洗衣机", "手机"]):
                item = self.candidate("洗衣机", "hold-" + str(len(self.db.new)) + str(categories))
                item.candidate_payload = {**item.candidate_payload, "knowledge": {
                    **item.candidate_payload["knowledge"], "applicable_categories": categories,
                }}
                self.assertTrue(queue_ingestion(self.db, item))
                self.assertEqual(item.status, "feishu_scope_hold")
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 0)

    def test_match_never_uses_an_unrelated_category_as_covered_knowledge(self):
        self.formal("冰箱")
        sync.import_formal(self.db, self.source, client=self.fake)
        with patch("app.services.feishu_matching._compare") as compare:
            match_ingestion(self.db, self.source, self.template.id)
        compare.assert_not_called()
        draft = self.db.query(FeishuKnowledgeDraft).one()
        self.assertEqual(draft.fields["适用范围"], "洗衣机")
        self.assertIsNone(draft.target_knowledge_id)

    def test_partial_category_coverage_cannot_hide_a_cross_category_candidate(self):
        self.formal("洗衣机")
        sync.import_formal(self.db, self.source, client=self.fake)
        target = self.db.query(Knowledge).one()
        self.template.candidate_payload = {**self.template.candidate_payload, "knowledge": {
            **self.template.candidate_payload["knowledge"], "applicable_categories": ["洗衣机", "冰箱"],
        }}
        with patch("app.services.feishu_matching._compare", return_value={
            "relation": "covered", "matched_ids": [target.id], "reason": "正文相同",
        }):
            match_ingestion(self.db, self.source, self.template.id)
        draft = self.db.query(FeishuKnowledgeDraft).one()
        self.assertEqual(draft.fields["适用范围"], "洗衣机\n冰箱")
        self.assertIsNone(draft.target_knowledge_id)

    def test_supplement_routes_to_original_aggregated_knowledge_and_keeps_identity(self):
        self.formal("洗衣机")
        sync.import_formal(self.db, self.source, client=self.fake)
        target = self.db.query(Knowledge).one()
        identity, key = target.id, target.feishu_record_key
        with patch("app.services.feishu_matching._compare", return_value={
            "relation": "supplement", "matched_ids": [identity], "target_id": identity,
            "reason": "补齐同品类检测步骤", "merged_content": "洗衣机原规则与完整新增步骤",
        }):
            match_ingestion(self.db, self.source, self.template.id)
        draft = self.db.query(FeishuKnowledgeDraft).one()
        self.assertEqual(draft.target_knowledge_id, identity)
        self.assertEqual(draft.correlation_key, key)
        self.approve(draft)
        self.assertEqual(self.db.query(Knowledge).count(), 1)
        self.assertEqual(target.applicable_categories, ["洗衣机"])
        self.assertEqual(target.id, identity)

    def test_narrower_candidate_cannot_auto_rewrite_cross_category_knowledge(self):
        self.formal("洗衣机、冰箱")
        sync.import_formal(self.db, self.source, client=self.fake)
        target = self.db.query(Knowledge).one()
        with patch("app.services.feishu_matching._compare", return_value={
            "relation": "update", "matched_ids": [target.id], "target_id": target.id,
            "reason": "只有洗衣机规则改变", "merged_content": "不应覆盖冰箱的规则",
        }):
            match_ingestion(self.db, self.source, self.template.id)
        draft = self.db.query(FeishuKnowledgeDraft).one()
        self.assertIsNone(draft.target_knowledge_id)
        self.assertEqual(draft.fields["适用范围"], "洗衣机")
        self.assertEqual(target.applicable_categories, ["洗衣机", "冰箱"])

    def test_direct_standard_edit_updates_same_id_and_actual_scope(self):
        self.formal("洗衣机")
        sync.import_formal(self.db, self.source, client=self.fake)
        target = self.db.query(Knowledge).one()
        identity, key = target.id, target.feishu_record_key
        rows = self.fake.rows(FORMAL_KEY)
        rows[1][rows[0].index("适用范围")] = "洗衣机、冰箱"
        rows[1][rows[0].index("知识内容")] = "人工维护的统一标准"
        self.fake.seed(FORMAL_KEY, rows)
        result = sync.import_formal(self.db, self.source, client=self.fake)
        self.assertEqual(result["counts"]["updated"], 1, result)
        self.assertEqual(target.id, identity)
        self.assertEqual(target.feishu_record_key, key)
        self.assertEqual(target.applicable_categories, ["洗衣机", "冰箱"])
        self.assertEqual(target.applicable_brands, [])

    def test_generated_drafts_approval_revision_and_backfill_share_one_pair_of_sheets(self):
        for category in ("洗衣机", "冰箱"):
            item = self.candidate(category, "flow-" + category)
            with patch("app.services.feishu_matching._compare", return_value={
                "relation": "new", "matched_ids": [], "reason": "新增知识",
            }):
                match_ingestion(self.db, self.source, item.id)
            draft = self.db.get(FeishuKnowledgeDraft, item.review_metadata["feishu"]["draft_ids"][0])
            self.approve(draft, 知识内容=category + "人工批准正文")
        self.assertEqual(self.db.query(Knowledge).count(), 2)
        targets = {k.applicable_categories[0]: k for k in self.db.query(Knowledge).all()}
        target = targets["洗衣机"]
        identity, key = target.id, target.feishu_record_key
        draft = sync.create_draft(
            self.db, self.source,
            fields={"主标题": "洗衣机修订", "知识内容": "完整修订正文", "适用范围": "洗衣机",
                    "知识分类": "质检标准", "知识来源": "业务沉淀", "使用对象": "答疑"},
            change_type="修改", target_knowledge_id=identity, base_version=knowledge_version(target), actor="tester",
        )
        self.approve(draft)
        self.assertEqual(target.id, identity)
        self.assertEqual(target.feishu_record_key, key)
        self.assertEqual(target.applicable_categories, ["洗衣机"])
        self.assertEqual(target.content["blocks"][0]["value"], "完整修订正文")
        self.assertEqual(self.db.query(Knowledge).count(), 2)
        result = sync.import_formal(self.db, self.source, client=self.fake)
        self.assertEqual(result["counts"]["unchanged"], 2, result)
        self.assertEqual({row["答疑中台知识ID"] for row in self.parsed()}, {k.id for k in targets.values()})
        self.assertNotIn("适用类目", self.fake.rows(DRAFT_KEY)[0])
        self.assertNotIn("适用类目", self.fake.rows(FORMAL_KEY)[0])

    def test_manual_draft_registration_uses_scope_categories(self):
        fields = {"主标题": "人工冰箱知识", "知识内容": "人工正文", "适用范围": "冰箱",
                  "知识分类": "质检标准", "知识来源": "业务沉淀", "草稿状态": "待审核",
                  "变更类型": "新增", "使用对象": "答疑"}
        self.fake.seed(DRAFT_KEY, [self.draft_headers, [fields.get(h, "") for h in self.draft_headers]])
        result = sync.poll_reviews(self.db, self.source, client=self.fake)
        self.assertEqual(result["counts"]["registered"], 1, result)
        draft = self.db.query(FeishuKnowledgeDraft).one()
        self.assertEqual(draft.fields["适用类目"], "冰箱")
        self.approve(draft)
        self.assertEqual(self.db.query(Knowledge).one().applicable_categories, ["冰箱"])

    def test_baseline_exports_all_aggregated_categories_without_adding_columns(self):
        for index, category in enumerate(("洗衣机", "冰箱")):
            self.db.add(Knowledge(
                id=f"A-local-{index}", title=category, subtitles=[], content={"blocks": [
                    {"type": "text", "value": category + "正文"},
                ]}, business_type="aggregated", knowledge_origin="business_accumulation",
                category_id="cat-qc-standard", status=KnowledgeStatus.PUBLISHED,
                applicable_categories=[category], applicable_brands=[], applicable_models=[],
                source="manual", created_by="tester",
            ))
        self.db.flush()
        manifest = preview_baseline(self.db, self.source, client=self.fake)
        self.assertTrue(manifest["ready"], manifest["blockers"])
        self.assertEqual(manifest["total"], 2)
        apply_baseline(self.db, self.source, {"manifest": manifest, "digest": manifest["digest"], "actor": "tester"},
                       client=self.fake)
        self.assertEqual({r["适用范围"] for r in self.parsed()}, {"洗衣机", "冰箱"})
        self.assertEqual(self.db.query(Knowledge).count(), 2)
        self.assertNotIn("适用类目", self.fake.rows(FORMAL_KEY)[0])

    def test_source_configuration_requires_a_single_aggregated_pool(self):
        body = {"name": "聚合回收", "business_type": "aggregated", "product_name": "聚合回收",
                "draft_url": "https://x.feishu.cn/wiki/draft", "formal_url": "https://x.feishu.cn/wiki/formal"}
        self.assertEqual(FeishuSourceWrite(**body).product_name, "聚合回收")
        for category in ("洗衣机", "冰箱"):
            with self.assertRaises(ValueError):
                FeishuSourceWrite(**{**body, "product_name": category})
        with self.assertRaises(ValueError):
            FeishuSourceWrite(**{**body, "business_type": "self_operated", "product_name": "洗衣机"})
        self.assertFalse(FeishuSourceWrite(**{**body, "product_name": "洗衣机", "enabled": False}).enabled)

    def test_offline_reconciliation_accepts_pool_without_category_column(self):
        self.formal("冰箱", 知识关联键="K-00099")
        book = Workbook()
        book.active.title = self.source.config["formal_sheet"]
        for row in self.fake.rows(FORMAL_KEY):
            book.active.append(row)
        stream = BytesIO()
        book.save(stream)
        book.close()
        rows = read_formal_workbook(stream.getvalue(), self.source.config["formal_sheet"], product_name="聚合回收")
        plan = plan_snapshot(self.db, self.source, rows)
        self.assertEqual(plan["counts"]["create"], 1)
        self.assertEqual(plan["operations"][0]["fields"]["适用类目"], "冰箱")
        self.assertEqual(self.db.query(Knowledge).count(), 0)
