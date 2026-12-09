"""正式库正文工作表集合；辅助表和各品类机型配置不参与正文发布。"""

from collections import Counter

from app.core.config import settings
from app.services.feishu_sheet import FeishuSheetError, cell_text, formal_header_index, parse_formal_rows


def formal_sheet_specs(config: dict) -> list[tuple[str, str]]:
    specs = [(config.get("formal_sheet") or "标准内容", "standard")]
    for key, role in (("nonstandard_sheet", "business"), ("inactive_sheet", "inactive")):
        if config.get(key):
            specs.append((config[key], role))
    return specs


def read_formal_tables(client, source) -> list[dict]:
    # 延迟导入使单表和多表共用相同的绑定验证、容量保护及 API 读取路径。
    from app.services.feishu_sync import _formal_sheet, _read_rows

    tables = []
    physical = set()
    for name, role in formal_sheet_specs(source.config or {}):
        token, sheet, _ = _formal_sheet(client, source, name)
        if (token, sheet) in physical:
            raise FeishuSheetError("多个正式工作表配置指向同一个 Sheet，请核对绑定。")
        physical.add((token, sheet))
        raw = _read_rows(client, token, sheet)
        indexes = formal_header_index(raw[0] if raw else [], product_name=source.product_name)
        rows = parse_formal_rows(raw, max_rows=settings.FEISHU_SYNC_MAX_ROWS, product_name=source.product_name)
        for row in rows:
            row.update(_sheet=name, _role=role, _token=token, _sheet_id=sheet)
            if role == "inactive" and (
                row.get("生效状态") != source.config.get("inactive_status", "已停用")
                or not cell_text(row.get("失效原因"))
            ):
                raise FeishuSheetError(f"“{name}”第 {row['_row']} 行必须明确填写停用状态和失效原因。")
        tables.append(dict(name=name, role=role, token=token, sheet=sheet, raw=raw, indexes=indexes, rows=rows))
    if sum(len(table["rows"]) for table in tables) > settings.FEISHU_SYNC_MAX_ROWS:
        raise FeishuSheetError("正式库全部正文工作表合计达到读取上限，不能用截断的数据同步或判断覆盖。")
    return tables


def table_rows(tables: list[dict]) -> list[dict]:
    return [row for table in tables for row in table["rows"]]


def require_unique_identity(rows: list[dict]) -> None:
    for field in (settings.FEISHU_CORRELATION_KEY_COLUMN, "答疑中台知识ID", "百晓生知识ID"):
        counts = Counter(cell_text(row.get(field)) for row in rows if cell_text(row.get(field)))
        if any(count > 1 for count in counts.values()):
            raise FeishuSheetError(f"正式库正文工作表之间存在重复{field}，请先对账。", "FEISHU_KEY_CONFLICT")


def publication_table(tables: list[dict], fields: dict) -> dict:
    if fields.get("知识来源") not in {"总部标准", "业务沉淀"}:
        raise FeishuSheetError("发布前必须明确知识来源为总部标准或业务沉淀，不能猜测正式工作表。")
    role = "business" if fields.get("知识来源") == "业务沉淀" else "standard"
    return next((table for table in tables if table["role"] == role), tables[0])
