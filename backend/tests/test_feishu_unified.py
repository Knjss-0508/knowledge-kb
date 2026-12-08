import copy
from itertools import count
import unittest
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models.feishu_knowledge import FeishuKnowledgeDraft, FeishuKnowledgeSource
from app.models.knowledge import Category, Knowledge
from app.services import feishu_sync as sync
from app.services.feishu_sheet import (
    DRAFT_HEADERS,
    FORMAL_HEADERS,
    build_draft_row,
)


FORMAL_KEY = "知识关联键"
DRAFT_KEY = "知识关联键"


class FakeFeishuClient:
    """内存假飞书：按表头行读写，用于离线验证同步与发布机制。"""

    def __init__(self) -> None:
        self.urls = {
            "https://x.feishu.cn/wiki/draft": ("draft-token", "draft-sheet"),
            "https://x.feishu.cn/wiki/formal": ("formal-token", "formal-sheet"),
        }
        self.books: dict[tuple[str, str], list[list]] = {}
        self.write_calls: list[tuple] = []

    def seed(self, key, rows):
        self.books[key] = copy.deepcopy(rows)

    def rows(self, key):
        return copy.deepcopy(self.books[key])

    def resolve_wiki_sheet(self, wiki_url, sheet_name):
        token, sheet_id = self.urls[wiki_url]
        return token, sheet_id, {"obj_type": "sheet", "obj_token": token}

    def read_range(self, spreadsheet_token, sheet_id, cell_range="A1:ZZ5000"):
        return copy.deepcopy(self.books[(spreadsheet_token, sheet_id)])

    def write_range(self, spreadsheet_token, sheet_id, cell_range, values):
        key = (spreadsheet_token, sheet_id)
        book = self.books[key]
        start = cell_range.split(":")[0]
        letters = "".join(ch for ch in start if ch.isalpha())
        row_no = int("".join(ch for ch in start if ch.isdigit()))
        col = 0
        for ch in letters:
            col = col * 26 + (ord(ch.upper()) - ord("A") + 1)
        col -= 1
        while len(book) < row_no:
            book.append([])
        while len(book[row_no - 1]) < col + len(values[0]):
            book[row_no - 1].append("")
        for offset, value in enumerate(values[0]):
            book[row_no - 1][col + offset] = value
        self.write_calls.append((spreadsheet_token, sheet_id, cell_range))
        return {"updatedRange": cell_range}

    def append_row(self, spreadsheet_token, sheet_id, values, header_range="A1:AZ1"):
        key = (spreadsheet_token, sheet_id)
        self.books[key].append(copy.deepcopy(values))
        self.write_calls.append((spreadsheet_token, sheet_id, "append"))
        return {"updatedRange": f"{sheet_id}!A{len(self.books[key])}"}


def formal_rows():
    header = [*FORMAL_HEADERS, FORMAL_KEY]
    row = [
        "",  # 百晓生知识ID
        "",  # 答疑中台知识ID
        "通用",
        "测试知识",
        "测试问法",
        "这是知识正文。",
        "",
        "",
        "生效中",
        "质检标准",
        "总部标准",
        "【基本情况】-【设备来源】-【零售机】",
        "手机",
        "D-手机-00001",
        "答疑和百晓生共用",
        "",
        "",  # 知识关联键（由系统生成）
    ]
    return [header, row]


def draft_rows():
    header = [*DRAFT_HEADERS, DRAFT_KEY, "基准版本"]
    return [header]


class FeishuSyncTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()
        self.db.add(Category(id="cat-qc-standard", name="质检标准", level=1))
        self.source = FeishuKnowledgeSource(
            id="fss-test",
            name="手机知识库",
            business_type="self_operated",
            product_name="手机",
            config={
                "draft_url": "https://x.feishu.cn/wiki/draft",
                "draft_sheet": "Sheet1",
                "formal_url": "https://x.feishu.cn/wiki/formal",
                "formal_sheet": "标准内容",
                "active_status": "生效中",
                "inactive_status": "已停用",
                "pending_status": "待审核",
                "approval_status": "已审核",
            },
            updated_by="tester",
        )
        self.db.add(self.source)
        self.db.commit()
        self.fake = FakeFeishuClient()
        self.fake.seed(("formal-token", "formal-sheet"), formal_rows())
        self.fake.seed(("draft-token", "draft-sheet"), draft_rows())
        self.id_counter = iter(f"A-{index:05d}" for index in range(1, 100))
        self.patcher = mock.patch(
            "app.routes.knowledge._generate_knowledge_id",
            side_effect=lambda _db: next(self.id_counter),
        )
        self.patcher.start()
        counters = {"D": count(1), "K": count(1)}
        self.number_patcher = mock.patch(
            "app.services.feishu_identifiers._next_number",
            side_effect=lambda _db, prefix: next(counters[prefix]),
        )
        self.number_patcher.start()
        self.addCleanup(self.number_patcher.stop)

    def tearDown(self):
        self.number_patcher.stop()
        self.patcher.stop()
        self.db.close()

    def _import(self):
        return sync.import_formal(self.db, self.source, client=self.fake, actor="tester")

    def test_import_creates_knowledge_and_backfills_ids(self):
        result = self._import()
        self.assertEqual(result["counts"]["created"], 1)
        self.assertEqual(result["counts"]["backfilled"], 1)
        knowledge = self.db.query(Knowledge).one()
        self.assertEqual(knowledge.id, "A-00001")
        self.assertTrue(knowledge.feishu_record_key.startswith("K-"))
        self.assertEqual(knowledge.feishu_source_id, "fss-test")
        self.assertEqual(knowledge.status.value, "published")
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        self.assertEqual(rows[1][1], "A-00001")  # 答疑中台知识ID
        self.assertEqual(rows[1][rows[0].index("知识关联键")], knowledge.feishu_record_key)

    def test_import_is_idempotent(self):
        self._import()
        second = self._import()
        self.assertEqual(second["counts"]["unchanged"], 1)
        self.assertEqual(second["counts"]["created"], 0)
        self.assertEqual(self.db.query(Knowledge).count(), 1)

    def test_import_updates_same_knowledge_by_correlation_key(self):
        self._import()
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        rows[1][3] = "测试知识（改名）"
        rows[1][rows[0].index("来源版本")] = "D-手机-00002"
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        result = self._import()
        self.assertEqual(result["counts"]["updated"], 1)
        knowledge = self.db.query(Knowledge).one()
        self.assertEqual(knowledge.title, "测试知识（改名）")
        self.assertEqual(self.db.query(Knowledge).count(), 1)

    def test_dry_run_does_not_write(self):
        result = sync.import_formal(
            self.db, self.source, client=self.fake, actor="tester", dry_run=True
        )
        self.assertEqual(result["counts"]["created"], 1)
        self.assertEqual(self.db.query(Knowledge).count(), 0)
        self.assertEqual(self.fake.write_calls, [])

    def test_duplicate_correlation_key_is_blocked(self):
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        duplicate = list(rows[1])
        duplicate[3] = "重复知识"
        duplicate[-1] = "K-duplicate"
        rows[1][-1] = "K-duplicate"
        rows.append(duplicate)
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        result = self._import()
        self.assertEqual(result["counts"]["blocked"], 2)
        self.assertEqual(result["counts"]["created"], 0)

    def test_create_draft_deliver_and_auto_publish(self):
        draft = sync.create_draft(
            self.db,
            self.source,
            fields={
                "主标题": "新沉淀知识",
                "副标题": "怎么判断",
                "知识内容": "正文内容",
                "知识分类": "质检标准",
                "知识来源": "业务沉淀",
                "适用范围": "通用",
                "适用类目": "手机",
                "变更类型": "新增",
                "草稿状态": "待审核",
                "差异及处理说明": "新增",
            },
            change_type="新增",
            target_knowledge_id=None,
            base_version="",
            actor="tester",
        )
        self.db.commit()
        self.assertTrue(draft.correlation_key.startswith("K-"))
        delivery = sync.deliver_draft(self.db, draft, client=self.fake)
        self.db.commit()
        self.assertTrue(delivery["delivered"])
        rows = self.fake.rows(("draft-token", "draft-sheet"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][0], draft.id)
        self.assertEqual(rows[1][19], draft.correlation_key)

        rows[1][10] = "已审核"  # 草稿状态
        self.fake.seed(("draft-token", "draft-sheet"), rows)
        result = sync.poll_reviews(self.db, self.source, client=self.fake, actor="tester")
        self.db.commit()
        self.assertEqual(result["counts"]["published"], 1)
        self.db.refresh(draft)
        self.assertEqual(draft.status, "synced")
        knowledge = self.db.query(Knowledge).filter(Knowledge.title == "新沉淀知识").one()
        self.assertEqual(draft.target_knowledge_id, None)
        formal = self.fake.rows(("formal-token", "formal-sheet"))
        matched = [row for row in formal if row and row[-1] == draft.correlation_key]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0][1], knowledge.id)

    def test_approval_hash_mismatch_blocks_publish(self):
        draft = sync.create_draft(
            self.db,
            self.source,
            fields={
                "主标题": "待发布",
                "知识内容": "正文",
                "知识分类": "质检标准",
                "知识来源": "业务沉淀",
                "适用范围": "通用",
                "适用类目": "手机",
                "变更类型": "新增",
                "草稿状态": "待审核",
                "差异及处理说明": "新增",
            },
            change_type="新增",
            target_knowledge_id=None,
            base_version="",
            actor="tester",
        )
        self.db.commit()
        draft.approval_snapshot = {"hash": "stale-hash"}
        self.db.commit()
        sync.deliver_draft(self.db, draft, client=self.fake)
        self.db.commit()
        rows = self.fake.rows(("draft-token", "draft-sheet"))
        rows[1][10] = "已审核"
        self.fake.seed(("draft-token", "draft-sheet"), rows)
        result = sync.poll_reviews(self.db, self.source, client=self.fake, actor="tester")
        self.db.commit()
        self.db.refresh(draft)
        self.assertEqual(result["counts"]["blocked"], 1)
        self.assertEqual(draft.status, "blocked_after_review")


if __name__ == "__main__":
    unittest.main()
