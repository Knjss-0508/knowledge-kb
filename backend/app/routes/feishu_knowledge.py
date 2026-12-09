import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.models.feishu_knowledge import (
    FeishuKnowledgeDraft,
    FeishuKnowledgeLink,
    FeishuKnowledgeSource,
    FeishuSyncRun,
    FeishuSyncTask,
    FeishuSyncSchedule,
)
from app.models.knowledge import Knowledge
from app.models.integration import IntegrationIngestion
from app.models.user import User
from app.routes.auth import require_permission
from app.schemas.feishu_knowledge import (
    FeishuDraftCreate, FeishuSourceWrite, FeishuScheduleWrite, BaselineConfirm, PendingDraftTransfer,
)
from app.services.feishu_tasks import enqueue_task, retry_task
from app.services.feishu_schedule import next_run
from app.services.feishu_client import FeishuApiError, get_feishu_client
from app.services.feishu_mock import get_mock_client
from app.services.feishu_sheet import DRAFT_TECH_HEADERS, FORMAL_TECH_HEADERS, FeishuSheetError
from app.services.feishu_knowledge import (
    DRAFT_HEADERS,
    FORMAL_HEADERS,
    export_draft,
    fail,
    get_source,
    plan_snapshot,
    prepare_revision,
    read_formal_workbook,
)
from app.services.feishu_sync import (
    FeishuSyncError,
    create_draft as create_sync_draft,
    deliver_draft,
    poll_reviews,
    sync_source as run_sync_source,
)
from app.services.knowledge_excel import MAX_IMPORT_FILE_BYTES

router = APIRouter(prefix="/feishu-knowledge", tags=["飞书知识库接入"])


def _feishu_ready() -> bool:
    return bool(
        settings.FEISHU_MOCK_ENABLED
        or (settings.FEISHU_APP_ID and settings.FEISHU_APP_SECRET)
    )


def source_response(source) -> dict:
    return {
        "id": source.id,
        "name": source.name,
        "business_type": source.business_type,
        "product_name": source.product_name,
        **source.config,
        "updated_by": source.updated_by,
        "updated_at": source.updated_at,
        "last_synced_at": source.last_synced_at,
        "connection_status": (
            "feishu_api_configured" if _feishu_ready() else "missing_credentials"
        ),
        "enabled": (source.config or {}).get("enabled", True),
        "publish_enabled": (source.config or {}).get("publish_enabled", True),
        "takeover_enabled": (source.config or {}).get("takeover_enabled", False),
    }


def draft_response(draft) -> dict:
    return {
        key: getattr(draft, key)
        for key in (
            "id",
            "source_id",
            "target_knowledge_id",
            "correlation_key",
            "base_version",
            "change_type",
            "fields",
            "status",
            "feishu_draft_ref",
            "approval_snapshot",
            "published_at",
            "synced_at",
            "note",
            "created_by",
            "created_at",
        )
    }


def _raise_sync_error(exc: Exception):
    if isinstance(exc, FeishuApiError):
        raise HTTPException(
            502, detail={"code": "FEISHU_API_ERROR", "message": str(exc)}
        )
    if isinstance(exc, (FeishuSyncError, FeishuSheetError)):
        raise HTTPException(
            409, detail={"code": exc.code, "message": str(exc)}
        )
    if isinstance(exc, ValueError):
        raise HTTPException(409, detail={"code": "FEISHU_VALIDATION", "message": str(exc)})
    raise exc


@router.get("/sources")
def list_sources(db: Session = Depends(get_db), _=Depends(require_permission("knowledge:view"))):
    return {
        "items": [
            source_response(s)
            for s in db.query(FeishuKnowledgeSource)
            .order_by(FeishuKnowledgeSource.created_at)
            .all()
        ],
        "formal_fields": FORMAL_HEADERS,
        "draft_fields": DRAFT_HEADERS,
        "formal_tech_fields": FORMAL_TECH_HEADERS,
        "draft_tech_fields": DRAFT_TECH_HEADERS,
        "delivery_mode": "feishu_api",
        "credentials_ready": bool(settings.FEISHU_APP_ID and settings.FEISHU_APP_SECRET),
        "media_links_ready": bool(settings.FEISHU_MEDIA_BASE_URL),
        "mock_enabled": settings.FEISHU_MOCK_ENABLED,
        "message": (
            "当前为本地 Mock 模式：不连接真实飞书，可在页面内跑通完整流程。"
            if settings.FEISHU_MOCK_ENABLED
            else (
                "已启用飞书直连同步；发布执行方为答疑后台。"
                if _feishu_ready()
                else "尚未配置 FEISHU_APP_ID / FEISHU_APP_SECRET；可用 Mock 模式或离线只读对账。"
            )
        ),
    }


