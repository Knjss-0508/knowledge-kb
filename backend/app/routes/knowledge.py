import json
import re
import uuid
import logging
import string
import hashlib
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Response, UploadFile, File, Form
from fastapi.responses import StreamingResponse
from sqlalchemy import cast, func, inspect as sqlalchemy_inspect, or_, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.orm.attributes import flag_modified
from starlette.concurrency import run_in_threadpool

from app.core.database import SessionLocal, get_db
from app.routes.auth import get_current_user, has_permission, require_permission
from app.routes.manhattan import (
    cached_applicable_category_keys,
    cached_manhattan_options_snapshot,
)
from app.models.user import User
from app.models.knowledge import (
    Category, Knowledge, KnowledgeStatus,
    KnowledgeTag, KnowledgeMedia, MediaUploadStaging,
    KnowledgeDeduplicationFeedback, KnowledgeChangeLog, KnowledgeImportTask,
    KnowledgeEmbedding, KnowledgeSearchEmbedding, KnowledgeVectorTask,
)
from app.core.config import settings
from app.services.embedding import EmbeddingServiceUnavailable, embed_texts
from app.services.applicability import (
    build_applicability_canonicalizer,
    scope_keys,
)
from app.services.candidate_business import (
    business_type_for_products,
    categories_from_manhattan,
    reconcile_business_type,
)
from app.services.knowledge_dedup import (
    DedupDecision,
    build_dedup_documents,
    build_search_documents_for_fields,
    check_duplicate,
    content_hash_for_text,
    ensure_embedding,
    ensure_search_embeddings,
    save_embedding,
    search_embeddings,
)
from app.services.knowledge_consolidation import (
    build_plan,
    find_merge_candidates,
    suggest_title,
    validate_merge_items,
)
from app.services.knowledge_excel import (
    DEPRECATED_SOURCE_STATUS,
    HEADER_ALIASES,
    MAX_IMPORT_FILE_BYTES,
    KnowledgeExcelError,
    IMPORTABLE_SOURCE_STATUS,
    build_knowledge_update_template,
    build_model_configuration_import_template,
    build_knowledge_export_workbook,
    build_knowledge_import_template,
    parse_model_configuration_workbook,
    parse_knowledge_workbook,
    parse_knowledge_update_workbook,
)
from app.services.model_configuration import (
    ModelConfigurationSyncError,
    acquire_model_configuration_write_lock,
    parse_model_configuration_payload,
    sync_model_configurations,
)
from app.services.media_deletion import (
    delete_media_immediately_or_enqueue,
    enqueue_media_deletion,
)
from app.services.media_storage import MediaStorageError, get_media_storage
from app.schemas.knowledge import (
    BusinessType,
    KnowledgeImportType,
    KnowledgeOrigin,
    KnowledgeCreate, KnowledgeUpdate, KnowledgeResponse,
    KnowledgeMergeCandidatesResponse,
    KnowledgeMergePreview,
    KnowledgeMergeRequest,
    ModelConfigurationUpdate,
    CandidateSubmit, DeduplicationFeedbackSubmit, FeedbackSubmit,
    ExcelImportRowResult, KnowledgeImportTaskListResponse,
    KnowledgeImportTaskResponse,
    KnowledgeBatchApprove, KnowledgeBatchApproveResponse, KnowledgeBatchApproveResult,
    KnowledgeReviewSelectionResponse,
    SearchRequest, SearchResponse, SearchResult,
)

router = APIRouter(prefix="/knowledge", tags=["知识库管理"])
logger = logging.getLogger(__name__)
media_storage = get_media_storage()


@dataclass
class _ImportEmbeddingBundle:
    """Vectors prepared before a row is processed, keyed by exact source text."""

    dedup_vectors: tuple[list[float], list[float], list[float]] | None = None
    search_vectors: dict[tuple[str, int, str], list[float]] | None = None
    error: Exception | None = None


@dataclass
class _ImportEmbeddingPlan:
    row_number: int
    dedup_texts: tuple[str, str, str]
    search_documents: list[tuple[str, int, str]]

    @property
    def texts(self) -> list[str]:
        return [
            *self.dedup_texts,
            *(text for _, _, text in self.search_documents),
        ]

    @property
    def character_count(self) -> int:
        return sum(len(text) for text in self.texts)


class _ImportTaskLeaseLost(RuntimeError):
    """Raised when a persisted import task can no longer be renewed safely."""


class _ImportTaskRetryableError(RuntimeError):
    """Raised when a transient dependency failure should retry the whole task."""


_RETRYABLE_IMPORT_RESULT_CODES = {
    "EMBEDDING_UNAVAILABLE",
    "DEDUP_UNAVAILABLE",
}


ALLOWED_IMAGE = {"image/png", "image/jpeg", "image/gif", "image/webp"}
ALLOWED_VIDEO = {"video/mp4", "video/webm", "video/quicktime"}
MIME_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
}
ALPHA = string.ascii_uppercase  # A-Z


def _generate_knowledge_id(db: Session) -> str:
    sequence_number = db.execute(
        text("SELECT nextval('knowledge_item_number_seq')")
    ).scalar_one()
    if sequence_number > len(ALPHA) * 99999:
        raise ValueError("Knowledge ID limit reached.")
    letter_idx, number = divmod(sequence_number - 1, 99999)
    return f"{ALPHA[letter_idx]}-{number + 1:05d}"


def _normalize_content(raw):
    if raw is None:
        return {"blocks": []}
    if isinstance(raw, str):
        return {"blocks": [{"type": "text", "value": raw}]}
    if isinstance(raw, dict) and "blocks" in raw:
        return raw
    return {"blocks": [{"type": "text", "value": str(raw)}]}


def _jsonb_text_match(column, json_path: str, keyword: str):
    """在 JSON 中匹配已解码的文本，避免 JSON 转义破坏中文 ILIKE 搜索。"""
    escaped_keyword = json.dumps(re.escape(keyword), ensure_ascii=False)
    path_expression = f'{json_path} ? (@ like_regex {escaped_keyword} flag "i")'
    return func.jsonb_path_exists(
        cast(column, JSONB),
        cast(path_expression, JSONPATH),
    )


def _auto_publish_approved_source_excel(
    item: Knowledge,
    *,
    source_status: str,
    current_user: User,
) -> bool:
    """将源表已生效知识直接发布，疑似重复仍必须人工确认。"""
    if source_status != IMPORTABLE_SOURCE_STATUS:
        return False
    if (item.deduplication_metadata or {}).get("action") == "review_duplicate":
        return False
    item.status = KnowledgeStatus.PUBLISHED
    item.updated_by = current_user.username
    return True


MANHATTAN_APPLICABILITY_CATEGORY_IDS = {
    "cat-qc-standard",
    "cat-qc-process",
}

# 适用范围历史上同时存在 Manhattan ID、中文名称和对象值三种形态。
# 管理端筛选仍然提交选项 ID，但查询时需要把同一选项的名称/ID别名
# 一并纳入，才能兼容历史知识而不改写存量数据。
_SCOPE_FILTER_VALUE_KEYS = {
    "category": (
        "categoryId",
        "category_id",
        "categoryName",
        "category_name",
        "id",
        "code",
        "value",
        "name",
        "label",
        "title",
        "text",
    ),
    "brand": (
        "brandId",
        "brand_id",
        "brandName",
        "brand_name",
        "id",
        "code",
        "value",
        "name",
        "label",
        "title",
        "text",
    ),
    "model": (
        "modelId",
        "model_id",
        "modelName",
        "model_name",
        "id",
        "code",
        "value",
        "name",
        "label",
        "title",
        "text",
    ),
}


def _clean_scope_filter_values(values: list[str] | None) -> list[str]:
    """清理查询参数，同时保留稳定顺序，避免重复生成 SQL 条件。"""

    cleaned: list[str] = []
    for value in values or []:
        normalized = str(value or "").strip()
        if normalized and normalized not in cleaned:
            cleaned.append(normalized)
    return cleaned


def _scope_filter_options(
    snapshot: dict[str, Any] | None,
    business_type: str | None,
    kind: str,
):
    """从 Manhattan 快照中取得指定业务的类目/品牌/机型选项。"""

    if not isinstance(snapshot, dict):
        return

    grouped = snapshot.get("options_by_business_type")
    groups: list[dict[str, Any]] = []
    if isinstance(grouped, dict):
        if business_type:
            group = grouped.get(business_type)
            if isinstance(group, dict):
                groups = [group]
        else:
            groups = [
                group
                for group in grouped.values()
                if isinstance(group, dict)
            ]
    if not groups:
        # 兼容旧版未分业务缓存；当前 cached_manhattan_options_snapshot
        # 会自动补齐 options_by_business_type，但测试/迁移期间可能只有旧结构。
        groups = [snapshot]

    for group in groups:
        if kind == "category":
            for option in group.get("applicable_categories") or []:
                yield option
        elif kind == "brand":
            brands_by_category = group.get("brands_by_category") or {}
            if isinstance(brands_by_category, dict):
                for brands in brands_by_category.values():
                    for option in brands or []:
                        yield option
        elif kind == "model":
            for option in group.get("models") or []:
                yield option


def _scope_filter_raw_values(option: Any, kind: str) -> list[str]:
    """提取一个字典选项中可用于兼容查询的 ID/名称原值。"""

    keys = _SCOPE_FILTER_VALUE_KEYS[kind]
    if not isinstance(option, dict):
        value = str(option or "").strip()
        return [value] if value else []
    values: list[str] = []
    for key in keys:
        raw = option.get(key)
        if raw is None or isinstance(raw, (dict, list, tuple, set)):
            continue
        value = str(raw).strip()
        if value and value not in values:
            values.append(value)
    return values


def _expanded_scope_filter_values(
    values: list[str] | None,
    *,
    kind: str,
    business_type: str | None,
) -> list[str]:
    """将请求值展开为同一选项的 ID、名称及历史别名。"""

    requested = _clean_scope_filter_values(values)
    if not requested:
        return []

    expanded = list(requested)
    requested_keys: set[str] = set()
    for value in requested:
        requested_keys.update(scope_keys([value], kind))
    if not requested_keys:
        return expanded

    try:
        snapshot = cached_manhattan_options_snapshot()
    except (OSError, ValueError, TypeError):
        # 快照不可用时仍按原请求值查询，不能因为字典服务异常导致知识列表不可用。
        snapshot = {}

    for option in _scope_filter_options(snapshot, business_type, kind):
        option_keys = scope_keys(option, kind)
        if option_keys.isdisjoint(requested_keys):
            continue
        aliases = [
            *_scope_filter_raw_values(option, kind),
            *sorted(option_keys),
        ]
        for alias in aliases:
            if alias not in expanded:
                expanded.append(alias)
    return expanded


def _numeric_scope_value(value: str) -> int | None:
    """JSON 中部分旧记录把 ID 保存成数字，补充数字形态的匹配。"""

    if not re.fullmatch(r"[+-]?\d+", value):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _scope_filter_expression(column, values: list[str], kind: str):
    """生成兼容标量数组及对象数组的 JSONB 筛选表达式。"""

    json_column = cast(column, JSONB)
    conditions = []
    seen: set[tuple[str, str]] = set()
    for value in values:
        scalar_values: list[Any] = [value]
        numeric_value = _numeric_scope_value(value)
        if numeric_value is not None:
            scalar_values.append(numeric_value)
        for scalar in scalar_values:
            scalar_key = repr(scalar)
            marker = ("scalar", scalar_key)
            if marker not in seen:
                conditions.append(json_column.contains([scalar]))
                seen.add(marker)
            for field in _SCOPE_FILTER_VALUE_KEYS[kind]:
                marker = (field, scalar_key)
                if marker in seen:
                    continue
                conditions.append(json_column.contains([{field: scalar}]))
                seen.add(marker)
    return or_(*conditions) if conditions else None


BUSINESS_TYPE_LABELS = {
    "self_operated": "自营回收",
    "aggregated": "聚合回收",
}


def _require_manual_applicable_category(
    *,
    source: str,
    category_id: str | None,
    applicable_categories,
) -> None:
    """质检知识的人工维护至少绑定一个适用类目，允许选择多个。"""
    if source != "manual" or category_id not in MANHATTAN_APPLICABILITY_CATEGORY_IDS:
        return
    selected = [
        str(value).strip()
        for value in (applicable_categories or [])
        if str(value).strip()
    ]
    if not selected:
        raise HTTPException(
            status_code=422,
            detail="适用类目至少选择一项，可多选。",
        )


def _applicable_option_id(value) -> str:
    if isinstance(value, dict):
        for key in ("categoryId", "category_id", "id", "code", "value"):
            raw = value.get(key)
            if raw is not None and str(raw).strip():
                return str(raw).strip()
        return ""
    return str(value or "").strip()


def _validate_business_applicable_categories(
    *,
    business_type: str,
    applicable_categories,
) -> None:
    selected_values = {
        option_id.strip()
        for option_id in (
            _applicable_option_id(value)
            for value in (applicable_categories or [])
        )
        if option_id.strip()
    }
    if not selected_values:
        return
    allowed_keys = cached_applicable_category_keys(business_type)
    if business_type == "aggregated":
        # 聚合回收的品类库包含手机等上门品类；显式聚合不能因品类名称被拒。
        allowed_keys = allowed_keys | cached_applicable_category_keys(
            "self_operated"
        )
    business_label = BUSINESS_TYPE_LABELS.get(business_type, business_type)
    if not allowed_keys:
        raise HTTPException(
            status_code=422,
            detail=f"{business_label}适用类目缓存尚未准备，请先登录 Manhattan 并刷新类目缓存。",
        )
    invalid_values = sorted(
        value
        for value in selected_values
        if value.casefold() not in allowed_keys
    )
    if invalid_values:
        raise HTTPException(
            status_code=422,
            detail=(
                f"所选适用类目不属于{business_label}："
                + "、".join(invalid_values[:5])
            ),
        )


def _business_type_from_applicability(values) -> str | None:
    """按适用品类名称推导业务类型。

    上门回收只覆盖 12 个固定品类，其余具体品类一律归聚合回收。
    只有名称和 Manhattan 缓存都还原不出具体品类时返回 ``None``，
    由调用方保留历史值，避免缺证据的数据被静默改判。
    """
    direct = business_type_for_products(values)
    if direct:
        return direct
    try:
        snapshot = cached_manhattan_options_snapshot()
    except Exception:
        return None
    return business_type_for_products(values, categories_from_manhattan(values, snapshot))


def _apply_product_business_type(knowledge: Any) -> bool:
    """按适用品类校正业务类型；返回是否发生改动。

    已有业务类型优先，只把“自营 + 非上门 12 类”纠正为聚合回收。
    """
    derived = _business_type_from_applicability(
        getattr(knowledge, "applicable_categories", None) or []
    )
    current = getattr(knowledge, "business_type", "")
    resolved = reconcile_business_type(current, derived)
    if not resolved or resolved == current:
        return False
    knowledge.business_type = resolved
    return True


def _reclassify_for_review(
    db: Session,
    item: Knowledge,
    *,
    actor: str,
    confirm_dedup_review: bool = False,
) -> bool:
    """发布前纠正业务类型，并让查重按新业务类型重新计算。

    业务类型同时是查重与向量隔离条件。如果审核时才发现类型不一致，
    不能直接沿用旧类型的查重结果发布；纠正后重新入队，等待完成再发布。
    """
    if not _apply_product_business_type(item):
        return False
    item.updated_by = actor
    item.updated_at = datetime.utcnow()
    if _vector_task_table_available(db):
        _invalidate_knowledge_vectors(db, item.id)
        _enqueue_manual_vectorization(db, item, requested_by=actor)
        db.commit()
        db.refresh(item)
        return True
    decision = _check_manual_deduplication(
        db,
        title=item.title,
        subtitles=item.subtitles or [],
        content=item.content,
        scene_tags=item.applicable_scenes or [],
        knowledge_origin=item.knowledge_origin,
        business_type=item.business_type,
        applicable_categories=getattr(item, "applicable_categories", None),
        exclude_knowledge_id=item.id,
        confirm_dedup_review=confirm_dedup_review,
        allow_duplicate_review=True,
    )
    item.deduplication_metadata = _deduplication_metadata(decision)
    if decision.embedding:
        save_embedding(
            db,
            knowledge=item,
            content_hash=decision.content_hash,
            embedding=decision.embedding,
            title_embedding=decision.title_embedding,
            content_embedding=decision.content_embedding,
        )
    ensure_search_embeddings(db, item)
    db.commit()
    db.refresh(item)
    return True


def _manhattan_option_text(option, *keys: str) -> str:
    if not isinstance(option, dict):
        return ""
    for key in keys:
        value = option.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _resolve_model_configuration_scope(
    *,
    category_id: str,
    brand_id: str,
    model_id: str,
) -> dict[str, str]:
    """按自营 Manhattan 缓存解析机型配置的可信名称和父子关系。"""
    snapshot = cached_manhattan_options_snapshot()
    business_options = (
        snapshot.get("options_by_business_type", {}).get("self_operated")
        if isinstance(snapshot, dict)
        else None
    )
    categories = (
        business_options.get("applicable_categories", [])
        if isinstance(business_options, dict)
        else []
    )
    if not categories:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "MANHATTAN_CACHE_UNAVAILABLE",
                "message": "自营类目缓存尚未准备，暂不能保存机型配置信息。",
            },
        )

    category_matches = [
        option
        for option in categories
        if _manhattan_option_text(
            option,
            "categoryId",
            "id",
            "code",
            "value",
        )
        == category_id
    ]
    if len(category_matches) != 1:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "MODEL_CONFIGURATION_CATEGORY_INVALID",
                "message": f"类目ID {category_id} 不在当前自营类目缓存中。",
            },
        )
    category_name = _manhattan_option_text(
        category_matches[0],
        "categoryName",
        "name",
        "label",
        "title",
        "text",
    )
    if not category_name:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "MANHATTAN_CACHE_INCOMPLETE",
                "message": f"类目ID {category_id} 缺少名称，暂不能保存。",
            },
        )

    brands_by_category = business_options.get("brands_by_category", {})
    category_brands = (
        brands_by_category.get(category_id, [])
        if isinstance(brands_by_category, dict)
        else []
    )
    if not category_brands:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "MANHATTAN_BRAND_CACHE_UNAVAILABLE",
                "message": f"类目ID {category_id} 的品牌缓存尚未准备。",
            },
        )
    brand_matches = [
        option
        for option in category_brands
        if _manhattan_option_text(
            option,
            "brandId",
            "id",
            "code",
            "value",
        )
        == brand_id
    ]
    if len(brand_matches) != 1:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "MODEL_CONFIGURATION_BRAND_SCOPE_INVALID",
                "message": (
                    f"品牌ID {brand_id} 不属于当前类目ID {category_id}。"
                ),
            },
        )
    brand_name = _manhattan_option_text(
        brand_matches[0],
        "brandName",
        "name",
        "label",
        "title",
        "text",
    )
    if not brand_name:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "MANHATTAN_CACHE_INCOMPLETE",
                "message": f"品牌ID {brand_id} 缺少名称，暂不能保存。",
            },
        )

    models = business_options.get("models", [])
    if not models:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "MANHATTAN_MODEL_CACHE_UNAVAILABLE",
                "message": "自营机型缓存尚未准备，暂不能保存。",
            },
        )
    model_matches = [
        option
        for option in models
        if (
            _manhattan_option_text(
                option,
                "modelId",
                "id",
                "code",
                "value",
            )
            == model_id
            and _manhattan_option_text(
                option,
                "categoryId",
                "category_id",
            )
            == category_id
            and _manhattan_option_text(
                option,
                "brandId",
                "brand_id",
            )
            == brand_id
        )
    ]
    if len(model_matches) != 1:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "MODEL_CONFIGURATION_MODEL_SCOPE_INVALID",
                "message": (
                    f"机型ID {model_id} 不属于当前类目ID {category_id} "
                    f"和品牌ID {brand_id}。"
                ),
            },
        )
    model_name = _manhattan_option_text(
        model_matches[0],
        "modelName",
        "name",
        "label",
        "title",
        "text",
    )
    if not model_name:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "MANHATTAN_CACHE_INCOMPLETE",
                "message": f"机型ID {model_id} 缺少名称，暂不能保存。",
            },
        )
    return {
        "category_id": category_id,
        "category_name": category_name,
        "brand_id": brand_id,
        "brand_name": brand_name,
        "model_id": model_id,
        "model_name": model_name,
    }


class SourceKnowledgeMatchError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _source_identifier_values(row) -> list[tuple[str, str]]:
    return [
        ("知识键", (row.source_knowledge_key or "").strip()),
        ("主题键", (row.source_topic_key or "").strip()),
        ("记录ID", (row.source_record_id or "").strip()),
    ]


def _find_source_knowledge(db: Session, row) -> Knowledge:
    identifier_columns = {
        "知识键": Knowledge.source_knowledge_key,
        "主题键": Knowledge.source_topic_key,
        "记录ID": Knowledge.source_record_id,
    }
    ambiguous_identifiers: list[tuple[str, str]] = []
    for label, value in _source_identifier_values(row):
        if not value:
            continue
        query = db.query(Knowledge).filter(identifier_columns[label] == value)
        knowledge_origin = str(getattr(row, "knowledge_origin", "") or "").strip()
        if knowledge_origin:
            query = query.filter(Knowledge.knowledge_origin == knowledge_origin)
        business_type = str(getattr(row, "business_type", "") or "").strip()
        if business_type:
            query = query.filter(Knowledge.business_type == business_type)
        matches = query.all()
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            ambiguous_identifiers.append((label, value))
    if ambiguous_identifiers:
        label, value = ambiguous_identifiers[0]
        raise SourceKnowledgeMatchError(
            "SOURCE_IDENTIFIER_AMBIGUOUS",
            f"来源{label}“{value}”匹配到多条知识，未执行废弃操作。",
        )
    raise SourceKnowledgeMatchError(
        "SOURCE_KNOWLEDGE_NOT_FOUND",
        "未根据知识键、主题键或记录ID找到原知识，未执行废弃操作。",
    )


def _bind_source_identifiers(item: Knowledge, row) -> list[str]:
    changed_fields: list[str] = []
    for field in (
        "source_topic_key",
        "source_record_id",
        "source_knowledge_key",
    ):
        value = (getattr(row, field, "") or "").strip() or None
        if value and getattr(item, field) != value:
            setattr(item, field, value)
            changed_fields.append(field)
    source_fields = getattr(row, "source_fields", None) or {}
    if source_fields and getattr(item, "source_fields", None) != source_fields:
        item.source_fields = source_fields
        changed_fields.append("source_fields")
    return changed_fields


