"""本地联调用的假飞书客户端（仅 FEISHU_MOCK_ENABLED=true 时启用）。

不访问网络、不读写真实飞书；用进程内工作表跑通
「来源配置 → 正式库同步 → 草稿投递 → 模拟审核 → 自动发布 → 回流中台 → 回填」。
生产环境必须保持 FEISHU_MOCK_ENABLED=false。
"""

from __future__ import annotations

import copy
import hashlib
from urllib.parse import urlsplit

from app.core.config import settings
from app.services.feishu_sheet import (
    DRAFT_HEADERS,
    FORMAL_HEADERS,
    build_formal_row,
)


def _token_for(url: str) -> str:
    digest = hashlib.sha1((url or "").encode("utf-8")).hexdigest()[:16]
    return f"mock-{digest}"


def _sheet_id(name: str) -> str:
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]
    return f"mock-sheet-{digest}"


class MockFeishuClient:
    def __init__(self) -> None:
        # (spreadsheet_token, sheet_id) -> rows
        self.books: dict[tuple[str, str], list[list]] = {}

    # ---- 构造/复位 ----
    def _ensure_book(self, url: str, sheet_name: str) -> tuple[str, str]:
        token = _token_for(url)
        sheet_id = _sheet_id(sheet_name)
        key = (token, sheet_id)
        if key not in self.books:
            if sheet_name in {"知识库主表", "标准内容", "非标准内容", "已禁用"}:
                self.books[key] = [
                    [*FORMAL_HEADERS, settings.FEISHU_CORRELATION_KEY_COLUMN],
                ]
                if sheet_name in {"知识库主表", "标准内容"}:
                    self.books[key].append(self._demo_formal_row())
            else:
                self.books[key] = [
                    [*DRAFT_HEADERS, settings.FEISHU_CORRELATION_KEY_COLUMN,
                     settings.FEISHU_BASE_VERSION_COLUMN],
                ]
        return token, sheet_id

    @staticmethod
    def _demo_formal_row() -> list[str]:
        return build_formal_row(
            {
                "百晓生知识ID": "",
                "答疑中台知识ID": "",
                "适用范围": "通用",
                "主标题": "示例知识（本地 Mock）",
                "副标题": "示例问法\n本地联调问法",
                "知识内容": "这是本地联调用的示例正文，可同步到中台。",
                "推荐回复": "",
                "校验备注": "",
                "生效状态": "生效中",
                "知识分类": "质检标准",
                "知识来源": "总部标准",
                "关联标准项": "【基本情况】-【设备来源】-【零售机】",
                "适用类目": "手机",
                "来源版本": "mock-seed",
                "使用对象": "答疑和百晓生共用",
                "失效原因": "",
            },
            "",
        )

    def reset(self) -> None:
        self.books.clear()

    def seed_formal_row(self, *, title: str = "新增示例知识（本地 Mock）",
                        formal_url="https://mock.feishu.cn/wiki/formal", sheet_name="知识库主表") -> dict:
        token, sheet_id = self._ensure_book(formal_url, sheet_name)
        row = self._demo_formal_row()
        row[3] = title
        self.books[(token, sheet_id)].append(row)
        return {"spreadsheet_token": token, "sheet_id": sheet_id, "row": len(self.books[(token, sheet_id)])}

    # ---- 与 FeishuClient 同名接口 ----
    def resolve_wiki_sheet(self, wiki_url: str, sheet_name: str):
        token, sheet_id = self._ensure_book(wiki_url, sheet_name)
        return token, sheet_id, {"obj_type": "sheet", "obj_token": token}

    def read_range(self, spreadsheet_token: str, sheet_id: str, cell_range: str = ""):
        self._ensure_book_by_token(spreadsheet_token, sheet_id)
        return copy.deepcopy(self.books[(spreadsheet_token, sheet_id)])

    def _ensure_book_by_token(self, spreadsheet_token: str, sheet_id: str) -> None:
        key = (spreadsheet_token, sheet_id)
        if key not in self.books:
            # 直接按 token 访问时，按 sheet 名无法判断草稿/正式；默认正式表头。
            self.books[key] = [
                [*FORMAL_HEADERS, settings.FEISHU_CORRELATION_KEY_COLUMN],
            ]

    @staticmethod
    def _parse_start(cell_range: str) -> tuple[int, int]:
        start = cell_range.split(":")[0]
        letters = "".join(ch for ch in start if ch.isalpha())
        row_no = int("".join(ch for ch in start if ch.isdigit()) or "1")
        col = 0
        for ch in letters:
            col = col * 26 + (ord(ch.upper()) - ord("A") + 1)
        return row_no - 1, max(0, col - 1)

    def write_range(self, spreadsheet_token, sheet_id, cell_range, values):
        self._ensure_book_by_token(spreadsheet_token, sheet_id)
        book = self.books[(spreadsheet_token, sheet_id)]
        row_no, col = self._parse_start(cell_range)
        while len(book) <= row_no:
            book.append([])
        width = max(len(values[0]) if values else 0, 1)
        while len(book[row_no]) < col + width:
            book[row_no].append("")
        for offset, value in enumerate(values[0] if values else []):
            book[row_no][col + offset] = value
        return {"updatedRange": cell_range, "revision": self.revision()}

    def append_row(self, spreadsheet_token, sheet_id, values, header_range="A1:AZ1"):
        self._ensure_book_by_token(spreadsheet_token, sheet_id)
        book = self.books[(spreadsheet_token, sheet_id)]
        book.append(list(values))
        return {
            "updatedRange": f"{sheet_id}!A{len(book)}",
            "revision": self.revision(),
        }

    def revision(self) -> int:
        return sum(len(rows) for rows in self.books.values())

    # ---- 本地联调辅助 ----
    def mark_draft_reviewed(self, draft_id: str) -> bool:
        for key, rows in self.books.items():
            if not rows:
                continue
            headers = [str(cell or "") for cell in rows[0]]
            if "草稿ID" not in headers:
                continue
            draft_col = headers.index("草稿ID")
            status_col = headers.index("草稿状态") if "草稿状态" in headers else None
            if status_col is None:
                continue
            for row in rows[1:]:
                if str(row[draft_col] if draft_col < len(row) else "") == draft_id:
                    while len(row) <= status_col:
                        row.append("")
                    row[status_col] = "已审核"
                    return True
        return False


_mock_client: MockFeishuClient | None = None


def get_mock_client() -> MockFeishuClient:
    global _mock_client
    if _mock_client is None:
        _mock_client = MockFeishuClient()
    return _mock_client