def _validate_formal_sheet_change(db, source, body):
    config = source.config or {}
    if (source.business_type != body.business_type or source.product_name != body.product_name
            or any(config.get(k) != getattr(body, k) for k in ("formal_url", "draft_url", "draft_sheet"))):
        fail("调整正文工作表时不能同时更换来源范围、工作簿或草稿绑定，请分别保存并重新验证。", status=409)
    if any(config.get(k, k == "enabled") or getattr(body, k)
           for k in ("enabled", "takeover_enabled", "publish_enabled")):
        fail("调整正文工作表前，请先停用来源、关闭接管和自动发布并保存；调整时保持关闭，随后重新验证和初始化。", status=409)
    if db.query(FeishuSyncTask.id).filter(
        FeishuSyncTask.source_id == source.id,
        FeishuSyncTask.status.in_(["queued", "retry", "running"]),
    ).first():
        fail("来源仍有在途同步任务，请先完成或处理这些任务后再调整工作表。", status=409)
    unfinished = db.query(FeishuKnowledgeDraft).filter(
        FeishuKnowledgeDraft.source_id == source.id,
        FeishuKnowledgeDraft.status.notin_(["synced", "published", "published_pending_sync"]),
    ).all()
    if any((draft.feishu_draft_ref or {}).get("publish_intent") for draft in unfinished):
        fail("来源仍有未完成的发布意图，请先对账完成原发布，再调整工作表。", status=409)
    if config.get("inactive_sheet") and config["inactive_sheet"] != body.inactive_sheet:
        fail("已绑定的已禁用工作表不能移除或改名，请先完成专项对账。", status=409)
    preserved = {k: v for k, v in config.items()
                 if k in {"formal_token", "formal_sheet_id", "formal_bindings", "draft_token", "draft_sheet_id"}}
    from app.services.feishu_sync import _formal_sheet, _read_rows
    from app.services.feishu_sheet import parse_formal_rows, formal_header_index
    client = None
    if config.get("formal_sheet") != body.formal_sheet:
        binding = (config.get("formal_bindings") or {}).get(config.get("formal_sheet")) or {
            "token": config.get("formal_token"), "sheet_id": config.get("formal_sheet_id"),
        }
        if not binding.get("token") or not binding.get("sheet_id"):
            fail("主表改名需要原 Sheet 的已验证物理绑定，请先验证原来源。", status=409)
        client = get_feishu_client()
        token, sheet, _ = client.resolve_wiki_sheet(config["formal_url"], body.formal_sheet)
        if (token, sheet) != (binding["token"], binding["sheet_id"]):
            fail("主表改名必须仍指向原物理 Sheet，不能直接换表；请先在飞书将原表改名为“知识库主表”。", status=409)
        raw = _read_rows(client, token, sheet)
        formal_header_index(raw[0] if raw else [], product_name=source.product_name)
        bindings = dict(config.get("formal_bindings") or {})
        bindings.pop(config.get("formal_sheet"), None)
        bindings[body.formal_sheet] = binding
        preserved.update(formal_bindings=bindings, formal_token=token, formal_sheet_id=sheet)
    if config.get("nonstandard_sheet") and not body.nonstandard_sheet:
        client = client or get_feishu_client()
        token, sheet, _ = _formal_sheet(client, source, config["nonstandard_sheet"])
        if parse_formal_rows(_read_rows(client, token, sheet), product_name=source.product_name):
            fail("历史正文表仍有知识，请先保留关联键和 ID，将原记录移入主表；历史表为空后才能取消绑定。", status=409)
        from types import SimpleNamespace
        from app.services.feishu_formal_tables import read_formal_tables, table_rows, require_unique_identity
        remaining = SimpleNamespace(product_name=source.product_name, config={
            **config, **preserved, "formal_sheet": body.formal_sheet, "nonstandard_sheet": "",
        })
        rows = table_rows(read_formal_tables(client, remaining))
        require_unique_identity(rows)
        identities = {(row["知识关联键"], row["答疑中台知识ID"]) for row in rows}
        for item in db.query(Knowledge).filter_by(feishu_source_id=source.id).all():
            if (item.feishu_record_key, item.id) not in identities:
                fail(f"{item.id}：知识未在主表或已绑定归档表中保留完整身份，不能取消历史表绑定。", status=409)
        bindings = dict(preserved.get("formal_bindings") or {})
        bindings.pop(config["nonstandard_sheet"], None)
        preserved["formal_bindings"] = bindings
    return preserved