async def _read_validated_upload(file: UploadFile, media_type: str) -> tuple[bytes, str]:
    allowed_types = ALLOWED_IMAGE if media_type == "image" else ALLOWED_VIDEO if media_type == "video" else None
    if not allowed_types or file.content_type not in allowed_types:
        raise HTTPException(400, "Unsupported media type.")

    data = await file.read(settings.UPLOAD_MAX_BYTES + 1)
    if len(data) > settings.UPLOAD_MAX_BYTES:
        raise HTTPException(413, "Uploaded file is too large.")
    return data, MIME_EXTENSIONS[file.content_type]


def _persist_temp_media(
    db: Session,
    item: Knowledge,
    content: dict,
    username: str,
) -> None:
    pending: dict[str, list[dict]] = {}
    for block in content.get("blocks", []):
        temp_id = block.get("media_id")
        if not isinstance(temp_id, str) or not temp_id.startswith("temp-"):
            continue
        pending.setdefault(temp_id, []).append(block)

    if not pending:
        return

    temp_ids = list(pending)
    lock_order = sorted(temp_ids)
    now = datetime.utcnow()
    staged_uploads = (
        db.query(MediaUploadStaging)
        .filter(
            MediaUploadStaging.id.in_(lock_order),
            MediaUploadStaging.username == username,
            MediaUploadStaging.expires_at > now,
            MediaUploadStaging.status == "ready",
            MediaUploadStaging.storage_backend == media_storage.backend,
        )
        .order_by(MediaUploadStaging.id)
        .with_for_update()
        .all()
    )
    staged_by_id = {staged.id: staged for staged in staged_uploads}
    unavailable = [
        temp_id
        for temp_id in temp_ids
        if temp_id not in staged_by_id
    ]
    if unavailable:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "TEMP_UPLOAD_UNAVAILABLE",
                "message": "临时媒体已过期或不可用",
                "temp_ids": unavailable,
            },
        )

    type_mismatches = [
        temp_id
        for temp_id in temp_ids
        if any(
            block.get("type") != staged_by_id[temp_id].media_type
            for block in pending[temp_id]
        )
    ]
    if type_mismatches:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "TEMP_UPLOAD_TYPE_MISMATCH",
                "message": "临时媒体类型与内容块不一致",
                "temp_ids": type_mismatches,
            },
        )

    for temp_id in temp_ids:
        staged = staged_by_id[temp_id]
        blocks = pending[temp_id]
        primary_block = blocks[0]
        db.add(
            KnowledgeMedia(
                id=f"media-{uuid.uuid4().hex[:8]}",
                knowledge_id=item.id,
                media_type=staged.media_type,
                filename=staged.filename,
                original_name=staged.original_name,
                file_path=staged.storage_key,
                file_size=staged.file_size,
                mime_type=staged.mime_type,
                alt=primary_block.get("alt") or staged.alt or staged.filename,
                caption=primary_block.get("caption") or staged.caption,
            )
        )
        for block in blocks:
            block["media_id"] = staged.filename
        db.delete(staged)
    flag_modified(item, "content")


def _sync_media_meta(db: Session, knowledge_id: str, content: dict):
    """将 content.blocks 中的 alt/caption 同步到 media 表"""
    blocks = content.get("blocks", [])
    media_map = {}
    for m in db.query(KnowledgeMedia).filter(KnowledgeMedia.knowledge_id == knowledge_id).all():
        media_map[m.filename] = m
    for b in blocks:
        if b.get("type") in ("image", "video") and b.get("media_id"):
            media_obj = media_map.get(b["media_id"])
            if media_obj:
                if b.get("alt"):
                    media_obj.alt = b["alt"]
                if b.get("caption"):
                    media_obj.caption = b["caption"]


def _referenced_media_filenames(content: dict) -> set[str]:
    filenames: set[str] = set()
    for block in content.get("blocks", []):
        media_id = block.get("media_id")
        if (
            block.get("type") in ("image", "video")
            and isinstance(media_id, str)
            and media_id
        ):
            filenames.add(media_id.replace("/uploads/", "", 1))
    return filenames


def _deduplication_metadata(
    decision: DedupDecision,
    *,
    confirmed_by: str | None = None,
) -> dict:
    metadata = {
        "action": decision.action,
        "embedding_model": settings.EMBEDDING_MODEL,
        "content_hash": decision.content_hash,
        "block_threshold": decision.block_threshold,
        "review_threshold": decision.review_threshold,
        "matches": [
            {
                "knowledge_id": match.knowledge_id,
                "title": match.title,
                "status": match.status,
                "knowledge_origin": match.knowledge_origin,
                "business_type": match.business_type,
                "category_id": match.category_id,
                "match_type": match.match_type,
                "similarity": match.similarity,
                "title_similarity": match.title_similarity,
                "content_similarity": match.content_similarity,
            }
            for match in decision.matches
        ],
    }
    if decision.action == "review_duplicate" and confirmed_by:
        metadata["review_confirmation"] = {
            "confirmed_by": confirmed_by,
            "confirmed_at": datetime.utcnow().isoformat(),
        }
    return metadata


# 这些字段会改变查重输入，或改变查重适用范围。人工保存后只要其中任意
# 字段发生变化，就必须让旧向量立即失效，并重新进入后台任务队列。
_MANUAL_VECTOR_TRIGGER_FIELDS = frozenset(
    {
        "title",
        "subtitles",
        "content",
        "knowledge_origin",
        "business_type",
        "category_id",
        "applicable_scenes",
        "applicable_categories",
        "applicable_brands",
        "applicable_models",
    }
)


def _knowledge_vector_content_hash(item: Knowledge) -> str:
    """计算人工向量任务使用的整套输入哈希。

    查重服务自身会分别计算正文/标题哈希；队列哈希则覆盖所有会影响查重
    结果的字段，用于 worker 写回前的乐观并发校验，避免旧任务覆盖新编辑。
    """

    payload = {
        "title": str(getattr(item, "title", "") or ""),
        "subtitles": deepcopy(getattr(item, "subtitles", None) or []),
        "content": deepcopy(getattr(item, "content", None) or {}),
        "knowledge_origin": str(
            getattr(item, "knowledge_origin", "") or ""
        ),
        "business_type": str(getattr(item, "business_type", "") or ""),
        "category_id": str(getattr(item, "category_id", "") or ""),
        "applicable_scenes": deepcopy(
            getattr(item, "applicable_scenes", None) or []
        ),
        "applicable_categories": deepcopy(
            getattr(item, "applicable_categories", None) or []
        ),
        "applicable_brands": deepcopy(
            getattr(item, "applicable_brands", None) or []
        ),
        "applicable_models": deepcopy(
            getattr(item, "applicable_models", None) or []
        ),
    }
    serialized = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _vector_task_table_available(db: Session) -> bool:
    """判断当前数据库是否已执行向量任务迁移。

    旧测试数据库和未升级的开发库可能没有新表。生产环境完成迁移后走
    异步路径；未迁移时保留原同步路径，避免把保存误报为成功却丢失向量。
    """

    bind = getattr(db, "bind", None)
    if not isinstance(bind, (Engine, Connection)):
        return False
    try:
        return bool(
            sqlalchemy_inspect(bind).has_table(
                KnowledgeVectorTask.__tablename__
            )
        )
    except Exception:
        return False


def _invalidate_knowledge_vectors(db: Session, knowledge_id: str) -> None:
    """删除当前知识的旧查重/检索向量，防止旧正文继续参与服务。"""

    db.query(KnowledgeEmbedding).filter(
        KnowledgeEmbedding.knowledge_id == knowledge_id
    ).delete(synchronize_session=False)
    db.query(KnowledgeSearchEmbedding).filter(
        KnowledgeSearchEmbedding.knowledge_id == knowledge_id
    ).delete(synchronize_session=False)


def _pending_vector_metadata(
    item: Knowledge,
    *,
    task_id: str,
    requested_by: str | None = None,
    allow_duplicate_review: bool = False,
) -> dict:
    previous_metadata = (
        item.deduplication_metadata
        if isinstance(getattr(item, "deduplication_metadata", None), dict)
        else {}
    )
    metadata = {
        "action": "pending",
        "vector_status": "queued",
        "vector_task_id": task_id,
        "vector_content_hash": _knowledge_vector_content_hash(item),
        "embedding_model": settings.EMBEDDING_MODEL,
        "matches": [],
    }
    if isinstance(previous_metadata.get("merge"), dict):
        metadata["merge"] = deepcopy(previous_metadata["merge"])
    if requested_by:
        metadata["review_confirmation_requested_by"] = requested_by
    if allow_duplicate_review:
        # 查重在后台完成；保留用户在保存时的“确认仍要提交”意图，
        # worker 产生疑似重复结果后可直接附带确认记录。
        metadata["allow_duplicate_review"] = True
    return metadata


def _enqueue_manual_vectorization(
    db: Session,
    item: Knowledge,
    *,
    requested_by: str | None = None,
    allow_duplicate_review: bool = False,
) -> KnowledgeVectorTask:
    """使旧任务失效并为当前知识内容创建一个持久化向量任务。"""

    content_hash = _knowledge_vector_content_hash(item)
    now = datetime.utcnow()
    previous_tasks = (
        db.query(KnowledgeVectorTask)
        .filter(
            KnowledgeVectorTask.knowledge_id == item.id,
            KnowledgeVectorTask.status.in_(
                ["queued", "running", "completed", "failed"]
            ),
        )
        .with_for_update()
        .all()
    )
    for previous in previous_tasks:
        previous.status = "superseded"
        previous.lease_expires_at = None
        previous.updated_at = now

    task = KnowledgeVectorTask(
        id=f"kvt-{uuid.uuid4().hex[:16]}",
        knowledge_id=item.id,
        task_type="manual_vectorization",
        content_hash=content_hash,
        status="queued",
        attempt_count=0,
        next_attempt_at=now,
        error_message="",
        created_at=now,
        updated_at=now,
    )
    db.add(task)
    item.deduplication_metadata = _pending_vector_metadata(
        item,
        task_id=task.id,
        requested_by=requested_by,
        allow_duplicate_review=allow_duplicate_review,
    )
    db.flush()
    return task


def _vector_task_for_current_content(
    db: Session,
    item: Knowledge,
) -> KnowledgeVectorTask | None:
    current_hash = _knowledge_vector_content_hash(item)
    return (
        db.query(KnowledgeVectorTask)
        .filter(
            KnowledgeVectorTask.knowledge_id == item.id,
            KnowledgeVectorTask.content_hash == current_hash,
        )
        .order_by(KnowledgeVectorTask.created_at.desc())
        .first()
    )


def _vector_status_for_response(item: Knowledge) -> str:
    metadata = getattr(item, "deduplication_metadata", None) or {}
    if isinstance(metadata, dict) and metadata.get("vector_status"):
        return str(metadata["vector_status"])
    return "ready"


def _manual_async_vector_enabled(
    db: Session,
    *,
    source: str,
    embedding_vectors: tuple[list[float], list[float], list[float]] | None,
    search_embedding_vectors: dict[tuple[str, int, str], list[float]] | None,
) -> bool:
    """仅对人工写入启用异步队列，Excel 导入继续使用其批量向量计划。"""

    return bool(
        source == "manual"
        and embedding_vectors is None
        and search_embedding_vectors is None
        and _vector_task_table_available(db)
    )


def _vector_processing_gate(
    db: Session,
    item: Knowledge,
) -> tuple[str, str] | None:
    """返回发布前的向量/查重阻断原因，旧数据库无新表时返回 None。"""

    if not _vector_task_table_available(db):
        return None
    metadata = getattr(item, "deduplication_metadata", None) or {}
    if not isinstance(metadata, dict):
        metadata = {}
    task = _vector_task_for_current_content(db, item)
    status = str(metadata.get("vector_status") or "")
    if task is not None:
        status = task.status
    if status in {"queued", "running"}:
        return (
            "VECTOR_PROCESSING",
            "知识已保存，向量与查重仍在后台处理中，请稍后再发布。",
        )
    if status == "failed":
        return (
            "VECTOR_PROCESSING_FAILED",
            "向量与查重后台处理失败，请重新保存知识后再发布。",
        )
    if task is not None and task.status != "completed":
        return (
            "VECTOR_NOT_READY",
            "当前知识的向量与查重尚未完成，请稍后再发布。",
        )
    if status == "pending":
        return (
            "VECTOR_NOT_READY",
            "当前知识的向量与查重尚未完成，请稍后再发布。",
        )
    action = str(metadata.get("action") or "")
    if action == "block_duplicate":
        return (
            "DUPLICATE_BLOCKED",
            "检测到重复或高度相似的已有知识，未发布。",
        )
    return None


def _vector_task_lease_expiry(now: datetime) -> datetime:
    return now + timedelta(
        seconds=max(1, int(settings.KNOWLEDGE_VECTOR_LEASE_SECONDS))
    )


def _vector_retry_delay_seconds(attempt_count: int) -> int:
    base_seconds = max(1, int(settings.KNOWLEDGE_VECTOR_RETRY_BASE_SECONDS))
    max_seconds = max(
        base_seconds,
        int(settings.KNOWLEDGE_VECTOR_RETRY_MAX_SECONDS),
    )
    exponent = max(0, int(attempt_count) - 1)
    return min(max_seconds, base_seconds * (2 ** min(exponent, 20)))


def _lock_vector_task_attempt(
    db: Session,
    task_id: str,
    claimed_attempt: int,
) -> KnowledgeVectorTask | None:
    return (
        db.query(KnowledgeVectorTask)
        .filter(
            KnowledgeVectorTask.id == task_id,
            KnowledgeVectorTask.attempt_count == claimed_attempt,
        )
        .execution_options(populate_existing=True)
        .with_for_update()
        .first()
    )


def _owns_vector_task_attempt(
    task: KnowledgeVectorTask | None,
    claimed_attempt: int,
) -> bool:
    return bool(
        task
        and task.status == "running"
        and int(task.attempt_count or 0) == claimed_attempt
    )


def _mark_vector_task_superseded(
    task: KnowledgeVectorTask,
    *,
    now: datetime,
    reason: str = "知识内容已变化，旧向量任务不再写回。",
) -> None:
    task.status = "superseded"
    task.error_message = reason
    task.lease_expires_at = None
    task.completed_at = now
    task.updated_at = now


def _mark_vector_task_failed(
    task: KnowledgeVectorTask,
    message: str,
    *,
    now: datetime,
) -> None:
    task.status = "failed"
    task.error_message = message[:2000]
    task.lease_expires_at = None
    task.completed_at = now
    task.updated_at = now


def _schedule_vector_task_retry(
    task: KnowledgeVectorTask,
    message: str,
    *,
    now: datetime,
) -> bool:
    max_attempts = max(1, int(settings.KNOWLEDGE_VECTOR_MAX_ATTEMPTS))
    attempt_count = int(task.attempt_count or 0)
    if attempt_count >= max_attempts:
        _mark_vector_task_failed(
            task,
            (
                f"后台向量处理达到最大尝试次数（{attempt_count}/{max_attempts}）："
                f"{message}"
            ),
            now=now,
        )
        return False
    delay = _vector_retry_delay_seconds(attempt_count)
    task.status = "queued"
    task.error_message = (
        f"后台向量处理暂时失败，将在 {delay} 秒后自动重试"
        f"（{attempt_count}/{max_attempts}）：{message}"
    )[:2000]
    task.lease_expires_at = None
    task.next_attempt_at = now + timedelta(seconds=delay)
    task.completed_at = None
    task.updated_at = now
    return True


def _is_retryable_vector_exception(exc: Exception) -> bool:
    if isinstance(exc, EmbeddingServiceUnavailable):
        return bool(exc.retryable)
    # 只把数据库连接失效视为可重试；IntegrityError 等约束/数据错误
    # 不能靠重试恢复，否则会把永久失败拖成多轮后台任务。
    if isinstance(exc, OperationalError):
        return True
    if isinstance(exc, DBAPIError):
        return bool(getattr(exc, "connection_invalidated", False))
    return False


def _set_vector_metadata_status(
    item: Knowledge,
    *,
    status: str,
    task: KnowledgeVectorTask,
    message: str | None = None,
) -> None:
    metadata = dict(
        item.deduplication_metadata
        if isinstance(getattr(item, "deduplication_metadata", None), dict)
        else {}
    )
    metadata["vector_status"] = status
    metadata["vector_task_id"] = task.id
    metadata["vector_content_hash"] = task.content_hash
    if message:
        metadata["vector_error"] = message[:2000]
    else:
        metadata.pop("vector_error", None)
    item.deduplication_metadata = metadata


def _vector_decision_metadata(
    decision: DedupDecision,
    *,
    task: KnowledgeVectorTask,
    previous_metadata: dict | None = None,
) -> dict:
    metadata = _deduplication_metadata(decision)
    # 知识点整合信息不属于查重结果，后台向量任务完成时不能覆盖掉，
    # 否则主知识的 merged_from 追溯信息会丢失。
    if isinstance(previous_metadata, dict):
        for key in ("merge", "knowledge_point_title"):
            if key in previous_metadata:
                metadata[key] = deepcopy(previous_metadata[key])
    metadata["vector_status"] = "completed"
    metadata["vector_task_id"] = task.id
    metadata["vector_content_hash"] = task.content_hash
    return metadata


def _manual_dedup_decision_for_worker(
    db: Session,
    item: Knowledge,
) -> DedupDecision:
    decision = check_duplicate(
        db,
        title=item.title,
        subtitles=item.subtitles or [],
        content=item.content,
        scene_tags=item.applicable_scenes or [],
        knowledge_origin=item.knowledge_origin,
        business_type=item.business_type,
        applicable_categories=getattr(item, "applicable_categories", None),
        exclude_knowledge_id=item.id,
    )
    if (
        decision.action == "block_duplicate"
        and decision.matches
        and decision.matches[0].match_type == "semantic"
    ):
        # 与人工提交流程保持一致：语义命中先进入疑似重复复核，不直接阻断。
        decision.action = "review_duplicate"
    return decision


def process_knowledge_vector_task(
    task_id: str,
    *,
    claimed_attempt: int,
    session_factory=SessionLocal,
) -> None:
    """处理一个已领取的人工向量任务。

    模型调用发生在事务之外；写回前重新锁定任务并比较内容哈希，确保
    用户在后台计算期间再次编辑时，旧结果只会被标记为 superseded。
    """

    db = session_factory()
    try:
        task = _lock_vector_task_attempt(db, task_id, claimed_attempt)
        if not _owns_vector_task_attempt(task, claimed_attempt):
            return
        item = db.query(Knowledge).filter(Knowledge.id == task.knowledge_id).first()
        if not item:
            _mark_vector_task_failed(
                task,
                "关联知识不存在，无法生成向量。",
                now=datetime.utcnow(),
            )
            db.commit()
            return
        if _knowledge_vector_content_hash(item) != task.content_hash:
            _mark_vector_task_superseded(task, now=datetime.utcnow())
            db.commit()
            return

        _set_vector_metadata_status(item, status="running", task=task)
        task.updated_at = datetime.utcnow()
        db.commit()

        # 模型请求和候选查询不持有任务行锁，避免阻塞保存/编辑接口。
        decision = _manual_dedup_decision_for_worker(db, item)

        task = _lock_vector_task_attempt(db, task_id, claimed_attempt)
        if not _owns_vector_task_attempt(task, claimed_attempt):
            return
        item = (
            db.query(Knowledge)
            .filter(Knowledge.id == task.knowledge_id)
            .execution_options(populate_existing=True)
            .first()
        )
        if not item or _knowledge_vector_content_hash(item) != task.content_hash:
            _mark_vector_task_superseded(task, now=datetime.utcnow())
            db.commit()
            return

        if decision.embedding:
            save_embedding(
                db,
                knowledge=item,
                content_hash=decision.content_hash,
                embedding=decision.embedding,
                title_embedding=decision.title_embedding,
                content_embedding=decision.content_embedding,
            )
        else:
            # 精确重复判断会刻意跳过查重模型向量，但该知识后续仍需具备
            # 完整查重向量，避免审批时才第一次触发模型调用。
            ensure_embedding(db, item)
        # Exact标题+正文命中时，查重函数会有意不生成查重向量；检索向量
        # 仍必须建立，否则即使后续人工确认通过，该知识也无法参与检索。
        ensure_search_embeddings(db, item)

        # 已发布知识在重新计算查重后命中重复风险时，回到发布审核状态。
        # 这保持了原先同步编辑路径的门禁语义，避免后台异步处理完成后
        # 仍把存在重复风险的新内容继续当作已发布知识提供给检索。
        previous_metadata = (
            item.deduplication_metadata
            if isinstance(getattr(item, "deduplication_metadata", None), dict)
            else {}
        )
        is_consolidated = isinstance(
            previous_metadata.get("merge"),
            dict,
        ) and bool(previous_metadata["merge"].get("merged_from"))
        if (
            item.status == KnowledgeStatus.PUBLISHED
            and decision.action in {"review_duplicate", "block_duplicate"}
            and not is_consolidated
        ):
            item.status = KnowledgeStatus.REVIEW

        item.deduplication_metadata = _vector_decision_metadata(
            decision,
            task=task,
            previous_metadata=item.deduplication_metadata,
        )
        task.status = "completed"
        task.error_message = ""
        task.lease_expires_at = None
        task.completed_at = datetime.utcnow()
        task.updated_at = task.completed_at
        db.commit()
    except Exception as exc:
        db.rollback()
        task = _lock_vector_task_attempt(db, task_id, claimed_attempt)
        if not _owns_vector_task_attempt(task, claimed_attempt):
            return
        item = db.query(Knowledge).filter(Knowledge.id == task.knowledge_id).first()
        retryable = _is_retryable_vector_exception(exc)
        if item and _knowledge_vector_content_hash(item) != task.content_hash:
            _mark_vector_task_superseded(task, now=datetime.utcnow())
        elif retryable:
            scheduled = _schedule_vector_task_retry(
                task,
                str(exc) or type(exc).__name__,
                now=datetime.utcnow(),
            )
            if item:
                _set_vector_metadata_status(
                    item,
                    status="queued" if scheduled else "failed",
                    task=task,
                    message=None if scheduled else str(exc),
                )
        else:
            _mark_vector_task_failed(
                task,
                str(exc) or type(exc).__name__,
                now=datetime.utcnow(),
            )
            if item:
                _set_vector_metadata_status(
                    item,
                    status="failed",
                    task=task,
                    message=str(exc),
                )
        db.commit()
        if retryable:
            logger.warning(
                "Knowledge vector task %s failed transiently: %s",
                task_id,
                exc,
            )
        else:
            logger.exception("Knowledge vector task %s failed.", task_id)
    finally:
        db.close()


