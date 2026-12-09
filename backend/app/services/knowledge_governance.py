import hashlib
import json

from fastapi import HTTPException


def answer_visible_clause():
    from sqlalchemy import or_
    from app.models.knowledge import Knowledge
    return or_(
        Knowledge.feishu_source_id.is_(None),
        Knowledge.feishu_source_id == "",
        Knowledge.feishu_metadata["audience"].as_string().in_(["answer", "both"]),
    )


def is_feishu_managed(item) -> bool:
    return bool(getattr(item, "feishu_source_id", None))


def knowledge_version(item) -> str:
    values = {
        key: getattr(item, key, None)
        for key in (
            "id", "title", "subtitles", "content", "knowledge_origin", "business_type",
            "category_id", "applicable_categories", "applicable_brands", "applicable_models",
            "applicable_scenes", "related_standard_items", "source_fields",
            "feishu_source_id", "feishu_record_key",
        )
    }
    status = getattr(item, "status", None)
    values["status"] = getattr(status, "value", status)
    return hashlib.sha256(
        json.dumps(values, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def require_local_knowledge(item) -> None:
    from sqlalchemy import inspect
    from sqlalchemy.orm import object_session
    db = object_session(item) if inspect(item, raiseerr=False) is not None else None
    if (getattr(item, "feishu_metadata", None) or {}).get("pending_transfer_draft_id"):
        raise HTTPException(409, detail={"code": "FEISHU_PENDING_TRANSFER", "message": "该记录已转飞书草稿审核，请在草稿跟踪处理。"})
    if db is not None and not is_feishu_managed(item):
        require_local_scope(db, {
            "knowledge_origin": item.knowledge_origin, "business_type": item.business_type,
            "applicable_categories": item.applicable_categories,
        })
    if is_feishu_managed(item):
        raise HTTPException(
            409,
            detail={
                "code": "FEISHU_MANAGED",
                "message": "该知识由飞书统一维护，请前往飞书修改内容或生效状态。",
                "formal_url": (getattr(item, "feishu_metadata", None) or {}).get("formal_url", ""),
            },
        )


def require_local_scope(db, values):
    from app.services.feishu_matching import sources_for_knowledge
    sources = sources_for_knowledge(db, values)
    if sources:
        raise HTTPException(409, detail={
            "code": "FEISHU_SCOPE_MANAGED", "message": "该品类已由飞书统一维护，请前往飞书处理。",
            "formal_url": sources[0].config.get("formal_url"),
        })


def require_local_candidate(db, item):
    metadata = getattr(item, "review_metadata", None) or {}
    if metadata.get("feishu"):
        raise HTTPException(409, detail={
            "code": "FEISHU_CANDIDATE_MANAGED", "message": "该候选已走飞书统一流程，请在草稿跟踪查看，人工修改和审核在飞书处理。",
        })
    require_local_scope(db, (getattr(item, "candidate_payload", None) or {}).get("knowledge") or {})


def feishu_response(item) -> dict | None:
    data = getattr(item, "feishu_metadata", None) or {}
    if data.get("pending_transfer_draft_id"):
        return {**data, "pending_transfer": True, "version": knowledge_version(item)}
    if not is_feishu_managed(item):
        return None
    return {
        "source_id": item.feishu_source_id,
        "record_key": item.feishu_record_key,
        "formal_url": data.get("formal_url", ""),
        "draft_url": data.get("draft_url", ""),
        "source_name": data.get("source_name", ""),
        "formal_sheet": data.get("formal_sheet", ""),
        "source_version": data.get("source_version", ""),
        "synced_at": data.get("synced_at"),
        "version": knowledge_version(item),
        "fields": data.get("fields", {}),
        "audience": data.get("audience", ""),
        "backfill_status": data.get("backfill_status", "pending"),
    }
