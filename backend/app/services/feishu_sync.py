"""飞书统一知识库同步与草稿发布（一期机制）。

原则：
- 知识内容原样透传，不在此清洗/改写；
- 发布/更新/回填只按「知识关联键」定位，不按标题/行号；
- 飞书人工状态只有 待审核 / 已审核；中台机器阶段单独记录；
- 「已审核」绑定批准内容快照，发布前复核，内容变化则不发布。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import Counter
from collections.abc import Collection
from datetime import datetime

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.feishu_knowledge import (
    FeishuKnowledgeDraft,
    FeishuKnowledgeLink,
    FeishuKnowledgeSource,
    FeishuSyncRun,
    FeishuSyncTask,
)
from app.models.knowledge import Category, Knowledge, KnowledgeStatus
from app.services.feishu_client import FeishuApiError, FeishuClient, get_feishu_client
from app.services.feishu_identifiers import new_correlation_key, new_draft_id
from app.services.feishu_sheet import (
    CHANGE_TYPES,
    CODE_TO_CHANGE_TYPE,
    DRAFT_HEADERS,
    FORMAL_ACTIVE,
    FORMAL_HEADERS,
    FORMAL_INACTIVE,
    ORIGIN_VALUES,
    REVIEW_APPROVED,
    REVIEW_PENDING,
    FeishuSheetError,
    approval_hash,
    build_draft_row,
    build_formal_row,
    cell_text,
    draft_header_index,
    formal_header_index,
    header_index,
    parse_draft_rows,
    parse_formal_rows,
    rows_as_dicts,
    decode_source_scope,
    normalize_source_fields,
)
from app.services.knowledge_governance import knowledge_version
from app.services.feishu_scope import is_aggregated_source
from app.services.feishu_formal_tables import (
    read_formal_tables, table_rows, require_unique_identity, publication_table,
)


class FeishuSyncError(RuntimeError):
    def __init__(self, message: str, code: str = "FEISHU_SYNC_ERROR") -> None:
        super().__init__(message)
        self.code = code


def _now() -> datetime:
    return datetime.utcnow()


def _run_id() -> str:
    return "fsr-" + uuid.uuid4().hex


def _task_id() -> str:
    return "fst-" + uuid.uuid4().hex


def _link_id() -> str:
    return "fsl-" + uuid.uuid4().hex


def a1_column(index: int) -> str:
    column = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        column = chr(ord("A") + remainder) + column
    return column


def _source_config(source: FeishuKnowledgeSource) -> dict:
    config = source.config or {}
    if not config.get("draft_url") or not config.get("formal_url"):
        raise FeishuSyncError("来源缺少草稿/正式表链接配置。")
    return config


def _formal_sheet(client: FeishuClient, source: FeishuKnowledgeSource, sheet_name=None):
    config = _source_config(source)
    name = sheet_name or config.get("formal_sheet") or "知识库主表"
    resolved = client.resolve_wiki_sheet(
        str(config["formal_url"]), str(name)
    )
    binding = (config.get("formal_bindings") or {}).get(name)
    if binding and resolved[:2] != (binding["token"], binding["sheet_id"]):
        raise FeishuSyncError("正式工作表绑定发生变化，请重新验证来源。")
    if name == (config.get("formal_sheet") or "知识库主表") and config.get("formal_sheet_id") and resolved[:2] != (config.get("formal_token"), config["formal_sheet_id"]):
        raise FeishuSyncError("正式工作表绑定发生变化，请重新验证来源。")
    return resolved


def _draft_sheet(client: FeishuClient, source: FeishuKnowledgeSource):
    config = _source_config(source)
    resolved = client.resolve_wiki_sheet(
        str(config["draft_url"]), str(config.get("draft_sheet") or "Sheet1")
    )
    if config.get("draft_sheet_id") and resolved[:2] != (config.get("draft_token"), config["draft_sheet_id"]):
        raise FeishuSyncError("草稿工作表绑定发生变化，请重新验证来源。")
    return resolved


def _read_rows(
    client: FeishuClient,
    spreadsheet_token: str,
    sheet_id: str,
    *,
    max_rows: int | None = None,
) -> list[list]:
    limit = max_rows or settings.FEISHU_SYNC_MAX_ROWS
    if hasattr(client, "read_table"):
        return client.read_table(spreadsheet_token, sheet_id, max_rows=limit)
    return client.read_range(
        spreadsheet_token, sheet_id, f"A1:AZ{int(limit) + 2}"
    )


# ---------------------------------------------------------------------------
# 正式库 → 中台
# ---------------------------------------------------------------------------


FORMAL_ID_FIELDS = {"百晓生知识ID", "答疑中台知识ID"}


def _business_fields_hash(fields: dict) -> str:
    payload = {
        name: cell_text(fields.get(name, ""))
        for name in FORMAL_HEADERS
        if name not in FORMAL_ID_FIELDS
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _split_lines(value: str) -> list[str]:
    text = cell_text(value)
    if not text:
        return []
    parts: list[str] = []
    for line in text.replace("\r", "\n").split("\n"):
        for item in line.replace("；", "\n").replace(";", "\n").split("\n"):
            item = item.strip()
            if item and item not in parts:
                parts.append(item)
    return parts


def _origin_from_label(label: str) -> str:
    text = cell_text(label)
    if text in ORIGIN_VALUES:
        return ORIGIN_VALUES[text]
    raise FeishuSyncError("知识来源必须明确为总部标准或业务沉淀，不能自动猜测。")


def _category_id(db: Session, label: str) -> str:
    text = cell_text(label)
    category = db.query(Category).filter(Category.name == text).first()
    if category is None and text:
        category = db.query(Category).filter(Category.id == text).first()
    if category is None:
        raise FeishuSyncError(
            f"知识分类“{text}”不在中台字典中，已阻止该行写入。",
            "FEISHU_CATEGORY_UNKNOWN",
        )
    return category.id


def _content_from_text(text: str) -> dict:
    from app.services.knowledge_excel import _content_with_external_media

    value = _content_with_external_media(text)
    return value if isinstance(value, dict) else {"blocks": [{"type": "text", "value": value}]}


def _find_knowledge(
    db: Session, source: FeishuKnowledgeSource, correlation_key: str, knowledge_id: str
) -> Knowledge | None:
    if correlation_key:
        found = (
            db.query(Knowledge)
            .filter(
                Knowledge.feishu_source_id == source.id,
                Knowledge.feishu_record_key == correlation_key,
            )
            .first()
        )
        if found is not None:
            if knowledge_id and found.id != knowledge_id:
                raise FeishuSyncError("知识关联键与中台 ID 指向不同知识。", "FEISHU_KEY_CONFLICT")
            return found
    if knowledge_id:
        found = db.query(Knowledge).filter(Knowledge.id == knowledge_id).first()
        if found is not None:
            if found.knowledge_origin == "model_configuration" or found.business_type != source.business_type:
                raise FeishuSyncError("不能绑定机型配置或其他业务类型的知识。", "FEISHU_SCOPE_CONFLICT")
            if found.feishu_source_id and found.feishu_source_id != source.id:
                raise FeishuSyncError(
                    f"知识 {knowledge_id} 已绑定其他飞书来源，已阻止写入。",
                    "FEISHU_SOURCE_CONFLICT",
                )
            from app.services.feishu_baseline import in_source_scope
            if not in_source_scope(found, source):
                raise FeishuSyncError("已有中台 ID 不属于该品类，不能自动改绑。", "FEISHU_SCOPE_CONFLICT")
            if (
                found.feishu_record_key
                and correlation_key
                and found.feishu_record_key != correlation_key
            ):
                raise FeishuSyncError(
                    f"知识 {knowledge_id} 的知识关联键与正式表不一致，已阻止写入。",
                    "FEISHU_KEY_CONFLICT",
                )
            return found
        raise FeishuSyncError("正式行中的中台 ID 不存在，不能按新增处理。", "FEISHU_ID_UNKNOWN")
    return None


def _require_inferred_scope(target, source, indexes):
    if target is not None and "适用类目" not in indexes and not is_aggregated_source(source):
        from app.services.applicability import scope_keys
        if scope_keys(target.applicable_categories, "category") != scope_keys([source.product_name], "category"):
            raise FeishuSyncError(
                "正式表未设置“适用类目”列，不能缩小已有跨品类或通用知识的范围；请先补充该列或人工对账。",
                "FEISHU_SCOPE_CONFLICT",
            )


def validate_formal_fields(db, source, fields):
    """发布前和回流前使用相同的业务校验，避免先污染正式表再发现错误。"""
    config = _source_config(source)
    if not cell_text(fields.get("主标题")) or len(cell_text(fields.get("主标题"))) > 256 or not cell_text(fields.get("知识内容")):
        raise FeishuSyncError("主标题不能为空且不能超过 256 字，知识内容不能为空。")
    key = cell_text(fields.get(settings.FEISHU_CORRELATION_KEY_COLUMN))
    if len(key) > 64:
        raise FeishuSyncError("知识关联键不能超过 64 字。")
    if fields.get("生效状态") not in {config.get("active_status", FORMAL_ACTIVE), config.get("inactive_status", FORMAL_INACTIVE)}:
        raise FeishuSyncError("生效状态未识别。")
    if is_aggregated_source(source):
        normalize_source_fields(fields, product_name=source.product_name)
    elif source.product_name not in _split_lines(fields.get("适用类目")):
        raise FeishuSyncError("适用类目必须包含当前来源品类。", "FEISHU_SCOPE_CONFLICT")
    _origin_from_label(fields.get("知识来源"))
    _category_id(db, fields.get("知识分类"))
    decode_source_scope(fields.get("适用范围"), product_name=source.product_name)
    audiences = {
        "答疑": "answer", "答疑中台": "answer", "百晓生": "baixiaosheng",
        "双方": "both", "答疑和百晓生共用": "both",
    }
    if cell_text(fields.get("使用对象")) not in audiences:
        raise FeishuSyncError("使用对象未配置或待确认，已阻止自动同步。", "FEISHU_AUDIENCE_UNKNOWN")
    if fields.get("生效状态") == config.get("inactive_status", FORMAL_INACTIVE) and not cell_text(fields.get("失效原因")):
        raise FeishuSyncError("停用知识必须填写失效原因。")


def _upsert_knowledge(
    db: Session,
    source: FeishuKnowledgeSource,
    fields: dict,
    correlation_key: str,
    *,
    row_no: int,
    actor: str,
) -> tuple[Knowledge, str]:
    """按正式表一行写入/更新中台知识；返回 (知识, 动作)。"""

    from app.routes.knowledge import (
        _generate_knowledge_id, _invalidate_knowledge_vectors, _enqueue_manual_vectorization,
        _knowledge_snapshot, _change_log_from_snapshots,
    )

    validate_formal_fields(db, source, fields)
    title = cell_text(fields.get("主标题"))
    if not title:
        raise FeishuSyncError("正式表行缺少主标题，已阻止该行写入。")
    status_label = cell_text(fields.get("生效状态"))
    config = _source_config(source)
    active, inactive = config.get("active_status", FORMAL_ACTIVE), config.get("inactive_status", FORMAL_INACTIVE)
    if status_label not in (active, inactive):
        raise FeishuSyncError(
            f"正式表行“{title}”的生效状态“{status_label}”未识别，已阻止该行写入。",
            "FEISHU_STATUS_UNKNOWN",
        )
    target = _find_knowledge(
        db, source, correlation_key, cell_text(fields.get("答疑中台知识ID"))
    )
    scopes = _split_lines(normalize_source_fields(fields, product_name=source.product_name).get("适用类目"))
    if not is_aggregated_source(source) and source.product_name not in scopes:
        raise FeishuSyncError("适用类目必须包含当前来源品类。", "FEISHU_SCOPE_CONFLICT")
    audience = cell_text(fields.get("使用对象"))
    audiences = config.get("audience_mapping") or {
        "答疑": "answer", "答疑中台": "answer", "百晓生": "baixiaosheng",
        "双方": "both", "答疑和百晓生共用": "both",
    }
    if audience not in audiences:
        raise FeishuSyncError("使用对象未配置或待确认，已阻止自动同步。", "FEISHU_AUDIENCE_UNKNOWN")
    before = _knowledge_snapshot(target) if target else {}
    content = _content_from_text(fields.get("知识内容"))
    from app.services.feishu_media import restore_media
    try:
        content = restore_media(db, content, target)
    except ValueError as exc:
        raise FeishuSyncError(str(exc), "FEISHU_MEDIA_RECONCILIATION") from exc
    content["recommended_reply"] = cell_text(fields.get("推荐回复"))
    origin = _origin_from_label(fields.get("知识来源"))
    category_id = _category_id(db, fields.get("知识分类"))
    brands, models, scenes = decode_source_scope(fields.get("适用范围"), product_name=source.product_name)
    now = _now()
    metadata = {
        **((target.feishu_metadata or {}) if target else {}),
        "source_name": source.name,
        "formal_url": (source.config or {}).get("formal_url"),
        "draft_url": (source.config or {}).get("draft_url"),
        "row": row_no,
        "formal_sheet": fields.get("_sheet"),
        "formal_sheet_id": fields.get("_sheet_id"),
        "fields": {name: cell_text(fields.get(name, "")) for name in FORMAL_HEADERS},
        "synced_at": now.isoformat() + "Z",
        "source_version": cell_text(fields.get("来源版本")),
        "audience": audiences[audience],
        "remote_missing": False,
    }
    metadata.pop("pending_transfer_draft_id", None)
    incoming_status = (
        KnowledgeStatus.PUBLISHED
        if status_label == active
        else KnowledgeStatus.DEPRECATED
    )
    if target is None:
        if status_label == inactive:
            raise FeishuSyncError(
                f"正式表行“{title}”是已停用知识但没有已绑定中台记录，已阻止新建。"
            )
        target = Knowledge(
            id=_generate_knowledge_id(db),
            title=title,
            subtitles=_split_lines(fields.get("副标题")),
            content=content,
            knowledge_origin=origin,
            business_type=source.business_type,
            category_id=category_id,
            status=incoming_status,
            source="feishu",
            applicable_categories=scopes,
            applicable_brands=brands,
            applicable_models=models,
            applicable_scenes=scenes,
            related_standard_items=_split_lines(fields.get("关联标准项")),
            source_fields={},
            feishu_source_id=source.id,
            feishu_record_key=correlation_key,
            feishu_metadata=metadata,
            created_by=actor,
            updated_by=actor,
        )
        db.add(target)
        db.flush()
        target.feishu_metadata = {
            **metadata,
            "fields_hash": _business_fields_hash(fields),
        }
        action = "created"
    else:
        before_hash = (target.feishu_metadata or {}).get("fields_hash", "")
        after_hash = _business_fields_hash(fields)
        if before_hash == after_hash and target.status == incoming_status:
            target.feishu_metadata = {**metadata, "fields_hash": after_hash}
            target.source_fields = {**(target.source_fields or {}), **metadata["fields"]}
            return target, "unchanged"
        target.title = title
        target.subtitles = _split_lines(fields.get("副标题"))
        target.content = content
        target.knowledge_origin = origin
        target.business_type = source.business_type
        target.category_id = category_id
        target.status = incoming_status
        target.applicable_brands = brands
        target.applicable_models = models
        target.applicable_scenes = scenes
        target.applicable_categories = scopes
        target.related_standard_items = _split_lines(fields.get("关联标准项"))
        target.feishu_source_id = source.id
        target.feishu_record_key = correlation_key
        metadata["fields_hash"] = after_hash
        target.feishu_metadata = metadata
        target.updated_by = actor
        target.updated_at = now
        action = "updated"
    target.source_fields = {**(target.source_fields or {}), **metadata["fields"]}
    db.flush()
    _invalidate_knowledge_vectors(db, target.id)
    if target.status == KnowledgeStatus.PUBLISHED and metadata["audience"] in {"answer", "both"}:
        _enqueue_manual_vectorization(db, target, requested_by=actor, allow_duplicate_review=True)
    else:
        from app.models.knowledge import KnowledgeVectorTask
        for task in db.query(KnowledgeVectorTask).filter(
            KnowledgeVectorTask.knowledge_id == target.id,
            KnowledgeVectorTask.status.in_(["queued", "running", "failed", "completed"]),
        ).all():
            task.status, task.lease_expires_at = "superseded", None
        target.deduplication_metadata = {
            **(target.deduplication_metadata or {}), "vector_status": "not_applicable",
        }
    log = _change_log_from_snapshots(
        target, changed_by=actor, before_data=before, after_data=_knowledge_snapshot(target), created_at=now,
    )
    if log:
        db.add(log)
    return target, action


def _get_or_create_link(
    db: Session,
    source: FeishuKnowledgeSource,
    correlation_key: str,
    *,
    knowledge: Knowledge | None = None,
) -> FeishuKnowledgeLink:
    link = (
        db.query(FeishuKnowledgeLink)
        .filter(
            FeishuKnowledgeLink.source_id == source.id,
            FeishuKnowledgeLink.correlation_key == correlation_key,
        )
        .first()
    )
    if link is None:
        link = FeishuKnowledgeLink(
            id=_link_id(),
            source_id=source.id,
            correlation_key=correlation_key,
            knowledge_id=knowledge.id if knowledge else None,
            status="active",
        )
        db.add(link)
    elif knowledge is not None:
        link.knowledge_id = knowledge.id
    return link


def _write_formal_cell(
    client: FeishuClient,
    spreadsheet_token: str,
    sheet_id: str,
    row_no: int,
    column_index: int,
    value: str,
) -> None:
    column = a1_column(column_index)
    client.write_range(
        spreadsheet_token,
        sheet_id,
        f"{column}{row_no}:{column}{row_no}",
        [[cell_text(value)]],
    )


def import_formal(
    db: Session,
    source: FeishuKnowledgeSource,
    *,
    client: FeishuClient | None = None,
    actor: str = "feishu-sync",
    dry_run: bool = False,
    defer_backfill: bool = False,
) -> dict:
    """读取飞书正式库并同步到中台；按知识关联键幂等。"""

    client = client or get_feishu_client()
    config = _source_config(source)
    if not dry_run:
        source.config = {**config, "last_pull_complete": False}
        config = source.config
    try:
        tables = read_formal_tables(client, source)
        rows = table_rows(tables)
        if len(tables) > 1:
            require_unique_identity(rows)
    except (FeishuApiError, FeishuSheetError) as exc:
        raise FeishuSyncError(str(exc), getattr(exc, "code", "FEISHU_READ_FAILED")) from exc

    counts = {"created": 0, "updated": 0, "unchanged": 0, "blocked": 0, "backfilled": 0}
    errors: list[str] = []
    key_counts = Counter(cell_text(row.get(settings.FEISHU_CORRELATION_KEY_COLUMN)) for row in rows)
    id_counts = Counter(cell_text(row.get("答疑中台知识ID")) for row in rows)
    publications = db.query(FeishuKnowledgeDraft).filter(
        FeishuKnowledgeDraft.source_id == source.id,
        FeishuKnowledgeDraft.status.notin_(["synced", "published_pending_sync", "published"]),
    ).all()
    incomplete_keys = {
        d.correlation_key for d in publications
        if (d.feishu_draft_ref or {}).get("publish_intent")
    }
    for row in rows:
        table = next(table for table in tables if table["name"] == row["_sheet"])
        spreadsheet_token, sheet_id = table["token"], table["sheet"]
        indexes = table["indexes"]
        had_key = bool(cell_text(row.get(settings.FEISHU_CORRELATION_KEY_COLUMN)))
        correlation_key = cell_text(row.get(settings.FEISHU_CORRELATION_KEY_COLUMN))
        if correlation_key in incomplete_keys:
            counts["blocked"] += 1
            errors.append(f"第{row['_row']}行：发布步骤尚未确认完成，暂缓回流，避免导入部分写入内容。")
            continue
        if (correlation_key and key_counts[correlation_key] > 1) or (
            row.get("答疑中台知识ID") and id_counts[row["答疑中台知识ID"]] > 1
        ):
            counts["blocked"] += 1
            errors.append(
                f"{row['_sheet']}第{row['_row']}行：知识关联键或 ID {correlation_key} 重复，已阻止。"
            )
            continue
        if dry_run:
            try:
                validate_formal_fields(db, source, row)
                target = _find_knowledge(
                    db, source, correlation_key, cell_text(row.get("答疑中台知识ID"))
                )
                _require_inferred_scope(target, source, indexes)
                metadata_fields = {
                    name: cell_text(row.get(name, "")) for name in FORMAL_HEADERS
                }
                fields_hash = _business_fields_hash(metadata_fields)
                if target is None:
                    counts["created"] += 1
                elif (target.feishu_metadata or {}).get("fields_hash") == fields_hash:
                    counts["unchanged"] += 1
                else:
                    counts["updated"] += 1
            except FeishuSyncError as exc:
                counts["blocked"] += 1
                errors.append(f"第{row['_row']}行：{exc}")
            continue
        try:
            validate_formal_fields(db, source, row)
            target = _find_knowledge(db, source, correlation_key, cell_text(row.get("答疑中台知识ID")))
            _require_inferred_scope(target, source, indexes)
            if not correlation_key:
                # 先在远端登记身份并回读；断线或进程退出后仍能沿用此键。
                fresh_raw = _read_rows(client, spreadsheet_token, sheet_id)
                fresh = parse_formal_rows(fresh_raw, product_name=source.product_name)
                identical = [
                    r for r in fresh
                    if all(cell_text(r.get(h)) == cell_text(row.get(h)) for h in FORMAL_HEADERS)
                ]
                if len(identical) != 1:
                    raise FeishuSyncError("无关联键的行存在重复或内容已变，不能凭行号/标题补键。")
                correlation_key = identical[0].get(settings.FEISHU_CORRELATION_KEY_COLUMN) or new_correlation_key(
                    db, reserved=[r.get(settings.FEISHU_CORRELATION_KEY_COLUMN, "") for r in table_rows(read_formal_tables(client, source))]
                )
                if not identical[0].get(settings.FEISHU_CORRELATION_KEY_COLUMN):
                    fresh_indexes = formal_header_index(fresh_raw[0], product_name=source.product_name)
                    _write_formal_cell(client, spreadsheet_token, sheet_id, identical[0]["_row"],
                                       fresh_indexes[settings.FEISHU_CORRELATION_KEY_COLUMN], correlation_key)
                fresh_raw = _read_rows(client, spreadsheet_token, sheet_id)
                verified = [r for r in parse_formal_rows(fresh_raw, product_name=source.product_name)
                            if r.get(settings.FEISHU_CORRELATION_KEY_COLUMN) == correlation_key]
                if len(verified) != 1 or any(cell_text(verified[0].get(h)) != cell_text(row.get(h)) for h in FORMAL_HEADERS):
                    raise FeishuSyncError("关联键登记回读不一致，等待对账。")
                row = verified[0]
            else:
                # 每次按键重定位，表格排序后不用旧行号或旧内容回流。
                fresh_raw = _read_rows(client, spreadsheet_token, sheet_id)
                verified = [r for r in parse_formal_rows(fresh_raw, product_name=source.product_name)
                            if r.get(settings.FEISHU_CORRELATION_KEY_COLUMN) == correlation_key]
                if len(verified) != 1:
                    raise FeishuSyncError("正式行在读取后被删除或重复，等待对账。")
                row = verified[0]
            row.update(_sheet=table["name"], _role=table["role"], _token=spreadsheet_token, _sheet_id=sheet_id)
            if len(tables) > 1:
                require_unique_identity(table_rows(read_formal_tables(client, source)))
            target = _find_knowledge(db, source, correlation_key, cell_text(row.get("答疑中台知识ID")))
            _require_inferred_scope(target, source, formal_header_index(fresh_raw[0], product_name=source.product_name))
            with db.begin_nested():
                knowledge, action = _upsert_knowledge(
                    db, source, row, correlation_key, row_no=int(row["_row"]), actor=actor
                )
                counts[action] = counts.get(action, 0) + 1
            link = _get_or_create_link(db, source, correlation_key, knowledge=knowledge)
            link.status = "active"
            link.read_version = str(row.get("来源版本") or "")
            link.applied_version = link.read_version
            link.baixiaosheng_knowledge_id = row.get("百晓生知识ID") or None
            link.formal_record_ref = {"spreadsheet_token": spreadsheet_token, "sheet_id": sheet_id, "key": correlation_key}
            from app.services.feishu_tasks import enqueue_task, retry_task, _backfill
            task = enqueue_task(db, source.id, "backfill", correlation_key, {"knowledge_id": knowledge.id})
            if row.get("答疑中台知识ID") != knowledge.id:
                if task.status == "success":
                    task.status = "queued"
                retry_task(db, task) if task.status in {"failed", "retry"} else None
                knowledge.feishu_metadata = {**knowledge.feishu_metadata, "backfill_status": "pending"}
            else:
                knowledge.feishu_metadata = {**knowledge.feishu_metadata, "backfill_status": "success"}
            if not defer_backfill:
                _backfill(db, source, task, client)
                counts["backfilled"] += int(not row.get("答疑中台知识ID"))
                task.status = "success"
        except FeishuSyncError as exc:
            counts["blocked"] += 1
            errors.append(f"第{row['_row']}行：{exc}")
        except Exception as exc:  # noqa: BLE001 - 单行隔离，保留其他行结果
            counts["blocked"] += 1
            errors.append(f"第{row['_row']}行：{exc}")
    # 本轮可能刚给无键行补过身份；缺失核查必须读取补写后的完整表。
    current_rows = rows if dry_run else table_rows(read_formal_tables(client, source))
    if len(tables) > 1:
        require_unique_identity(current_rows)
    remote_keys = {cell_text(row.get(settings.FEISHU_CORRELATION_KEY_COLUMN)) for row in current_rows}
    for missing in db.query(Knowledge).filter_by(feishu_source_id=source.id).all():
        if missing.feishu_record_key in remote_keys:
            continue
        counts["missing"] = counts.get("missing", 0) + 1
        errors.append(f"{missing.id}：正式库记录已删除或关联键变化，停止用于答疑，等待飞书对账。")
        if not dry_run:
            from app.routes.knowledge import _invalidate_knowledge_vectors
            from app.models.knowledge import KnowledgeVectorTask
            missing.status = KnowledgeStatus.DEPRECATED
            missing.feishu_metadata = {**(missing.feishu_metadata or {}), "remote_missing": True,
                                        "backfill_status": "blocked_missing_formal"}
            link = db.query(FeishuKnowledgeLink).filter_by(
                source_id=source.id, correlation_key=missing.feishu_record_key,
            ).first()
            if link:
                link.status = "missing_formal"
            _invalidate_knowledge_vectors(db, missing.id)
            for task in db.query(KnowledgeVectorTask).filter_by(knowledge_id=missing.id).all():
                task.status, task.lease_expires_at = "superseded", None
    if not dry_run:
        source.last_synced_at = _now()
        source.config = {**config, "last_pull_rows": len(rows), "last_pull_complete": not errors}
    return {
        "counts": counts,
        "errors": errors[:20],
        "total": len(rows),
        "dry_run": dry_run,
        "formal_url": config.get("formal_url"),
    }


def sync_source(
    db: Session,
    source: FeishuKnowledgeSource,
    *,
    actor: str = "feishu-sync",
    trigger: str = "manual",
    client: FeishuClient | None = None,
    dry_run: bool = False,
    commit: bool = True,
    defer_backfill: bool = False,
) -> dict:
    run = FeishuSyncRun(
        id=_run_id(),
        source_id=source.id,
        trigger=trigger,
        mode="pull_formal",
        status="running",
        counts={},
        started_at=_now(),
    )
    if not dry_run:
        db.add(run)
        if commit:
            db.commit()
    try:
        result = import_formal(db, source, client=client, actor=actor, dry_run=dry_run, defer_backfill=defer_backfill)
        run.status = "success" if not result["errors"] else "partial"
        run.counts = result["counts"]
        run.error_summary = "；".join(result["errors"])[:2048]
        run.finished_at = _now()
        if not dry_run and commit:
            db.commit()
        return {
            "run_id": run.id,
            "status": run.status,
            **result,
        }
    except Exception as exc:
        run.status = "failed"
        run.error_summary = str(exc)[:2048]
        run.finished_at = _now()
        if not dry_run and commit:
            db.commit()
        raise


# ---------------------------------------------------------------------------
# 草稿投递 / 审核 / 自动发布
# ---------------------------------------------------------------------------


def create_draft(
    db: Session,
    source: FeishuKnowledgeSource,
    *,
    fields: dict,
    change_type: str,
    target_knowledge_id: str | None,
    base_version: str,
    actor: str,
    correlation_key: str | None = None,
    request_id: str | None = None,
    draft_id: str | None = None,
    reserved_draft_ids: Collection[str] = (),
    reserved_correlation_keys: Collection[str] = (),
) -> FeishuKnowledgeDraft:
    if change_type not in CHANGE_TYPES:
        raise FeishuSyncError("变更类型必须是 新增/修改/融合/停用/恢复。")
    if change_type != "新增" and not target_knowledge_id:
        raise FeishuSyncError("修改/融合/停用/恢复必须指定目标中台知识。")
    target = None
    if target_knowledge_id:
        target = db.get(Knowledge, target_knowledge_id)
        if target is None:
            raise FeishuSyncError("目标中台知识不存在。")
        if target.feishu_source_id != source.id or not target.feishu_record_key:
            raise FeishuSyncError("修订目标尚未完成正式库初始化或属于其他来源。")
        if not base_version or knowledge_version(target) != base_version:
            raise FeishuSyncError("目标版本已变化，请重新匹配。", "FEISHU_VERSION_CONFLICT")
        if correlation_key and correlation_key != target.feishu_record_key:
            raise FeishuSyncError("修订关联键与原知识不一致。", "FEISHU_KEY_CONFLICT")
    values = {name: cell_text(fields.get(name, "")) for name in DRAFT_HEADERS}
    if is_aggregated_source(source):
        values = normalize_source_fields(values, product_name=source.product_name)
    elif "适用类目" not in fields:
        values["适用类目"] = source.product_name
    values["变更类型"] = change_type
    values["草稿状态"] = REVIEW_PENDING
    values["审核意见"] = cell_text(fields.get("审核意见", ""))
    values["使用对象"] = values["使用对象"] or "答疑"
    if not values["主标题"]:
        raise FeishuSyncError("草稿缺少主标题。")
    if change_type == "停用" and not values["失效原因"]:
        raise FeishuSyncError("停用草稿必须填写失效原因。")
    request_key = hashlib.sha256(
        json.dumps(
            {
                "source": source.id,
                "target": target_knowledge_id,
                "base": base_version,
                "change_type": change_type,
                "fields": values,
                "key": correlation_key or (target.feishu_record_key if target else ""),
                "request_id": request_id or "",
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    existing = (
        db.query(FeishuKnowledgeDraft)
        .filter(
            FeishuKnowledgeDraft.source_id == source.id,
            FeishuKnowledgeDraft.request_key == request_key,
        )
        .first()
    )
    if existing:
        return existing
    key = correlation_key or (
        target.feishu_record_key if target else new_correlation_key(db, reserved_correlation_keys)
    )
    draft_id = draft_id or new_draft_id(db, reserved_draft_ids)
    values["草稿ID"] = draft_id
    draft = FeishuKnowledgeDraft(
        id=draft_id,
        source_id=source.id,
        target_knowledge_id=target_knowledge_id,
        correlation_key=key,
        base_version=cell_text(base_version),
        request_key=request_key,
        change_type=code_for_change_type(change_type),
        fields=values,
        status="pending_delivery",
        feishu_draft_ref={
            "base_fields_hash": (target.feishu_metadata or {}).get("fields_hash") if target else None,
            "request_id": request_id,
        },
        note="草稿已在中台登记，尚未投递飞书。",
        created_by=actor,
    )
    db.add(draft)
    db.flush()
    return draft


def code_for_change_type(change_type: str) -> str:
    return {
        "新增": "create",
        "修改": "update",
        "融合": "merge",
        "停用": "deprecate",
        "恢复": "restore",
    }[change_type]


def _draft_row_values(draft: FeishuKnowledgeDraft) -> list[str]:
    return build_draft_row(draft.fields or {}, draft.correlation_key, draft.base_version)


def _draft_sheet_indexes(headers, source, fields):
    indexes = draft_header_index(headers, product_name=source.product_name)
    if is_aggregated_source(source):
        normalize_source_fields(fields, product_name=source.product_name)
    elif "适用类目" not in indexes and set(_split_lines(fields.get("适用类目"))) != {source.product_name}:
        raise FeishuSheetError("草稿表按品类绑定，当前草稿范围与绑定品类不一致，已停止投递或发布；请先核对知识适用范围。",
                               "FEISHU_SCOPE_CONFLICT")
    return indexes


def _locate_row(
    db: Session,
    source: FeishuKnowledgeSource,
    draft: FeishuKnowledgeDraft,
    client: FeishuClient,
    spreadsheet_token: str,
    sheet_id: str,
) -> dict | None:
    raw = _read_rows(client, spreadsheet_token, sheet_id)
    _draft_sheet_indexes(raw[0] if raw else [], source, draft.fields or {})
    matches = [row for row in parse_draft_rows(raw, max_rows=settings.FEISHU_SYNC_MAX_ROWS, product_name=source.product_name)
               if cell_text(row.get("草稿ID")) == draft.id]
    if len(matches) > 1:
        raise FeishuSyncError("草稿 ID 重复，不能按第一行认领或发布。")
    if not matches:
        return None
    row = matches[0]
    if (row.get(settings.FEISHU_CORRELATION_KEY_COLUMN) != draft.correlation_key
            or row.get(settings.FEISHU_BASE_VERSION_COLUMN, "") != draft.base_version
            or row.get("变更类型") != CODE_TO_CHANGE_TYPE[draft.change_type]):
        raise FeishuSyncError("草稿关联键、基准版本或变更类型发生变化，已阻止写入。")
    return row


def deliver_draft(
    db: Session,
    draft: FeishuKnowledgeDraft,
    *,
    client: FeishuClient | None = None,
) -> dict:
    source = db.get(FeishuKnowledgeSource, draft.source_id)
    if source is None:
        raise FeishuSyncError("来源不存在。")
    client = client or get_feishu_client()
    if draft.status not in {"pending_delivery", "delivery_failed"}:
        return {"draft_id": draft.id, "status": draft.status, "delivered": False}
    try:
        spreadsheet_token, sheet_id, _node = _draft_sheet(client, source)
        # 同一知识关联键 + 草稿ID 已存在则直接认领，避免重复投递。
        existing = _locate_row(db, source, draft, client, spreadsheet_token, sheet_id)
        if existing is None:
            raw = _read_rows(client, spreadsheet_token, sheet_id)
            headers = [cell_text(c) for c in raw[0]] if raw else []
            _draft_sheet_indexes(headers, source, draft.fields or {})
            header_len = len(raw[0]) if raw else len(DRAFT_HEADERS) + 2
            header_range = f"A1:{a1_column(header_len - 1)}1"
            client.append_row(
                spreadsheet_token,
                sheet_id,
                [cell_text({
                    **draft.fields, settings.FEISHU_CORRELATION_KEY_COLUMN: draft.correlation_key,
                    settings.FEISHU_BASE_VERSION_COLUMN: draft.base_version,
                }.get(name, "")) for name in headers],
                header_range=header_range,
            )
            existing = _locate_row(db, source, draft, client, spreadsheet_token, sheet_id)
        if not existing or existing.get(settings.FEISHU_CORRELATION_KEY_COLUMN) != draft.correlation_key:
            raise FeishuSyncError("草稿投递回读未确认，不能报告已投递。")
        draft.status = "awaiting_review"
        draft.feishu_draft_ref = {
            **(draft.feishu_draft_ref or {}),
            "spreadsheet_token": spreadsheet_token,
            "sheet_id": sheet_id,
            "row": (existing or {}).get("_row"),
            "correlation_key": draft.correlation_key,
        }
        draft.note = "已投递飞书草稿箱，等待人工审核。"
        draft.updated_at = _now()
        db.flush()
        return {
            "draft_id": draft.id,
            "status": draft.status,
            "delivered": True,
            "row": draft.feishu_draft_ref.get("row"),
        }
    except (FeishuApiError, FeishuSheetError) as exc:
        draft.status = "delivery_failed"
        draft.note = str(exc)[:1000]
        draft.updated_at = _now()
        db.flush()
        raise FeishuSyncError(str(exc), "FEISHU_DELIVERY_FAILED") from exc


def _publish_to_formal(
    db: Session,
    source: FeishuKnowledgeSource,
    draft: FeishuKnowledgeDraft,
    *,
    client: FeishuClient,
    actor: str,
    defer_sync: bool = False,
    prepare_only: bool = False,
) -> dict:
    config = _source_config(source)
    tables = read_formal_tables(client, source)
    require_unique_identity(table_rows(tables))
    changes = CODE_TO_CHANGE_TYPE.get(draft.change_type, "修改")
    if draft.change_type == "restore":
        changes = "恢复"
    formal_rows = table_rows(tables)
    matches = [row for row in formal_rows if row.get(settings.FEISHU_CORRELATION_KEY_COLUMN) == draft.correlation_key]
    if len(matches) > 1:
        raise FeishuSyncError("正式库存在重复知识关联键，已阻止发布。")
    existing = matches[0] if matches else None
    snapshot = draft.approval_snapshot or {}
    if not snapshot.get("fields"):
        raise FeishuSyncError("缺少批准内容快照，已阻止发布。")
    # 发布前重新读取人工状态与版本。原始生成内容始终留在 draft.fields。
    draft_token, draft_sheet, _ = _draft_sheet(client, source)
    approved = _locate_row(db, source, draft, client, draft_token, draft_sheet)
    if not approved or approved.get("草稿状态") != config.get("approval_status", REVIEW_APPROVED):
        raise FeishuSyncError("飞书草稿已撤回审核，已停止发布。", "FEISHU_APPROVAL_CHANGED")
    if approval_hash(approved) != snapshot.get("hash"):
        raise FeishuSyncError("飞书批准内容已变化，需在飞书重新审核。", "FEISHU_APPROVAL_CHANGED")
    fields = dict(snapshot["fields"])
    table = (next(table for table in tables if table["name"] == existing["_sheet"])
             if existing else publication_table(tables, fields))
    if table["role"] == "legacy":
        raise FeishuSyncError("目标知识仍在历史正文表，请在飞书保留关联键和知识 ID，将原记录移入知识库主表并同步后再发布修订。")
    spreadsheet_token, sheet_id = table["token"], table["sheet"]
    headers = [cell_text(cell) for cell in table["raw"][0]]
    indexes = table["indexes"]
    if changes == "停用":
        fields["生效状态"] = config.get("inactive_status", FORMAL_INACTIVE)
    elif changes == "恢复":
        fields["生效状态"] = config.get("active_status", FORMAL_ACTIVE)
    elif "生效状态" not in fields or not fields.get("生效状态"):
        fields["生效状态"] = config.get("active_status", FORMAL_ACTIVE)
    if draft.change_type != "create" and existing is None:
        raise FeishuSyncError("修订目标不在正式库中，请先完成基线对账。", "FEISHU_TARGET_MISSING")
    expected = {
        name: cell_text(fields.get(name, existing.get(name, "") if existing else ""))
        for name in FORMAL_HEADERS if name not in FORMAL_ID_FIELDS
    }
    validate_formal_fields(db, source, expected)
    if table["role"] == "inactive" and expected["生效状态"] != config.get("inactive_status", FORMAL_INACTIVE):
        raise FeishuSyncError("已禁用工作表中的知识需先在飞书移回正文工作表，再执行恢复。")
    if not is_aggregated_source(source) and "适用类目" not in indexes and set(_split_lines(expected.get("适用类目"))) != {source.product_name}:
        raise FeishuSyncError("正式表未设置“适用类目”列，仅可发布当前绑定品类；跨品类知识需先补充该列。",
                              "FEISHU_SCOPE_CONFLICT")
    already_written = existing is not None and _business_fields_hash(existing) == _business_fields_hash(expected)
    pending_id = (draft.feishu_draft_ref or {}).get("pending_knowledge_id")
    if pending_id:
        pending = db.query(Knowledge).filter_by(id=pending_id).with_for_update().first()
        recovered = pending and pending.feishu_source_id == source.id and pending.feishu_record_key == draft.correlation_key
        if not pending or (not recovered and (
            pending.status not in {KnowledgeStatus.DRAFT, KnowledgeStatus.REVIEW}
            or pending.feishu_source_id
            or knowledge_version(pending) != (draft.feishu_draft_ref or {}).get("pending_version")
        )):
            raise FeishuSyncError("历史待审核目标已变化，请重新对账，不能另建知识。")
        if existing and existing.get("答疑中台知识ID") != pending_id:
            raise FeishuSyncError("历史待审核目标的正式 ID 不一致，已阻止发布。")
    intent = (draft.feishu_draft_ref or {}).get("publish_intent") or {}
    intent_current = intent.get("approval_hash") == snapshot.get("hash")
    if intent_current and intent.get("formal_sheet") and intent["formal_sheet"] != table["name"]:
        raise FeishuSyncError("发布步骤执行期间目标 Sheet 发生变化，请先在飞书对账，不能跨 Sheet 继续写入。")
    if draft.change_type == "create" and existing is not None and not already_written and not intent_current:
        raise FeishuSyncError("新增草稿关联键已被正式记录占用，不能覆盖。")
    if draft.target_knowledge_id and not already_written:
        target = db.get(Knowledge, draft.target_knowledge_id)
        if not target or knowledge_version(target) != draft.base_version:
            raise FeishuSyncError("目标知识已更新，过期草稿不能覆盖。", "FEISHU_VERSION_CONFLICT")
        if existing.get("答疑中台知识ID") != target.id:
            raise FeishuSyncError("正式目标的中台 ID 与草稿目标不一致。", "FEISHU_KEY_CONFLICT")
        recoverable = intent_current and all(
            cell_text(existing.get(h)) in {cell_text(intent.get("base", {}).get(h)), expected[h]}
            for h in expected
        )
        if _business_fields_hash(existing) != (draft.feishu_draft_ref or {}).get("base_fields_hash") and not recoverable:
            raise FeishuSyncError("飞书正式内容已更新，请重新生成修订。", "FEISHU_VERSION_CONFLICT")
    if prepare_only:
        draft.feishu_draft_ref = {
            **(draft.feishu_draft_ref or {}),
            "publish_intent": {"approval_hash": snapshot["hash"], "formal_sheet": table["name"], "base": {
                h: cell_text((existing or {}).get(h)) for h in expected
            }},
        }
        return {"prepared": True}
    if existing is not None:
        values = {
            **existing, **expected, settings.FEISHU_CORRELATION_KEY_COLUMN: draft.correlation_key,
        }
        row_no = int(existing["_row"])
        if not already_written:
            # 只写批准的业务字段，保留百晓生/中台 ID 及未知列。
            for name, value in expected.items():
                if name == "适用类目" and name not in indexes and is_aggregated_source(source):
                    continue
                if cell_text(existing.get(name)) != value:
                    require_unique_identity(table_rows(read_formal_tables(client, source)))
                    current_raw = _read_rows(client, spreadsheet_token, sheet_id)
                    current = [r for r in parse_formal_rows(current_raw, product_name=source.product_name)
                               if r[settings.FEISHU_CORRELATION_KEY_COLUMN] == draft.correlation_key]
                    if len(current) != 1 or any(
                        cell_text(current[0].get(h)) not in {cell_text(existing.get(h)), expected[h]}
                        for h in expected
                    ):
                        raise FeishuSyncError("发布期间正式内容变化，已停止写入。")
                    current_indexes = formal_header_index(current_raw[0], product_name=source.product_name)
                    if name not in current_indexes:
                        raise FeishuSyncError("发布期间正式表字段变化，已停止写入。")
                    _write_formal_cell(client, spreadsheet_token, sheet_id, current[0]["_row"], current_indexes[name], value)
        action = "updated"
    else:
        latest_tables = read_formal_tables(client, source)
        latest_rows = table_rows(latest_tables)
        require_unique_identity(latest_rows)
        if any(r.get(settings.FEISHU_CORRELATION_KEY_COLUMN) == draft.correlation_key for r in latest_rows):
            raise FeishuSyncError("新增知识在发布期间已出现，请重试并按关联键核对，不能重复追加。")
        latest_table = next(t for t in latest_tables if t["name"] == table["name"])
        headers = [cell_text(cell) for cell in latest_table["raw"][0]]
        values = {**expected, settings.FEISHU_CORRELATION_KEY_COLUMN: draft.correlation_key}
        if pending_id:
            values["答疑中台知识ID"] = pending_id
        header_range = f"A1:{a1_column(len(headers) - 1)}1"
        client.append_row(
            spreadsheet_token, sheet_id, [values.get(name, "") for name in headers], header_range=header_range
        )
        action = "created"
    # 回读目标行并同步中台（含 ID 回填）。
    raw_after = _read_rows(client, spreadsheet_token, sheet_id)
    require_unique_identity(table_rows(read_formal_tables(client, source)))
    for row in parse_formal_rows(raw_after, max_rows=settings.FEISHU_SYNC_MAX_ROWS, product_name=source.product_name):
        if cell_text(row.get(settings.FEISHU_CORRELATION_KEY_COLUMN)) != draft.correlation_key:
            continue
        if _business_fields_hash(row) != _business_fields_hash(expected):
            raise FeishuSyncError("正式库写后回读与批准内容不一致，待对账恢复。")
        if defer_sync:
            from app.services.feishu_tasks import enqueue_task
            enqueue_task(db, source.id, "pull", draft.id + ":" + snapshot["hash"], {}, draft_id=draft.id)
            return {"action": action, "row": int(row["_row"])}
        row.update(_sheet=table["name"], _sheet_id=sheet_id, _token=spreadsheet_token, _role=table["role"])
        knowledge, upsert_action = _upsert_knowledge(
            db, source, row, draft.correlation_key, row_no=int(row["_row"]), actor=actor
        )
        link = _get_or_create_link(db, source, draft.correlation_key, knowledge=knowledge)
        link.formal_record_ref = {"spreadsheet_token": spreadsheet_token, "sheet_id": sheet_id,
                                  "key": draft.correlation_key}
        link.applied_version = str(row.get("来源版本") or "")
        link.approval_hash = (draft.approval_snapshot or {}).get("hash")
        from app.services.feishu_tasks import enqueue_task, _backfill
        task = enqueue_task(db, source.id, "backfill", draft.correlation_key, {"knowledge_id": knowledge.id})
        knowledge.feishu_metadata = {**knowledge.feishu_metadata, "backfill_status": "pending"}
        _backfill(db, source, task, client)
        task.status = "success"
        return {
            "action": action,
            "upsert": upsert_action,
            "knowledge_id": knowledge.id,
            "row": int(row["_row"]),
        }
    raise FeishuSyncError("写入正式库后未找到目标行，已停止发布。")


def poll_reviews(
    db: Session,
    source: FeishuKnowledgeSource,
    *,
    client: FeishuClient | None = None,
    actor: str = "feishu-sync",
    defer_publish: bool = False,
) -> dict:
    """读取草稿箱人工状态；已审核且批准快照未变化则自动发布。"""

    client = client or get_feishu_client()
    spreadsheet_token, sheet_id, _node = _draft_sheet(client, source)
    from app.services.feishu_manual_drafts import register_manual_drafts
    registration, registration_errors = register_manual_drafts(db, source, client, spreadsheet_token, sheet_id)
    raw = _read_rows(client, spreadsheet_token, sheet_id)
    rows = parse_draft_rows(
        raw,
        max_rows=settings.FEISHU_SYNC_MAX_ROWS,
        product_name=source.product_name,
    )
    counts = {"pending": 0, "approved": 0, "published": 0, **registration}
    errors: list[str] = list(registration_errors)
    draft_counts = Counter(row.get("草稿ID") for row in rows)
    for row in rows:
        draft_id = cell_text(row.get("草稿ID"))
        if not draft_id:
            continue
        draft = db.get(FeishuKnowledgeDraft, draft_id)
        if draft is None or draft.source_id != source.id:
            continue
        if (draft.feishu_draft_ref or {}).get("manual_registration_pending"):
            continue
        try:
            _draft_sheet_indexes(raw[0], source, draft.fields or {})
        except FeishuSheetError as exc:
            draft.status, draft.note = "blocked_identity", str(exc)
            draft.approval_snapshot = None
            counts["blocked"] += 1
            continue
        if draft_counts[draft_id] != 1 or row.get(settings.FEISHU_CORRELATION_KEY_COLUMN) != draft.correlation_key:
            draft.status, draft.note = "blocked_identity", "草稿 ID 重复或知识关联键发生变化，等待飞书对账。"
            counts["blocked"] += 1
            continue
        if row.get(settings.FEISHU_BASE_VERSION_COLUMN, "") != draft.base_version or (
            CODE_TO_CHANGE_TYPE.get(draft.change_type) != row.get("变更类型")
        ):
            draft.status, draft.note = "blocked_identity", "基准版本或变更类型发生变化，需重新生成草稿。"
            counts["blocked"] += 1
            continue
        draft.feishu_draft_ref = {
            **(draft.feishu_draft_ref or {}),
            "latest_fields": {name: row.get(name, "") for name in DRAFT_HEADERS},
            "row": row["_row"], "review_seen_at": _now().isoformat() + "Z",
        }
        if draft.status in {"synced", "published", "published_pending_sync"}:
            continue
        review_status = cell_text(row.get("草稿状态"))
        if review_status in {"已退回", "已驳回", "已拒绝"}:
            draft.status, draft.approval_snapshot = "rejected", None
            draft.note = cell_text(row.get("审核意见")) or "人工已在飞书退回。"
            continue
        if review_status == (source.config or {}).get("pending_status", REVIEW_PENDING):
            draft.approval_snapshot = None
            if draft.status != "awaiting_review":
                draft.status = "awaiting_review"
            counts["pending"] += 1
            continue
        if review_status != (source.config or {}).get("approval_status", REVIEW_APPROVED):
            draft.status, draft.note = "blocked_review", "草稿状态未识别，等待在飞书确认。"
            continue
        counts["approved"] += 1
        if draft.status in {"synced", "published"}:
            continue
        current_hash = approval_hash(row)
        snapshot = draft.approval_snapshot or {}
        if snapshot.get("hash") and snapshot["hash"] != current_hash:
            draft.status = "blocked_after_review"
            draft.note = "审核后内容发生变化，已阻止发布，需重新确认。"
            counts["blocked"] += 1
            continue
        if not snapshot.get("hash"):
            draft.approval_snapshot = {
                "hash": current_hash,
                "captured_at": _now().isoformat() + "Z",
                "fields": {name: cell_text(row.get(name, "")) for name in DRAFT_HEADERS},
            }
        if defer_publish:
            from app.services.feishu_tasks import enqueue_task
            enqueue_task(
                db, source.id, "publish", draft.id + ":" + current_hash,
                {"actor": actor}, draft_id=draft.id,
            )
            draft.status = "approved_pending_publish"
            continue
        try:
            result = _publish_to_formal(db, source, draft, client=client, actor=actor)
            draft.status = "synced"
            draft.published_at = _now()
            draft.synced_at = _now()
            draft.note = f"已发布并回流中台：{result.get('knowledge_id')}"
            counts["published"] += 1
        except (FeishuSyncError, FeishuApiError, FeishuSheetError) as exc:
            draft.status = "publish_failed"
            draft.note = str(exc)[:1000]
            counts["blocked"] += 1
            errors.append(f"{draft.id}：{exc}")
    seen_ids = {cell_text(row.get("草稿ID")) for row in rows}
    for missing in db.query(FeishuKnowledgeDraft).filter_by(source_id=source.id).all():
        if missing.id not in seen_ids and missing.status in {"awaiting_review", "approved_pending_publish", "blocked_after_review", "blocked_review"}:
            missing.status, missing.note = "blocked_missing_draft", "飞书草稿行已删除或 ID 变化，停止发布，请在飞书对账。"
            missing.approval_snapshot = None
            counts["blocked"] += 1
    db.flush()
    return {"counts": counts, "errors": errors[:20], "total": len(rows)}