@router.put("/sources/{source_id}")
def save_source(
    source_id: str,
    body: FeishuSourceWrite,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("account:manage")),
):
    preserved_bindings = {}
    if source_id != "new":
        source = get_source(db, source_id)
        current = source_response(source)
        if body.nonstandard_sheet and body.nonstandard_sheet != (current.get("nonstandard_sheet") or ""):
            fail("正式正文统一写入知识库主表，不再新增非标准内容发布表。", status=409)
        has_records = bool(
            db.query(Knowledge.id)
            .filter(Knowledge.feishu_source_id == source_id)
            .first()
            or db.query(FeishuKnowledgeDraft.id)
            .filter(FeishuKnowledgeDraft.source_id == source_id)
            .first()
        )
        if has_records:
            if any(current.get(k) != getattr(body, k) for k in (
                "business_type", "product_name", "draft_url", "draft_sheet", "formal_url",
            )):
                fail(
                    "该来源已有知识或草稿，绑定配置不能直接更改；请建立新来源并先对账。",
                    status=409,
                )
        if (has_records or current.get("formal_sheet_id") or current.get("nonstandard_sheet")) and any(
            (current.get(k) or "") != getattr(body, k)
            for k in ("formal_sheet", "nonstandard_sheet", "inactive_sheet")
        ):
            try:
                preserved_bindings = _validate_formal_sheet_change(db, source, body)
            except (FeishuApiError, FeishuSheetError, FeishuSyncError) as exc:
                _raise_sync_error(exc)
    else:
        if body.nonstandard_sheet:
            fail("正式正文统一写入知识库主表，不再新增非标准内容发布表。", status=409)
        source = FeishuKnowledgeSource(id="fss-" + uuid.uuid4().hex)
    was_taken_over = bool((source.config or {}).get("takeover_enabled"))
    binding_changed = bool(source.config) and (
        source.business_type != body.business_type or source.product_name != body.product_name
        or any(source.config.get(k) != getattr(body, k) for k in ("formal_url", "formal_sheet", "draft_url", "draft_sheet"))
        or any((source.config.get(k) or "") != getattr(body, k) for k in ("nonstandard_sheet", "inactive_sheet"))
    )
    if binding_changed and body.takeover_enabled:
        fail("来源绑定变化后需重新验证和初始化，暂不能同时开启接管。", status=409)
    data = body.model_dump()
    duplicate_query = db.query(FeishuKnowledgeSource).filter(
        FeishuKnowledgeSource.id != source.id,
        FeishuKnowledgeSource.business_type == body.business_type,
    )
    if body.business_type != "aggregated":
        duplicate_query = duplicate_query.filter(FeishuKnowledgeSource.product_name == body.product_name)
    duplicates = duplicate_query.all()
    if body.enabled and any((s.config or {}).get("enabled", True) for s in duplicates):
        if body.business_type == "aggregated":
            fail("聚合回收已有启用来源，请维护原来源；历史按品类来源需先停用并对账后再统一。", status=409)
        fail("相同品类和业务类型已有启用的来源，请维护原来源。", status=409)
    for key in ("name", "business_type", "product_name"):
        setattr(source, key, data.pop(key))
    if body.takeover_enabled and not (source.config or {}).get("baseline_confirmed_at"):
        fail("请先完成有效基线对账和初始化，才能接管业务沉淀与旧维护入口。", status=409)
    if body.takeover_enabled and not was_taken_over:
        from app.services.feishu_baseline import require_baseline_ready
        if (source.config or {}).get("baseline_status") != "complete":
            fail("初始化尚未完成，请先对账并等待回填和索引完成。", status=409)
        try:
            require_baseline_ready(db, source)
        except (ValueError, RuntimeError) as exc:
            fail(str(exc), status=409)
    if binding_changed:
        source.config = {k: v for k, v in source.config.items()
                         if k not in {"verified_at", "formal_token", "formal_sheet_id", "draft_token", "draft_sheet_id",
                                      "baseline_confirmed_at", "baseline_digest", "baseline_status", "baseline_task_id",
                                      "baseline_reserved_keys", "last_pull_complete", "last_pull_rows", "formal_bindings"}}
        source.config = {**source.config, **preserved_bindings}
    source.config = {**(source.config or {}), **data}
    source.updated_by = user.username
    source.updated_at = datetime.utcnow()
    db.add(source)
    if body.takeover_enabled and not was_taken_over:
        from app.services.feishu_matching import queue_ingestion
        db.flush()
        backlog = db.query(IntegrationIngestion).filter(
            IntegrationIngestion.knowledge_id.is_(None),
            IntegrationIngestion.review_status.isnot(None),
            IntegrationIngestion.source_system != "excel",
        ).yield_per(100)
        for item in backlog:
            queue_ingestion(db, item)
    db.commit()
    db.refresh(source)
    return source_response(source)


