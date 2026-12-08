"""统一知识库的真实维护路径回归：人工改文、重试、冲突和表格调列。"""

import unittest

from backend.tests.test_feishu_unified import FeishuSyncTests
from app.core.config import settings
from app.models.feishu_knowledge import FeishuKnowledgeDraft
from app.models.knowledge import Knowledge, KnowledgeStatus, KnowledgeVectorTask
from app.services import feishu_sync as sync
from app.services.feishu_sheet import FORMAL_HEADERS, parse_formal_rows
from app.services.knowledge_governance import knowledge_version


class FeishuSafetyTests(unittest.TestCase):
    def setUp(self):
        self.fixture = FeishuSyncTests()
        self.fixture.setUp()
        self.db = self.fixture.db
        self.source = self.fixture.source
        self.fake = self.fixture.fake
        # 独立测试不依赖旧样例的列序。
        fields = dict(zip(FORMAL_HEADERS, self.fake.rows(("formal-token", "formal-sheet"))[1]))
        fields.update({"适用类目": "手机", "来源版本": "v1", "使用对象": "答疑和百晓生共用"})
        self.fake.seed(
            ("formal-token", "formal-sheet"),
            [[*FORMAL_HEADERS, "知识关联键"], [fields.get(h, "") for h in FORMAL_HEADERS] + [""]],
        )

    def tearDown(self):
        self.fixture.tearDown()

    def create(self, target=None, **overrides):
        fields = {
            "主标题": "业务知识", "知识内容": "原始生成正文 A",
            "知识分类": "质检标准", "知识来源": "业务沉淀",
            "适用范围": "通用", "适用类目": "手机", "使用对象": "答疑和百晓生共用",
        }
        fields.update(overrides)
        return sync.create_draft(
            self.db, self.source, fields=fields, change_type="修改" if target else "新增",
            target_knowledge_id=target.id if target else None,
            base_version=knowledge_version(target) if target else "", actor="tester",
        )

    def approve(self, draft, **edits):
        sync.deliver_draft(self.db, draft, client=self.fake)
        rows = self.fake.rows(("draft-token", "draft-sheet"))
        row = next(row for row in rows[1:] if row[rows[0].index("草稿ID")] == draft.id)
        for name, value in {**edits, "草稿状态": "已审核"}.items():
            row[rows[0].index(name)] = value
        self.fake.seed(("draft-token", "draft-sheet"), rows)
        return sync.poll_reviews(self.db, self.source, client=self.fake, actor="tester")

    def test_publish_uses_human_approved_fields_and_keeps_original_generation(self):
        draft = self.create()
        result = self.approve(draft, 知识内容="人工批准正文 B", 主标题="人工修改的标题")
        self.assertEqual(result["counts"]["published"], 1)
        item = self.db.query(Knowledge).filter(Knowledge.feishu_record_key == draft.correlation_key).one()
        self.assertEqual(item.title, "人工修改的标题")
        self.assertEqual(item.content["blocks"][0]["value"], "人工批准正文 B")
        self.assertEqual(draft.fields["知识内容"], "原始生成正文 A")

    def test_identical_new_request_reuses_draft_and_correlation_key(self):
        first, second = self.create(), self.create()
        self.assertEqual(first.id, second.id)
        self.assertEqual(first.correlation_key, second.correlation_key)
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 1)

    def test_publish_follows_actual_header_order_and_preserves_foreign_columns(self):
        self.fixture._import()
        target = self.db.query(Knowledge).one()
        draft = self.create(target)
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        rows = [[row[5], *row[:5], *row[6:], "外部保留值"] for row in rows]
        rows[0][-1] = "其他系统字段"
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        self.approve(draft)
        after = self.fake.rows(("formal-token", "formal-sheet"))
        parsed = parse_formal_rows(after)[0]
        self.assertEqual(parsed["主标题"], "业务知识")
        self.assertEqual(parsed["知识内容"], "原始生成正文 A")
        self.assertEqual(after[1][-1], "外部保留值")

    def test_stale_revision_does_not_override_new_formal_content(self):
        self.fixture._import()
        draft = self.create(self.db.query(Knowledge).one())
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        rows[1][rows[0].index("知识内容")] = "其他维护者的新版本"
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        result = self.approve(draft)
        self.assertEqual(result["counts"]["published"], 0)
        self.assertIn(draft.status, {"blocked_version", "publish_failed"})
        self.assertEqual(parse_formal_rows(self.fake.rows(("formal-token", "formal-sheet")))[0]["知识内容"], "其他维护者的新版本")

    def test_revision_missing_formal_target_is_blocked_instead_of_created(self):
        self.fixture._import()
        draft = self.create(self.db.query(Knowledge).one())
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        self.fake.seed(("formal-token", "formal-sheet"), rows[:1])
        result = self.approve(draft)
        self.assertEqual(result["counts"]["published"], 0)
        self.assertEqual(len(self.fake.rows(("formal-token", "formal-sheet"))), 1)

    def test_all_duplicate_formal_keys_are_blocked_before_writes(self):
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        rows[1][-1] = "K-duplicate"
        rows.append(list(rows[1]))
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        result = self.fixture._import()
        self.assertEqual(result["counts"]["blocked"], 2)
        self.assertEqual(self.db.query(Knowledge).count(), 0)
        self.assertEqual(self.fake.write_calls, [])

    def test_unknown_existing_id_is_not_treated_as_new(self):
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        rows[1][1] = "A-unknown"
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        result = self.fixture._import()
        self.assertEqual(result["counts"]["blocked"], 1)
        self.assertEqual(self.db.query(Knowledge).count(), 0)

    def test_cannot_bind_model_configuration_or_other_business(self):
        item = Knowledge(
            id="A-old", title="机型配置", content={}, category_id="cat-qc-standard",
            status=KnowledgeStatus.PUBLISHED, knowledge_origin="model_configuration",
            business_type="aggregated", created_by="tester",
        )
        self.db.add(item)
        self.db.flush()
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        rows[1][1] = item.id
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        result = self.fixture._import()
        self.assertEqual(result["counts"]["blocked"], 1)
        self.assertEqual(item.knowledge_origin, "model_configuration")
        self.assertEqual(item.business_type, "aggregated")

    def test_import_queues_index_and_retains_applicability(self):
        self.fixture._import()
        item = self.db.query(Knowledge).one()
        self.assertEqual(item.applicable_categories, ["手机"])
        self.assertEqual(self.db.query(KnowledgeVectorTask).filter_by(knowledge_id=item.id, status="queued").count(), 1)

    def test_wrong_id_with_existing_key_is_blocked(self):
        self.fixture._import()
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        rows[1][1] = "A-other"
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        self.assertEqual(self.fixture._import()["counts"]["blocked"], 1)


if __name__ == "__main__":
    unittest.main()
