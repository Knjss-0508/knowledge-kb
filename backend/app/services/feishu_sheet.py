"""飞书草稿箱 / 正式知识库的表头约定、行解析与渲染。

业务列来自飞书母文档；技术列（知识关联键、基准版本）由系统填写。
运行时按表头名解析，列字母只用于对账。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime

from app.core.config import settings
from app.services.applicability import scope_keys
from app.services.feishu_scope import aggregated_category_names, is_aggregated_product


FORMAL_HEADERS = [
    "百晓生知识ID",
    "答疑中台知识ID",
    "适用范围",
    "主标题",
    "副标题",
    "知识内容",
    "推荐回复",
    "校验备注",
    "生效状态",
    "知识分类",
    "知识来源",
    "关联标准项",
    "适用类目",
    "来源版本",
    "使用对象",
    "失效原因",
]
DRAFT_HEADERS = [
    "草稿ID",
    "适用范围",
    "主标题",
    "副标题",
    "原文快照",
    "知识内容",
    "推荐回复",
    "变更类型",
    "校验备注",
    "差异及处理说明",
    "草稿状态",
    "知识分类",
    "知识来源",
    "关联标准项",
    "适用类目",
    "来源版本",
    "使用对象",
    "失效原因",
    "审核意见",
]
FORMAL_TECH_HEADERS = [settings.FEISHU_CORRELATION_KEY_COLUMN]
DRAFT_TECH_HEADERS = [
    settings.FEISHU_CORRELATION_KEY_COLUMN,
    settings.FEISHU_BASE_VERSION_COLUMN,
]

CHANGE_TYPES = {"新增", "修改", "融合", "停用", "恢复"}
CHANGE_TYPE_TO_CODE = {
    "新增": "create",
    "修改": "update",
    "融合": "merge",
    "停用": "deprecate",
    "恢复": "restore",
}
CODE_TO_CHANGE_TYPE = {code: name for name, code in CHANGE_TYPE_TO_CODE.items()}

# 草稿人工状态（两值）；中台机器阶段另存于 FeishuKnowledgeDraft.status。
REVIEW_PENDING = "待审核"
REVIEW_APPROVED = "已审核"
REVIEW_STATUSES = {REVIEW_PENDING, REVIEW_APPROVED}

FORMAL_ACTIVE = "生效中"
FORMAL_INACTIVE = "已停用"
FORMAL_STATUSES = {FORMAL_ACTIVE, FORMAL_INACTIVE}

ORIGIN_LABELS = {
    "headquarters_standard": "总部标准",
    "business_accumulation": "业务沉淀",
}
ORIGIN_VALUES = {label: code for code, label in ORIGIN_LABELS.items()}


class FeishuSheetError(RuntimeError):
    def __init__(self, message: str, code: str = "FEISHU_SHEET_INVALID") -> None:
        super().__init__(message)
        self.code = code


def cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value).strip()


def encode_scope(brands=None, models=None, scenes=None, *, categories=None):
    if categories is not None:
        categories = aggregated_category_names(categories)
        if not brands and not models and not scenes:
            return "\n".join(categories)
        return json.dumps({"品类": categories, "品牌": brands or [], "机型": models or [], "场景": scenes or []}, ensure_ascii=False)
    if not brands and not models and not scenes:
        return "通用"
    return json.dumps({"品牌": brands or [], "机型": models or [], "场景": scenes or []}, ensure_ascii=False)


def decode_scope(value):
    text = cell_text(value)
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise FeishuSheetError("适用范围 JSON 无效。") from exc
        if not isinstance(parsed, dict):
            raise FeishuSheetError("适用范围 JSON 必须是对象。")
        allowed = {"品牌", "机型", "场景"}
        valid_keys = (set(parsed) == allowed or (
            "品类" in parsed and set(parsed) <= allowed | {"品类"}
        ))
        if not valid_keys or any(not isinstance(parsed[k], list) for k in parsed):
            raise FeishuSheetError("结构化适用范围须包含品牌、机型、场景三个数组。")
        return parsed.get("品牌", []), parsed.get("机型", []), parsed.get("场景", [])
    return ([] if text in {"", "通用"} else [v.strip() for v in text.replace("；", "\n").split("\n") if v.strip()]), [], []


def scope_categories(value):
    text = cell_text(value)
    if text.startswith("{"):
        decode_scope(text)
        values = json.loads(text).get("品类", [])
    else:
        values = [v.strip() for v in re.split(r"[\n；;、，,]+", text) if v.strip()]
    try:
        return aggregated_category_names(values)
    except ValueError as exc:
        raise FeishuSheetError(str(exc), "FEISHU_SCOPE_CONFLICT") from exc


def normalize_source_fields(fields, *, product_name):
    """聚合表从适用范围读实际品类，适用类目仅作内部兼容字段。"""
    values = dict(fields)
    if is_aggregated_product(product_name):
        categories = scope_categories(values.get("适用范围"))
        explicit = values.get("适用类目", "")
        if explicit and scope_keys(
            [v.strip() for v in re.split(r"[\n；;、，,]+", explicit) if v.strip()], "category",
        ) != scope_keys(categories, "category"):
            raise FeishuSheetError("适用范围中的品类与适用类目不一致，请在飞书核对。", "FEISHU_SCOPE_CONFLICT")
        values["适用类目"] = "\n".join(categories)
    elif "适用类目" not in values:
        values["适用类目"] = cell_text(product_name)
    return values


def decode_source_scope(value, *, product_name):
    if is_aggregated_product(product_name):
        scope_categories(value)
        if not cell_text(value).startswith("{"):
            return [], [], []
    return decode_scope(value)


def header_index(headers: list, required: list[str]) -> dict[str, int]:
    normalized = [cell_text(cell) for cell in headers]
    indexes: dict[str, int] = {}
    for name in required:
        if normalized.count(name) != 1:
            raise FeishuSheetError(f"飞书表头必须包含且仅包含一列“{name}”。")
        indexes[name] = normalized.index(name)
    return indexes


def formal_header_index(headers: list, *, product_name: str = "") -> dict[str, int]:
    normalized = [cell_text(cell) for cell in headers]
    required = [*FORMAL_HEADERS, settings.FEISHU_CORRELATION_KEY_COLUMN]
    # 按品类分表的旧正式库没有此列；只接受来源明确提供的品类。
    if cell_text(product_name) and "适用类目" not in normalized:
        required.remove("适用类目")
    return header_index(normalized, required)


def draft_header_index(headers: list, *, product_name: str = "") -> dict[str, int]:
    normalized = [cell_text(cell) for cell in headers]
    required = [*DRAFT_HEADERS, *DRAFT_TECH_HEADERS]
    if cell_text(product_name) and "适用类目" not in normalized:
        required.remove("适用类目")
    return header_index(normalized, required)


def rows_as_dicts(values: list[list]) -> list[dict]:
    if not values:
        return []
    headers = [cell_text(cell) for cell in values[0]]
    rows: list[dict] = []
    for row_no, cells in enumerate(values[1:], start=2):
        if not any(cell_text(cell) for cell in cells):
            continue
        row = {"_row": row_no}
        for index, name in enumerate(headers):
            if not name:
                continue
            row[name] = cell_text(cells[index]) if index < len(cells) else ""
        rows.append(row)
    return rows


def parse_formal_rows(
    values: list[list], *, max_rows: int | None = None, product_name: str = "",
) -> list[dict]:
    if not values:
        return []
    headers = [cell_text(cell) for cell in values[0]]
    indexes = formal_header_index(headers, product_name=product_name)
    rows: list[dict] = []
    for row_no, cells in enumerate(values[1:], start=2):
        if not any(cell_text(cell) for cell in cells):
            continue
        row = {
            name: cell_text(cells[index]) if index < len(cells) else ""
            for name, index in indexes.items()
        }
        row = normalize_source_fields(row, product_name=product_name)
        row["_row"] = row_no
        rows.append(row)
        if max_rows and len(rows) > max_rows:
            raise FeishuSheetError("正式库读取达到上限，不能用截断的数据同步或判断覆盖。")
    return rows


def parse_draft_rows(
    values: list[list], *, max_rows: int | None = None, product_name: str = "",
) -> list[dict]:
    if not values:
        return []
    headers = [cell_text(cell) for cell in values[0]]
    indexes = draft_header_index(headers, product_name=product_name)
    correlation_column = settings.FEISHU_CORRELATION_KEY_COLUMN
    base_version_column = settings.FEISHU_BASE_VERSION_COLUMN
    extra: dict[str, int] = {}
    for name in (correlation_column, base_version_column):
        if headers.count(name) == 1:
            extra[name] = headers.index(name)
    rows: list[dict] = []
    for row_no, cells in enumerate(values[1:], start=2):
        if not any(cell_text(cell) for cell in cells):
            continue
        row = {
            name: cell_text(cells[index]) if index < len(cells) else ""
            for name, index in indexes.items()
        }
        row = normalize_source_fields(row, product_name=product_name)
        for name, index in extra.items():
            row[name] = cell_text(cells[index]) if index < len(cells) else ""
        row["_row"] = row_no
        rows.append(row)
        if max_rows and len(rows) > max_rows:
            raise FeishuSheetError("草稿箱读取达到上限，请提高容量配置后重试。")
    return rows


def build_formal_row(fields: dict, correlation_key: str) -> list[str]:
    row = [cell_text(fields.get(name, "")) for name in FORMAL_HEADERS]
    row.append(cell_text(correlation_key))
    return row


def build_draft_row(
    fields: dict, correlation_key: str, base_version: str
) -> list[str]:
    row = [cell_text(fields.get(name, "")) for name in DRAFT_HEADERS]
    row.extend([cell_text(correlation_key), cell_text(base_version)])
    return row


def row_hash(fields: dict, headers: list[str]) -> str:
    payload = {name: cell_text(fields.get(name, "")) for name in headers}
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def approval_hash(fields: dict) -> str:
    return row_hash(fields, DRAFT_HEADERS)


def now_utc() -> datetime:
    return datetime.utcnow()