@router.post("/sources/{source_id}/verify")
def verify_source(source_id: str, db: Session = Depends(get_db), user=Depends(require_permission("account:manage"))):
    from app.services.feishu_sync import _draft_sheet, _read_rows
    from app.services.feishu_formal_tables import read_formal_tables, table_rows, require_unique_identity
    from app.services.feishu_sheet import parse_draft_rows
    source = get_source(db, source_id)
    try:
        client = get_feishu_client()
        tables = read_formal_tables(client, source)
        formal = table_rows(tables)
        require_unique_identity(formal)
        formal_token, formal_sheet = tables[0]["token"], tables[0]["sheet"]
        draft_token, draft_sheet, _ = _draft_sheet(client, source)
        draft_raw = _read_rows(client, draft_token, draft_sheet)
        if not draft_raw:
            raise FeishuSheetError("工作表为空，请先填写业务表头和技术列。")
        drafts = parse_draft_rows(draft_raw, product_name=source.product_name)
        source.config = {
            **source.config, "verified_at": datetime.utcnow().isoformat() + "Z",
            "formal_token": formal_token, "formal_sheet_id": formal_sheet,
            "formal_bindings": {t["name"]: {"token": t["token"], "sheet_id": t["sheet"]} for t in tables},
            "draft_token": draft_token, "draft_sheet_id": draft_sheet,
            "write_permission": "pending_first_verified_write",
        }
        db.commit()
        return {"read_verified": True, "write_verified": False, "formal_rows": len(formal), "draft_rows": len(drafts),
                "formal_sheets": [{"name": t["name"], "role": t["role"], "rows": len(t["rows"])} for t in tables],
                "message": "表格与表头读取验证通过；写权限由首次受控投递、发布及回填的回读结果确认。"}
    except Exception as exc:
        db.rollback()
        _raise_sync_error(exc)


@router.get("/sources/{source_id}/baseline")
def baseline_preview(source_id: str, db: Session = Depends(get_db), _=Depends(require_permission("account:manage"))):
    from app.services.feishu_baseline import preview_baseline
    source = get_source(db, source_id)
    try:
        return preview_baseline(db, source, client=get_feishu_client())
    except Exception as exc:
        _raise_sync_error(exc)


@router.post("/sources/{source_id}/baseline")
def baseline_confirm(source_id: str, body: BaselineConfirm, db: Session = Depends(get_db), user=Depends(require_permission("account:manage"))):
    from app.services.feishu_baseline import preview_baseline
    source = get_source(db, source_id)
    if not source.config.get("verified_at"):
        fail("请先验证来源表格与表头。", status=409)
    try:
        manifest = preview_baseline(db, source, client=get_feishu_client())
    except Exception as exc:
        _raise_sync_error(exc)
    if manifest["digest"] != body.digest:
        fail("清单或正式库已变化，请重新预览。", status=409)
    if not manifest["ready"]:
        fail("清单仍有阻塞项，请先完成对账。", status=409)
    task = enqueue_task(db, source.id, "baseline", body.digest,
                        {"digest": body.digest, "manifest": manifest, "actor": user.username})
    source.config = {**source.config, "baseline_status": "queued", "baseline_task_id": task.id}
    db.commit()
    return {"queued": True, "task_id": task.id}