def process_next_knowledge_vector_task(
    *,
    session_factory=SessionLocal,
) -> bool:
    """领取并处理一条 queued 或租约过期的人工向量任务。"""

    db = session_factory()
    task_id = ""
    claimed_attempt = 0
    now = datetime.utcnow()
    try:
        # 迁移尚未执行时，API 仍可按旧逻辑同步保存；worker 应安静地
        # 空转，而不是每秒对不存在的表打出数据库异常日志。
        if not _vector_task_table_available(db):
            return False
        task = (
            db.query(KnowledgeVectorTask)
            .filter(
                or_(
                    (
                        (KnowledgeVectorTask.status == "queued")
                        & (KnowledgeVectorTask.next_attempt_at <= now)
                    ),
                    (
                        (KnowledgeVectorTask.status == "running")
                        & or_(
                            KnowledgeVectorTask.lease_expires_at <= now,
                            KnowledgeVectorTask.lease_expires_at.is_(None),
                        )
                    ),
                )
            )
            .order_by(KnowledgeVectorTask.created_at)
            .with_for_update(skip_locked=True)
            .first()
        )
        if not task:
            return False
        max_attempts = max(1, int(settings.KNOWLEDGE_VECTOR_MAX_ATTEMPTS))
        if int(task.attempt_count or 0) >= max_attempts:
            _mark_vector_task_failed(
                task,
                (
                    "后台向量任务租约已到期，且达到最大尝试次数"
                    f"（{int(task.attempt_count or 0)}/{max_attempts}）。"
                ),
                now=now,
            )
            db.commit()
            return True
        task.status = "running"
        task.attempt_count = int(task.attempt_count or 0) + 1
        task.started_at = task.started_at or now
        task.lease_expires_at = _vector_task_lease_expiry(now)
        task.updated_at = now
        task_id = task.id
        claimed_attempt = int(task.attempt_count)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to claim a knowledge vector task.")
        return False
    finally:
        db.close()

    process_knowledge_vector_task(
        task_id,
        claimed_attempt=claimed_attempt,
        session_factory=session_factory,
    )
    return True


def _pending_deduplication_matches(item: Knowledge) -> list[dict]:
    """返回尚未确认“确实不同”的疑似重复命中。"""
    metadata = getattr(item, "deduplication_metadata", None) or {}
    if (
        not isinstance(metadata, dict)
        or metadata.get("action") != "review_duplicate"
    ):
        return []
    matches = metadata.get("matches")
    if not isinstance(matches, list) or not matches:
        # 数据异常时保持发布门禁，避免缺失查重证据被当作已确认。
        return [{}]
    confirmed_ids = {
        str(entry.get("matched_knowledge_id"))
        for entry in metadata.get("feedback", [])
        if isinstance(entry, dict)
        and entry.get("verdict") == "different"
    }
    return [
        match
        for match in matches
        if not isinstance(match, dict)
        or not match.get("knowledge_id")
        or str(match["knowledge_id"]) not in confirmed_ids
    ]


def _deduplication_confirmation_message(pending_matches: list[dict]) -> str:
    knowledge_ids = [
        str(match.get("knowledge_id"))
        for match in pending_matches
        if isinstance(match, dict) and match.get("knowledge_id")
    ]
    suffix = f"（{'、'.join(knowledge_ids[:3])}）" if knowledge_ids else ""
    return f"请先在“对比详情”中确认疑似重复知识确实不同，再发布{suffix}。"


def _check_manual_deduplication(
    db: Session,
    *,
    title: str,
    subtitles: list[str],
    content: dict,
    scene_tags: list[str],
    knowledge_origin: str,
    business_type: str,
    applicable_categories: list[object] | None = None,
    exclude_knowledge_id: str | None = None,
    confirm_dedup_review: bool = False,
    allow_duplicate_review: bool = False,
    embedding_vectors: tuple[list[float], list[float], list[float]] | None = None,
) -> DedupDecision:
    try:
        decision = check_duplicate(
            db,
            title=title,
            subtitles=subtitles,
            content=content,
            scene_tags=scene_tags,
            knowledge_origin=knowledge_origin,
            business_type=business_type,
            applicable_categories=applicable_categories,
            exclude_knowledge_id=exclude_knowledge_id,
            embedding_vectors=embedding_vectors,
        )
    except EmbeddingServiceUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail="Embedding 服务不可用，无法完成查重，请稍后再提交审核。",
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if (
        decision.action == "block_duplicate"
        and decision.matches
        and decision.matches[0].match_type == "semantic"
    ):
        # Human-submitted knowledge needs a review path when semantics are uncertain.
        decision.action = "review_duplicate"

    if (
        decision.action == "review_duplicate"
        and not confirm_dedup_review
        and not allow_duplicate_review
    ):
        metadata = _deduplication_metadata(decision)
        top_match = metadata["matches"][0] if metadata["matches"] else None
        message = "检测到疑似重复知识，请对比后确认是否仍要提交审核。"
        if top_match:
            if top_match["match_type"] == "title_exact":
                message = "检测到标题完全相同但正文不同的知识，请对比后确认是否仍要提交审核。"
            message += f" 命中 {top_match['knowledge_id']}《{top_match['title']}》。"
        raise HTTPException(
            status_code=409,
            detail={
                "code": "DUPLICATE_REVIEW_REQUIRED",
                "message": message,
                "deduplication": metadata,
            },
        )

    if decision.action == "block_duplicate":
        metadata = _deduplication_metadata(decision)
        top_match = metadata["matches"][0] if metadata["matches"] else None
        message = "检测到重复或高度相似的已有知识，未提交审核。"
        if top_match:
            message += f" 命中 {top_match['knowledge_id']}《{top_match['title']}》。"
        raise HTTPException(
            status_code=409,
            detail={
                "code": "DUPLICATE_BLOCKED",
                "message": message,
                "deduplication": metadata,
            },
        )
    return decision


def _import_review_metadata(item: Knowledge) -> dict[str, str]:
    """只向审核界面暴露 Excel 原始行中与人工复核直接相关的字段。"""
    if item.source != "excel" or item.status != KnowledgeStatus.REVIEW:
        return {}
    source_fields = item.source_fields or {}
    if not isinstance(source_fields, dict):
        return {}

    normalized = {
        re.sub(r"[（(].*?[）)]", "", str(key))
        .replace("*", "")
        .replace(" ", "")
        .strip(): str(value or "").strip()
        for key, value in source_fields.items()
    }
    metadata = {
        "validation_remark": normalized.get("校验备注", ""),
        "source_trace": normalized.get("来源追溯", ""),
    }
    return {key: value for key, value in metadata.items() if value}


def _model_configuration_detail(item: Knowledge) -> dict | None:
    if getattr(item, "knowledge_origin", "") != "model_configuration":
        return None
    source_fields = (
        item.source_fields
        if isinstance(getattr(item, "source_fields", None), dict)
        else {}
    )
    content = str(source_fields.get("综合内容") or "").strip()
    if not content:
        normalized_content = _normalize_content(item.content)
        content = "\n".join(
            str(block.get("value") or "")
            for block in normalized_content.get("blocks", [])
            if block.get("type") == "text"
        ).strip()
    return {
        "title": item.title,
        "content": content,
        "category_id": str(source_fields.get("品类ID") or "").strip(),
        "category_name": str(source_fields.get("品类") or "").strip(),
        "brand_id": str(source_fields.get("品牌ID") or "").strip(),
        "brand_name": str(source_fields.get("品牌") or "").strip(),
        "model_id": str(source_fields.get("型号ID") or "").strip(),
        "model_name": str(source_fields.get("型号") or "").strip(),
    }


def _to_response(item: Knowledge) -> dict:
    tags = []
    for kt in item.tags:
        tv = kt.tag_value
        if tv:
            tags.append({"id": tv.id, "dimension_id": tv.dimension_id, "value": tv.value})
    media_list = []
    for m in (item.media or []):
        media_list.append({
            "id": m.id,
            "media_type": m.media_type,
            "filename": m.filename,
            "original_name": m.original_name,
            "file_path": f"/uploads/{m.filename}",
            "file_size": m.file_size,
            "mime_type": m.mime_type,
            "alt": m.alt,
            "caption": m.caption,
            "duration": m.duration,
            "sort_order": m.sort_order,
        })
    return {
        "id": item.id,
        "title": item.title,
        "subtitles": item.subtitles or [],
        "content": item.content,
        "knowledge_origin": getattr(item, "knowledge_origin", "business_accumulation"),
        "business_type": item.business_type,
        "category_id": item.category_id,
        "status": item.status.value,
        "source": item.source,
        "quality_score": item.quality_score or 0.0,
        "applicable_scenes": item.applicable_scenes or [],
        "applicable_categories": item.applicable_categories or [],
        "applicable_brands": item.applicable_brands or [],
        "applicable_models": item.applicable_models or [],
        "related_standard_items": item.related_standard_items or [],
        "source_topic_key": item.source_topic_key,
        "source_record_id": item.source_record_id,
        "source_knowledge_key": item.source_knowledge_key,
        "import_review_metadata": _import_review_metadata(item),
        "deduplication_metadata": item.deduplication_metadata or {},
        "vector_status": _vector_status_for_response(item),
        "created_by": item.created_by,
        "updated_by": item.updated_by,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
        "tags": tags,
        "media": media_list,
        "model_configuration": _model_configuration_detail(item),
    }


def _merge_rows(
    db: Session,
    primary_id: str,
    duplicate_ids: list[str],
    *,
    lock: bool = False,
) -> tuple[Knowledge, list[Knowledge]]:
    """按前端选择顺序加载主知识和待并入知识。"""

    normalized_ids: list[str] = []
    for value in duplicate_ids:
        item_id = str(value or "").strip()
        if item_id and item_id not in normalized_ids:
            normalized_ids.append(item_id)
    query = db.query(Knowledge)
    if lock:
        query = query.with_for_update()
    rows = query.filter(
        Knowledge.id.in_([primary_id, *normalized_ids])
    ).all()
    by_id = {item.id: item for item in rows}
    primary = by_id.get(primary_id)
    if primary is None:
        raise HTTPException(404, "知识条目不存在")
    duplicates = [by_id[item_id] for item_id in normalized_ids if item_id in by_id]
    missing = [
        item_id for item_id in normalized_ids if item_id not in by_id
    ]
    if missing:
        raise HTTPException(
            404,
            f"待并入知识不存在：{'、'.join(missing)}",
        )
    return primary, duplicates


def _apply_consolidation_plan(
    db: Session,
    primary: Knowledge,
    duplicates: list[Knowledge],
    plan,
    *,
    actor: str,
) -> None:
    """把整合方案写入主知识，并把被并入条目转为废弃。"""

    now = datetime.utcnow()
    primary_before = _knowledge_snapshot(primary)
    primary_before["deduplication_metadata"] = deepcopy(
        primary.deduplication_metadata or {}
    )
    primary.title = plan.title
    primary.subtitles = plan.subtitles
    primary.content = plan.content
    primary.applicable_scenes = plan.applicable_scenes
    primary.applicable_categories = plan.applicable_categories
    primary.applicable_brands = plan.applicable_brands
    primary.applicable_models = plan.applicable_models
    primary.related_standard_items = plan.related_standard_items
    primary.updated_by = actor
    primary.updated_at = now

    next_sort_order = max(
        [int(media.sort_order or 0) for media in (primary.media or [])]
        or [0]
    )
    merged_from = []
    existing_tag_ids = {
        tag.tag_value_id for tag in (primary.tags or [])
    }
    primary_usage = getattr(primary, "usage_stats", None)
    for duplicate in duplicates:
        merged_from.append(
            {
                "knowledge_id": duplicate.id,
                "title": duplicate.title,
                "status": duplicate.status.value,
            }
        )
        for media in list(duplicate.media or []):
            next_sort_order += 1
            media.knowledge_id = primary.id
            media.sort_order = next_sort_order

        for tag in list(duplicate.tags or []):
            if tag.tag_value_id in existing_tag_ids:
                db.delete(tag)
                continue
            tag.knowledge_id = primary.id
            existing_tag_ids.add(tag.tag_value_id)

        duplicate_usage = getattr(duplicate, "usage_stats", None)
        if duplicate_usage is not None:
            if primary_usage is None:
                duplicate_usage.knowledge_id = primary.id
                primary_usage = duplicate_usage
            else:
                primary_usage.recommend_count = (
                    int(primary_usage.recommend_count or 0)
                    + int(duplicate_usage.recommend_count or 0)
                )
                primary_usage.click_count = (
                    int(primary_usage.click_count or 0)
                    + int(duplicate_usage.click_count or 0)
                )
                primary_usage.feedback_score = max(
                    float(primary_usage.feedback_score or 0),
                    float(duplicate_usage.feedback_score or 0),
                )
                if (
                    duplicate_usage.last_used_at
                    and (
                        primary_usage.last_used_at is None
                        or duplicate_usage.last_used_at
                        > primary_usage.last_used_at
                    )
                ):
                    primary_usage.last_used_at = duplicate_usage.last_used_at
                db.delete(duplicate_usage)

        duplicate_before = _knowledge_snapshot(duplicate)
        duplicate_before["deduplication_metadata"] = deepcopy(
            duplicate.deduplication_metadata or {}
        )
        duplicate.status = KnowledgeStatus.DEPRECATED
        duplicate.updated_by = actor
        duplicate.updated_at = now
        duplicate_metadata = deepcopy(
            duplicate.deduplication_metadata or {}
        )
        duplicate_metadata["merge"] = {
            "merged_into": primary.id,
            "merged_from_title": duplicate.title,
            "knowledge_point_title": plan.title,
            "merged_by": actor,
            "merged_at": now.isoformat(),
        }
        duplicate.deduplication_metadata = duplicate_metadata
        duplicate_after = _knowledge_snapshot(duplicate)
        duplicate_after["deduplication_metadata"] = deepcopy(
            duplicate_metadata
        )
        change_log = _change_log_from_snapshots(
            duplicate,
            changed_by=actor,
            before_data=duplicate_before,
            after_data=duplicate_after,
            created_at=now,
        )
        if change_log is not None:
            db.add(change_log)
        _invalidate_knowledge_vectors(db, duplicate.id)

    merge_metadata = {
        "merged_from": merged_from,
        "knowledge_point_title": plan.title,
        "merged_by": actor,
        "merged_at": now.isoformat(),
    }
    metadata = deepcopy(primary.deduplication_metadata or {})
    metadata["merge"] = merge_metadata
    primary.deduplication_metadata = metadata
    flag_modified(primary, "deduplication_metadata")
    if _vector_task_table_available(db):
        _invalidate_knowledge_vectors(db, primary.id)
        _enqueue_manual_vectorization(
            db,
            primary,
            requested_by=actor,
        )
        # _pending_vector_metadata 会保留 merge 信息；这里再确认一次，
        # 保证后台任务完成前前端也能看到 merged_from 追溯。
        metadata = deepcopy(primary.deduplication_metadata or {})
        metadata["merge"] = merge_metadata
        primary.deduplication_metadata = metadata
        flag_modified(primary, "deduplication_metadata")
    else:
        ensure_embedding(db, primary)
        ensure_search_embeddings(db, primary)
    primary_after = _knowledge_snapshot(primary)
    primary_after["deduplication_metadata"] = deepcopy(
        primary.deduplication_metadata or {}
    )
    primary_change_log = _change_log_from_snapshots(
        primary,
        changed_by=actor,
        before_data=primary_before,
        after_data=primary_after,
        created_at=now,
    )
    if primary_change_log is not None:
        db.add(primary_change_log)
    db.flush()


# ---- CRUD ----

def _create_knowledge_item(
    body: KnowledgeCreate,
    db: Session,
    current_user: User,
    *,
    source: str = "manual",
    allow_duplicate_review: bool = False,
    embedding_vectors: tuple[list[float], list[float], list[float]] | None = None,
    search_embedding_vectors: dict[tuple[str, int, str], list[float]] | None = None,
    ensure_search_index: bool = True,
) -> Knowledge:
    if body.knowledge_origin == "model_configuration":
        raise HTTPException(
            status_code=422,
            detail="机型配置信息由飞书专用同步维护，不能人工创建或普通导入。",
        )
    body.business_type = (
        reconcile_business_type(
            body.business_type,
            _business_type_from_applicability(body.applicable_categories),
        )
        or body.business_type
    )
    _require_manual_applicable_category(
        source=source,
        category_id=body.category_id,
        applicable_categories=body.applicable_categories,
    )
    _validate_business_applicable_categories(
        business_type=body.business_type,
        applicable_categories=body.applicable_categories,
    )
    if not db.query(Category.id).filter(Category.id == body.category_id).first():
        raise HTTPException(status_code=422, detail="所属分类不存在。")

    normalized_content = _normalize_content(body.content)
    async_vector = _manual_async_vector_enabled(
        db,
        source=source,
        embedding_vectors=embedding_vectors,
        search_embedding_vectors=search_embedding_vectors,
    )
    decision = None
    if not async_vector:
        decision = _check_manual_deduplication(
            db,
            title=body.title,
            subtitles=body.subtitles or [],
            content=normalized_content,
            knowledge_origin=body.knowledge_origin,
            scene_tags=body.applicable_scenes or [],
            business_type=body.business_type,
            applicable_categories=body.applicable_categories,
            confirm_dedup_review=body.confirm_dedup_review,
            allow_duplicate_review=allow_duplicate_review,
            embedding_vectors=embedding_vectors,
        )
    item = Knowledge(
        id=_generate_knowledge_id(db),
        title=body.title,
        subtitles=body.subtitles or [],
        content=normalized_content,
        knowledge_origin=body.knowledge_origin,
        business_type=body.business_type,
        category_id=body.category_id,
        status=KnowledgeStatus.REVIEW,
        source=source,
        applicable_scenes=body.applicable_scenes,
        applicable_categories=body.applicable_categories,
        applicable_brands=body.applicable_brands,
        applicable_models=body.applicable_models,
        related_standard_items=body.related_standard_items,
        source_topic_key=(body.source_topic_key or "").strip() or None,
        source_record_id=(body.source_record_id or "").strip() or None,
        source_knowledge_key=(body.source_knowledge_key or "").strip() or None,
        source_fields=body.source_fields or {},
        deduplication_metadata=(
            {}
            if async_vector
            else _deduplication_metadata(
                decision,
                confirmed_by=(
                    current_user.username if body.confirm_dedup_review else None
                ),
            )
        ),
        created_by=current_user.username,
        updated_by=current_user.username,
    )
    db.add(item)
    db.flush()
    _persist_temp_media(
        db,
        item,
        item.content,
        current_user.username,
    )
    if async_vector:
        _invalidate_knowledge_vectors(db, item.id)
        _enqueue_manual_vectorization(
            db,
            item,
            requested_by=current_user.username if body.confirm_dedup_review else None,
            allow_duplicate_review=(
                bool(body.confirm_dedup_review) or bool(allow_duplicate_review)
            ),
        )
    elif decision and decision.embedding:
        save_embedding(
            db,
            knowledge=item,
            content_hash=decision.content_hash,
            embedding=decision.embedding,
            title_embedding=decision.title_embedding,
            content_embedding=decision.content_embedding,
        )
    if ensure_search_index and not async_vector:
        ensure_search_embeddings(
            db,
            item,
            precomputed_vectors=search_embedding_vectors,
        )
    return item


@router.post(
    "",
    response_model=KnowledgeResponse,
    status_code=201,
    summary="创建知识条目",
    description=(
        "新建知识先保存主表并进入待审核；已完成向量任务迁移时，"
        "查重与检索向量由后台任务异步处理。"
    ),
)
def create_knowledge(
    body: KnowledgeCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:create")),
):
    try:
        item = _create_knowledge_item(body, db, current_user)
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(item)
    return _to_response(item)


