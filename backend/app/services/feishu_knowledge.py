"""来源、离线只读对账和草稿导出；正式写入由在线同步服务负责。"""

import hashlib
import json
from datetime import datetime
from io import BytesIO

from fastapi import HTTPException
from openpyxl import Workbook, load_workbook
from sqlalchemy.orm import Session

from app.models.feishu_knowledge import FeishuKnowledgeDraft, FeishuKnowledgeSource
from app.models.knowledge import Category, Knowledge, KnowledgeStatus
from app.schemas.feishu_knowledge import FeishuDraftCreate
from app.services.feishu_identifiers import new_draft_id
from app.services.knowledge_excel import (
    MAX_IMPORT_FILE_BYTES, _content_with_external_media, _split_values,
    _validate_xlsx_container,
)
from app.services.knowledge_governance import knowledge_version
from app.services.feishu_scope import is_aggregated_source
from app.services.feishu_sheet import FeishuSheetError, normalize_source_fields


FORMAL_HEADERS = [
    "百晓生知识ID", "答疑中台知识ID", "适用范围", "主标题", "副标题", "知识内容",
    "推荐回复", "校验备注", "生效状态", "知识分类", "知识来源", "关联标准项",
    "适用类目", "来源版本", "使用对象", "失效原因",
]
DRAFT_HEADERS = [
    "草稿ID", "适用范围", "主标题", "副标题", "原文快照", "知识内容", "推荐回复",
    "变更类型", "校验备注", "差异及处理说明", "草稿状态", "知识分类", "知识来源",
    "关联标准项", "适用类目", "来源版本", "使用对象", "失效原因", "审核意见",
]
ORIGINS = {"总部标准": "headquarters_standard", "业务沉淀": "business_accumulation"}


def fail(message: str, code: str = "FEISHU_VALIDATION", status: int = 422):
    raise HTTPException(status, detail={"code": code, "message": message})


def digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def get_source(db: Session, source_id: str) -> FeishuKnowledgeSource:
    source = db.get(FeishuKnowledgeSource, source_id)
    if source is None:
        fail("飞书来源不存在。", status=404)
    return source


def read_formal_workbook(data: bytes, sheet_name: str, *, product_name="", extra_sheet_names=()) -> list[dict[str, str]]:
    if not data or len(data) > MAX_IMPORT_FILE_BYTES:
        fail("请选择不超过 5MB 的正式库 Excel 文件。")
    try:
        _validate_xlsx_container(data)
        book = load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
    except Exception:
        fail("正式库 Excel 无法读取。")
    try:
        result = []
        for name in (sheet_name, *extra_sheet_names):
            result.extend(_read_formal_workbook_sheet(book, name, product_name=product_name))
            if len(result) > 2000:
                fail("本次全部正文工作表合计最多校验 2000 条正式知识，请按批次处理。")
        return result
    finally:
        book.close()


def _read_formal_workbook_sheet(book, sheet_name, *, product_name):
    try:
        if sheet_name not in book.sheetnames:
            fail(f"未找到正式工作表“{sheet_name}”。")
        sheet = book[sheet_name]
        sheet.reset_dimensions()
        rows = sheet.iter_rows()
        first = next(rows, ())
        headers = [str(cell.value or "").strip() for cell in first]
        required = [h for h in FORMAL_HEADERS if h != "适用类目" or not product_name or "适用类目" in headers]
        if any(headers.count(h) != 1 for h in required):
            fail(f"“{sheet_name}”缺少融合正文必填字段或存在重复表头；机型配置和辅助工作表不使用此模板。")
        indexes = {h: headers.index(h) for h in required}
        for key_column in ("知识关联键", "正式知识键"):
            if key_column in headers:
                if headers.count(key_column) != 1:
                    fail(f"{key_column}列不能重复。")
                indexes[key_column] = headers.index(key_column)
        result = []
        for row_number, cells in enumerate(rows, 2):
            if not any(c.value is not None for c in cells):
                continue
            if len(result) >= 2000 or row_number > 20000:
                fail("本次最多校验 2000 条正式知识，请按批次处理。")
            values = {}
            for label, index in indexes.items():
                cell = cells[index] if index < len(cells) else None
                if cell is not None and cell.data_type == "f":
                    fail(f"第 {row_number} 行“{label}”为公式，请提供已计算的值。")
                value = cell.value if cell is not None else None
                if value is not None and not isinstance(value, (str, int, float, bool)):
                    fail(f"第 {row_number} 行“{label}”不是可读取的文本或数值。")
                values[label] = str(value).strip() if value is not None else ""
                if len(values[label]) > 100_000:
                    fail(f"第 {row_number} 行“{label}”超过长度限制。")
            values["_row"] = str(row_number)
            values["_sheet"] = sheet_name
            try:
                result.append(normalize_source_fields(values, product_name=product_name))
            except FeishuSheetError as exc:
                fail(f"第 {row_number} 行：{exc}")
        return result
    except FeishuSheetError as exc:
        fail(str(exc))