@router.post("/sources/{source_id}/pending:transfer")
def transfer_pending(source_id: str, body: PendingDraftTransfer, db: Session = Depends(get_db), user=Depends(require_permission("account:manage"))):
    from app.models.knowledge import KnowledgeStatus
    from app.services.feishu_baseline import in_source_scope, item_fields, media_blockers
    source = get_source(db, source_id)
    if not source.config.get("verified_at"):
        fail("请先验证来源表格与表头。", status=409)
    drafts = []
    for knowledge_id in dict.fromkeys(body.knowledge_ids):
        item = db.query(Knowledge).filter_by(id=knowledge_id).with_for_update().first()
        if not item or item.status not in {KnowledgeStatus.DRAFT, KnowledgeStatus.REVIEW} or item.business_type != source.business_type or item.knowledge_origin == "model_configuration" or not in_source_scope(item, source):
            fail("所选待审核记录不存在、已发布或不属于该来源。", status=409)
        if media_blockers(item.content, db, item.id):
            fail(f"{item.id} 含未完成迁移的媒体，暂不能转草稿。", status=409)
        existing_id = (item.feishu_metadata or {}).get("pending_transfer_draft_id")
        if existing_id:
            existing = db.get(FeishuKnowledgeDraft, existing_id)
            if not existing or existing.source_id != source.id:
                fail("待审核记录已转其他来源或关联异常，请先对账。", status=409)
            drafts.append(existing.id)
            continue
        fields = item_fields(db, source, item)
        fields["差异及处理说明"] = "历史中台待审核记录转飞书审核，原记录：" + item.id
        draft = create_sync_draft(db, source, fields=fields, change_type="新增", target_knowledge_id=None,
                                 base_version="", actor=user.username, request_id="pending:" + item.id)
        from app.services.knowledge_governance import knowledge_version
        draft.feishu_draft_ref = {
            **(draft.feishu_draft_ref or {}),
            "pending_knowledge_id": item.id, "pending_version": knowledge_version(item),
        }
        enqueue_task(db, source.id, "deliver", draft.id, {}, draft_id=draft.id)
        item.feishu_metadata = {
            **(item.feishu_metadata or {}), "pending_transfer_draft_id": draft.id,
            "source_id": source.id, "draft_url": source.config["draft_url"],
            "formal_url": source.config["formal_url"], "source_name": source.name,
        }
        drafts.append(draft.id)
    db.commit()
    return {"draft_ids": drafts, "queued": True}


@router.get("/schedule")
def get_schedule(db: Session = Depends(get_db), _=Depends(require_permission("knowledge:view"))):
    record = db.get(FeishuSyncSchedule, "shared")
    return {
        **(record.config if record else FeishuScheduleWrite().model_dump()),
        "next_run_at": record.next_run_at if record else None,
        "worker_enabled": settings.FEISHU_SYNC_ENABLED,
    }


@router.put("/schedule")
def save_schedule(body: FeishuScheduleWrite, db: Session = Depends(get_db), user=Depends(require_permission("account:manage"))):
    record = db.get(FeishuSyncSchedule, "shared")
    if record is None:
        record = FeishuSyncSchedule(id="shared", updated_by=user.username)
        db.add(record)
    record.config = body.model_dump()
    record.next_run_at = next_run(record.config) if body.enabled else None
    record.updated_by, record.updated_at = user.username, datetime.utcnow()
    db.commit()
    return get_schedule(db=db, _=None)


@router.get("/discover")
def discover(url: str, _=Depends(require_permission("account:manage"))):
    try:
        FeishuSourceWrite.validate_feishu_url(url)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    client = get_feishu_client()
    if settings.FEISHU_MOCK_ENABLED:
        return {"items": [], "message": "模拟模式不发现真实目录。"}
    try:
        from urllib.parse import urlsplit
        if "/sheets/" in urlsplit(url).path:
            sheets = client.get_spreadsheet_sheets(client.wiki_token_from_url(url))
            return {"items": [{"url": url, "sheets": sheets}]}
        node = client.get_wiki_node(client.wiki_token_from_url(url))
        if node.get("obj_type") == "sheet":
            return {"items": [{"url": url, "title": node.get("title", ""), "sheets": client.get_spreadsheet_sheets(node["obj_token"])}]}
        return {"items": client.list_wiki_children(url), "message": "请选择对应品类的电子表格节点后填写工作表。"}
    except Exception as exc:
        _raise_sync_error(exc)


@router.post("/sources/{source_id}/sync")
def sync_source(
    source_id: str,
    dry_run: bool = Query(False),
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("account:manage")),
):
    source = get_source(db, source_id)
    if not _feishu_ready():
        raise HTTPException(
            409,
            detail={
                "code": "FEISHU_CREDENTIALS_MISSING",
                "message": "尚未配置 FEISHU_APP_ID / FEISHU_APP_SECRET，不能执行真实同步。",
            },
        )
    try:
        if dry_run:
            return run_sync_source(db, source, actor=user.username, trigger="manual", client=get_feishu_client(), dry_run=True)
        task = enqueue_task(db, source.id, "pull", "manual:" + uuid.uuid4().hex, {"actor": user.username})
        db.commit()
        return {"queued": True, "task_id": task.id, "status": task.status}
    except Exception as exc:  # noqa: BLE001
        _raise_sync_error(exc)


@router.post("/sources/{source_id}/poll")
def poll_source(
    source_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("account:manage")),
):
    source = get_source(db, source_id)
    try:
        task = enqueue_task(db, source.id, "poll", "manual:" + uuid.uuid4().hex, {"actor": user.username})
        db.commit()
        return {"queued": True, "task_id": task.id}
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        _raise_sync_error(exc)