@router.get("/import/template", summary="下载 Excel 批量处理模板")
def download_knowledge_import_template(
    import_type: KnowledgeImportType = Query(
        "knowledge",
        description=(
            "导入类型：knowledge=普通知识，"
            "knowledge_update=按知识ID批量修改，"
            "model_configuration=机型配置信息"
        ),
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_import_type_permission(import_type, current_user)
    if import_type == "model_configuration":
        payload = build_model_configuration_import_template()
        filename = "model-configuration-import-template.xlsx"
    elif import_type == "knowledge_update":
        categories = db.query(Category).order_by(
            Category.level,
            Category.sort_order,
        ).all()
        payload = build_knowledge_update_template(categories)
        filename = "knowledge-update-template.xlsx"
    else:
        categories = db.query(Category).order_by(
            Category.level,
            Category.sort_order,
        ).all()
        payload = build_knowledge_import_template(categories)
        filename = "knowledge-import-template.xlsx"
    return StreamingResponse(
        BytesIO(payload),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"'
        },
    )


@router.post(
    "/import/excel",
    response_model=KnowledgeImportTaskResponse,
    status_code=202,
    summary="上传 Excel 并创建后台处理任务",
)
async def import_knowledge_excel(
    file: UploadFile = File(...),
    import_type: KnowledgeImportType = Form("knowledge"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_import_type_permission(import_type, current_user)
    filename = file.filename or ""
    if not filename.lower().endswith(".xlsx"):
        raise HTTPException(status_code=422, detail="仅支持 .xlsx 文件。")

    data = await file.read(MAX_IMPORT_FILE_BYTES + 1)
    if len(data) > MAX_IMPORT_FILE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"导入文件不能超过 {MAX_IMPORT_FILE_BYTES // (1024 * 1024)} MB。",
        )

    # Fail the upload before persisting a background task.  The parser scans
    # the entire workbook and returns row/field/reason details for malformed
    # rows, so no valid prefix can be imported while later rows fail.
    preflight_total_rows = _validate_excel_before_queue(data, import_type, db)

    task = KnowledgeImportTask(
        id=f"import-{uuid.uuid4().hex}",
        import_type=import_type,
        created_by=current_user.username,
        original_filename=filename[:256],
        file_size=len(data),
        file_sha256=hashlib.sha256(data).hexdigest(),
        file_content=data,
        status="queued",
        total_rows=preflight_total_rows,
        next_attempt_at=datetime.utcnow(),
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return _to_import_task_response(task)


def _to_import_task_response(
    task: KnowledgeImportTask,
    *,
    include_results: bool = False,
    result_limit: int = 100,
) -> KnowledgeImportTaskResponse:
    return KnowledgeImportTaskResponse(
        id=task.id,
        import_type=(
            getattr(task, "import_type", None)
            or "knowledge"
        ),
        original_filename=task.original_filename,
        file_size=task.file_size,
        status=task.status,
        total_rows=task.total_rows,
        processed_rows=task.processed_rows,
        imported=task.imported,
        review_required=task.review_required,
        pending_review=task.pending_review,
        deprecated=task.deprecated,
        failed=task.failed,
        created=int(getattr(task, "created", 0) or 0),
        updated=int(getattr(task, "updated", 0) or 0),
        unchanged=int(getattr(task, "unchanged", 0) or 0),
        retry_rows=[
            int(row_number)
            for row_number in (task.retry_rows or [])
        ],
        attempt_count=task.attempt_count,
        next_attempt_at=task.next_attempt_at,
        error_message=task.error_message or "",
        created_at=task.created_at,
        started_at=task.started_at,
        completed_at=task.completed_at,
        results=[
            ExcelImportRowResult.model_validate(result)
            for result in (
                task.results or []
            )[:max(1, min(result_limit, 5000))]
        ]
        if include_results
        else [],
    )


def _can_view_import_task(task: KnowledgeImportTask, current_user: User) -> bool:
    return (
        current_user.role == "super_admin"
        or task.created_by == current_user.username
    )


def _can_access_import_tasks(current_user: User) -> bool:
    return (
        has_permission(current_user, "knowledge:create")
        or has_permission(current_user, "knowledge:edit_published")
    )


def _require_import_task_access(
    current_user: User = Depends(get_current_user),
) -> User:
    if not _can_access_import_tasks(current_user):
        raise HTTPException(status_code=403, detail="无权访问 Excel 后台任务。")
    return current_user


def _require_import_type_permission(
    import_type: KnowledgeImportType,
    current_user: User,
) -> None:
    permission = (
        "knowledge:edit_published"
        if import_type == "knowledge_update"
        else "knowledge:create"
    )
    if not has_permission(current_user, permission):
        raise HTTPException(status_code=403, detail="Permission denied.")


_EXCEL_VALIDATION_FIELD_LABELS = {
    "KNOWLEDGE_ID_REQUIRED": "知识ID",
    "KNOWLEDGE_ID_TOO_LONG": "知识ID",
    "KNOWLEDGE_ID_NOT_ALLOWED": "知识ID",
    "KNOWLEDGE_ID_DUPLICATED": "知识ID",
    "KNOWLEDGE_ORIGIN_REQUIRED": "知识来源",
    "KNOWLEDGE_ORIGIN_INVALID": "知识来源",
    "KNOWLEDGE_ORIGIN_MANAGED": "知识来源",
    "BUSINESS_TYPE_REQUIRED": "业务类型",
    "BUSINESS_TYPE_INVALID": "业务类型",
    "SOURCE_STATUS_REQUIRED": "生效状态",
    "SOURCE_STATUS_INVALID": "生效状态",
    "SOURCE_STATUS_NOT_IMPORTABLE": "生效状态",
    "SOURCE_IDENTIFIER_REQUIRED": "来源标识",
    "TITLE_REQUIRED": "标题",
    "TITLE_TOO_LONG": "标题",
    "CATEGORY_REQUIRED": "知识分类",
    "CATEGORY_NOT_FOUND": "知识分类",
    "CATEGORY_AMBIGUOUS": "知识分类",
    "CONTENT_REQUIRED": "正文",
    "CONTENT_TOO_LONG": "正文",
    "LOCAL_MEDIA_PLACEHOLDER_UNSUPPORTED": "正文",
    "APPLICABLE_CATEGORY_INVALID": "适用类目",
    "APPLICABLE_CATEGORY_CACHE_UNAVAILABLE": "适用类目",
    "WORKBOOK_VALIDATION_ERROR": "数据",
}


def _excel_validation_issue_from_row(row) -> dict:
    code = str(getattr(row, "error_code", "") or "INVALID_ROW")
    return {
        "row": int(getattr(row, "row_number", 0) or 0),
        "title": str(getattr(row, "title", "") or ""),
        "field": (
            getattr(row, "error_field", None)
            or _EXCEL_VALIDATION_FIELD_LABELS.get(code, "数据")
        ),
        "code": code,
        "message": str(
            getattr(row, "error_message", "")
            or "数据校验失败。"
        ),
    }


def _excel_validation_exception(
    *,
    message: str,
    rows: list | None = None,
    errors: list[dict] | None = None,
) -> HTTPException:
    """Return a stable, readable whole-workbook validation response.

    The parser deliberately keeps row-level errors on ``ExcelKnowledgeRow`` so
    the background worker can report historical task results.  Upload-time
    validation must instead reject the complete workbook before a task is
    persisted; this helper turns those row errors into an API response that
    includes the original Excel row, field and reason.
    """

    validation_errors = list(errors or [])
    if errors is None:
        for row in rows or []:
            if getattr(row, "is_valid", True):
                continue
            validation_errors.append(_excel_validation_issue_from_row(row))

    # 表头、工作表组合、文件结构等错误没有对应的数据行，也必须返回
    # 至少一条可展示的原因，避免前端收到 error_count=0 的“空失败”。
    if not validation_errors:
        validation_errors = [
            {
                "row": 1,
                "title": "",
                "field": "工作簿",
                "code": "WORKBOOK_VALIDATION_ERROR",
                "message": message or "工作簿校验失败。",
            }
        ]
    message = (
        f"Excel 全表校验失败，共 {len(validation_errors)} 条问题；"
        "未创建导入任务，也未写入知识。请修正后重新上传。"
    )
    return HTTPException(
        status_code=422,
        detail={
            "code": "EXCEL_VALIDATION_FAILED",
            "message": message,
            "error_count": len(validation_errors),
            "errors": validation_errors,
        },
    )


def _validate_excel_row_applicability(rows: list) -> list:
    """校验已解析行的适用类目，并返回所有无效行。"""

    for row in rows:
        if not row.is_valid or row.source_status == DEPRECATED_SOURCE_STATUS:
            continue
        try:
            _validate_business_applicable_categories(
                business_type=row.business_type,
                applicable_categories=row.applicable_categories,
            )
        except HTTPException as exc:
            detail = exc.detail
            if isinstance(detail, dict):
                row.error_code = str(
                    detail.get("code") or "APPLICABLE_CATEGORY_INVALID"
                )
                row.error_message = str(detail.get("message") or detail)
            else:
                row.error_code = (
                    "APPLICABLE_CATEGORY_CACHE_UNAVAILABLE"
                    if "缓存尚未准备" in str(detail)
                    else "APPLICABLE_CATEGORY_INVALID"
                )
                row.error_message = str(detail)
    return [row for row in rows if not row.is_valid]


def _validate_excel_before_queue(
    data: bytes,
    import_type: KnowledgeImportType,
    db: Session,
) -> int:
    """Parse and validate the complete workbook before creating a task.

    Row-level parser errors are intentionally retained for the worker's
    historical task-result compatibility, but an upload containing any such
    row must never enter the asynchronous processing pipeline.  This keeps
    malformed files from partially writing knowledge or starting embedding
    work before the user has a chance to correct the source workbook.  The
    returned count is written to the task immediately so the progress panel
    can show a real denominator from the moment the upload is accepted.
    """

    try:
        if import_type == "model_configuration":
            workbook = parse_model_configuration_workbook(data)
            return len(workbook.records)

        categories = db.query(Category).order_by(
            Category.level,
            Category.sort_order,
        ).all()
        parser = (
            parse_knowledge_update_workbook
            if import_type == "knowledge_update"
            else parse_knowledge_workbook
        )
        rows = parser(data, categories)
        # Resolve and validate applicability while the request is still in the
        # preflight phase.  This uses the same cached snapshot as the worker,
        # but does not call Embedding or mutate the database.
        # Canonicalization is part of validation, but an unavailable external
        # Manhattan cache must be reported as a row/workbook validation issue
        # instead of escaping as a 500 response.
        try:
            _canonicalize_excel_rows_applicability(
                rows,
                cached_manhattan_options_snapshot(),
            )
        except Exception as exc:
            raise KnowledgeExcelError(
                f"适用范围全表校验失败：{exc}"
            ) from exc
        invalid_rows = _validate_excel_row_applicability(rows)
    except KnowledgeExcelError as exc:
        message = str(exc)
        issues = list(getattr(exc, "issues", []) or [])
        if not issues:
            row_match = re.search(
                r"(?:第\s*)(?P<row>\d+)(?:\s*行)[：:]?\s*(?P<reason>.*)",
                message,
            )
            if row_match:
                reason = row_match.group("reason").strip() or message
                issues.append(
                    {
                        "row": int(row_match.group("row")),
                        "title": "",
                        "field": "数据",
                        "code": "WORKBOOK_VALIDATION_ERROR",
                        "message": reason,
                    }
                )
        raise _excel_validation_exception(
            message=(
                "Excel 全表校验失败，未创建导入任务，也未写入知识："
                f"{exc}"
            ),
            errors=issues,
        ) from exc

    if invalid_rows:
        raise _excel_validation_exception(
            message="Excel 全表校验失败，未创建导入任务，也未写入知识。",
            rows=invalid_rows,
        )
    return len(rows)


@router.get(
    "/import/tasks",
    response_model=KnowledgeImportTaskListResponse,
    summary="查看 Excel 后台任务",
)
def list_knowledge_import_tasks(
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_import_task_access),
):
    query = db.query(KnowledgeImportTask)
    if current_user.role != "super_admin":
        query = query.filter(KnowledgeImportTask.created_by == current_user.username)
    tasks = (
        query.order_by(KnowledgeImportTask.created_at.desc())
        .limit(limit)
        .all()
    )
    return KnowledgeImportTaskListResponse(
        tasks=[_to_import_task_response(task) for task in tasks]
    )


@router.get(
    "/import/tasks/{task_id}",
    response_model=KnowledgeImportTaskResponse,
    summary="查看 Excel 后台任务详情",
)
def get_knowledge_import_task(
    task_id: str,
    include_results: bool = Query(False, description="是否返回逐行处理结果"),
    result_limit: int = Query(
        100,
        ge=1,
        le=5000,
        description="最多返回的逐行结果数",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_import_task_access),
):
    task = db.query(KnowledgeImportTask).filter(
        KnowledgeImportTask.id == task_id
    ).first()
    if not task:
        raise HTTPException(status_code=404, detail="导入任务不存在。")
    if not _can_view_import_task(task, current_user):
        raise HTTPException(status_code=403, detail="无权查看该导入任务。")
    return _to_import_task_response(
        task,
        include_results=include_results,
        result_limit=result_limit,
    )


def _retryable_import_result(result: dict) -> bool:
    error_code = str(result.get("error_code") or "").strip()
    if error_code in _RETRYABLE_IMPORT_RESULT_CODES:
        return True
    error_message = str(result.get("error_message") or "")
    return (
        error_code == "IMPORT_REJECTED"
        and (
            "Embedding 服务不可用" in error_message
            or "Embedding service is unavailable" in error_message
        )
    )


@router.post(
    "/import/tasks/{task_id}/cancel",
    response_model=KnowledgeImportTaskResponse,
    summary="取消 Excel 后台任务",
)
def cancel_knowledge_import_task(
    task_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_import_task_access),
):
    task = (
        db.query(KnowledgeImportTask)
        .filter(KnowledgeImportTask.id == task_id)
        .with_for_update()
        .first()
    )
    if not task:
        raise HTTPException(status_code=404, detail="导入任务不存在。")
    if not _can_view_import_task(task, current_user):
        raise HTTPException(status_code=403, detail="无权取消该导入任务。")
    if task.status == "cancelled":
        return _to_import_task_response(task)
    if task.status not in {"queued", "running"}:
        raise HTTPException(
            status_code=409,
            detail="只有排队中或处理中的导入任务可以取消。",
        )

    now = datetime.utcnow()
    task.status = "cancelled"
    task.attempt_count = int(task.attempt_count or 0) + 1
    task.lease_expires_at = None
    task.completed_at = now
    task.error_message = ""
    task.updated_at = now
    db.commit()
    db.refresh(task)
    return _to_import_task_response(task)


@router.post(
    "/import/tasks/{task_id}/retry-failed",
    response_model=KnowledgeImportTaskResponse,
    summary="重试 Excel 任务中的基础设施失败行",
)
def retry_failed_knowledge_import_task(
    task_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_import_task_access),
):
    task = (
        db.query(KnowledgeImportTask)
        .filter(KnowledgeImportTask.id == task_id)
        .with_for_update()
        .first()
    )
    if not task:
        raise HTTPException(status_code=404, detail="导入任务不存在。")
    if not _can_view_import_task(task, current_user):
        raise HTTPException(status_code=403, detail="无权重试该导入任务。")
    if task.status != "completed_with_errors":
        raise HTTPException(
            status_code=409,
            detail="只有“完成有失败”的导入任务可以重试失败行。",
        )

    file_content = bytes(task.file_content or b"")
    if (
        len(file_content) != int(task.file_size or 0)
        or hashlib.sha256(file_content).hexdigest() != task.file_sha256
    ):
        raise HTTPException(
            status_code=409,
            detail="原始 Excel 文件完整性校验失败，无法安全重试。",
        )

    results = list(task.results or [])
    try:
        validated_results = [
            ExcelImportRowResult.model_validate(result)
            for result in results
        ]
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=409,
            detail="任务逐行结果格式异常，无法安全重试。",
        ) from exc

    if int(task.processed_rows or 0) != len(validated_results):
        raise HTTPException(
            status_code=409,
            detail="任务进度与逐行结果数量不一致，无法安全重试。",
        )
    result_row_numbers = [result.row for result in validated_results]
    if (
        any(row_number < 2 for row_number in result_row_numbers)
        or len(set(result_row_numbers)) != len(result_row_numbers)
    ):
        raise HTTPException(
            status_code=409,
            detail="任务逐行结果缺少唯一 Excel 行号，无法安全重试。",
        )

    failed_pairs = [
        (raw_result, validated_result)
        for raw_result, validated_result in zip(
            results,
            validated_results,
            strict=True,
        )
        if validated_result.status == "failed"
    ]
    failed_results = [raw_result for raw_result, _ in failed_pairs]
    if not failed_results:
        raise HTTPException(
            status_code=409,
            detail="该任务没有可重试的失败行。",
        )
    if int(task.failed or 0) != len(failed_results):
        raise HTTPException(
            status_code=409,
            detail="任务失败计数与逐行结果不一致，无法安全重试。",
        )
    non_retryable = [
        result for result in failed_results
        if not _retryable_import_result(result)
    ]
    if non_retryable:
        rows = "、".join(
            str(result.get("row") or "?")
            for result in non_retryable[:10]
        )
        raise HTTPException(
            status_code=409,
            detail=f"失败行包含数据或业务校验错误，不能自动重试：{rows}",
        )

    retry_rows = sorted(
        result.row
        for _, result in failed_pairs
    )
    categories = db.query(Category).order_by(
        Category.level,
        Category.sort_order,
    ).all()
    try:
        parser = (
            parse_knowledge_update_workbook
            if task.import_type == "knowledge_update"
            else parse_knowledge_workbook
        )
        workbook_rows = parser(file_content, categories)
    except KnowledgeExcelError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"原始 Excel 已无法重新解析，不能安全重试：{exc}",
        ) from exc
    if len(workbook_rows) != int(task.total_rows or 0):
        raise HTTPException(
            status_code=409,
            detail="原始 Excel 行数与任务记录不一致，无法安全重试。",
        )
    available_row_numbers = {
        int(row.row_number)
        for row in workbook_rows
    }
    missing_retry_rows = sorted(
        set(retry_rows) - available_row_numbers
    )
    if missing_retry_rows:
        raise HTTPException(
            status_code=409,
            detail=(
                "原始 Excel 缺少待重试行，无法安全重试："
                + "、".join(str(row) for row in missing_retry_rows[:20])
            ),
        )

    now = datetime.utcnow()
    remaining_pairs = [
        (raw_result, validated_result)
        for raw_result, validated_result in zip(
            results,
            validated_results,
            strict=True,
        )
        if validated_result.status != "failed"
    ]
    task.results = [
        raw_result
        for raw_result, _ in remaining_pairs
    ]
    task.retry_rows = retry_rows
    task.processed_rows = len(remaining_pairs)
    task.imported = sum(
        result.status in {
            "imported",
            "review_pending",
            "review_required",
        }
        for _, result in remaining_pairs
    )
    task.review_required = sum(
        result.status == "review_required"
        for _, result in remaining_pairs
    )
    task.pending_review = sum(
        result.status == "review_pending"
        for _, result in remaining_pairs
    )
    task.deprecated = sum(
        result.status == "deprecated"
        for _, result in remaining_pairs
    )
    task.created = sum(
        result.operation == "created"
        for _, result in remaining_pairs
    )
    task.updated = sum(
        result.operation == "updated"
        for _, result in remaining_pairs
    )
    task.unchanged = sum(
        result.operation == "unchanged"
        for _, result in remaining_pairs
    )
    task.failed = 0
    task.status = "queued"
    task.attempt_count = 0
    task.next_attempt_at = now
    task.lease_expires_at = None
    task.started_at = None
    task.completed_at = None
    task.error_message = ""
    task.updated_at = now
    db.commit()
    db.refresh(task)
    return _to_import_task_response(task)


def _task_lease_expiry(now: datetime) -> datetime:
    # One CPU embedding request may legitimately occupy the worker until the
    # import-specific timeout. Keep the lease alive beyond that request even
    # when an older deployment still configures the previous 120-second lease.
    # The auto provider may try both protocol variants before returning.
    provider_attempts = (
        2
        if settings.EMBEDDING_PROVIDER.strip().lower() == "auto"
        else 1
    )
    lease_seconds = max(
        30.0,
        float(settings.KNOWLEDGE_IMPORT_LEASE_SECONDS),
        (
            float(settings.KNOWLEDGE_IMPORT_EMBEDDING_TIMEOUT_SECONDS)
            * provider_attempts
            + 60.0
        ),
    )
    return now + timedelta(
        seconds=lease_seconds
    )


def _append_import_task_result(
    task: KnowledgeImportTask,
    result: ExcelImportRowResult,
    *,
    now: datetime,
) -> None:
    results = list(task.results or [])
    results.append(result.model_dump(mode="json"))
    task.results = results
    task.retry_rows = [
        int(row_number)
        for row_number in (task.retry_rows or [])
        if int(row_number) != result.row
    ]
    task.processed_rows = (task.processed_rows or 0) + 1
    if result.status in {"imported", "review_pending", "review_required"}:
        task.imported = (task.imported or 0) + 1
    if result.status == "review_required":
        task.review_required = (task.review_required or 0) + 1
    if result.status == "review_pending":
        task.pending_review = (task.pending_review or 0) + 1
    if result.status == "deprecated":
        task.deprecated = (task.deprecated or 0) + 1
    if result.status == "failed":
        task.failed = (task.failed or 0) + 1
    if result.operation == "created":
        task.created = (task.created or 0) + 1
    if result.operation == "updated":
        task.updated = (task.updated or 0) + 1
    if result.operation == "unchanged":
        task.unchanged = (task.unchanged or 0) + 1
    task.lease_expires_at = _task_lease_expiry(now)
    task.updated_at = now


def _excel_row_failure_result(row, exc: Exception) -> ExcelImportRowResult:
    if isinstance(exc, EmbeddingServiceUnavailable):
        return ExcelImportRowResult(
            row=row.row_number,
            title=row.title,
            status="failed",
            knowledge_id=getattr(row, "knowledge_id", None) or None,
            error_code=(
                "EMBEDDING_UNAVAILABLE"
                if exc.retryable
                else "EMBEDDING_REJECTED"
            ),
            error_message=str(exc),
        )
    if isinstance(exc, HTTPException):
        detail = exc.detail
        error_code = "IMPORT_REJECTED"
        if isinstance(detail, dict):
            error_code = str(detail.get("code") or error_code)
            error_message = str(detail.get("message") or detail)
        else:
            error_message = str(detail)
        return ExcelImportRowResult(
            row=row.row_number,
            title=row.title,
            status="failed",
            knowledge_id=getattr(row, "knowledge_id", None) or None,
            error_code=error_code,
            error_message=error_message,
            deduplication=(
                detail.get("deduplication")
                if isinstance(detail, dict)
                else None
            ),
        )
    if isinstance(exc, IntegrityError):
        logger.exception(
            "Excel knowledge import hit a database constraint at row %s",
            row.row_number,
        )
        return ExcelImportRowResult(
            row=row.row_number,
            title=row.title,
            status="failed",
            knowledge_id=getattr(row, "knowledge_id", None) or None,
            error_code="INVALID_ROW",
            error_message="数据校验失败，请检查分类和字段格式。",
        )
    if isinstance(exc, SourceKnowledgeMatchError):
        return ExcelImportRowResult(
            row=row.row_number,
            title=row.title,
            status="failed",
            knowledge_id=getattr(row, "knowledge_id", None) or None,
            error_code=exc.code,
            error_message=str(exc),
        )
    if isinstance(exc, ValueError):
        return ExcelImportRowResult(
            row=row.row_number,
            title=row.title,
            status="failed",
            knowledge_id=getattr(row, "knowledge_id", None) or None,
            error_code="INVALID_ROW",
            error_message=str(exc),
        )
    logger.exception("Excel knowledge import failed at row %s", row.row_number)
    return ExcelImportRowResult(
        row=row.row_number,
        title=row.title,
        status="failed",
        knowledge_id=getattr(row, "knowledge_id", None) or None,
        error_code="IMPORT_FAILED",
        error_message="导入失败，请检查服务日志。",
    )