def plan_snapshot(db: Session, source, rows: list[dict[str, str]]) -> dict:
    categories = {c.name: c.id for c in db.query(Category).all()}
    category_ids = set(categories.values())
    seen_keys, seen_ids, seen_bxs_ids = set(), set(), set()
    operations = []
    for fields in rows:
        try:
            fields = normalize_source_fields(fields, product_name=source.product_name)
        except FeishuSheetError as exc:
            fail(str(exc))
        row = fields["_row"]
        knowledge_id = fields["答疑中台知识ID"]
        key = fields.get("知识关联键") or fields.get("正式知识键") or ("id:" + knowledge_id if knowledge_id else "")
        if fields.get("知识关联键") and fields.get("正式知识键") and fields["知识关联键"] != fields["正式知识键"]:
            fail(f"第 {row} 行新旧关联键不一致，请先对账。")
        if not key or len(key) > 256:
            fail(f"第 {row} 行需要“正式知识键”或已有“答疑中台知识ID”；不能按标题或行号定位。")
        bxs_id = fields.get("百晓生知识ID")
        if key in seen_keys or (knowledge_id and knowledge_id in seen_ids) or (bxs_id and bxs_id in seen_bxs_ids):
            fail(f"第 {row} 行的正式知识键、中台知识ID或百晓生知识ID重复。")
        seen_keys.add(key)
        if knowledge_id:
            seen_ids.add(knowledge_id)
        if bxs_id:
            seen_bxs_ids.add(bxs_id)
        linked = db.query(Knowledge).filter(
            Knowledge.feishu_source_id == source.id, Knowledge.feishu_record_key == key,
        ).with_for_update().first()
        target = db.query(Knowledge).filter(Knowledge.id == knowledge_id).with_for_update().first() if knowledge_id else linked
        if knowledge_id and target is None:
            fail(f"第 {row} 行中台知识ID不存在；已有ID不能被当成新增。")
        if linked is not None and target is not None and linked.id != target.id:
            fail(f"第 {row} 行的来源键与中台知识ID指向不同知识。")
        if target is not None:
            if target.knowledge_origin == "model_configuration" or target.business_type != source.business_type:
                fail(f"第 {row} 行不能绑定其他业务或机型配置知识。")
            if target.feishu_source_id and (target.feishu_source_id != source.id or target.feishu_record_key != key):
                fail(f"第 {row} 行已绑定其他飞书来源或正式知识键。")
        from app.services.feishu_sync import validate_formal_fields, FeishuSyncError
        try:
            validate_formal_fields(db, source, fields)
        except (FeishuSyncError, FeishuSheetError) as exc:
            fail(f"第 {row} 行：{exc}")
        origin = ORIGINS.get(fields["知识来源"])
        if not origin:
            fail(f"第 {row} 行知识来源仅支持总部标准或业务沉淀。")
        if not fields["主标题"] or len(fields["主标题"]) > 256 or not fields["知识内容"]:
            fail(f"第 {row} 行需要有效主标题和知识内容。")
        category = categories.get(fields["知识分类"]) or (fields["知识分类"] if fields["知识分类"] in category_ids else None)
        if not category:
            fail(f"第 {row} 行知识分类未在中台字典中找到。")
        states = {source.config["active_status"]: "published", source.config["inactive_status"]: "deprecated"}
        state = states.get(fields["生效状态"])
        if not state:
            fail(f"第 {row} 行不属于配置的正式生效或失效状态。")
        scopes = _split_values(fields["适用类目"])
        if not is_aggregated_source(source) and source.product_name not in scopes:
            fail(f"第 {row} 行适用类目需包含来源品类“{source.product_name}”；本批次不猜测类目ID或别名。")
        if state == "deprecated" and target is None:
            fail(f"第 {row} 行失效知识没有已绑定的中台记录。")
        incoming = {k: fields[k] for k in FORMAL_HEADERS if k not in {"百晓生知识ID", "答疑中台知识ID"}}
        old_fields = {k: v for k, v in ((target.feishu_metadata or {}).get("fields", {}) if target else {}).items()
                      if k not in {"百晓生知识ID", "答疑中台知识ID"}}
        unchanged = target is not None and old_fields == incoming
        operations.append({
            "row": int(row), "key": key, "knowledge_id": target.id if target else None,
            "sheet": fields.get("_sheet"),
            "title": fields["主标题"], "action": "unchanged" if unchanged else ("update" if target else "create"),
            "base_version": knowledge_version(target) if target else "",
            "fields": incoming, "category_id": category, "knowledge_origin": origin, "status": state,
        })
    fingerprint = digest({
        "source_id": source.id, "source_config": source.config,
        "business_type": source.business_type, "product_name": source.product_name,
        "operations": operations,
    })
    return {
        "digest": fingerprint, "total": len(operations), "operations": operations,
        "counts": {action: sum(op["action"] == action for op in operations) for action in ("create", "update", "unchanged")},
        "message": "正式表为空，等待初始化；不会失效或删除现有知识。" if not operations else "仅同步本文件明确列出的正式知识；缺行不会删除。",
    }