@router.get("/sources/{source_id}/runs")
def list_runs(
    source_id: str,
    limit: int = Query(50, ge=1, le=200),
    page: int = Query(1, ge=1),
    db: Session = Depends(get_db),
    _=Depends(require_permission("knowledge:view")),
):
    query = db.query(FeishuSyncRun).filter(FeishuSyncRun.source_id == source_id)
    total = query.count()
    rows = (
        query
        .order_by(FeishuSyncRun.started_at.desc())
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )
    return {
        "total": total, "page": page, "size": limit,
        "items": [
            {
                "id": row.id,
                "trigger": row.trigger,
                "mode": row.mode,
                "status": row.status,
                "counts": row.counts,
                "error_summary": row.error_summary,
                "started_at": row.started_at,
                "finished_at": row.finished_at,
            }
            for row in rows
        ]
    }


@router.get("/sources/{source_id}/tasks")
def list_tasks(
    source_id: str,
    limit: int = Query(50, ge=1, le=200),
    page: int = Query(1, ge=1),
    task_status: str = "",
    db: Session = Depends(get_db),
    _=Depends(require_permission("knowledge:view")),
):
    query = db.query(FeishuSyncTask).filter(FeishuSyncTask.source_id == source_id)
    if task_status:
        query = query.filter(FeishuSyncTask.status == task_status)
    total = query.count()
    rows = (
        query
        .order_by(FeishuSyncTask.created_at.desc())
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )
    return {
        "total": total, "page": page, "size": limit,
        "items": [
            {
                "id": row.id,
                "draft_id": row.draft_id,
                "task_type": row.task_type,
                "status": row.status,
                "target_key": row.target_key,
                "attempt_count": row.attempt_count,
                "last_error": row.last_error,
                "created_at": row.created_at,
                "next_attempt_at": row.next_attempt_at,
            }
            for row in rows
        ]
    }


@router.get("/links")
def list_links(
    source_id: str | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
    page: int = Query(1, ge=1),
    db: Session = Depends(get_db),
    _=Depends(require_permission("knowledge:view")),
):
    query = db.query(FeishuKnowledgeLink)
    if source_id:
        query = query.filter(FeishuKnowledgeLink.source_id == source_id)
    total = query.count()
    rows = query.order_by(FeishuKnowledgeLink.updated_at.desc()).offset((page - 1) * limit).limit(limit).all()
    return {
        "total": total, "page": page, "size": limit,
        "items": [
            {
                "id": row.id,
                "source_id": row.source_id,
                "correlation_key": row.correlation_key,
                "knowledge_id": row.knowledge_id,
                "baixiaosheng_knowledge_id": row.baixiaosheng_knowledge_id,
                "status": row.status,
                "read_version": row.read_version,
                "applied_version": row.applied_version,
            }
            for row in rows
        ]
    }


@router.post("/sources/{source_id}/snapshot")
def import_snapshot(
    source_id: str,
    file: UploadFile = File(...),
    confirmed_digest: str = Form(""),
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("account:manage")),
):
    """离线文件仅作对账；写入由在线回流核验当前正式表。"""

    source = (
        db.query(FeishuKnowledgeSource)
        .filter(FeishuKnowledgeSource.id == source_id)
        .with_for_update()
        .first()
    )
    if source is None:
        fail("飞书来源不存在。", status=404)
    if confirmed_digest:
        fail("离线快照仅供只读对账。请执行正式库在线同步，以核验当前内容、身份、回填及索引。", "FEISHU_SNAPSHOT_READ_ONLY", 409)
    rows = read_formal_workbook(
        file.file.read(MAX_IMPORT_FILE_BYTES + 1), source.config["formal_sheet"], product_name=source.product_name,
        extra_sheet_names=[source.config[k] for k in ("nonstandard_sheet", "inactive_sheet") if source.config.get(k)],
    )
    plan = plan_snapshot(db, source, rows)
    public = {key: value for key, value in plan.items() if key != "operations"}
    public["rows"] = [
        {k: operation[k] for k in ("sheet", "row", "key", "knowledge_id", "title", "action")}
        for operation in plan["operations"]
    ]
    return {**public, "applied": False, "read_only": True,
            "message": "离线快照仅供对账，正式写入请执行在线同步。"}


@router.get("/revision/{knowledge_id}")
def revision_template(
    knowledge_id: str,
    db: Session = Depends(get_db),
    _=Depends(require_permission("knowledge:submit")),
):
    return prepare_revision(db, knowledge_id)