def _excel_row_body(row) -> KnowledgeCreate:
    return KnowledgeCreate(
        title=row.title,
        subtitles=row.subtitles or [],
        content=row.content,
        knowledge_origin=row.knowledge_origin,
        business_type=row.business_type,
        category_id=row.category_id,
        applicable_scenes=row.applicable_scenes or [],
        applicable_categories=row.applicable_categories or [],
        applicable_brands=row.applicable_brands or [],
        applicable_models=row.applicable_models or [],
        related_standard_items=row.related_standard_items or [],
        source_topic_key=row.source_topic_key or None,
        source_record_id=row.source_record_id or None,
        source_knowledge_key=row.source_knowledge_key or None,
        source_fields=row.source_fields,
    )


def _canonicalize_excel_rows_applicability(rows: list, cache: dict) -> None:
    """用同一缓存快照规范化一次任务内的全部有效行。"""
    canonicalizers = {}
    for row in rows:
        if not row.is_valid or row.source_status == DEPRECATED_SOURCE_STATUS:
            continue
        canonicalizer = canonicalizers.get(row.business_type)
        if canonicalizer is None:
            canonicalizer = build_applicability_canonicalizer(
                cache,
                row.business_type,
            )
            canonicalizers[row.business_type] = canonicalizer
        applicability = canonicalizer.canonicalize(
            category_values=row.applicable_categories,
            brand_values=row.applicable_brands,
            model_values=row.applicable_models,
        )
        row.applicable_categories = applicability["categories"]
        row.applicable_brands = applicability["brands"]
        row.applicable_models = applicability["models"]


def _build_import_embedding_plan(row) -> _ImportEmbeddingPlan:
    body = _excel_row_body(row)
    normalized_content = _normalize_content(body.content)
    dedup_texts = build_dedup_documents(body.title, normalized_content)
    search_documents = (
        build_search_documents_for_fields(
            body.title,
            body.subtitles or [],
            normalized_content,
        )
        if row.source_status == IMPORTABLE_SOURCE_STATUS
        else []
    )
    return _ImportEmbeddingPlan(
        row_number=row.row_number,
        dedup_texts=dedup_texts,
        search_documents=search_documents,
    )


def _store_import_embedding_vectors(
    plan: _ImportEmbeddingPlan,
    vectors: list[list[float]],
) -> _ImportEmbeddingBundle:
    expected_count = len(plan.texts)
    if len(vectors) != expected_count:
        raise ValueError(
            "Embedding result count does not match the import row plan."
        )
    search_vectors: dict[tuple[str, int, str], list[float]] = {}
    for (kind, index, text), vector in zip(
        plan.search_documents,
        vectors[3:],
    ):
        search_vectors[(kind, index, content_hash_for_text(text))] = vector
    return _ImportEmbeddingBundle(
        dedup_vectors=(
            vectors[0],
            vectors[1],
            vectors[2],
        ),
        search_vectors=search_vectors,
    )


def _import_embedding_batches(
    rows: list,
) -> list[list[tuple[object, _ImportEmbeddingPlan | None]]]:
    max_rows = max(1, settings.KNOWLEDGE_IMPORT_EMBEDDING_BATCH_ROWS)
    max_chars = max(settings.EMBEDDING_MAX_BATCH_CHARS, 1)
    batches: list[list[tuple[object, _ImportEmbeddingPlan | None]]] = []
    current: list[tuple[object, _ImportEmbeddingPlan | None]] = []
    current_chars = 0
    for row in rows:
        if not row.is_valid or row.source_status == DEPRECATED_SOURCE_STATUS:
            if current:
                batches.append(current)
                current = []
                current_chars = 0
            batches.append([(row, None)])
            continue
        try:
            plan = _build_import_embedding_plan(row)
        except Exception:
            if current:
                batches.append(current)
                current = []
                current_chars = 0
            batches.append([(row, None)])
            continue
        plan_chars = plan.character_count
        if current and (
            len(current) >= max_rows
            or current_chars + plan_chars > max_chars
        ):
            batches.append(current)
            current = []
            current_chars = 0
        current.append((row, plan))
        current_chars += plan_chars
    if current:
        batches.append(current)
    return batches


def _precompute_import_embeddings(
    rows: list,
    *,
    on_batch_complete: Callable[[int, int], None] | None = None,
) -> dict[int, _ImportEmbeddingBundle]:
    def embed_with_progress(texts: list[str]) -> list[list[float]]:
        if on_batch_complete is None:
            return embed_texts(
                texts,
                timeout_seconds=(
                    settings.KNOWLEDGE_IMPORT_EMBEDDING_TIMEOUT_SECONDS
                ),
            )
        return embed_texts(
            texts,
            on_batch_complete=on_batch_complete,
            timeout_seconds=(
                settings.KNOWLEDGE_IMPORT_EMBEDDING_TIMEOUT_SECONDS
            ),
        )

    bundles: dict[int, _ImportEmbeddingBundle] = {}
    for batch in _import_embedding_batches(rows):
        valid_plans = [
            (row, plan)
            for row, plan in batch
            if plan is not None and plan.dedup_texts[0]
        ]
        if not valid_plans:
            continue

        flat_texts: list[str] = []
        for _, plan in valid_plans:
            flat_texts.extend(plan.texts)
        try:
            flat_vectors = embed_with_progress(flat_texts)
            offset = 0
            for row, plan in valid_plans:
                count = len(plan.texts)
                bundles[row.row_number] = _store_import_embedding_vectors(
                    plan,
                    flat_vectors[offset : offset + count],
                )
                offset += count
        except _ImportTaskLeaseLost:
            raise
        except Exception as batch_exc:
            if (
                isinstance(batch_exc, EmbeddingServiceUnavailable)
                and batch_exc.retryable
            ):
                raise
            # A long document can make a combined request fail. Retry rows
            # individually so one bad row does not fail the whole task.
            for row, plan in valid_plans:
                try:
                    bundles[row.row_number] = _store_import_embedding_vectors(
                        plan,
                        embed_with_progress(plan.texts),
                    )
                except Exception as exc:
                    if isinstance(exc, _ImportTaskLeaseLost):
                        raise
                    if (
                        isinstance(exc, EmbeddingServiceUnavailable)
                        and exc.retryable
                    ):
                        raise
                    bundles[row.row_number] = _ImportEmbeddingBundle(error=exc)
    return bundles


def _process_excel_import_row(
    db: Session,
    row,
    current_user: User,
    *,
    embedding_bundle: _ImportEmbeddingBundle | None = None,
) -> ExcelImportRowResult:
    embedding_bundle = embedding_bundle or _ImportEmbeddingBundle()
    if not row.is_valid:
        return ExcelImportRowResult(
            row=row.row_number,
            title=row.title,
            status="failed",
            error_code=row.error_code,
            error_message=row.error_message,
        )

    if row.source_status == DEPRECATED_SOURCE_STATUS:
        item = _find_source_knowledge(db, row)
        before_data = _knowledge_snapshot(item)
        changed_fields = _bind_source_identifiers(item, row)
        if item.status != KnowledgeStatus.DEPRECATED:
            item.status = KnowledgeStatus.DEPRECATED
            changed_fields.append("status")
        item.updated_by = current_user.username
        item.updated_at = datetime.utcnow()
        after_data = _knowledge_snapshot(item)
        if changed_fields:
            db.add(
                KnowledgeChangeLog(
                    id=f"kcl-{uuid.uuid4().hex[:12]}",
                    knowledge_id=item.id,
                    changed_by=current_user.username,
                    changed_fields=changed_fields,
                    before_data=before_data,
                    after_data=after_data,
                )
            )
        return ExcelImportRowResult(
            row=row.row_number,
            title=row.title,
            status="deprecated",
            knowledge_id=item.id,
            error_message=(
                "原知识已是废弃状态。"
                if not changed_fields
                else "已按来源标识同步为废弃状态。"
            ),
        )

    if embedding_bundle.error is not None:
        if isinstance(embedding_bundle.error, EmbeddingServiceUnavailable):
            raise embedding_bundle.error
        raise embedding_bundle.error

    body = _excel_row_body(row)
    item = _create_knowledge_item(
        body,
        db,
        current_user,
        source="excel",
        allow_duplicate_review=True,
        embedding_vectors=embedding_bundle.dedup_vectors,
        search_embedding_vectors=embedding_bundle.search_vectors,
        ensure_search_index=False,
    )
    _auto_publish_approved_source_excel(
        item,
        source_status=row.source_status,
        current_user=current_user,
    )
    if item.status == KnowledgeStatus.PUBLISHED:
        ensure_search_embeddings(
            db,
            item,
            precomputed_vectors=embedding_bundle.search_vectors,
        )
    deduplication = item.deduplication_metadata or {}
    is_review_required = deduplication.get("action") == "review_duplicate"
    is_pending_review = item.status == KnowledgeStatus.REVIEW
    return ExcelImportRowResult(
        row=row.row_number,
        title=row.title,
        status=(
            "review_required"
            if is_review_required
            else "review_pending"
            if is_pending_review
            else "imported"
        ),
        knowledge_id=item.id,
        error_code=(
            "DUPLICATE_REVIEW_REQUIRED"
            if is_review_required
            else None
        ),
        error_message=(
            "已进入知识待发布审核，请确认是否与命中知识重复。"
            if is_review_required
            else None
        ),
        deduplication=deduplication if is_review_required else None,
    )


_UPDATE_SNAPSHOT_TO_EXCEL_FIELD = {
    "title": "title",
    "subtitles": "subtitles",
    "content": "content",
    "knowledge_origin": "knowledge_origin",
    "business_type": "business_type",
    "category_id": "category",
    "applicable_scenes": "scenes",
    "applicable_categories": "applicable_categories",
    "applicable_brands": "brands",
    "applicable_models": "models",
    "related_standard_items": "related_standard_items",
}


def _source_fields_after_excel_update(
    item: Knowledge,
    row,
    changed_fields: list[str],
) -> dict:
    """同步已有追溯字段的对应值，不新增或覆盖系统字段。"""

    source_fields = deepcopy(
        item.source_fields
        if isinstance(item.source_fields, dict)
        else {}
    )
    for snapshot_field in changed_fields:
        excel_field = _UPDATE_SNAPSHOT_TO_EXCEL_FIELD.get(snapshot_field)
        if not excel_field:
            continue
        aliases = HEADER_ALIASES.get(excel_field, set())
        raw_value = next(
            (
                row.source_fields[alias]
                for alias in aliases
                if alias in row.source_fields
            ),
            None,
        )
        if raw_value is None:
            continue
        for alias in aliases:
            if alias in source_fields:
                source_fields[alias] = raw_value

    applicability_fields = {
        "applicable_scenes",
        "applicable_categories",
        "applicable_brands",
        "applicable_models",
    }
    if (
        applicability_fields.intersection(changed_fields)
        and "scope" not in row.provided_fields
    ):
        for alias in HEADER_ALIASES.get("scope", set()):
            source_fields.pop(alias, None)
    return source_fields


def _process_excel_update_row(
    db: Session,
    row,
    current_user: User,
) -> ExcelImportRowResult:
    if not row.is_valid:
        return ExcelImportRowResult(
            row=row.row_number,
            title=row.title,
            status="failed",
            knowledge_id=row.knowledge_id or None,
            error_code=row.error_code,
            error_message=row.error_message,
        )

    item = (
        db.query(Knowledge)
        .filter(Knowledge.id == row.knowledge_id)
        .with_for_update()
        .first()
    )
    if not item:
        return ExcelImportRowResult(
            row=row.row_number,
            title=row.title,
            status="failed",
            knowledge_id=row.knowledge_id,
            error_code="KNOWLEDGE_ID_NOT_FOUND",
            error_message=(
                f"未找到知识ID“{row.knowledge_id}”，该行不会新增知识。"
            ),
        )
    if item.knowledge_origin == "model_configuration":
        return ExcelImportRowResult(
            row=row.row_number,
            title=row.title,
            status="failed",
            knowledge_id=item.id,
            error_code="KNOWLEDGE_ORIGIN_MANAGED",
            error_message=(
                "机型配置信息由专用 Excel 同步维护，"
                "不能通过知识批量修改覆盖。"
            ),
        )
    if not _can_edit_knowledge(item, current_user):
        return ExcelImportRowResult(
            row=row.row_number,
            title=row.title,
            status="failed",
            knowledge_id=item.id,
            error_code="KNOWLEDGE_UPDATE_FORBIDDEN",
            error_message="当前账号无权修改该状态下的知识。",
        )
    if item.media:
        return ExcelImportRowResult(
            row=row.row_number,
            title=row.title,
            status="failed",
            knowledge_id=item.id,
            error_code="LOCAL_MEDIA_BATCH_UPDATE_UNSUPPORTED",
            error_message=(
                "该知识包含本地上传的图片或视频，"
                "Excel 无法安全回填媒体，请在页面中单条编辑。"
            ),
        )

    provided_fields = set(row.provided_fields or set())
    next_values = {
        "title": row.title,
        "knowledge_origin": row.knowledge_origin,
        "business_type": row.business_type,
        "category_id": row.category_id,
        "content": _normalize_content(row.content),
    }
    optional_values = {
        "subtitles": row.subtitles or [],
        "applicable_scenes": row.applicable_scenes or [],
        "applicable_categories": row.applicable_categories or [],
        "applicable_brands": row.applicable_brands or [],
        "applicable_models": row.applicable_models or [],
        "related_standard_items": row.related_standard_items or [],
    }
    optional_columns = {
        "subtitles": {"subtitles"},
        "applicable_scenes": {"scenes", "scope"},
        "applicable_categories": {"applicable_categories"},
        "applicable_brands": {"brands"},
        "applicable_models": {"models"},
        "related_standard_items": {"related_standard_items"},
    }
    for field, columns in optional_columns.items():
        if columns.intersection(provided_fields):
            next_values[field] = optional_values[field]

    _require_manual_applicable_category(
        source=item.source,
        category_id=next_values["category_id"],
        applicable_categories=next_values.get(
            "applicable_categories",
            item.applicable_categories,
        ),
    )
    _validate_business_applicable_categories(
        business_type=next_values["business_type"],
        applicable_categories=next_values.get(
            "applicable_categories",
            item.applicable_categories,
        ),
    )

    before_data = _knowledge_snapshot(item)
    for field, value in next_values.items():
        setattr(item, field, value)

    core_after_data = _knowledge_snapshot(item)
    core_changed_fields = [
        field
        for field, before_value in before_data.items()
        if field != "source_fields"
        and before_value != core_after_data.get(field)
    ]
    if not core_changed_fields:
        return ExcelImportRowResult(
            row=row.row_number,
            title=row.title,
            status="imported",
            knowledge_id=item.id,
            operation="unchanged",
        )

    item.source_fields = _source_fields_after_excel_update(
        item,
        row,
        core_changed_fields,
    )
    after_data = _knowledge_snapshot(item)
    changed_at = datetime.utcnow()
    item.updated_by = current_user.username
    item.updated_at = changed_at
    change_log = _change_log_from_snapshots(
        item,
        changed_by=current_user.username,
        before_data=before_data,
        after_data=after_data,
        created_at=changed_at,
    )
    if change_log is not None:
        db.add(change_log)

    if {"title", "subtitles", "content"}.intersection(core_changed_fields):
        ensure_embedding(db, item)
        ensure_search_embeddings(db, item)

    return ExcelImportRowResult(
        row=row.row_number,
        title=row.title,
        status="imported",
        knowledge_id=item.id,
        operation="updated",
    )


def _mark_import_task_failed(
    task: KnowledgeImportTask,
    message: str,
    *,
    now: datetime,
) -> None:
    task.status = "failed"
    task.error_message = message[:2000]
    task.lease_expires_at = None
    task.completed_at = now
    task.updated_at = now


def _import_retry_delay_seconds(attempt_count: int) -> int:
    base_seconds = max(
        1,
        int(settings.KNOWLEDGE_IMPORT_RETRY_BASE_SECONDS),
    )
    max_seconds = max(
        base_seconds,
        int(settings.KNOWLEDGE_IMPORT_RETRY_MAX_SECONDS),
    )
    exponent = max(0, int(attempt_count) - 1)
    return min(max_seconds, base_seconds * (2 ** min(exponent, 20)))


def _mark_import_task_retry(
    task: KnowledgeImportTask,
    message: str,
    *,
    now: datetime,
) -> bool:
    max_attempts = max(1, int(settings.KNOWLEDGE_IMPORT_MAX_ATTEMPTS))
    attempt_count = int(task.attempt_count or 0)
    if attempt_count >= max_attempts:
        _mark_import_task_failed(
            task,
            (
                f"后台处理达到最大尝试次数（{attempt_count}/{max_attempts}）："
                f"{message}"
            ),
            now=now,
        )
        return False

    retry_delay = _import_retry_delay_seconds(attempt_count)
    task.status = "queued"
    task.error_message = (
        f"后台处理暂时失败，将在 {retry_delay} 秒后自动重试"
        f"（{attempt_count}/{max_attempts}）：{message}"
    )[:2000]
    task.lease_expires_at = None
    task.next_attempt_at = now + timedelta(seconds=retry_delay)
    task.completed_at = None
    task.updated_at = now
    return True


def _is_retryable_import_exception(exc: Exception) -> bool:
    if isinstance(exc, EmbeddingServiceUnavailable):
        return exc.retryable
    return (
        isinstance(exc, _ImportTaskRetryableError)
        or (
            isinstance(exc, HTTPException)
            and exc.status_code == 503
        )
    )


def _retryable_import_exception(exc: Exception) -> _ImportTaskRetryableError:
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            message = str(detail.get("message") or detail)
        else:
            message = str(detail)
    else:
        message = str(exc)
    return _ImportTaskRetryableError(
        message or "Embedding 服务暂时不可用。"
    )


def _lock_import_task_attempt(
    db: Session,
    task_id: str,
    claimed_attempt: int,
) -> KnowledgeImportTask | None:
    """Reload and lock the claimed task before mutating its lifecycle state."""

    return (
        db.query(KnowledgeImportTask)
        .filter(
            KnowledgeImportTask.id == task_id,
            KnowledgeImportTask.attempt_count == claimed_attempt,
        )
        .execution_options(populate_existing=True)
        .with_for_update()
        .first()
    )


def _owns_import_task_attempt(
    task: KnowledgeImportTask | None,
    claimed_attempt: int,
) -> bool:
    return bool(
        task
        and task.status == "running"
        and int(task.attempt_count or 0) == claimed_attempt
    )


def _process_model_configuration_import_task(
    db: Session,
    task_id: str,
    claimed_attempt: int,
) -> None:
    task = _lock_import_task_attempt(
        db,
        task_id,
        claimed_attempt,
    )
    if not _owns_import_task_attempt(task, claimed_attempt):
        return

    try:
        workbook = parse_model_configuration_workbook(
            bytes(task.file_content or b"")
        )
    except KnowledgeExcelError as exc:
        _mark_import_task_failed(
            task,
            str(exc),
            now=datetime.utcnow(),
        )
        db.commit()
        return

    if task.total_rows and task.total_rows != len(workbook.records):
        _mark_import_task_failed(
            task,
            "机型配置文件解析结果发生变化，任务已停止以避免重复写入。",
            now=datetime.utcnow(),
        )
        db.commit()
        return
    if int(task.processed_rows or 0) or list(task.results or []):
        _mark_import_task_failed(
            task,
            "机型配置整批任务存在非原子历史进度，已停止以避免部分覆盖。",
            now=datetime.utcnow(),
        )
        db.commit()
        return

    task.total_rows = len(workbook.records)
    task.error_message = ""
    task.lease_expires_at = _task_lease_expiry(datetime.utcnow())
    task.updated_at = datetime.utcnow()
    db.commit()

    task = _lock_import_task_attempt(
        db,
        task_id,
        claimed_attempt,
    )
    if not _owns_import_task_attempt(task, claimed_attempt):
        return
    # 机型配置必须整批原子提交，因此从同步开始到完成始终持有任务行锁。
    # 此阶段取消请求会等待事务结束；调用端只应向 queued 任务提供取消入口。
    try:
        sync_result = sync_model_configurations(
            db,
            workbook.records,
            actor=task.created_by,
        )
        if len(sync_result.items) != len(workbook.records):
            raise RuntimeError(
                "机型配置同步结果数量与工作簿记录数不一致。"
            )
        if (
            sync_result.total != len(workbook.records)
            or (
                sync_result.created
                + sync_result.updated
                + sync_result.unchanged
            )
            != sync_result.total
        ):
            raise RuntimeError("机型配置同步汇总数量不一致。")

        results: list[dict] = []
        for row_number, record, item_result in zip(
            workbook.row_numbers,
            workbook.records,
            sync_result.items,
            strict=True,
        ):
            if item_result.source_record_id != record.source_record_id:
                raise RuntimeError(
                    "机型配置同步结果顺序与工作簿记录不一致。"
                )
            results.append(
                ExcelImportRowResult(
                    row=row_number,
                    title=record.title,
                    status="imported",
                    knowledge_id=item_result.knowledge_id,
                    operation=item_result.operation,
                ).model_dump(mode="json")
            )

        completed_at = datetime.utcnow()
        task.results = results
        task.retry_rows = []
        task.processed_rows = sync_result.total
        task.imported = sync_result.total
        task.review_required = 0
        task.pending_review = 0
        task.deprecated = 0
        task.failed = 0
        task.created = sync_result.created
        task.updated = sync_result.updated
        task.unchanged = sync_result.unchanged
        task.status = "completed"
        task.error_message = ""
        task.lease_expires_at = None
        task.completed_at = completed_at
        task.updated_at = completed_at
        db.commit()
    except Exception as exc:
        db.rollback()
        task = _lock_import_task_attempt(
            db,
            task_id,
            claimed_attempt,
        )
        if not _owns_import_task_attempt(task, claimed_attempt):
            return
        task.results = []
        task.retry_rows = []
        task.processed_rows = int(task.total_rows or 0)
        task.imported = 0
        task.review_required = 0
        task.pending_review = 0
        task.deprecated = 0
        task.failed = int(task.total_rows or 0)
        task.created = 0
        task.updated = 0
        task.unchanged = 0
        if isinstance(exc, ModelConfigurationSyncError):
            row_by_source_knowledge_key = {
                record.source_knowledge_key: row_number
                for row_number, record in zip(
                    workbook.row_numbers,
                    workbook.records,
                    strict=True,
                )
            }
            excel_row = row_by_source_knowledge_key.get(
                exc.source_knowledge_key or ""
            )
            row_prefix = f"Excel 第 {excel_row} 行，" if excel_row else ""
            message = f"{row_prefix}{exc.code}：{exc}"
        elif isinstance(exc, IntegrityError):
            message = (
                "数据库唯一键冲突，请检查品类/品牌/型号ID组合。"
            )
        else:
            logger.exception(
                "Model configuration import task %s failed.",
                task_id,
            )
            message = "机型配置信息整批同步失败，请检查服务日志。"
        _mark_import_task_failed(
            task,
            f"机型配置信息整批导入失败，全部数据已回滚：{message}",
            now=datetime.utcnow(),
        )
        db.commit()