def apply_snapshot(db: Session, source, plan: dict, actor: str) -> list[dict]:
    # Reuse the existing ID sequence, audit log and asynchronous vector queue.
    from app.routes.knowledge import (
        _generate_knowledge_id, _knowledge_snapshot, _change_log_from_snapshots,
        _invalidate_knowledge_vectors, _enqueue_manual_vectorization,
    )
    now = datetime.utcnow()
    results = []
    for operation in plan["operations"]:
        item = db.get(Knowledge, operation["knowledge_id"]) if operation["knowledge_id"] else None
        if operation["action"] == "unchanged":
            results.append({"row": operation["row"], "knowledge_id": item.id, "action": "unchanged"})
            continue
        before = _knowledge_snapshot(item) if item else {}
        if item is None:
            item = Knowledge(id=_generate_knowledge_id(db), source="feishu", created_by=actor, content={})
            db.add(item)
        fields = operation["fields"]
        item.title = fields["主标题"]
        item.subtitles = _split_values(fields["副标题"])
        content = _content_with_external_media(fields["知识内容"])
        item.content = content if isinstance(content, dict) else {"blocks": [{"type": "text", "value": content}]}
        item.content["recommended_reply"] = fields["推荐回复"]
        item.knowledge_origin = operation["knowledge_origin"]
        item.business_type = source.business_type
        item.category_id = operation["category_id"]
        item.applicable_categories = _split_values(fields["适用类目"])
        item.related_standard_items = _split_values(fields["关联标准项"])
        item.source_fields = {**(item.source_fields or {}), **fields}
        item.status = KnowledgeStatus(operation["status"])
        item.feishu_source_id = source.id
        item.feishu_record_key = operation["key"]
        item.feishu_metadata = {
            "formal_url": source.config["formal_url"], "draft_url": source.config["draft_url"],
            "source_name": source.name, "source_version": fields["来源版本"],
            "synced_at": now.isoformat() + "Z", "fields": fields,
        }
        item.updated_by = actor
        item.updated_at = now
        db.flush()
        _invalidate_knowledge_vectors(db, item.id)
        if item.status == KnowledgeStatus.PUBLISHED:
            _enqueue_manual_vectorization(db, item, requested_by=actor)
        log = _change_log_from_snapshots(item, changed_by=actor, before_data=before, after_data=_knowledge_snapshot(item), created_at=now)
        if log is not None:
            db.add(log)
        results.append({"row": operation["row"], "knowledge_id": item.id, "action": operation["action"]})
    if plan["operations"]:
        source.last_synced_at = now
    return results