@router.get("/drafts")
def list_drafts(
    source_id: str | None = None,
    keyword: str = "",
    draft_status: str = "",
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    _=Depends(require_permission("knowledge:view")),
):
    query = db.query(FeishuKnowledgeDraft)
    if source_id:
        query = query.filter(FeishuKnowledgeDraft.source_id == source_id)
    if keyword:
        query = query.filter(or_(
            FeishuKnowledgeDraft.fields["主标题"].as_string().ilike(f"%{keyword}%"),
            FeishuKnowledgeDraft.fields["差异及处理说明"].as_string().ilike(f"%{keyword}%"),
            FeishuKnowledgeDraft.id.ilike(f"%{keyword}%"),
        ))
    if draft_status:
        query = query.filter(FeishuKnowledgeDraft.status.like("blocked%") if draft_status == "blocked"
                             else FeishuKnowledgeDraft.status == draft_status)
    total = query.count()
    items = query.order_by(FeishuKnowledgeDraft.created_at.desc()).offset((page - 1) * size).limit(size).all()
    return {"items": [draft_response(item) for item in items], "total": total, "page": page, "size": size}


@router.get("/candidates")
def tracked_candidates(source_id: str = "", page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
                       db: Session = Depends(get_db), _=Depends(require_permission("knowledge:view"))):
    query = db.query(IntegrationIngestion).filter(IntegrationIngestion.status.like("feishu_%"))
    rows = query.order_by(IntegrationIngestion.updated_at.desc()).all()
    rows = [row for row in rows if not source_id or source_id in (row.review_metadata or {}).get("feishu", {}).get("source_ids", [])]
    total = len(rows)
    rows = rows[(page - 1) * size:page * size]
    return {"items": [{
        "id": row.id, "title": (row.candidate_payload or {}).get("knowledge", {}).get("title", ""),
        "tracking": (row.review_metadata or {}).get("feishu", {}), "error": row.error_message,
    } for row in rows], "total": total, "page": page, "size": size}


@router.get("/summary")
def unified_summary(source_id: str = "", db: Session = Depends(get_db), user=Depends(require_permission("knowledge:view"))):
    from app.models.knowledge import KnowledgeStatus
    knowledge = db.query(Knowledge).filter(
        Knowledge.status.in_([KnowledgeStatus.PUBLISHED, KnowledgeStatus.DEPRECATED]),
        Knowledge.knowledge_origin.in_(["headquarters_standard", "business_accumulation"]),
    )
    if user.role == "visitor":
        knowledge = knowledge.filter(Knowledge.status == KnowledgeStatus.PUBLISHED)
    drafts, tasks = db.query(FeishuKnowledgeDraft), db.query(FeishuSyncTask)
    if source_id:
        knowledge = knowledge.filter(Knowledge.feishu_source_id == source_id)
        drafts = drafts.filter(FeishuKnowledgeDraft.source_id == source_id)
        tasks = tasks.filter(FeishuSyncTask.source_id == source_id)
    return {
        "formal_total": knowledge.count(),
        "active": knowledge.filter(Knowledge.status == KnowledgeStatus.PUBLISHED).count(),
        "draft_total": drafts.count(),
        "awaiting_review": drafts.filter(FeishuKnowledgeDraft.status == "awaiting_review").count(),
        "post_review": drafts.filter(FeishuKnowledgeDraft.status.in_(
            ["approved_pending_publish", "published", "published_pending_sync"],
        )).count(),
        "delivery_failed": drafts.filter(FeishuKnowledgeDraft.status.in_(["delivery_failed", "deliver_failed"])).count(),
        "task_errors": tasks.filter(FeishuSyncTask.status.in_(["failed", "retry"]), FeishuSyncTask.last_error != "",
                                    FeishuSyncTask.attempt_count > 0).count(),
    }


@router.post("/candidates/{ingestion_id}/retry")
def retry_candidate(ingestion_id: str, db: Session = Depends(get_db), _=Depends(require_permission("knowledge:submit"))):
    from app.services.feishu_matching import queue_ingestion
    item = db.get(IntegrationIngestion, ingestion_id)
    if not item or not queue_ingestion(db, item):
        fail("候选不属于接管范围。", status=409)
    for task_id in (item.review_metadata or {}).get("feishu", {}).get("task_ids", []):
        task = db.get(FeishuSyncTask, task_id)
        if task and task.status != "running":
            if task.status == "success":
                task.status = "queued"
            retry_task(db, task)
    db.commit()
    return {"queued": True}