def process_knowledge_import_task(
    task_id: str,
    *,
    session_factory=SessionLocal,
) -> None:
    """Process a persisted task from the first uncommitted Excel row onward."""

    db = session_factory()
    claimed_attempt: int | None = None

    def owns_import_task(candidate: KnowledgeImportTask | None) -> bool:
        return bool(
            candidate
            and claimed_attempt is not None
            and candidate.status == "running"
            and int(candidate.attempt_count or 0) == claimed_attempt
        )

    try:
        task = db.query(KnowledgeImportTask).filter(
            KnowledgeImportTask.id == task_id
        ).first()
        if not task or task.status != "running":
            return
        claimed_attempt = int(task.attempt_count or 0)

        if task.import_type == "model_configuration":
            _process_model_configuration_import_task(
                db,
                task_id,
                claimed_attempt,
            )
            return

        is_knowledge_update = task.import_type == "knowledge_update"
        categories = db.query(Category).order_by(
            Category.level,
            Category.sort_order,
        ).all()
        try:
            parser = (
                parse_knowledge_update_workbook
                if is_knowledge_update
                else parse_knowledge_workbook
            )
            rows = parser(task.file_content, categories)
            _canonicalize_excel_rows_applicability(
                rows,
                cached_manhattan_options_snapshot(),
            )
            invalid_rows = _validate_excel_row_applicability(rows)
            if invalid_rows:
                raise KnowledgeExcelError(
                    "Excel 全表校验失败：后台校验发现数据不完整，整批未写入。",
                    issues=[
                        _excel_validation_issue_from_row(row)
                        for row in invalid_rows
                    ],
                )
        except KnowledgeExcelError as exc:
            current_task = _lock_import_task_attempt(
                db,
                task_id,
                claimed_attempt,
            )
            if not owns_import_task(current_task):
                return
            _mark_import_task_failed(current_task, str(exc), now=datetime.utcnow())
            db.commit()
            return

        current_task = _lock_import_task_attempt(
            db,
            task_id,
            claimed_attempt,
        )
        if not owns_import_task(current_task):
            return
        task = current_task
        if task.total_rows and task.total_rows != len(rows):
            _mark_import_task_failed(
                task,
                "导入文件解析结果发生变化，任务已停止以避免重复写入。",
                now=datetime.utcnow(),
            )
            db.commit()
            return
        if task.processed_rows > len(rows):
            _mark_import_task_failed(
                task,
                "导入进度超出文件行数，任务已停止以避免重复写入。",
                now=datetime.utcnow(),
            )
            db.commit()
            return

        task.total_rows = len(rows)
        task.error_message = ""
        task.lease_expires_at = _task_lease_expiry(datetime.utcnow())
        db.commit()

        if is_knowledge_update:
            background_user = (
                db.query(User)
                .filter(
                    User.username == task.created_by,
                    User.is_active.is_(True),
                )
                .first()
            )
            if (
                background_user is None
                or not has_permission(
                    background_user,
                    "knowledge:edit_published",
                )
            ):
                task = _lock_import_task_attempt(
                    db,
                    task_id,
                    claimed_attempt,
                )
                if not owns_import_task(task):
                    return
                _mark_import_task_failed(
                    task,
                    "任务创建人不存在、已停用或已失去批量修改权限，任务未继续执行。",
                    now=datetime.utcnow(),
                )
                db.commit()
                return
        else:
            background_user = SimpleNamespace(username=task.created_by)

        def renew_import_task_lease(_processed: int, _total: int) -> None:
            current_task = _lock_import_task_attempt(
                db,
                task_id,
                claimed_attempt,
            )
            if not owns_import_task(current_task):
                raise _ImportTaskLeaseLost(
                    f"Import task {task_id} is no longer running."
                )
            now = datetime.utcnow()
            current_task.lease_expires_at = _task_lease_expiry(now)
            current_task.updated_at = now
            db.commit()

        retry_row_numbers = {
            int(row_number)
            for row_number in (task.retry_rows or [])
        }
        if retry_row_numbers:
            available_row_numbers = {
                int(row.row_number)
                for row in rows
            }
            missing_retry_rows = sorted(
                retry_row_numbers - available_row_numbers
            )
            if missing_retry_rows:
                task = _lock_import_task_attempt(
                    db,
                    task_id,
                    claimed_attempt,
                )
                if not owns_import_task(task):
                    return
                _mark_import_task_failed(
                    task,
                    (
                        "原始 Excel 中缺少待重试行，任务已停止："
                        + "、".join(str(row) for row in missing_retry_rows[:20])
                    ),
                    now=datetime.utcnow(),
                )
                db.commit()
                return
            remaining_rows = [
                row
                for row in rows
                if int(row.row_number) in retry_row_numbers
            ]
        else:
            remaining_rows = rows[task.processed_rows:]
        row_batches = (
            [[(row, None)] for row in remaining_rows]
            if is_knowledge_update
            else _import_embedding_batches(remaining_rows)
        )
        for row_batch in row_batches:
            task = _lock_import_task_attempt(
                db,
                task_id,
                claimed_attempt,
            )
            if not owns_import_task(task):
                return
            task.lease_expires_at = _task_lease_expiry(datetime.utcnow())
            task.updated_at = datetime.utcnow()
            db.commit()

            batch_rows = [row for row, _ in row_batch]
            bundles = (
                {}
                if is_knowledge_update
                else _precompute_import_embeddings(
                    batch_rows,
                    on_batch_complete=renew_import_task_lease,
                )
            )

            task = _lock_import_task_attempt(
                db,
                task_id,
                claimed_attempt,
            )
            if not owns_import_task(task):
                return
            task.lease_expires_at = _task_lease_expiry(datetime.utcnow())
            task.updated_at = datetime.utcnow()
            db.commit()
            for row in batch_rows:
                task = _lock_import_task_attempt(
                    db,
                    task_id,
                    claimed_attempt,
                )
                if not owns_import_task(task):
                    return
                try:
                    if is_knowledge_update:
                        result = _process_excel_update_row(
                            db,
                            row,
                            background_user,
                        )
                    else:
                        bundle = bundles.get(row.row_number)
                        if (
                            bundle is None
                            or (
                                bundle.error is not None
                                and not isinstance(
                                    bundle.error,
                                    EmbeddingServiceUnavailable,
                                )
                            )
                        ):
                            result = _process_excel_import_row(
                                db,
                                row,
                                background_user,
                            )
                        else:
                            result = _process_excel_import_row(
                                db,
                                row,
                                background_user,
                                embedding_bundle=bundle,
                            )
                except Exception as exc:
                    db.rollback()
                    if _is_retryable_import_exception(exc):
                        raise _retryable_import_exception(exc) from exc
                    task = _lock_import_task_attempt(
                        db,
                        task_id,
                        claimed_attempt,
                    )
                    if not owns_import_task(task):
                        return
                    result = _excel_row_failure_result(row, exc)

                _append_import_task_result(task, result, now=datetime.utcnow())
                db.commit()

        task = _lock_import_task_attempt(
            db,
            task_id,
            claimed_attempt,
        )
        if not owns_import_task(task):
            return
        task.status = "completed_with_errors" if task.failed else "completed"
        task.error_message = ""
        task.lease_expires_at = None
        task.completed_at = datetime.utcnow()
        task.updated_at = task.completed_at
        db.commit()
    except Exception as exc:
        db.rollback()
        task = (
            _lock_import_task_attempt(
                db,
                task_id,
                claimed_attempt,
            )
            if claimed_attempt is not None
            else None
        )
        can_retry = (
            task is not None
            and task.status == "running"
        )
        retry_scheduled = False
        if can_retry:
            retry_scheduled = _mark_import_task_retry(
                task,
                str(exc) or type(exc).__name__,
                now=datetime.utcnow(),
            )
            db.commit()
        if isinstance(exc, _ImportTaskLeaseLost):
            logger.info(
                "Knowledge import task %s stopped because its lease was lost.",
                task_id,
            )
        elif _is_retryable_import_exception(exc) and retry_scheduled:
            logger.warning(
                "Knowledge import task %s will retry after a transient failure: %s",
                task_id,
                exc,
            )
        elif (
            _is_retryable_import_exception(exc)
            and task is not None
            and task.status == "failed"
        ):
            logger.error(
                "Knowledge import task %s stopped after a transient failure: %s",
                task_id,
                exc,
            )
        elif _is_retryable_import_exception(exc):
            logger.info(
                "Knowledge import task %s stopped because its ownership changed.",
                task_id,
            )
        else:
            logger.exception("Knowledge import task %s crashed.", task_id)
    finally:
        db.close()


def process_next_knowledge_import_task(
    *,
    session_factory=SessionLocal,
) -> bool:
    """Claim one queued or expired task, then process it outside the claim lock."""

    db = session_factory()
    task_id = ""
    now = datetime.utcnow()
    try:
        task = (
            db.query(KnowledgeImportTask)
            .filter(
                or_(
                    (
                        (KnowledgeImportTask.status == "queued")
                        & (KnowledgeImportTask.next_attempt_at <= now)
                    ),
                    (
                        (KnowledgeImportTask.status == "running")
                        & (KnowledgeImportTask.lease_expires_at <= now)
                    ),
                )
            )
            .order_by(KnowledgeImportTask.created_at)
            .with_for_update(skip_locked=True)
            .first()
        )
        if not task:
            return False
        max_attempts = max(
            1,
            int(settings.KNOWLEDGE_IMPORT_MAX_ATTEMPTS),
        )
        if int(task.attempt_count or 0) >= max_attempts:
            _mark_import_task_failed(
                task,
                (
                    "后台任务租约已到期，且达到最大尝试次数"
                    f"（{int(task.attempt_count or 0)}/{max_attempts}）。"
                ),
                now=now,
            )
            db.commit()
            return True
        task.status = "running"
        task.attempt_count = (task.attempt_count or 0) + 1
        task.started_at = task.started_at or now
        task.lease_expires_at = _task_lease_expiry(now)
        task.updated_at = now
        task_id = task.id
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to claim a knowledge import task.")
        return False
    finally:
        db.close()

    process_knowledge_import_task(task_id, session_factory=session_factory)
    return True


def _filtered_knowledge_query(
    db: Session,
    current_user: User | None,
    *,
    _base_query=None,
    status: str | None = None,
    knowledge_origin: str | None = None,
    business_type: str | None = None,
    category_id: str | None = None,
    applicable_category_ids: list[str] | None = None,
    brand_ids: list[str] | None = None,
    model_ids: list[str] | None = None,
    keyword: str | None = None,
):
    q = _base_query if _base_query is not None else db.query(Knowledge)
    business_type_value = getattr(business_type, "value", business_type)
    if getattr(current_user, "role", None) == "visitor":
        q = q.filter(Knowledge.status == KnowledgeStatus.PUBLISHED)
    if status:
        q = q.filter(Knowledge.status == KnowledgeStatus(status))
    else:
        # “全部状态”默认隐藏已并入其他知识点的历史条目，避免同一个知识点
        # 在列表里仍以多个标题出现；切到“已废弃”仍可查看和追溯。
        merged_into = (
            Knowledge.deduplication_metadata["merge"]["merged_into"]
            .as_string()
        )
        q = q.filter(
            or_(merged_into.is_(None), merged_into == "")
        )
    if knowledge_origin:
        q = q.filter(Knowledge.knowledge_origin == knowledge_origin)
    if business_type:
        q = q.filter(Knowledge.business_type == business_type)
    if category_id:
        q = q.filter(Knowledge.category_id == category_id)
    for column, values, kind in (
        (
            Knowledge.applicable_categories,
            applicable_category_ids,
            "category",
        ),
        (Knowledge.applicable_brands, brand_ids, "brand"),
        (Knowledge.applicable_models, model_ids, "model"),
    ):
        expanded_values = _expanded_scope_filter_values(
            values,
            kind=kind,
            business_type=business_type_value,
        )
        expression = _scope_filter_expression(column, expanded_values, kind)
        if expression is not None:
            q = q.filter(expression)
    keyword = (keyword or "").strip()
    if keyword:
        keyword_pattern = f"%{keyword}%"
        q = q.filter(
            or_(
                Knowledge.title.ilike(keyword_pattern),
                _jsonb_text_match(Knowledge.subtitles, "$[*]", keyword),
                _jsonb_text_match(Knowledge.content, "$.blocks[*].value", keyword),
                _jsonb_text_match(Knowledge.related_standard_items, "$[*]", keyword),
                _jsonb_text_match(Knowledge.applicable_scenes, "$[*]", keyword),
                Knowledge.category.has(Category.name.ilike(keyword_pattern)),
            )
        )
    return q


def _has_knowledge_export_filter(
    *,
    status: str | None,
    knowledge_origin: str | None = None,
    business_type: str | None = None,
    category_id: str | None,
    applicable_category_ids: list[str] | None,
    brand_ids: list[str] | None,
    model_ids: list[str] | None,
    keyword: str | None,
) -> bool:
    """Avoid accidentally exporting the full knowledge base without a filter."""
    return bool(
        status
        or knowledge_origin
        or business_type
        or category_id
        or any(applicable_category_ids or [])
        or any(brand_ids or [])
        or any(model_ids or [])
        or (keyword or "").strip()
    )


@router.get("/export/excel", summary="导出知识库 Excel")
def export_knowledge_excel(
    status: str | None = Query(None, description="状态筛选"),
    knowledge_origin: KnowledgeOrigin | None = Query(None, description="知识来源"),
    business_type: BusinessType | None = Query(None, description="业务类型"),
    category_id: str | None = Query(None, description="分类ID"),
    applicable_category_ids: list[str] | None = Query(None, description="适用类目ID，可多选"),
    brand_ids: list[str] | None = Query(None, description="适用品牌ID，可多选"),
    model_ids: list[str] | None = Query(None, description="适用机型ID，可多选"),
    keyword: str | None = Query(
        None,
        description="主标题、副标题、正文、关联标准项、场景标签或分类名称关键词搜索",
    ),
    db: Session = Depends(get_db),
    _: User = Depends(require_permission("knowledge:view")),
    current_user: User = Depends(get_current_user),
):
    if not _has_knowledge_export_filter(
        status=status,
        knowledge_origin=knowledge_origin,
        business_type=business_type,
        category_id=category_id,
        applicable_category_ids=applicable_category_ids,
        brand_ids=brand_ids,
        model_ids=model_ids,
        keyword=keyword,
    ):
        raise HTTPException(
            status_code=422,
            detail="请至少设置一项筛选条件后再导出，避免误导出全部知识。",
        )
    query = _filtered_knowledge_query(
        db,
        current_user,
        status=status,
        knowledge_origin=knowledge_origin,
        business_type=business_type,
        category_id=category_id,
        applicable_category_ids=applicable_category_ids,
        brand_ids=brand_ids,
        model_ids=model_ids,
        keyword=keyword,
    )
    items = (
        query.options(joinedload(Knowledge.category))
        .order_by(Knowledge.id.asc())
        .all()
    )
    filename = f"知识库导出_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    return StreamingResponse(
        BytesIO(build_knowledge_export_workbook(items)),
        media_type=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        ),
        headers={
            "Content-Disposition": (
                "attachment; filename*=UTF-8''" + quote(filename)
            )
        },
    )


@router.get(
    "",
    response_model=list[KnowledgeResponse],
    responses={
        200: {
            "headers": {
                "X-Total-Count": {
                    "description": "符合当前筛选条件的知识总数",
                    "schema": {"type": "integer"},
                }
            }
        }
    },
    summary="查询知识条目列表",
    description="支持按状态、知识来源、业务类型、知识分类、适用类目、品牌和机型筛选，分页查询",
)
def list_knowledge(
    response: Response,
    status: str | None = Query(None, description="状态筛选"),
    knowledge_origin: KnowledgeOrigin | None = Query(None, description="知识来源"),
    business_type: BusinessType | None = Query(None, description="业务类型"),
    category_id: str | None = Query(None, description="分类ID"),
    applicable_category_ids: list[str] | None = Query(None, description="适用类目ID，可多选"),
    brand_ids: list[str] | None = Query(None, description="适用品牌ID，可多选"),
    model_ids: list[str] | None = Query(None, description="适用机型ID，可多选"),
    keyword: str | None = Query(
        None,
        description="主标题、副标题、正文、关联标准项、场景标签或分类名称关键词搜索",
    ),
    page: int = Query(1, ge=1, description="页码"),
    size: int = Query(20, ge=1, le=100, description="每页条数"),
    db: Session = Depends(get_db),
    _: User = Depends(require_permission("knowledge:view")),
    current_user: User = Depends(get_current_user),
):
    q = _filtered_knowledge_query(
        db,
        current_user,
        status=status,
        knowledge_origin=knowledge_origin,
        business_type=business_type,
        category_id=category_id,
        applicable_category_ids=applicable_category_ids,
        brand_ids=brand_ids,
        model_ids=model_ids,
        keyword=keyword,
    )
    response.headers["X-Total-Count"] = str(q.count())
    items = q.order_by(Knowledge.created_at.desc()).offset((page - 1) * size).limit(size).all()
    return [_to_response(i) for i in items]


@router.get(
    "/review:selection",
    response_model=KnowledgeReviewSelectionResponse,
    summary="获取全部待审核知识ID",
)
def list_review_selection(
    db: Session = Depends(get_db),
    _: User = Depends(require_permission("knowledge:approve")),
    knowledge_origin: KnowledgeOrigin | None = Query(None, description="知识来源"),
    business_type: BusinessType | None = Query(None, description="业务类型"),
    category_id: str | None = Query(None, description="分类ID"),
    applicable_category_ids: list[str] | None = Query(None, description="适用类目ID，可多选"),
    brand_ids: list[str] | None = Query(None, description="适用品牌ID，可多选"),
    model_ids: list[str] | None = Query(None, description="适用机型ID，可多选"),
    keyword: str | None = Query(None, description="知识关键词"),
):
    query = _filtered_knowledge_query(
        db,
        None,
        _base_query=db.query(Knowledge.id),
        status=KnowledgeStatus.REVIEW.value,
        knowledge_origin=knowledge_origin,
        business_type=business_type,
        category_id=category_id,
        applicable_category_ids=applicable_category_ids,
        brand_ids=brand_ids,
        model_ids=model_ids,
        keyword=keyword,
    )
    knowledge_ids = [
        item_id
        for (item_id,) in (
            query.order_by(Knowledge.created_at.desc())
            .all()
        )
    ]
    return KnowledgeReviewSelectionResponse(
        total=len(knowledge_ids),
        knowledge_ids=knowledge_ids,
    )


@router.get("/dashboard", summary="获取知识运营总览")
def get_dashboard(
    db: Session = Depends(get_db),
    _=Depends(require_permission("knowledge:view")),
    current_user: User = Depends(get_current_user),
):
    q = db.query(Knowledge)
    if current_user.role == "visitor":
        q = q.filter(Knowledge.status == KnowledgeStatus.PUBLISHED)

    counts = {
        status.value: 0
        for status in (
            KnowledgeStatus.DRAFT,
            KnowledgeStatus.REVIEW,
            KnowledgeStatus.PUBLISHED,
            KnowledgeStatus.DEPRECATED,
        )
    }
    for status, total in q.with_entities(
        Knowledge.status, func.count(Knowledge.id)
    ).group_by(Knowledge.status).all():
        counts[status.value] = total

    pending = q.filter(Knowledge.status == KnowledgeStatus.REVIEW).order_by(
        Knowledge.updated_at.asc()
    ).limit(5).all()
    recent_updates = (
        q.filter(Knowledge.status == KnowledgeStatus.PUBLISHED)
        .order_by(Knowledge.updated_at.desc())
        .limit(5)
        .all()
    )
    return {
        "counts": counts,
        "pending": [
            {
                "id": item.id,
                "title": item.title,
                "knowledge_origin": getattr(item, "knowledge_origin", "business_accumulation"),
                "status": item.status.value,
                "updated_at": item.updated_at,
                "created_by": item.created_by,
                "updated_by": item.updated_by,
            }
            for item in pending
        ],
        "recent_updates": [
            {
                "id": item.id,
                "title": item.title,
                "knowledge_origin": getattr(item, "knowledge_origin", "business_accumulation"),
                "status": item.status.value,
                "updated_at": item.updated_at,
                "created_by": item.created_by,
                "updated_by": item.updated_by,
            }
            for item in recent_updates
        ],
    }


def _knowledge_snapshot(item: Knowledge) -> dict:
    return {
        "title": item.title,
        "subtitles": deepcopy(item.subtitles or []),
        "content": deepcopy(item.content or {}),
        "knowledge_origin": getattr(item, "knowledge_origin", "business_accumulation"),
        "business_type": item.business_type,
        "category_id": item.category_id,
        "status": item.status.value,
        "applicable_scenes": deepcopy(item.applicable_scenes or []),
        "applicable_categories": deepcopy(item.applicable_categories or []),
        "applicable_brands": deepcopy(item.applicable_brands or []),
        "applicable_models": deepcopy(item.applicable_models or []),
        "related_standard_items": deepcopy(item.related_standard_items or []),
        "source_topic_key": item.source_topic_key,
        "source_record_id": item.source_record_id,
        "source_knowledge_key": item.source_knowledge_key,
        "source_fields": deepcopy(getattr(item, "source_fields", None) or {}),
    }


