"""短编号的真实业务路径回归；生产序列另用本地 PostgreSQL 验证。"""

import unittest
from unittest.mock import Mock, patch

from backend.tests import test_feishu_safety as safety
from app.models.feishu_knowledge import FeishuKnowledgeDraft, FeishuKnowledgeLink
from app.models.knowledge import Knowledge
from app.services import feishu_identifiers as identifiers
from app.services import feishu_sync as sync
from app.services.feishu_sheet import DRAFT_HEADERS, DRAFT_TECH_HEADERS, parse_draft_rows
from app.services.feishu_baseline import apply_baseline, preview_baseline


class FeishuIdentifierTests(unittest.TestCase):
    def setUp(self):
        self.fixture = safety.FeishuSafetyTests()
        self.fixture.setUp()
        self.db, self.source, self.fake = self.fixture.db, self.fixture.source, self.fixture.fake
        self.addCleanup(self.fixture.tearDown)

    def manual_rows(self, *overrides):
        fields = {
            "主标题": "人工新增知识", "知识内容": "业务正文", "知识分类": "质检标准",
            "知识来源": "业务沉淀", "变更类型": "新增", "适用范围": "通用",
            "适用类目": "手机", "使用对象": "双方", "草稿状态": "待审核",
        }
        headers = [*DRAFT_HEADERS, *DRAFT_TECH_HEADERS]
        rows = [{**fields, **values} for values in overrides]
        self.fake.seed(
            ("draft-token", "draft-sheet"),
            [headers, *[[row.get(h, "") for h in headers] for row in rows]],
        )

    def poll(self):
        return sync.poll_reviews(self.db, self.source, client=self.fake, defer_publish=True)

    def test_short_ids_are_persisted_and_idempotent_before_delivery(self):
        first = self.fixture.create()
        repeated = self.fixture.create()
        second = self.fixture.create(主标题="另一条知识")
        self.assertEqual((first.id, first.correlation_key), ("D-00001", "K-00001"))
        self.assertEqual(repeated.id, first.id)
        self.assertEqual((second.id, second.correlation_key), ("D-00002", "K-00002"))
        sync.deliver_draft(self.db, first, client=self.fake)
        row = parse_draft_rows(self.fake.rows(("draft-token", "draft-sheet")))[0]
        self.assertEqual((row["草稿ID"], row["知识关联键"]), ("D-00001", "K-00001"))

    def test_short_draft_keeps_legacy_knowledge_key_on_revision(self):
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        old_key = "K-" + "a" * 32
        rows[1][rows[0].index("知识关联键")] = old_key
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        sync.import_formal(self.db, self.source, client=self.fake, actor="tester")
        target = self.db.query(Knowledge).one()
        draft = self.fixture.create(target)
        self.assertEqual(draft.id, "D-00001")
        self.assertEqual(draft.correlation_key, old_key)
        self.assertEqual(target.feishu_record_key, old_key)
        self.fixture.approve(draft, 知识内容="修订后的正文")
        self.assertEqual(self.db.query(Knowledge).count(), 1)
        self.assertEqual(self.db.query(Knowledge).one().id, target.id)
        self.assertEqual(self.db.query(Knowledge).one().feishu_record_key, old_key)

    def test_allocator_skips_existing_draft_id_and_knowledge_key(self):
        first = self.fixture.create()
        with patch.object(identifiers, "_next_number", side_effect=[1, 2]):
            self.assertEqual(identifiers.new_draft_id(self.db), "D-00002")
        with patch.object(identifiers, "_next_number", side_effect=[1, 2]):
            self.assertEqual(identifiers.new_correlation_key(self.db), "K-00002")
        self.assertEqual(first.id, "D-00001")

    def test_allocator_skips_key_held_only_by_formal_knowledge(self):
        sync.import_formal(self.db, self.source, client=self.fake, actor="tester")
        item = self.db.query(Knowledge).one()
        self.db.query(FeishuKnowledgeLink).delete()
        item.feishu_record_key = "K-00001"
        self.db.flush()
        with patch.object(identifiers, "_next_number", side_effect=[1, 2]):
            self.assertEqual(identifiers.new_correlation_key(self.db), "K-00002")

    def test_allocator_skips_key_held_only_by_link(self):
        self.db.add(FeishuKnowledgeLink(
            id="fsl-reserved", source_id=self.source.id, correlation_key="K-00001",
        ))
        self.db.flush()
        self.assertEqual(identifiers.new_correlation_key(self.db), "K-00002")

    def test_import_reserves_keys_from_rows_not_yet_imported(self):
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        reserved_row = list(rows[1])
        reserved_row[rows[0].index("主标题")] = "已有短关联键的知识"
        reserved_row[rows[0].index("知识关联键")] = "K-00001"
        self.fake.seed(("formal-token", "formal-sheet"), [*rows, reserved_row])
        result = sync.import_formal(self.db, self.source, client=self.fake, actor="tester")
        self.assertEqual(result["counts"]["blocked"], 0)
        self.assertEqual(result["counts"]["created"], 2)
        self.assertEqual(
            {item.feishu_record_key for item in self.db.query(Knowledge).all()},
            {"K-00001", "K-00002"},
        )

    def test_manual_blank_ids_get_short_ids_and_keep_recovery(self):
        self.manual_rows({})
        with patch.object(self.fake, "write_range", side_effect=RuntimeError("首次补写前断网")):
            self.assertEqual(self.poll()["counts"]["blocked"], 1)
        draft = self.db.query(FeishuKnowledgeDraft).one()
        self.assertEqual((draft.id, draft.correlation_key), ("D-00001", "K-00001"))
        self.assertEqual(self.poll()["counts"]["registered"], 1)
        self.assertEqual(self.db.query(FeishuKnowledgeDraft).count(), 1)
        row = parse_draft_rows(self.fake.rows(("draft-token", "draft-sheet")))[0]
        self.assertEqual((row["草稿ID"], row["知识关联键"]), (draft.id, draft.correlation_key))

    def test_manual_registration_reserves_later_row_ids_and_keys(self):
        self.manual_rows({}, {"主标题": "已填编号的知识", "草稿ID": "D-00001", "知识关联键": "K-00001"})
        result = self.poll()
        self.assertEqual(result["counts"]["blocked"], 0)
        self.assertEqual(result["counts"]["registered"], 2)
        rows = parse_draft_rows(self.fake.rows(("draft-token", "draft-sheet")))
        self.assertEqual((rows[0]["草稿ID"], rows[0]["知识关联键"]), ("D-00002", "K-00002"))
        self.assertEqual((rows[1]["草稿ID"], rows[1]["知识关联键"]), ("D-00001", "K-00001"))

    def test_existing_manual_long_id_and_custom_key_are_preserved(self):
        old_id = "fsd-" + "b" * 32
        self.manual_rows({"草稿ID": old_id, "知识关联键": "K-manual-existing"})
        self.assertEqual(self.poll()["counts"]["registered"], 1)
        draft = self.db.query(FeishuKnowledgeDraft).one()
        self.assertEqual((draft.id, draft.correlation_key), (old_id, "K-manual-existing"))
        self.assertEqual(draft.fields["草稿ID"], old_id)

    def test_numbers_expand_after_five_digits_without_wrapping(self):
        with patch.object(identifiers, "_next_number", return_value=100000):
            self.assertEqual(identifiers.new_draft_id(self.db), "D-100000")
            self.assertEqual(identifiers.new_correlation_key(self.db), "K-100000")

    def test_baseline_allocates_short_key_only_after_confirmation_and_recovers(self):
        sync.import_formal(self.db, self.source, client=self.fake, actor="tester")
        item = self.db.query(Knowledge).one()
        item.feishu_source_id = item.feishu_record_key = None
        self.db.flush()
        headers = self.fake.rows(("formal-token", "formal-sheet"))[0]
        self.fake.seed(("formal-token", "formal-sheet"), [headers])
        with patch.object(identifiers, "_next_number", side_effect=AssertionError("预览不能取号")):
            plan = preview_baseline(self.db, self.source, client=self.fake)
            again = preview_baseline(self.db, self.source, client=self.fake)
        self.assertEqual(plan["digest"], again["digest"])
        self.assertFalse(plan["records"][0]["key"])
        payload = {"manifest": plan, "digest": plan["digest"], "actor": "tester"}
        original = self.fake.append_row
        def lose_response(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("写入成功后响应丢失")
        with patch.object(self.fake, "append_row", side_effect=lose_response):
            with self.assertRaises(RuntimeError):
                apply_baseline(self.db, self.source, payload, client=self.fake)
        self.assertFalse(payload["manifest"]["records"][0]["key"])
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        key = rows[1][rows[0].index("知识关联键")]
        self.assertRegex(key, r"^K-\d{5}$")
        apply_baseline(self.db, self.source, payload, client=self.fake)
        self.assertEqual(len(self.fake.rows(("formal-token", "formal-sheet"))), 2)
        self.assertEqual(item.feishu_record_key, key)

    def test_baseline_recovers_remote_short_key_when_transaction_was_lost(self):
        sync.import_formal(self.db, self.source, client=self.fake, actor="tester")
        item = self.db.query(Knowledge).one()
        item.feishu_source_id = item.feishu_record_key = None
        self.db.flush()
        headers = self.fake.rows(("formal-token", "formal-sheet"))[0]
        self.fake.seed(("formal-token", "formal-sheet"), [headers])
        plan = preview_baseline(self.db, self.source, client=self.fake)
        payload = {"manifest": plan, "digest": plan["digest"], "actor": "tester"}
        original = self.fake.append_row
        def lose_response(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("写入成功后进程退出")
        with patch.object(self.fake, "append_row", side_effect=lose_response):
            with self.assertRaises(RuntimeError):
                apply_baseline(self.db, self.source, payload, client=self.fake)
        self.source.config = {k: v for k, v in self.source.config.items() if k != "baseline_reserved_keys"}
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        key = rows[1][rows[0].index("知识关联键")]
        with patch.object(identifiers, "_next_number", side_effect=AssertionError("恢复不能重新取号")):
            apply_baseline(self.db, self.source, payload, client=self.fake)
        self.assertEqual(item.feishu_record_key, key)
        self.assertEqual(len(self.fake.rows(("formal-token", "formal-sheet"))), 2)


class FeishuSequenceTests(unittest.TestCase):
    def test_production_allocator_uses_database_sequence(self):
        db = Mock()
        db.execute.return_value.scalar_one.return_value = 42
        self.assertEqual(identifiers._next_number(db, "D"), 42)
        statement, parameters = db.execute.call_args.args
        self.assertIn("nextval", str(statement))
        self.assertEqual(parameters, {"sequence_name": "feishu_draft_number_seq"})