@router.post("/drafts", status_code=201)
def submit_draft(
    body: FeishuDraftCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("knowledge:submit")),
):
    source = get_source(db, body.source_id)
    try:
        draft = create_sync_draft(
            db,
            source,
            fields=body.fields,
            change_type=body.change_type,
            target_knowledge_id=body.target_knowledge_id,
            base_version=body.base_version,
            actor=user.username,
            correlation_key=body.correlation_key,
            request_id=body.request_id,
        )
        if body.deliver:
            task = enqueue_task(db, source.id, "deliver", draft.id, {}, draft_id=draft.id)
        db.commit()
        db.refresh(draft)
        result = {"draft": draft_response(draft)}
        if body.deliver:
            result["delivery"] = {"queued": True, "task_id": task.id}
        return result
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "草稿正在被其他请求保存，请重试。")
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        _raise_sync_error(exc)


@router.post("/drafts/{draft_id}/deliver")
def deliver(draft_id: str, db: Session = Depends(get_db), _=Depends(require_permission("knowledge:submit"))):
    draft = db.get(FeishuKnowledgeDraft, draft_id)
    if draft is None:
        fail("草稿不存在。", status=404)
    try:
        task = enqueue_task(db, draft.source_id, "deliver", draft.id, {}, draft_id=draft.id)
        retry_task(db, task)
        db.commit()
        return {"queued": True, "task_id": task.id}
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        _raise_sync_error(exc)


@router.post("/tasks/{task_id}/retry")
def retry(task_id: str, db: Session = Depends(get_db), _=Depends(require_permission("account:manage"))):
    task = db.get(FeishuSyncTask, task_id)
    if task is None:
        fail("任务不存在。", status=404)
    try:
        retry_task(db, task)
    except ValueError as exc:
        fail(str(exc), status=409)
    db.commit()
    return {"task_id": task.id, "status": task.status}


@router.get("/drafts/{draft_id}/export")
def download_draft(
    draft_id: str,
    db: Session = Depends(get_db),
    _=Depends(require_permission("knowledge:submit")),
):
    draft = db.get(FeishuKnowledgeDraft, draft_id)
    if draft is None:
        fail("草稿不存在。", status=404)
    return Response(
        content=export_draft(draft),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{draft.id}.xlsx"'},
    )


# ---------------------------------------------------------------------------
# 本地 Mock 联调（仅 FEISHU_MOCK_ENABLED=true）
# ---------------------------------------------------------------------------


def _require_mock() -> None:
    if not settings.FEISHU_MOCK_ENABLED:
        raise HTTPException(
            404,
            detail={
                "code": "FEISHU_MOCK_DISABLED",
                "message": "本地 Mock 模式未启用（FEISHU_MOCK_ENABLED=false）。",
            },
        )


@router.post("/mock:seed")
def mock_seed(source_id: str | None = None, db: Session = Depends(get_db),
              _=Depends(require_permission("knowledge:view"))):
    _require_mock()
    if source_id:
        source = get_source(db, source_id)
    else:
        sources = db.query(FeishuKnowledgeSource).limit(2).all()
        if len(sources) != 1:
            fail("请先保存并选择需要生成本地示例的来源。", status=409)
        source = sources[0]
    client = get_mock_client()
    result = client.seed_formal_row(formal_url=source.config["formal_url"],
                                    sheet_name=source.config.get("formal_sheet") or "知识库主表")
    return {"seeded": True, "mock_enabled": True, **result}


@router.post("/mock:reset")
def mock_reset(_=Depends(require_permission("account:manage"))):
    _require_mock()
    get_mock_client().reset()
    return {"reset": True, "mock_enabled": True}


@router.post("/drafts/{draft_id}/mock-approve")
def mock_approve_draft(
    draft_id: str,
    db: Session = Depends(get_db),
    _=Depends(require_permission("knowledge:submit")),
):
    """本地联调：把 Mock 草稿行人工状态改为“已审核”，触发自动发布。"""

    _require_mock()
    draft = db.get(FeishuKnowledgeDraft, draft_id)
    if draft is None:
        fail("草稿不存在。", status=404)
    updated = get_mock_client().mark_draft_reviewed(draft_id)
    if not updated:
        fail("Mock 草稿表中未找到该草稿，请先投递。", status=409)
    source = get_source(db, draft.source_id)
    try:
        task = enqueue_task(db, source.id, "poll", "mock:" + uuid.uuid4().hex, {"actor": "mock-approve"})
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        _raise_sync_error(exc)
    db.refresh(draft)
    return {"draft_id": draft_id, "draft_status": draft.status, "queued": True, "task_id": task.id}