def _change_log_from_snapshots(
    item: Knowledge,
    *,
    changed_by: str,
    before_data: dict,
    after_data: dict,
    created_at: datetime | None = None,
) -> KnowledgeChangeLog | None:
    """根据前后快照生成仅包含实际变化字段的审计记录。"""
    ordered_fields = list(before_data)
    ordered_fields.extend(
        field for field in after_data
        if field not in before_data
    )
    changed_fields = [
        field
        for field in ordered_fields
        if before_data.get(field) != after_data.get(field)
    ]
    if not changed_fields:
        return None
    return KnowledgeChangeLog(
        id=f"kcl-{uuid.uuid4().hex[:12]}",
        knowledge_id=item.id,
        changed_by=changed_by,
        changed_fields=changed_fields,
        before_data={
            field: deepcopy(before_data.get(field))
            for field in changed_fields
        },
        after_data={
            field: deepcopy(after_data.get(field))
            for field in changed_fields
        },
        created_at=created_at or datetime.utcnow(),
    )


def _approval_change_log(
    item: Knowledge,
    *,
    reviewed_by: str,
    reviewed_at: datetime,
) -> KnowledgeChangeLog:
    """记录待审核知识成功发布的审核人、审核时间和状态变化。"""
    change_log = _change_log_from_snapshots(
        item,
        changed_by=reviewed_by,
        before_data={"status": KnowledgeStatus.REVIEW.value},
        after_data={"status": KnowledgeStatus.PUBLISHED.value},
        created_at=reviewed_at,
    )
    if change_log is None:
        raise RuntimeError("发布审核状态未发生变化，无法生成变更日志。")
    return change_log


def _can_edit_knowledge(item: Knowledge, user: User) -> bool:
    if user.role == "super_admin":
        return True
    if item.status == KnowledgeStatus.PUBLISHED:
        return has_permission(user, "knowledge:edit_published")
    if item.status == KnowledgeStatus.REVIEW:
        return (
            has_permission(user, "knowledge:edit_review_all")
            or (
                item.created_by == user.username
                and has_permission(user, "knowledge:edit_own_review")
            )
        )
    if item.status == KnowledgeStatus.DRAFT:
        return (
            item.created_by == user.username
            and has_permission(user, "knowledge:create")
        )
    return False


@router.get("/{knowledge_id}", response_model=KnowledgeResponse, summary="获取知识条目详情")
def get_knowledge(knowledge_id: str, db: Session = Depends(get_db), _=Depends(require_permission("knowledge:view")), current_user: User = Depends(get_current_user)):
    item = db.query(Knowledge).filter(Knowledge.id == knowledge_id).first()
    if not item:
        raise HTTPException(404, "知识条目不存在")
    if current_user.role == "visitor" and item.status != KnowledgeStatus.PUBLISHED:
        raise HTTPException(403, "Permission denied.")
    return _to_response(item)


@router.get(
    "/{knowledge_id}/merge-candidates",
    response_model=KnowledgeMergeCandidatesResponse,
    summary="查找可并入当前知识点的同类知识",
)
def list_merge_candidates(
    knowledge_id: str,
    keyword: str | None = Query(None, description="按标题关键词筛选"),
    limit: int = Query(30, ge=1, le=100),
    db: Session = Depends(get_db),
    _=Depends(require_permission("knowledge:merge")),
):
    primary = (
        db.query(Knowledge)
        .filter(Knowledge.id == knowledge_id)
        .first()
    )
    if not primary:
        raise HTTPException(404, "知识条目不存在")
    if getattr(primary, "knowledge_origin", "") == "model_configuration":
        raise HTTPException(422, "机型配置信息不能参与知识点整合。")
    candidates = find_merge_candidates(
        db,
        primary,
        keyword=keyword,
        limit=limit,
    )
    return {
        "primary_id": primary.id,
        "suggested_title": suggest_title([primary]),
        "items": candidates,
    }


@router.post(
    "/{knowledge_id}/merge-preview",
    response_model=KnowledgeMergePreview,
    summary="预览知识点整合结果",
)
def preview_knowledge_merge(
    knowledge_id: str,
    body: KnowledgeMergeRequest,
    db: Session = Depends(get_db),
    _=Depends(require_permission("knowledge:merge")),
):
    primary, duplicates = _merge_rows(
        db,
        knowledge_id,
        body.duplicate_ids,
    )
    try:
        validate_merge_items(primary, duplicates)
        plan = build_plan(
            primary,
            duplicates,
            title=body.title,
            subtitles=body.subtitles,
            content=body.content,
            recommended_reply=body.recommended_reply,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "KNOWLEDGE_MERGE_INVALID",
                "message": str(exc),
            },
        ) from exc
    return plan.as_dict()


@router.post(
    "/{knowledge_id}/merge",
    response_model=KnowledgeResponse,
    summary="把同类知识整合为一个知识点",
    description=(
        "主知识保留一个标题和一条推荐回复；被并入条目的标题转为副标题，"
        "正文、媒体和适用范围合并后，被并入条目废弃以便追溯。"
    ),
)
def merge_knowledge(
    knowledge_id: str,
    body: KnowledgeMergeRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:merge")),
):
    primary, duplicates = _merge_rows(
        db,
        knowledge_id,
        body.duplicate_ids,
        lock=True,
    )
    try:
        validate_merge_items(primary, duplicates)
        plan = build_plan(
            primary,
            duplicates,
            title=body.title,
            subtitles=body.subtitles,
            content=body.content,
            recommended_reply=body.recommended_reply,
        )
        _apply_consolidation_plan(
            db,
            primary,
            duplicates,
            plan,
            actor=current_user.username,
        )
        db.commit()
    except ValueError as exc:
        db.rollback()
        raise HTTPException(
            status_code=422,
            detail={
                "code": "KNOWLEDGE_MERGE_INVALID",
                "message": str(exc),
            },
        ) from exc
    except Exception:
        db.rollback()
        raise
    db.refresh(primary)
    return _to_response(primary)


@router.get("/{knowledge_id}/change-logs", summary="获取已发布知识的变更日志")
def list_change_logs(
    knowledge_id: str,
    db: Session = Depends(get_db),
    _=Depends(require_permission("knowledge:view")),
    current_user: User = Depends(get_current_user),
):
    item = db.query(Knowledge).filter(Knowledge.id == knowledge_id).first()
    if not item:
        raise HTTPException(404, "知识条目不存在")
    if current_user.role == "visitor" and item.status != KnowledgeStatus.PUBLISHED:
        raise HTTPException(403, "Permission denied.")
    logs = (
        db.query(KnowledgeChangeLog)
        .filter(KnowledgeChangeLog.knowledge_id == knowledge_id)
        .order_by(KnowledgeChangeLog.created_at.desc())
        .all()
    )
    return [
        {
            "id": log.id,
            "changed_by": log.changed_by,
            "changed_fields": log.changed_fields or [],
            "before_data": log.before_data or {},
            "after_data": log.after_data or {},
            "created_at": log.created_at,
        }
        for log in logs
    ]


@router.put(
    "/{knowledge_id}/model-configuration",
    response_model=KnowledgeResponse,
    summary="更新机型配置信息",
)
def update_model_configuration(
    knowledge_id: str,
    body: ModelConfigurationUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_permission("knowledge:edit_published")
    ),
):
    try:
        acquire_model_configuration_write_lock(db)
    except ModelConfigurationSyncError as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail={
                "code": exc.code,
                "message": str(exc),
            },
        ) from exc

    item = (
        db.query(Knowledge)
        .populate_existing()
        .filter(Knowledge.id == knowledge_id)
        .with_for_update()
        .first()
    )
    if not item:
        db.rollback()
        raise HTTPException(404, "知识条目不存在")
    if item.knowledge_origin != "model_configuration":
        db.rollback()
        raise HTTPException(
            status_code=422,
            detail={
                "code": "MODEL_CONFIGURATION_ONLY",
                "message": "只有机型配置信息可以使用此编辑接口。",
            },
        )
    source_record_id = str(item.source_record_id or "").strip()
    try:
        resolved_scope = _resolve_model_configuration_scope(
            category_id=body.category_id,
            brand_id=body.brand_id,
            model_id=body.model_id,
        )
    except HTTPException:
        db.rollback()
        raise

    source_fields = deepcopy(
        item.source_fields
        if isinstance(item.source_fields, dict)
        else {}
    )

    payload = {
        "records": [
            {
                "source_record_id": source_record_id,
                "title": body.title,
                "content": body.content,
                **resolved_scope,
                "source_fields": source_fields,
            }
        ]
    }

    try:
        records = parse_model_configuration_payload(payload)
        sync_result = sync_model_configurations(
            db,
            records,
            actor=current_user.username,
            allow_source_key_change_for=item.id,
        )
        if (
            sync_result.total != 1
            or len(sync_result.items) != 1
            or sync_result.items[0].knowledge_id != item.id
        ):
            raise ModelConfigurationSyncError(
                "MODEL_CONFIGURATION_TARGET_MISMATCH",
                "机型配置同步结果与当前知识不一致，已取消更新。",
                source_record_id=source_record_id,
            )
        db.commit()
    except ModelConfigurationSyncError as exc:
        db.rollback()
        conflict_codes = {
            "SOURCE_IDENTIFIER_AMBIGUOUS",
            "SOURCE_IDENTIFIER_CONFLICT",
            "MODEL_CONFIGURATION_TARGET_MISMATCH",
        }
        raise HTTPException(
            status_code=409 if exc.code in conflict_codes else 422,
            detail={
                "code": exc.code,
                "message": str(exc),
            },
        ) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "SOURCE_IDENTIFIER_CONFLICT",
                "message": "新的品类、品牌和型号组合已绑定其他机型配置信息。",
            },
        ) from exc
    except Exception:
        db.rollback()
        raise

    db.refresh(item)
    return _to_response(item)


@router.patch(
    "/{knowledge_id}",
    response_model=KnowledgeResponse,
    summary="更新知识条目",
    description=(
        "人工修改先提交主表；已完成向量任务迁移时，相关向量与查重"
        "由后台任务异步刷新。"
    ),
)
def update_knowledge(
    knowledge_id: str,
    body: KnowledgeUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    item = db.query(Knowledge).filter(Knowledge.id == knowledge_id).first()
    if not item:
        raise HTTPException(404, "知识条目不存在")
    is_admin = current_user.role == "super_admin"
    is_owner = item.created_by == current_user.username
    if item.status == KnowledgeStatus.PUBLISHED:
        allowed = is_admin or has_permission(current_user, "knowledge:edit_published")
    elif item.status == KnowledgeStatus.REVIEW:
        allowed = (
            is_admin
            or has_permission(current_user, "knowledge:edit_review_all")
            or (is_owner and has_permission(current_user, "knowledge:edit_own_review"))
        )
    elif item.status == KnowledgeStatus.DRAFT:
        allowed = is_admin or (is_owner and has_permission(current_user, "knowledge:create"))
    else:
        allowed = is_admin
    if not allowed:
        raise HTTPException(403, "You do not have permission to edit this knowledge item.")
    body_fields_set = getattr(body, "model_fields_set", set())
    requested_origin = (
        getattr(body, "knowledge_origin", None)
        if "knowledge_origin" in body_fields_set
        else getattr(item, "knowledge_origin", "business_accumulation")
    )
    if (
        getattr(item, "knowledge_origin", "") == "model_configuration"
        or requested_origin == "model_configuration"
    ):
        raise HTTPException(
            status_code=422,
            detail="机型配置信息由飞书专用同步维护，不能人工修改知识来源或内容。",
        )
    was_published = item.status == KnowledgeStatus.PUBLISHED
    updates = body.model_dump(exclude_unset=True)
    updated_fields = set(updates)
    # 适用品类变化时只做“自营 + 非上门 12 类 → 聚合”的单向纠正；
    # 显式聚合回收（品类库包含手机等上门品类）保持不变。
    if "applicable_categories" in updated_fields:
        resolved_business_type = reconcile_business_type(
            updates.get("business_type", item.business_type),
            _business_type_from_applicability(updates["applicable_categories"]),
        )
        if resolved_business_type:
            updates["business_type"] = resolved_business_type
            updated_fields.add("business_type")
    # 这里已经进入人工 PATCH 路由，是否最初由 Excel/自动化创建不应让
    # 操作人重新承担模型调用等待；只要队列表已迁移，所有可编辑知识都
    # 统一走“主表先提交、向量后台处理”。
    async_vector = _vector_task_table_available(db)
    origin_changed = (
        "knowledge_origin" in updates
        and updates["knowledge_origin"]
        != getattr(item, "knowledge_origin", "business_accumulation")
    )
    business_type_changed = (
        "business_type" in updates
        and updates["business_type"] != item.business_type
    )
    applicable_categories_changed = (
        "applicable_categories" in updates
        and updates["applicable_categories"] != item.applicable_categories
    )
    if (
        "business_type" in updates
        and updates["business_type"] != item.business_type
        and any(
            (
                item.applicable_categories,
                item.applicable_brands,
                item.applicable_models,
            )
        )
        and not {
            "applicable_categories",
            "applicable_brands",
            "applicable_models",
        }.issubset(updated_fields)
    ):
        raise HTTPException(
            status_code=422,
            detail="更改业务类型时必须重新提交适用类目、品牌和机型，避免沿用另一业务的数据。",
        )
    _require_manual_applicable_category(
        source=item.source,
        category_id=updates.get("category_id", item.category_id),
        applicable_categories=updates.get(
            "applicable_categories",
            item.applicable_categories,
        ),
    )
    _validate_business_applicable_categories(
        business_type=updates.get("business_type", item.business_type),
        applicable_categories=updates.get(
            "applicable_categories",
            item.applicable_categories,
        ),
    )
    before_data = _knowledge_snapshot(item)
    try:
        for field, val in updates.items():
            if field == "content":
                normalized = _normalize_content(val)
                setattr(item, field, normalized)
                _persist_temp_media(
                    db,
                    item,
                    normalized,
                    current_user.username,
                )
                # 同步 content.blocks 里的 alt/caption 回 media 表
                _sync_media_meta(db, item.id, normalized)
                referenced_media = _referenced_media_filenames(normalized)
                for media in list(item.media):
                    if media.filename not in referenced_media:
                        enqueue_media_deletion(
                            db,
                            media.file_path,
                            media.filename,
                            storage_backend=media_storage.backend,
                        )
                        db.delete(media)
            elif field == "status":
                setattr(item, field, KnowledgeStatus(val))
            else:
                setattr(item, field, val)
        # 这一个快照同时用于“实际是否发生向量相关变化”的判断和变更
        # 日志，避免前端每次携带完整表单字段时把无变化保存误判成重算。
        after_data = _knowledge_snapshot(item)
        vector_fields_changed = any(
            before_data.get(field) != after_data.get(field)
            for field in _MANUAL_VECTOR_TRIGGER_FIELDS
        )
        if async_vector and vector_fields_changed:
            _invalidate_knowledge_vectors(db, item.id)
            _enqueue_manual_vectorization(
                db,
                item,
                requested_by=current_user.username,
            )
        elif origin_changed or business_type_changed or applicable_categories_changed:
            refreshed_decision = _check_manual_deduplication(
                db,
                title=item.title,
                subtitles=item.subtitles or [],
                content=item.content,
                scene_tags=item.applicable_scenes or [],
                knowledge_origin=getattr(
                    item,
                    "knowledge_origin",
                    "business_accumulation",
                ),
                business_type=item.business_type,
                applicable_categories=getattr(item, "applicable_categories", None),
                exclude_knowledge_id=item.id,
                allow_duplicate_review=True,
            )
            item.deduplication_metadata = _deduplication_metadata(
                refreshed_decision
            )
            if (
                was_published
                and refreshed_decision.action == "review_duplicate"
            ):
                item.status = KnowledgeStatus.REVIEW
                after_data["status"] = item.status.value
            if refreshed_decision.embedding:
                save_embedding(
                    db,
                    knowledge=item,
                    content_hash=refreshed_decision.content_hash,
                    embedding=refreshed_decision.embedding,
                    title_embedding=refreshed_decision.title_embedding,
                    content_embedding=refreshed_decision.content_embedding,
                )
        changed_fields = [
            field for field, before_value in (before_data or {}).items()
            if before_value != after_data.get(field)
        ]
        changed_at = datetime.utcnow()
        if changed_fields:
            item.updated_by = current_user.username
            change_log = _change_log_from_snapshots(
                item,
                changed_by=current_user.username,
                before_data=before_data,
                after_data=after_data,
                created_at=changed_at,
            )
            if change_log is not None:
                db.add(change_log)
        if not async_vector and {"title", "subtitles", "content"} & updated_fields:
            ensure_embedding(db, item)
            ensure_search_embeddings(db, item)
        item.updated_at = changed_at
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(item)
    return _to_response(item)


@router.delete("/{knowledge_id}", status_code=204, summary="删除知识条目")
def delete_knowledge(knowledge_id: str, db: Session = Depends(get_db), _=Depends(require_permission("knowledge:deprecate"))):
    item = db.query(Knowledge).filter(Knowledge.id == knowledge_id).first()
    if not item:
        raise HTTPException(404, "知识条目不存在")
    if getattr(item, "knowledge_origin", "") == "model_configuration":
        raise HTTPException(
            status_code=422,
            detail="机型配置信息由飞书专用同步维护，不能人工删除。",
        )
    try:
        for media in item.media:
            enqueue_media_deletion(
                db,
                media.file_path,
                media.filename,
                storage_backend=media_storage.backend,
            )
        db.delete(item)
        db.commit()
    except Exception:
        db.rollback()
        raise


@router.post(
    "/{knowledge_id}/deduplication-feedback",
    summary="提交知识查重人工反馈",
)
def submit_deduplication_feedback(
    knowledge_id: str,
    body: DeduplicationFeedbackSubmit,
    db: Session = Depends(get_db),
    _: None = Depends(require_permission("knowledge:approve")),
    current_user: User = Depends(get_current_user),
):
    item = db.query(Knowledge).filter(Knowledge.id == knowledge_id).first()
    if not item:
        raise HTTPException(404, "知识条目不存在")
    matched_item = db.query(Knowledge).filter(Knowledge.id == body.matched_knowledge_id).first()
    if not matched_item:
        raise HTTPException(404, "命中的知识条目不存在")
    if (
        item.knowledge_origin == "model_configuration"
        or matched_item.knowledge_origin == "model_configuration"
    ):
        raise HTTPException(
            status_code=422,
            detail="机型配置信息不参与查重反馈或向量训练。",
        )

    metadata = item.deduplication_metadata or {}
    matches = metadata.get("matches") if isinstance(metadata, dict) else []
    if not any(match.get("knowledge_id") == body.matched_knowledge_id for match in matches or []):
        raise HTTPException(422, "该知识不包含指定的查重命中记录")

    feedback = (
        db.query(KnowledgeDeduplicationFeedback)
        .filter(
            KnowledgeDeduplicationFeedback.knowledge_id == knowledge_id,
            KnowledgeDeduplicationFeedback.matched_knowledge_id == body.matched_knowledge_id,
            KnowledgeDeduplicationFeedback.submitted_by == current_user.username,
        )
        .first()
    )
    if feedback:
        feedback.verdict = body.verdict
        feedback.reason = body.reason.strip()
    else:
        feedback = KnowledgeDeduplicationFeedback(
            id=f"dfb-{uuid.uuid4().hex[:12]}",
            knowledge_id=knowledge_id,
            matched_knowledge_id=body.matched_knowledge_id,
            verdict=body.verdict,
            reason=body.reason.strip(),
            submitted_by=current_user.username,
        )
        db.add(feedback)

    metadata = dict(metadata)
    existing_feedback = [
        entry
        for entry in metadata.get("feedback", [])
        if not (
            entry.get("matched_knowledge_id") == body.matched_knowledge_id
            and entry.get("submitted_by") == current_user.username
        )
    ]
    existing_feedback.append(
        {
            "matched_knowledge_id": body.matched_knowledge_id,
            "verdict": body.verdict,
            "reason": body.reason.strip(),
            "submitted_by": current_user.username,
            "updated_at": datetime.utcnow().isoformat(),
        }
    )
    metadata["feedback"] = existing_feedback
    item.deduplication_metadata = metadata
    item.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(item)
    return {
        "status": "recorded",
        "deduplication_metadata": item.deduplication_metadata,
    }


# ---- 审核流程 ----

@router.post(
    "/{knowledge_id}/submit-review",
    response_model=KnowledgeResponse,
    summary="提交审核",
    description="先提交知识状态，向量与查重在后台任务中完成。",
)
def submit_review(
    knowledge_id: str,
    confirm_dedup_review: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:submit")),
):
    item = db.query(Knowledge).filter(Knowledge.id == knowledge_id).first()
    if not item:
        raise HTTPException(404, "知识条目不存在")
    if item.status != KnowledgeStatus.DRAFT:
        raise HTTPException(400, "只有草稿状态才能提交审核")
    if current_user.role != "super_admin" and item.created_by != current_user.username:
        raise HTTPException(403, "Only the creator can submit this knowledge item for review.")
    before_data = _knowledge_snapshot(item)
    # 从草稿直接提交时同样按品类回写，变更日志会保留这次纠正。
    _apply_product_business_type(item)
    # 提交审核同样是人工操作；已完成迁移时不在请求线程重复调用模型。
    async_vector = _vector_task_table_available(db)
    decision = None
    if not async_vector:
        decision = _check_manual_deduplication(
            db,
            title=item.title,
            subtitles=item.subtitles or [],
            content=item.content,
            scene_tags=item.applicable_scenes or [],
            knowledge_origin=item.knowledge_origin,
            business_type=item.business_type,
            applicable_categories=getattr(item, "applicable_categories", None),
            exclude_knowledge_id=item.id,
            confirm_dedup_review=confirm_dedup_review,
        )
    item.status = KnowledgeStatus.REVIEW
    if async_vector:
        _invalidate_knowledge_vectors(db, item.id)
        _enqueue_manual_vectorization(
            db,
            item,
            requested_by=current_user.username if confirm_dedup_review else None,
            allow_duplicate_review=confirm_dedup_review,
        )
    else:
        item.deduplication_metadata = _deduplication_metadata(
            decision,
            confirmed_by=current_user.username if confirm_dedup_review else None,
        )
        if decision and decision.embedding:
            save_embedding(
                db,
                knowledge=item,
                content_hash=decision.content_hash,
                embedding=decision.embedding,
                title_embedding=decision.title_embedding,
                content_embedding=decision.content_embedding,
            )
        ensure_search_embeddings(db, item)
    changed_at = datetime.utcnow()
    item.updated_by = current_user.username
    item.updated_at = changed_at
    after_data = _knowledge_snapshot(item)
    change_log = _change_log_from_snapshots(
        item,
        changed_by=current_user.username,
        before_data=before_data,
        after_data=after_data,
        created_at=changed_at,
    )
    if change_log is not None:
        db.add(change_log)
    db.commit()
    db.refresh(item)
    return _to_response(item)


@router.post("/{knowledge_id}/approve", response_model=KnowledgeResponse, summary="审批通过")
def approve_knowledge(
    knowledge_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:approve")),
):
    item = db.query(Knowledge).filter(Knowledge.id == knowledge_id).first()
    if not item:
        raise HTTPException(404, "知识条目不存在")
    if item.status != KnowledgeStatus.REVIEW:
        raise HTTPException(400, "只有审核中状态才能审批通过")
    if _reclassify_for_review(db, item, actor=current_user.username):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "BUSINESS_TYPE_CORRECTED",
                "message": (
                    "适用品类与业务类型不一致，已按品类规则改为"
                    f"{BUSINESS_TYPE_LABELS.get(item.business_type, item.business_type)}；"
                    "正在重新执行查重，请稍后再发布。"
                ),
            },
        )
    vector_gate = _vector_processing_gate(db, item)
    if vector_gate:
        code, message = vector_gate
        raise HTTPException(
            status_code=409,
            detail={"code": code, "message": message},
        )
    pending_matches = _pending_deduplication_matches(item)
    if pending_matches:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "DUPLICATE_CONFIRMATION_REQUIRED",
                "message": _deduplication_confirmation_message(pending_matches),
            },
        )
    ensure_embedding(db, item)
    ensure_search_embeddings(db, item)
    reviewed_at = datetime.utcnow()
    item.status = KnowledgeStatus.PUBLISHED
    item.updated_by = current_user.username
    item.updated_at = reviewed_at
    db.add(
        _approval_change_log(
            item,
            reviewed_by=current_user.username,
            reviewed_at=reviewed_at,
        )
    )
    db.commit()
    db.refresh(item)
    return _to_response(item)