def prepare_revision(db: Session, knowledge_id: str) -> dict:
    item = db.get(Knowledge, knowledge_id)
    if item is None or not item.feishu_source_id:
        fail("请选择已绑定飞书来源的正式知识。", status=404)
    fields = (item.feishu_metadata or {}).get("fields", {})
    return {
        "source_id": item.feishu_source_id, "target_knowledge_id": item.id,
        "base_version": knowledge_version(item), "change_type": "修改",
        "fields": {
            **{h: fields.get(h, "") for h in DRAFT_HEADERS},
            "原文快照": fields.get("知识内容", ""), "主标题": item.title,
            "变更类型": "修改", "草稿状态": "待审核", "审核意见": "",
        },
    }


def create_draft(db: Session, body: FeishuDraftCreate, actor: str):
    source = get_source(db, body.source_id)
    if set(body.fields) - set(DRAFT_HEADERS):
        fail("草稿包含模板以外的字段。")
    values = {key: body.fields.get(key, "").strip() for key in DRAFT_HEADERS}
    for key in ("主标题", "知识内容", "知识分类", "知识来源", "适用类目", "差异及处理说明"):
        if not values[key]:
            fail(f"请填写草稿“{key}”。")
    if len(values["主标题"]) > 256 or any(len(v) > 100_000 for v in values.values()):
        fail("草稿标题或内容超过长度限制。")
    if values["知识来源"] not in ORIGINS:
        fail("草稿知识来源仅支持总部标准或业务沉淀。")
    if source.product_name not in _split_values(values["适用类目"]):
        fail("草稿适用类目与来源品类不一致。")
    if values["知识分类"] not in {c.name for c in db.query(Category).all()}:
        fail("草稿知识分类未在中台字典中找到。")
    if body.target_knowledge_id:
        target = db.query(Knowledge).filter(Knowledge.id == body.target_knowledge_id).with_for_update().first()
        if target is None or target.feishu_source_id != source.id:
            fail("修订目标与飞书来源不一致。")
        if not body.base_version or knowledge_version(target) != body.base_version:
            fail("正式知识在编辑期间已变化，请重新加载后发起修订。", "FEISHU_VERSION_CONFLICT", 409)
        values["原文快照"] = (target.feishu_metadata or {}).get("fields", {}).get("知识内容", "")
        if values["知识来源"] != next(k for k, v in ORIGINS.items() if v == target.knowledge_origin):
            fail("修订草稿不能改变原知识来源。")
    values.update({"草稿ID": "", "变更类型": body.change_type, "草稿状态": "待复核", "审核意见": ""})
    request_key = digest({
        "target": body.target_knowledge_id, "base": body.base_version,
        "change_type": body.change_type, "fields": values,
    })
    existing = db.query(FeishuKnowledgeDraft).filter_by(source_id=source.id, request_key=request_key).first()
    if existing:
        return existing
    draft_id = new_draft_id(db)
    values["草稿ID"] = draft_id
    draft = FeishuKnowledgeDraft(
        id=draft_id, source_id=source.id, target_knowledge_id=body.target_knowledge_id,
        base_version=body.base_version, request_key=request_key, change_type=body.change_type,
        fields=values, status="pending_delivery",
        note="已保存到中台待送出；尚未写入飞书，不代表审核通过或正式发布。", created_by=actor,
    )
    db.add(draft)
    db.flush()
    return draft


def export_draft(draft) -> bytes:
    from app.services.feishu_sheet import DRAFT_TECH_HEADERS
    book = Workbook()
    sheet = book.active
    sheet.title = "草稿"
    headers = [*DRAFT_HEADERS, *DRAFT_TECH_HEADERS]
    sheet.append(headers)
    values = {**draft.fields, DRAFT_TECH_HEADERS[0]: draft.correlation_key,
              DRAFT_TECH_HEADERS[1]: draft.base_version}
    for i, name in enumerate(headers, 1):
        cell = sheet.cell(2, i, values.get(name, ""))
        cell.data_type = "s"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = "A1:U2"
    sheet.column_dimensions["F"].width = 70
    sheet.column_dimensions["J"].width = 50
    output = BytesIO()
    book.save(output)
    return output.getvalue()