@router.post(
    "/review:batch-approve",
    response_model=KnowledgeBatchApproveResponse,
    summary="批量通过待审核知识",
)
def batch_approve_knowledge(
    body: KnowledgeBatchApprove,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:approve")),
):
    approved = failed = reused = 0
    results: list[KnowledgeBatchApproveResult] = []
    seen_ids: set[str] = set()

    for knowledge_id in body.knowledge_ids:
        if knowledge_id in seen_ids:
            reused += 1
            results.append(
                KnowledgeBatchApproveResult(
                    knowledge_id=knowledge_id,
                    status="reused",
                    error_code="DUPLICATE_SELECTION",
                    error_message="该知识已在本次批量审核中处理。",
                )
            )
            continue
        seen_ids.add(knowledge_id)

        item = db.query(Knowledge).filter(Knowledge.id == knowledge_id).first()
        if not item:
            failed += 1
            results.append(
                KnowledgeBatchApproveResult(
                    knowledge_id=knowledge_id,
                    status="failed",
                    error_code="KNOWLEDGE_NOT_FOUND",
                    error_message="知识条目不存在。",
                )
            )
            continue
        if item.status == KnowledgeStatus.PUBLISHED:
            reused += 1
            results.append(
                KnowledgeBatchApproveResult(
                    knowledge_id=knowledge_id,
                    status="reused",
                    error_code="ALREADY_PUBLISHED",
                    error_message="该知识已发布。",
                )
            )
            continue
        if item.status != KnowledgeStatus.REVIEW:
            failed += 1
            results.append(
                KnowledgeBatchApproveResult(
                    knowledge_id=knowledge_id,
                    status="failed",
                    error_code="STATUS_NOT_REVIEW",
                    error_message="只有待审核状态的知识可以批量通过。",
                )
            )
            continue
        if _reclassify_for_review(db, item, actor=current_user.username):
            failed += 1
            results.append(
                KnowledgeBatchApproveResult(
                    knowledge_id=knowledge_id,
                    status="failed",
                    error_code="BUSINESS_TYPE_CORRECTED",
                    error_message=(
                        "适用品类与业务类型不一致，已按品类规则改为"
                        f"{BUSINESS_TYPE_LABELS.get(item.business_type, item.business_type)}；"
                        "正在重新执行查重，请稍后再发布。"
                    ),
                )
            )
            continue
        vector_gate = _vector_processing_gate(db, item)
        if vector_gate:
            failed += 1
            code, message = vector_gate
            results.append(
                KnowledgeBatchApproveResult(
                    knowledge_id=knowledge_id,
                    status="failed",
                    error_code=code,
                    error_message=message,
                )
            )
            continue
        pending_matches = _pending_deduplication_matches(item)
        if pending_matches:
            failed += 1
            results.append(
                KnowledgeBatchApproveResult(
                    knowledge_id=knowledge_id,
                    status="failed",
                    error_code="DUPLICATE_CONFIRMATION_REQUIRED",
                    error_message=_deduplication_confirmation_message(pending_matches),
                )
            )
            continue
        try:
            ensure_embedding(db, item)
            ensure_search_embeddings(db, item)
            reviewed_at = datetime.utcnow()
            item.status = KnowledgeStatus.PUBLISHED
            item.updated_by = current_user.username
            item.updated_at = reviewed_at
            db.add(
                _approval_change_log(
                    item,
                    reviewed_by=current_user.username,
                    reviewed_at=reviewed_at,
                )
            )
            db.commit()
            approved += 1
            results.append(
                KnowledgeBatchApproveResult(
                    knowledge_id=knowledge_id,
                    status="approved",
                )
            )
        except EmbeddingServiceUnavailable as exc:
            db.rollback()
            failed += 1
            results.append(
                KnowledgeBatchApproveResult(
                    knowledge_id=knowledge_id,
                    status="failed",
                    error_code="EMBEDDING_UNAVAILABLE",
                    error_message=f"向量服务不可用，未发布：{exc}",
                )
            )
        except Exception:
            db.rollback()
            logger.exception("Batch approval failed for knowledge %s", knowledge_id)
            failed += 1
            results.append(
                KnowledgeBatchApproveResult(
                    knowledge_id=knowledge_id,
                    status="failed",
                    error_code="APPROVE_FAILED",
                    error_message="批量审核失败，请稍后重试。",
                )
            )

    return KnowledgeBatchApproveResponse(
        approved=approved,
        failed=failed,
        reused=reused,
        results=results,
    )


@router.post("/{knowledge_id}/deprecate", response_model=KnowledgeResponse, summary="废弃知识条目")
def deprecate_knowledge(
    knowledge_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:deprecate")),
):
    item = db.query(Knowledge).filter(Knowledge.id == knowledge_id).first()
    if not item:
        raise HTTPException(404, "知识条目不存在")
    if getattr(item, "knowledge_origin", "") == "model_configuration":
        raise HTTPException(
            status_code=422,
            detail="机型配置信息由飞书专用同步维护，不能人工废弃。",
        )
    before_data = _knowledge_snapshot(item)
    changed_at = datetime.utcnow()
    item.status = KnowledgeStatus.DEPRECATED
    item.updated_by = current_user.username
    item.updated_at = changed_at
    after_data = _knowledge_snapshot(item)
    change_log = _change_log_from_snapshots(
        item,
        changed_by=current_user.username,
        before_data=before_data,
        after_data=after_data,
        created_at=changed_at,
    )
    if change_log is not None:
        db.add(change_log)
    db.commit()
    db.refresh(item)
    return _to_response(item)


@router.post("/{knowledge_id}/restore", response_model=KnowledgeResponse, summary="重新启用废弃知识")
def restore_knowledge(
    knowledge_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:deprecate")),
):
    item = db.query(Knowledge).filter(Knowledge.id == knowledge_id).first()
    if not item:
        raise HTTPException(404, "知识条目不存在")
    if getattr(item, "knowledge_origin", "") == "model_configuration":
        raise HTTPException(
            status_code=422,
            detail="机型配置信息由飞书专用同步维护，不能人工恢复。",
        )
    if item.status != KnowledgeStatus.DEPRECATED:
        raise HTTPException(400, "Only deprecated knowledge items can be restored.")
    merge_metadata = (
        (item.deduplication_metadata or {}).get("merge")
        if isinstance(item.deduplication_metadata, dict)
        else None
    )
    if isinstance(merge_metadata, dict) and merge_metadata.get("merged_into"):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "KNOWLEDGE_ALREADY_MERGED",
                "message": (
                    f"该知识已并入知识点 {merge_metadata['merged_into']}，"
                    "不能直接重新启用；请先在主知识中移除对应副标题和内容后再恢复。"
                ),
            },
        )
    before_data = _knowledge_snapshot(item)
    item.status = KnowledgeStatus.PUBLISHED
    item.updated_by = current_user.username
    changed_at = datetime.utcnow()
    item.updated_at = changed_at
    after_data = _knowledge_snapshot(item)
    change_log = _change_log_from_snapshots(
        item,
        changed_by=current_user.username,
        before_data=before_data,
        after_data=after_data,
        created_at=changed_at,
    )
    if change_log is not None:
        db.add(change_log)
    db.commit()
    db.refresh(item)
    return _to_response(item)


# ---- 媒体上传(图片+视频) ----

@router.post("/{knowledge_id}/media", summary="上传媒体文件", description="上传图片或视频到指定知识条目")
async def upload_media(
    knowledge_id: str,
    file: UploadFile = File(...),
    media_type: str = Form("image"),
    alt: str = Form(""),
    caption: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    item = db.query(Knowledge).filter(Knowledge.id == knowledge_id).first()
    if not item:
        raise HTTPException(404, "知识条目不存在")
    if getattr(item, "knowledge_origin", "") == "model_configuration":
        raise HTTPException(
            status_code=422,
            detail="机型配置信息由飞书专用同步维护，不能人工上传媒体。",
        )
    if not _can_edit_knowledge(item, current_user):
        raise HTTPException(403, "Permission denied.")

    content, extension = await _read_validated_upload(file, media_type)
    if media_type == "image" and file.content_type not in ALLOWED_IMAGE:
        raise HTTPException(400, f"不支持的图片格式: {file.content_type}，支持: png/jpg/gif/webp")
    if media_type == "video" and file.content_type not in ALLOWED_VIDEO:
        raise HTTPException(400, f"不支持的视频格式: {file.content_type}，支持: mp4/webm/mov")

    ext = extension
    filename = f"{uuid.uuid4().hex}{ext}"
    try:
        storage_key = await run_in_threadpool(
            media_storage.put,
            filename,
            content,
            file.content_type
            or ("video/mp4" if media_type == "video" else "image/png"),
        )
    except MediaStorageError as exc:
        raise HTTPException(502, "媒体存储服务不可用") from exc

    media = KnowledgeMedia(
        id=f"media-{uuid.uuid4().hex[:8]}",
        knowledge_id=knowledge_id,
        media_type=media_type,
        filename=filename,
        original_name=file.filename or filename,
        file_path=storage_key,
        file_size=len(content),
        mime_type=file.content_type or ("video/mp4" if media_type == "video" else "image/png"),
        alt=alt or filename,
        caption=caption or '',
    )
    try:
        db.add(media)
        db.commit()
    except Exception:
        db.rollback()
        await run_in_threadpool(
            delete_media_immediately_or_enqueue,
            storage_key,
            filename,
            storage=media_storage,
        )
        raise
    return {
        "id": media.id,
        "media_type": media.media_type,
        "filename": media.filename,
        "original_name": media.original_name,
        "file_path": f"/uploads/{media.filename}",
        "file_size": media.file_size,
        "mime_type": media.mime_type,
        "alt": media.alt,
        "caption": media.caption,
    }


@router.post("/upload-temp", summary="临时上传媒体文件", description="未创建知识条目时的临时上传，返回文件ID供编辑器使用")
async def upload_temp(
    file: UploadFile = File(...),
    media_type: str = Form("image"),
    alt: str = Form(""),
    caption: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:create")),
):
    content, extension = await _read_validated_upload(file, media_type)
    object_id = uuid.uuid4().hex
    temp_id = f"temp-{object_id}"
    filename = f"{object_id}{extension}"
    mime_type = file.content_type or (
        "video/mp4" if media_type == "video" else "image/png"
    )
    ready_ttl = max(1, settings.MEDIA_UPLOAD_STAGING_TTL_SECONDS)
    active_ttl = max(
        ready_ttl * 2,
        settings.MEDIA_UPLOAD_ACTIVE_TTL_SECONDS,
    )
    staging = MediaUploadStaging(
        id=temp_id,
        username=current_user.username,
        storage_backend=media_storage.backend,
        storage_key="",
        filename=filename,
        status="uploading",
        media_type=media_type,
        original_name=file.filename or filename,
        file_size=len(content),
        mime_type=mime_type,
        alt=alt,
        caption=caption,
        expires_at=datetime.utcnow() + timedelta(seconds=active_ttl),
    )
    try:
        db.add(staging)
        db.commit()
    except Exception:
        db.rollback()
        raise

    # Hold the staging row lock across the object upload. Expiry workers use
    # SKIP LOCKED, so they cannot retire this lease while put() is in flight.
    db.refresh(staging, with_for_update=True)
    try:
        storage_key = await run_in_threadpool(
            media_storage.put,
            filename,
            content,
            mime_type,
        )
    except MediaStorageError as exc:
        try:
            staging.expires_at = datetime.utcnow()
            db.commit()
        except Exception:
            db.rollback()
            logger.exception(
                "Failed to expire media staging after upload failure: %s",
                temp_id,
            )
        raise HTTPException(502, "媒体存储服务不可用") from exc

    staging.storage_key = storage_key
    staging.status = "ready"
    staging.expires_at = datetime.utcnow() + timedelta(seconds=ready_ttl)
    try:
        db.commit()
    except Exception:
        db.rollback()
        try:
            failed_staging = (
                db.query(MediaUploadStaging)
                .filter(MediaUploadStaging.id == temp_id)
                .with_for_update()
                .first()
            )
            if failed_staging:
                failed_staging.expires_at = datetime.utcnow()
                db.commit()
        except Exception:
            db.rollback()
            logger.exception(
                "Failed to expire media staging after finalize failure: %s",
                temp_id,
            )
        await run_in_threadpool(
            delete_media_immediately_or_enqueue,
            storage_key,
            filename,
            storage=media_storage,
        )
        raise
    return {
        "id": temp_id,
        "filename": temp_id,
        "original_name": file.filename,
        "file_path": None,
        "file_size": len(content),
        "mime_type": file.content_type,
        "alt": alt,
        "caption": caption,
    }

@router.get("/{knowledge_id}/media", summary="获取知识条目的媒体文件列表")
def list_media(knowledge_id: str, db: Session = Depends(get_db), _=Depends(require_permission("knowledge:view"))):
    items = db.query(KnowledgeMedia).filter(
        KnowledgeMedia.knowledge_id == knowledge_id
    ).order_by(KnowledgeMedia.sort_order).all()
    return [{
        "id": m.id, "media_type": m.media_type,
        "filename": m.filename, "original_name": m.original_name,
        "file_path": f"/uploads/{m.filename}", "file_size": m.file_size,
        "mime_type": m.mime_type, "alt": m.alt, "caption": m.caption,
        "duration": m.duration, "sort_order": m.sort_order,
    } for m in items]


@router.patch("/{knowledge_id}/media/{media_file}", summary="更新媒体信息", description="修改图片/视频的描述和说明文字")
def update_media(knowledge_id: str, media_file: str, alt: str = Form(""), caption: str = Form(""), db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    item = db.query(Knowledge).filter(Knowledge.id == knowledge_id).first()
    if not item:
        raise HTTPException(404, "知识条目不存在")
    if getattr(item, "knowledge_origin", "") == "model_configuration":
        raise HTTPException(
            status_code=422,
            detail="机型配置信息由飞书专用同步维护，不能人工修改媒体。",
        )
    if not _can_edit_knowledge(item, current_user):
        raise HTTPException(403, "Permission denied.")
    media = db.query(KnowledgeMedia).filter(
        KnowledgeMedia.filename == media_file, KnowledgeMedia.knowledge_id == knowledge_id
    ).first()
    if not media:
        raise HTTPException(404, "媒体文件不存在")
    media.alt = alt
    media.caption = caption
    db.commit()
    return {"status": "ok"}


@router.delete("/{knowledge_id}/media/{media_file}", status_code=204, summary="删除媒体文件")
def delete_media(knowledge_id: str, media_file: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    item = db.query(Knowledge).filter(Knowledge.id == knowledge_id).first()
    if not item:
        raise HTTPException(404, "知识条目不存在")
    if getattr(item, "knowledge_origin", "") == "model_configuration":
        raise HTTPException(
            status_code=422,
            detail="机型配置信息由飞书专用同步维护，不能人工删除媒体。",
        )
    if not _can_edit_knowledge(item, current_user):
        raise HTTPException(403, "Permission denied.")
    media = db.query(KnowledgeMedia).filter(
        KnowledgeMedia.filename == media_file, KnowledgeMedia.knowledge_id == knowledge_id
    ).first()
    if not media:
        raise HTTPException(404, "媒体文件不存在")
    storage_key = media.file_path
    filename = media.filename
    normalized = _normalize_content(deepcopy(item.content))
    original_block_count = len(normalized.get("blocks", []))
    normalized["blocks"] = [
        block
        for block in normalized.get("blocks", [])
        if not (
            isinstance(block.get("media_id"), str)
            and block["media_id"].replace("/uploads/", "", 1) == filename
        )
    ]
    content_changed = len(normalized["blocks"]) != original_block_count
    if content_changed:
        item.content = normalized
        item.updated_at = datetime.utcnow()
    try:
        enqueue_media_deletion(
            db,
            storage_key,
            filename,
            storage_backend=media_storage.backend,
        )
        db.delete(media)
        if content_changed:
            if _vector_task_table_available(db):
                _invalidate_knowledge_vectors(db, item.id)
                _enqueue_manual_vectorization(
                    db,
                    item,
                    requested_by=current_user.username,
                )
            else:
                ensure_embedding(db, item)
                ensure_search_embeddings(db, item)
        db.commit()
    except Exception:
        db.rollback()
        raise


# ---- 候选池 ----

@router.post("/candidates", response_model=KnowledgeResponse, status_code=201, summary="提交候选知识")
def submit_candidate(
    body: CandidateSubmit,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:create")),
):
    decision = _check_manual_deduplication(
        db,
        title=body.title,
        subtitles=[],
        content=_normalize_content(body.content),
        scene_tags=body.applicable_scenes,
        knowledge_origin=body.knowledge_origin,
        business_type=body.business_type,
        applicable_categories=body.applicable_categories,
        confirm_dedup_review=body.confirm_dedup_review,
    )

    item = Knowledge(
        id=_generate_knowledge_id(db),
        title=body.title,
        content=_normalize_content(body.content),
        knowledge_origin=body.knowledge_origin,
        business_type=body.business_type,
        category_id=body.category_id,
        status=KnowledgeStatus.REVIEW,
        applicable_scenes=body.applicable_scenes,
        applicable_categories=body.applicable_categories,
        source=body.source,
        source_session_id=body.source_session_id,
        related_standard_items=body.related_standard_items,
        created_by=current_user.username,
        updated_by=current_user.username,
        deduplication_metadata=_deduplication_metadata(
            decision,
            confirmed_by=(
                current_user.username if body.confirm_dedup_review else None
            ),
        ),
    )
    db.add(item)
    db.flush()
    if decision.embedding:
        save_embedding(
            db,
            knowledge=item,
            content_hash=decision.content_hash,
            embedding=decision.embedding,
            title_embedding=decision.title_embedding,
            content_embedding=decision.content_embedding,
        )
    ensure_search_embeddings(db, item)
    db.commit()
    db.refresh(item)
    return _to_response(item)


# ---- 检索 ----

@router.post("/search", response_model=SearchResponse, summary="检索知识库")
def search_knowledge(
    body: SearchRequest,
    db: Session = Depends(get_db),
    _: User = Depends(require_permission("knowledge:view")),
):
    try:
        ranked = search_embeddings(
            db,
            query=body.query,
            knowledge_origin=body.knowledge_origin,
            business_type=body.business_type,
            category_id=body.category_id,
            tags=body.tags,
            top_k=body.top_k,
        )
    except EmbeddingServiceUnavailable as exc:
        raise HTTPException(503, "Embedding 服务不可用，无法完成语义检索") from exc

    # Existing installations can still serve title matches while search vectors
    # are being rebuilt in the background.
    if not ranked:
        q = db.query(Knowledge).filter(
            Knowledge.status == KnowledgeStatus.PUBLISHED,
            Knowledge.knowledge_origin == body.knowledge_origin,
            Knowledge.business_type == body.business_type,
        )
        if body.category_id:
            q = q.filter(Knowledge.category_id == body.category_id)
        if body.tags:
            q = q.filter(
                Knowledge.tags.any(KnowledgeTag.tag_value_id.in_(body.tags))
            )
        q = q.filter(Knowledge.title.ilike(f"%{body.query}%"))
        ranked = [
            (item, float(item.quality_score or 0.0))
            for item in q.order_by(Knowledge.quality_score.desc()).limit(body.top_k).all()
        ]
    results = [
        SearchResult(
            id=i.id, title=i.title, content=i.content,
            score=round(score, 6),
            status=i.status.value,
            knowledge_origin=i.knowledge_origin,
            business_type=i.business_type,
            category_id=i.category_id,
        )
        for i, score in ranked
    ]
    return SearchResponse(query=body.query, total=len(results), results=results)


# ---- 反馈 ----

@router.post("/feedback", summary="提交使用反馈")
def submit_feedback(
    body: FeedbackSubmit,
    db: Session = Depends(get_db),
    _: User = Depends(require_permission("knowledge:view")),
):
    item = db.query(Knowledge).filter(Knowledge.id == body.knowledge_id).first()
    if not item:
        raise HTTPException(404, "知识条目不存在")
    from app.models.knowledge import UsageStat
    stat = db.query(UsageStat).filter(UsageStat.knowledge_id == body.knowledge_id).first()
    if not stat:
        stat = UsageStat(id=f"us-{uuid.uuid4().hex[:12]}", knowledge_id=body.knowledge_id)
        db.add(stat)
    if body.action == "useful":
        stat.click_count += 1
    stat.recommend_count += 1
    stat.last_used_at = datetime.utcnow()
    db.commit()
    return {"status": "ok", "message": "反馈已记录"}

