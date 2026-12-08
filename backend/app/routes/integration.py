import logging
import hashlib
import math
import uuid
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy import and_, case, cast, func, or_, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.engine import Row

from app.core.config import settings
from app.core.database import get_db
from app.core.integration_auth import require_integration_key, require_retrieval_key
from app.models.integration import CandidateModelTask, IntegrationIngestion, RetrievalQualityEvent
from app.models.knowledge import Category, Knowledge, KnowledgeStatus, TagDimension
from app.models.user import User
from app.routes.auth import get_current_user, require_permission
from app.routes.knowledge import _generate_knowledge_id, _normalize_content
from app.routes.manhattan import _read_cache as _read_manhattan_cache
from app.schemas.integration import (
    CandidateReviewAnnotateResult,
    CandidateReviewBatchAnnotate,
    CandidateReviewBatchAnnotateResponse,
    CandidateReviewBatchModelAnnotate,
    CandidateReviewBatchSubmit,
    CandidateReviewBatchSubmitResponse,
    CandidateReviewListItem,
    CandidateReviewListResponse,
    CandidateReviewSubmitResult,
    CandidateReviewUpdate,
    CandidateModelAutomationUpdate,
    CandidateModelTaskCreate,
    IntegrationCandidate,
    IntegrationCandidateBatch,
    IntegrationCandidateBatchResponse,
    IntegrationCandidateQueueBatchResponse,
    IntegrationCandidateQueueResult,
    IntegrationCandidateResult,
    IntegrationDedupCheckRequest,
    IntegrationDedupMatch,
    IntegrationDedupResponse,
    IntegrationIngestionResponse,
    IntegrationModelConfigurationItem,
    IntegrationModelConfigurationResult,
    IntegrationStandardSearchCandidate,
    IntegrationStandardSearchRequest,
    IntegrationStandardSearchResponse,
    IntegrationTaxonomyResponse,
    RetrievalQualityCandidatePayload,
    RetrievalQualityEventBatch,
    RetrievalQualityEventBatchResponse,
    RetrievalQualityEventResult,
    RetrievalQualityEventPayload,
)
from app.schemas.knowledge import (
    BusinessTypeOption,
    CategoryResponse,
    KnowledgeOriginOption,
    TagDimensionResponse,
    TagValueResponse,
)
from app.services.applicability import resolve_applicability_scope
from app.services.candidate_business import (
    candidate_business_type,
    categories_from_manhattan,
)
from app.services.candidate_model_tasks import (
    _mark_model_workflow_attempt, _record_service_outcome,
    automation_settings, candidate_model_execution_slot, enqueue_task, task_snapshot,
)
from app.services.candidate_review import (
    build_quick_human_review,
    current_draft_version,
    draft_blocking_reasons,
    evaluate_candidate_state,
    model_draft_disposition,
    model_priority_reasons,
    normalize_human_review,
    normalize_knowledge_value,
    upstream_candidate_eligible,
)
from app.services.model_annotation import (
    ModelAnnotationError,
    annotate_transcribed_candidate,
    complete_candidate_recommended_reply,
    revise_transcribed_candidate_draft,
)
from app.services.active_prompt import get_confidence_prompt_for_candidate
from app.services.embedding import EmbeddingServiceUnavailable
from app.services.embedding_runtime import get_active_runtime_values
from app.services.knowledge_dedup import (
    DedupDecision,
    _content_to_text,
    check_duplicate,
    ensure_search_embeddings,
    save_embedding,
    search_embeddings,
)
from app.services.model_configuration import (
    MODEL_CONFIGURATION_ORIGIN,
    ModelConfigurationAmbiguousError,
    ModelConfigurationMatch,
    find_exact_model_configuration,
)
from app.services.replay_scope_pilot_diagnostics import (
    ReplayScopeOutcome,
    record_replay_scope_outcome,
)
from app.services.retrieval_quality import (
    latest_retrieval_quality_request_event_ids,
)

router = APIRouter(prefix="/integration", tags=["自动化接入"])
logger = logging.getLogger(__name__)

TAXONOMY_VERSION = "automation-v6"
STANDARD_SEARCH_DEFAULT_RESULTS = 5
STANDARD_SEARCH_MAX_RESULTS = 10
RETRIEVAL_NEAR_THRESHOLD_MARGIN = 0.05
STANDARD_SEARCH_KNOWLEDGE_ORIGINS = (
    "headquarters_standard",
    "business_accumulation",
)
STANDARD_SEARCH_TOP_K_CONFIG_KEYS = {
    "headquarters_standard": "retrieval_headquarters_standard_top_k",
    "business_accumulation": "retrieval_business_accumulation_top_k",
}


def _retrieval_score_threshold(runtime_config: dict[str, Any]) -> float:
    try:
        score_threshold = float(runtime_config["retrieval_score_threshold"])
    except (KeyError, TypeError, ValueError):
        score_threshold = 0.42
    return max(0.0, min(1.0, score_threshold))


def _active_retrieval_score_threshold(db: Session) -> float:
    return _retrieval_score_threshold(get_active_runtime_values(db))


def _standard_search_top_k_by_origin(
    runtime_config: dict[str, Any],
    *,
    request_limit: int,
    candidate_pool_limit: int | None = None,
) -> dict[str, int]:
    requested_cap = None
    if candidate_pool_limit is not None:
        requested_cap = max(1, min(int(candidate_pool_limit), 20))
    result: dict[str, int] = {}
    for knowledge_origin in STANDARD_SEARCH_KNOWLEDGE_ORIGINS:
        if requested_cap is not None:
            result[knowledge_origin] = min(request_limit, requested_cap)
            continue
        config_key = STANDARD_SEARCH_TOP_K_CONFIG_KEYS[knowledge_origin]
        try:
            configured_top_k = int(runtime_config[config_key])
        except (KeyError, TypeError, ValueError):
            configured_top_k = STANDARD_SEARCH_DEFAULT_RESULTS
        configured_top_k = max(
            1,
            min(configured_top_k, STANDARD_SEARCH_MAX_RESULTS),
        )
        result[knowledge_origin] = min(request_limit, configured_top_k)
    return result


def _to_dedup_response(decision: DedupDecision) -> IntegrationDedupResponse:
    return IntegrationDedupResponse(
        action=decision.action,
        embedding_model=settings.EMBEDDING_MODEL,
        content_hash=decision.content_hash,
        block_threshold=decision.block_threshold,
        review_threshold=decision.review_threshold,
        matches=[
            IntegrationDedupMatch(
                knowledge_id=match.knowledge_id,
                title=match.title,
                status=match.status,
                knowledge_origin=match.knowledge_origin,
                business_type=match.business_type,
                category_id=match.category_id,
                match_type=match.match_type,
                similarity=match.similarity,
                title_similarity=match.title_similarity,
                content_similarity=match.content_similarity,
            )
            for match in decision.matches
        ],
    )


def _to_ingestion_response(item: IntegrationIngestion) -> IntegrationIngestionResponse:
    return IntegrationIngestionResponse(
        id=item.id,
        event_id=item.event_id,
        idempotency_key=item.idempotency_key,
        source_system=item.source_system,
        source_conversation_id=item.source_conversation_id,
        status=item.status,
        knowledge_id=item.knowledge_id,
        error_code=item.error_code,
        error_message=item.error_message,
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


def _candidate_payload_with_taxonomy_defaults(
    candidate_payload: dict | None,
) -> tuple[dict, dict]:
    """Normalize candidates created before the taxonomy fields became required."""

    payload = dict(candidate_payload or {})
    knowledge = dict(payload.get("knowledge") or {})
    knowledge.setdefault("knowledge_origin", "business_accumulation")
    derived_business_type = _candidate_business_type(knowledge, payload)
    if derived_business_type:
        knowledge["business_type"] = derived_business_type
    payload["knowledge"] = knowledge
    return payload, knowledge


def _candidate_business_type(knowledge: dict, payload: dict) -> str:
    """按适用品类回写业务类型，缺证据时保留历史值。"""

    try:
        resolved_categories = categories_from_manhattan(
            knowledge.get("applicable_categories"),
            _read_manhattan_cache(),
        )
    except (OSError, ValueError):
        resolved_categories = []
    return candidate_business_type(
        knowledge,
        payload,
        resolved_category_names=resolved_categories,
    )


def _ensure_candidate_origin_is_writable(knowledge: dict) -> None:
    if (
        str(knowledge.get("knowledge_origin") or "").strip()
        == MODEL_CONFIGURATION_ORIGIN
    ):
        raise ValueError("KNOWLEDGE_ORIGIN_MANAGED")


def _candidate_draft_snapshot(knowledge: dict) -> dict[str, Any]:
    return {
        "title": str(knowledge.get("title") or ""),
        "content": deepcopy(knowledge.get("content") or {"blocks": []}),
        "recommended_reply": str(knowledge.get("recommended_reply") or ""),
        "evidence_excerpt": str(knowledge.get("evidence_excerpt") or ""),
        "category_id": str(knowledge.get("category_id") or ""),
        "business_type": str(knowledge.get("business_type") or ""),
        "knowledge_origin": str(knowledge.get("knowledge_origin") or ""),
        **{
            field: deepcopy(knowledge.get(field) or [])
            for field in (
                "subtitles", "scene_tags", "applicable_categories",
                "applicable_brands", "applicable_models", "related_standard_items",
            )
        },
    }


def _candidate_topic_evidence(item: IntegrationIngestion, payload: dict) -> dict[str, Any]:
    for selection in (payload.get("selection"), item.selection_metadata):
        evidence = (selection or {}).get("answer_hub_replay_input")
        if isinstance(evidence, dict) and evidence:
            return deepcopy(evidence)
    return {}


def _content_with_revised_text(original: Any, revised: Any) -> Any:
    if isinstance(revised, dict):
        return deepcopy(revised)
    text_value = str(revised or "").strip()
    original_blocks = list((original or {}).get("blocks") or []) if isinstance(original, dict) else []
    media_blocks = [
        deepcopy(block) for block in original_blocks
        if isinstance(block, dict) and block.get("type") in {"image", "video"}
    ]
    return {"blocks": ([{"type": "text", "value": text_value}] if text_value else []) + media_blocks}


def _append_draft_revision_history(
    metadata: dict[str, Any],
    *,
    source: str,
    before: dict[str, Any],
    after: dict[str, Any],
    actor: str,
) -> int:
    version = current_draft_version(metadata)
    if before == after:
        metadata["draft_version"] = version
        return version
    history = list(metadata.get("draft_revision_history") or [])
    metadata.setdefault("human_review_draft_version", version)
    next_version = version + 1
    history.append({
        "revision": len(history) + 1,
        "draft_version": next_version,
        "source": source,
        "before": before,
        "after": after,
        "actor": actor,
        "created_at": datetime.utcnow().isoformat(),
    })
    metadata["draft_revision_history"] = history[-20:]
    metadata["draft_version"] = next_version
    return next_version


def _invalidate_pending_model_revision(
    metadata: dict[str, Any],
    *,
    reason: str,
) -> None:
    revision = dict(metadata.get("model_draft_revision") or {})
    if revision.get("status") != "pending_human_apply":
        return
    revision.update({
        "status": "stale",
        "stale_reason": reason,
        "stale_at": datetime.utcnow().isoformat(),
    })
    metadata["model_draft_revision"] = revision
    revision_id = revision.get("revision_id")
    if revision_id:
        metadata["model_draft_revisions"] = [
            {**entry, **revision}
            if isinstance(entry, dict) and entry.get("revision_id") == revision_id
            else entry
            for entry in metadata.get("model_draft_revisions", [])
        ]


def _candidate_is_locked(item: IntegrationIngestion) -> bool:
    return bool(
        ((getattr(item, "review_metadata", None) or {}).get("feishu") or {}).get("draft_ids")
        or ((getattr(item, "review_metadata", None) or {}).get("feishu") or {}).get("status") == "covered"
        or
        getattr(item, "knowledge_id", None)
        or getattr(item, "submitted_at", None)
        or getattr(item, "review_status", None) == "submitted"
        or getattr(item, "status", None) in {"review_submitted", "review_duplicate"}
    )


def _candidate_state(
    item: IntegrationIngestion,
    payload: dict[str, Any],
    review_metadata: dict[str, Any],
) -> dict[str, Any]:
    _, knowledge = _candidate_payload_with_taxonomy_defaults(payload)
    model_review = dict(
        payload.get("model_review")
        or review_metadata.get("model_review")
        or {}
    )
    human_review = dict(
        payload.get("human_review")
        or review_metadata.get("human_review")
        or {}
    )
    annotation = dict(review_metadata.get("model_annotation") or {})
    selection = dict(payload.get("selection") or item.selection_metadata or {})
    history = review_metadata.get("draft_revision_history") or []
    draft_version = current_draft_version(review_metadata)
    human_review_version = review_metadata.get("human_review_draft_version")
    if human_review_version is not None:
        try:
            human_review_is_current = int(human_review_version) == draft_version
        except (TypeError, ValueError):
            human_review_is_current = False
        if not human_review_is_current:
            human_review = {}
            selection["upstream_eligible"] = False
    failed_reason = (
        str(item.error_message or item.error_code or "送审失败，请修正后重试。")
        if item.review_status == "failed"
        else ""
    )
    return evaluate_candidate_state(
        selection,
        human_review,
        model_review,
        knowledge=knowledge,
        model_annotation=annotation,
        draft_version=draft_version,
        has_draft_revision_history=bool(history),
        submitted=_candidate_is_locked(item),
        failed_reason=failed_reason,
        auto_review_min_confidence=settings.AUTO_REVIEW_MIN_CONFIDENCE,
        batch_model_admission=review_metadata.get("batch_model_admission"),
    )


def _persist_candidate_state(
    item: IntegrationIngestion,
    payload: dict[str, Any],
    review_metadata: dict[str, Any],
) -> dict[str, Any]:
    selection = dict(payload.get("selection") or getattr(item, "selection_metadata", None) or {})
    # Keep upstream admission separate from the eligibility derived below.
    selection.setdefault("upstream_eligible", upstream_candidate_eligible(selection))
    payload["selection"] = selection
    state = _candidate_state(item, payload, review_metadata)
    selection.update({
        "eligible": state["eligible"],
        "review_reason": state["review_reason"],
        "blocking_reasons": state["blocking_reasons"],
        "next_action": state["next_action"],
        "draft_version": state["draft_version"],
    })
    payload["selection"] = selection
    review_metadata["draft_version"] = state["draft_version"]
    review_metadata["candidate_state"] = {
        key: state[key]
        for key in (
            "review_status",
            "eligible",
            "blocking_reasons",
            "review_reason",
            "next_action",
            "draft_version",
            "priority_review",
            "priority_reasons",
        )
    }
    item.candidate_payload = payload
    item.selection_metadata = selection
    item.review_metadata = review_metadata
    if not _candidate_is_locked(item) and state["review_status"] != "failed":
        item.review_status = state["review_status"]
        item.status = f"candidate_{state['review_status']}"
    from app.services.feishu_matching import queue_attached_ingestion
    queue_attached_ingestion(item)
    return state


def _generate_pending_model_draft_revision(
    item: IntegrationIngestion,
    knowledge: dict[str, Any],
    model_review: dict[str, Any],
    *,
    requested_by: str,
) -> dict[str, Any]:
    """Generate a reviewable revision suggestion without changing the source draft."""
    revision_required = (
        model_review.get("suggested_action") == "return_for_revision"
        or model_review.get("draft_quality") == "revision_required"
    )
    metadata = dict(item.review_metadata or {})
    previous = dict(metadata.get("model_draft_revision") or {})
    revision_history = [
        dict(entry)
        for entry in metadata.get("model_draft_revisions", [])
        if isinstance(entry, dict)
    ]
    if not revision_required:
        if previous.get("status") == "pending_human_apply":
            superseded = {
                **previous,
                "status": "superseded_by_model_annotation",
                "superseded_at": datetime.utcnow().isoformat(),
            }
            metadata["model_draft_revision"] = superseded
            previous_id = superseded.get("revision_id")
            metadata["model_draft_revisions"] = [
                superseded if entry.get("revision_id") == previous_id else entry
                for entry in revision_history
            ][-20:]
            item.review_metadata = metadata
        return {}

    original_draft = _candidate_draft_snapshot(knowledge)
    evidence_excerpt = str(knowledge.get("evidence_excerpt") or "")
    topic_evidence = _candidate_topic_evidence(item, item.candidate_payload or {})
    if (
        previous.get("status") == "pending_human_apply"
        and previous.get("original_draft") == original_draft
        and previous.get("source_model_review") == model_review
        and previous.get("topic_evidence_snapshot", {}) == topic_evidence
    ):
        return previous

    draft_version = current_draft_version(metadata)
    revision_number = max(
        (int(entry.get("revision") or 0) for entry in revision_history),
        default=0,
    ) + 1
    base = {
        "revision": revision_number,
        "revision_id": f"draft-v{draft_version}-r{revision_number}",
        "base_draft_version": draft_version,
        "original_draft": original_draft,
        "evidence_snapshot": evidence_excerpt,
        "topic_evidence_snapshot": topic_evidence,
        "source_model_version": model_review.get("resolved_model_version")
        or model_review.get("model_name"),
        "source_model_prompt_version": model_review.get("prompt_version"),
        "source_model_review": model_review,
        "requested_by": requested_by,
        "created_at": datetime.utcnow().isoformat(),
    }
    try:
        revised = revise_transcribed_candidate_draft({
            "draft": original_draft,
            "evidence_excerpt": evidence_excerpt,
            "topic_evidence": topic_evidence,
            "model_review": model_review,
            "source_conversation_id": item.source_conversation_id,
        })
    except ModelAnnotationError as exc:
        revision = {
            **base,
            "status": "generation_failed",
            "error_code": exc.error_code,
            "error_message": str(exc),
        }
    else:
        revised_content = revised.get("revised_content")
        revised_reply = str(revised.get("revised_recommended_reply") or "").strip()
        if not revised_content or not revised_reply:
            revision = {
                **base,
                "status": "generation_failed",
                "error_code": "INCOMPLETE_REVISION",
                "error_message": "模型修订结果缺少知识正文或推荐回复。",
            }
        else:
            revision = {
                **base,
                "status": "pending_human_apply",
                "revised_draft": {
                    "title": original_draft["title"],
                    "content": _content_with_revised_text(
                        original_draft["content"],
                        revised_content,
                    ),
                    "recommended_reply": revised_reply,
                },
                "change_summary": list(revised.get("change_summary") or []),
                "evidence_used": list(revised.get("evidence_used") or []),
                "limitations": list(revised.get("limitations") or []),
                "requested_model": revised.get("requested_model"),
                "resolved_model_version": revised.get("resolved_model_version"),
                "prompt_version": revised.get("prompt_version"),
                "revision_model_version": revised.get("resolved_model_version"),
                "revision_prompt_version": revised.get("prompt_version"),
            }
    metadata["model_draft_revision"] = revision
    revision_history.append(revision)
    metadata["model_draft_revisions"] = revision_history[-20:]
    item.review_metadata = metadata
    return revision


def _model_annotation_blockers(knowledge: dict[str, Any]) -> list[str]:
    blockers = draft_blocking_reasons(knowledge)
    if str(knowledge.get("evidence_excerpt") or "").strip():
        return [reason for reason in blockers if reason != "推荐回复为空"]
    return blockers


def _complete_missing_reply_for_annotation(
    knowledge: dict[str, Any],
    metadata: dict[str, Any],
    *,
    actor: str,
) -> None:
    if str(knowledge.get("recommended_reply") or "").strip():
        return
    before = _candidate_draft_snapshot(knowledge)
    audit = {
        "evidence_snapshot": str(knowledge.get("evidence_excerpt") or ""),
        "requested_by": actor,
        "created_at": datetime.utcnow().isoformat(),
    }
    try:
        completion = complete_candidate_recommended_reply({
            "title": knowledge.get("title"),
            "evidence_excerpt": knowledge.get("evidence_excerpt"),
        })
    except ModelAnnotationError as exc:
        metadata["reply_completion"] = {
            **audit, "status": "failed",
            "error_code": exc.error_code, "error_message": str(exc),
        }
        raise
    knowledge["recommended_reply"] = completion["recommended_reply"]
    version = _append_draft_revision_history(
        metadata, source="model_reply_completion", before=before,
        after=_candidate_draft_snapshot(knowledge), actor=actor,
    )
    _invalidate_pending_model_revision(metadata, reason="模型初标已根据来源证据摘要补充推荐回复。")
    metadata["reply_completion"] = {
        **audit, "status": "completed", "draft_version": version,
        "evidence_used": completion["evidence_used"],
        "resolved_model_version": completion.get("resolved_model_version"),
        "prompt_version": completion.get("prompt_version"),
    }


def _apply_candidate_model_review_gate(
    item: IntegrationIngestion,
    payload: dict[str, Any],
    model_review: dict[str, Any],
) -> None:
    metadata = dict(item.review_metadata or {})
    metadata["model_review"] = model_review
    _persist_candidate_state(item, payload, metadata)


def _preserve_previous_candidate_model_review(
    payload: dict[str, Any], metadata: dict[str, Any]
) -> None:
    previous = dict(payload.get("model_review") or metadata.get("model_review") or {})
    if previous:
        metadata["model_annotation_history"] = [
            *list(metadata.get("model_annotation_history") or []),
            {
                "model_review": previous,
                "model_annotation": dict(metadata.get("model_annotation") or {}),
                "replaced_at": datetime.utcnow().isoformat(),
            },
        ]


def _record_batch_model_admission(
    item: IntegrationIngestion,
    *,
    actor: str,
) -> dict[str, Any]:
    payload, _ = _candidate_payload_with_taxonomy_defaults(item.candidate_payload)
    metadata = dict(item.review_metadata or {})
    metadata["batch_model_admission"] = {
        "status": "approved",
        "source": "batch_model_workflow",
        "draft_version": current_draft_version(metadata),
        "approved_by": actor,
        "approved_at": datetime.utcnow().isoformat(),
    }
    return _persist_candidate_state(item, payload, metadata)


def _candidate_review_item(item: IntegrationIngestion) -> CandidateReviewListItem:
    payload, knowledge = _candidate_payload_with_taxonomy_defaults(
        item.candidate_payload
    )
    selection = dict(payload.get("selection") or item.selection_metadata or {})
    review_metadata = dict(item.review_metadata or {})
    model_review = dict(payload.get("model_review") or review_metadata.get("model_review") or {})
    model_annotation = dict(review_metadata.get("model_annotation") or {})
    model_draft_revision = dict(review_metadata.get("model_draft_revision") or {})
    state = _candidate_state(item, payload, review_metadata)
    human_review = normalize_human_review(
        payload.get("human_review") or review_metadata.get("human_review") or {}
    )
    selection.update({
        "eligible": state["eligible"],
        "review_reason": state["review_reason"],
        "blocking_reasons": state["blocking_reasons"],
        "next_action": state["next_action"],
        "draft_version": state["draft_version"],
    })
    deduplication = None
    raw_deduplication = review_metadata.get("deduplication")
    if isinstance(raw_deduplication, dict):
        try:
            deduplication = IntegrationDedupResponse.model_validate(raw_deduplication)
        except ValueError:
            logger.warning(
                "Ignoring malformed deduplication metadata for candidate review %s",
                item.id,
            )
    confirmation = dict(review_metadata.get("deduplication_confirmation") or {})
    return CandidateReviewListItem(
        id=item.id,
        event_id=item.event_id,
        source_system=item.source_system,
        source_conversation_id=item.source_conversation_id,
        source_conversation_url=item.source_conversation_url,
        review_status=state["review_status"],
        status=(
            item.status
            if state["review_status"] in {"submitted", "failed"}
            else f"candidate_{state['review_status']}"
        ),
        title=str(knowledge.get("title") or ""),
        subtitles=list(knowledge.get("subtitles") or []),
        content=knowledge.get("content") or {"blocks": []},
        knowledge_origin=str(knowledge["knowledge_origin"]),
        business_type=str(knowledge["business_type"]),
        category_id=str(knowledge.get("category_id") or ""),
        applicable_scenes=list(knowledge.get("scene_tags") or []),
        applicable_categories=list(knowledge.get("applicable_categories") or []),
        applicable_brands=list(knowledge.get("applicable_brands") or []),
        applicable_models=list(knowledge.get("applicable_models") or []),
        related_standard_items=list(knowledge.get("related_standard_items") or []),
        recommended_reply=knowledge.get("recommended_reply"),
        evidence_excerpt=knowledge.get("evidence_excerpt"),
        selection=selection,
        model_review=model_review,
        model_annotation=model_annotation,
        model_draft_revision=model_draft_revision,
        human_review=human_review,
        eligible=state["eligible"],
        blocking_reasons=state["blocking_reasons"],
        next_action=state["next_action"],
        draft_version=state["draft_version"],
        priority_review=state["priority_review"],
        priority_reasons=state["priority_reasons"],
        deduplication=deduplication,
        deduplication_confirmed=(
            _deduplication_confirmation_matches_response(
                confirmation,
                deduplication,
            )
            if deduplication
            else False
        ),
        deduplication_only=bool(review_metadata.get("deduplication_only")),
        knowledge_id=item.knowledge_id,
        error_code=item.error_code,
        error_message=item.error_message,
        reviewed_by=item.reviewed_by,
        reviewed_at=item.reviewed_at,
        submitted_at=item.submitted_at,
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


def _candidate_content(knowledge_payload: dict[str, Any]) -> Any:
    content = _normalize_content(knowledge_payload.get("content"))
    recommended_reply = str(knowledge_payload.get("recommended_reply") or "").strip()
    if recommended_reply and isinstance(content, dict):
        content = dict(content)
        content["recommended_reply"] = recommended_reply
    return content


def _candidate_queue_state(
    candidate: IntegrationCandidate,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]:
    selection = candidate.selection.model_dump(mode="json")
    selection["upstream_eligible"] = selection["eligible"]
    model_review = (
        candidate.model_review.model_dump(mode="json")
        if candidate.model_review
        else {}
    )
    human_review = normalize_human_review(
        candidate.human_review.model_dump(mode="json")
        if candidate.human_review
        else {}
    )
    payload, _ = _candidate_payload_with_taxonomy_defaults(
        candidate.model_dump(mode="json")
    )
    draft_version = 1
    model_annotation = (
        {
            "status": "completed",
            "draft_version": draft_version,
            "source": "candidate_ingestion",
        }
        if model_review
        else {}
    )
    state = evaluate_candidate_state(
        selection,
        human_review,
        model_review,
        knowledge=payload["knowledge"],
        model_annotation=model_annotation,
        draft_version=draft_version,
        auto_review_min_confidence=settings.AUTO_REVIEW_MIN_CONFIDENCE,
    )
    selection.update({
        "eligible": state["eligible"],
        "review_reason": state["review_reason"],
        "blocking_reasons": state["blocking_reasons"],
        "next_action": state["next_action"],
        "draft_version": draft_version,
    })
    payload["selection"] = selection
    payload["human_review"] = human_review
    payload["model_review"] = model_review
    review_metadata = {
        "model_review": model_review,
        "human_review": human_review,
        "model_annotation": model_annotation,
        "draft_version": draft_version,
        "human_review_draft_version": draft_version,
        "candidate_state": {
            key: state[key]
            for key in (
                "review_status",
                "eligible",
                "blocking_reasons",
                "review_reason",
                "next_action",
                "draft_version",
                "priority_review",
                "priority_reasons",
            )
        },
    }
    return payload, selection, review_metadata, state["review_status"]


def _refresh_unreviewed_candidate(
    existing: IntegrationIngestion,
    candidate: IntegrationCandidate,
    *,
    payload: dict[str, Any],
    selection: dict[str, Any],
    review_metadata: dict[str, Any],
    review_status: str,
) -> None:
    if _candidate_is_locked(existing):
        if (existing.review_metadata or {}).get("feishu"):
            return
        existing.review_status = "submitted"
        existing.submitted_at = existing.submitted_at or existing.created_at
        if existing.status not in {"review_submitted", "review_duplicate"}:
            existing.status = "review_submitted"
    elif existing.reviewed_at is None:
        existing.event_id = candidate.event_id
        existing.source_system = candidate.source.system
        existing.source_conversation_id = candidate.source.conversation_id
        existing.source_conversation_url = candidate.source.conversation_url
        existing.source_message_ids = candidate.source.message_ids
        existing.redaction_status = candidate.source.redaction_status
        existing.processing_metadata = candidate.processing.model_dump(mode="json")
        existing.selection_metadata = selection
        existing.candidate_payload = payload
        existing.review_metadata = review_metadata
        existing.review_status = review_status
        existing.status = f"candidate_{review_status}"
        existing.error_code = None
        existing.error_message = None
    from app.services.feishu_matching import queue_attached_ingestion
    queue_attached_ingestion(existing)


def _deduplication_match_keys(matches) -> list[str]:
    return sorted(
        f"{match.knowledge_id}:{match.match_type}"
        for match in matches
    )


def _deduplication_confirmation_matches(
    confirmation: dict[str, Any] | None,
    decision: DedupDecision,
) -> bool:
    if decision.action != "review_duplicate":
        return True
    confirmation = dict(confirmation or {})
    return (
        confirmation.get("content_hash") == decision.content_hash
        and confirmation.get("match_keys") == _deduplication_match_keys(decision.matches)
    )


def _deduplication_confirmation_matches_response(
    confirmation: dict[str, Any] | None,
    decision: IntegrationDedupResponse,
) -> bool:
    confirmation = dict(confirmation or {})
    return (
        decision.action == "review_duplicate"
        and confirmation.get("content_hash") == decision.content_hash
        and confirmation.get("match_keys") == _deduplication_match_keys(decision.matches)
    )


def _deduplication_confirmation(
    decision: IntegrationDedupResponse,
    username: str,
) -> dict[str, Any]:
    return {
        "content_hash": decision.content_hash,
        "match_keys": _deduplication_match_keys(decision.matches),
        "confirmed_by": username,
        "confirmed_at": datetime.utcnow().isoformat(),
    }


def _deduplication_review_message(deduplication: IntegrationDedupResponse) -> str:
    top_match = deduplication.matches[0] if deduplication.matches else None
    if top_match and top_match.match_type == "title_exact":
        message = "标题完全相同但正文不同，需人工核对后确认提交。"
    else:
        message = "检测到疑似重复知识，需人工核对后确认提交。"
    if top_match:
        message += f" 命中 {top_match.knowledge_id}《{top_match.title}》。"
    return message


def _queue_duplicate_candidate(
    db: Session,
    candidate: IntegrationCandidate,
    deduplication: IntegrationDedupResponse,
) -> IntegrationIngestion:
    payload, selection, review_metadata, review_status = _candidate_queue_state(candidate)
    review_metadata["deduplication"] = deduplication.model_dump(mode="json")
    return IntegrationIngestion(
        id=f"ing-{uuid.uuid4().hex[:12]}",
        event_id=candidate.event_id,
        idempotency_key=candidate.idempotency_key,
        source_system=candidate.source.system,
        source_conversation_id=candidate.source.conversation_id,
        source_conversation_url=candidate.source.conversation_url,
        source_message_ids=candidate.source.message_ids,
        redaction_status=candidate.source.redaction_status,
        processing_metadata=candidate.processing.model_dump(mode="json"),
        selection_metadata=selection,
        candidate_payload=payload,
        review_metadata=review_metadata,
        review_status=review_status,
        status=f"candidate_{review_status}",
        error_code="DUPLICATE_REVIEW_REQUIRED",
        error_message=_deduplication_review_message(deduplication),
    )


_RETRIEVAL_TECHNICAL_FAILURES = {"timeout", "error", "invalid_response"}
_RETRIEVAL_SELECTION_PENDING = "selection_pending"


def _metadata_value(candidate, key, default=None):
    metadata = candidate.metadata if isinstance(candidate.metadata, dict) else {}
    return metadata.get(key, default)


def _retrieval_event_metadata(value) -> dict[str, Any]:
    """Return retrieval metadata for either an API payload or a DB event."""

    metadata = getattr(value, "metadata", None)
    if not isinstance(metadata, dict):
        metadata = getattr(value, "event_metadata", None)
    return metadata if isinstance(metadata, dict) else {}


def _retrieval_selection_observed(value) -> bool:
    """Whether a retrieval event contains an actual user/plugin choice.

    Automatic ``standard-search`` telemetry deliberately records only the
    returned candidates.  It must not be interpreted as an explicit
    ``none_selected`` action.  Older events and normal plugin events retain
    the historical default of an observed selection state.
    """

    def marker_is_true(marker) -> bool:
        if isinstance(marker, str):
            return marker.strip().lower() in {
                "1",
                "true",
                "yes",
                "y",
                "observed",
            }
        return bool(marker)

    metadata = _retrieval_event_metadata(value)
    if "selection_observed" in metadata:
        return marker_is_true(metadata.get("selection_observed"))
    return not marker_is_true(metadata.get("telemetry_only"))


def _retrieval_candidate_origins(candidate) -> list[str | None]:
    candidate_origins = _metadata_value(candidate, "candidate_origins", [])
    if not isinstance(candidate_origins, list):
        candidate_origins = []
    return [
        value if value in STANDARD_SEARCH_KNOWLEDGE_ORIGINS else None
        for value in (
            str(candidate_origin or "").strip()
            for candidate_origin in candidate_origins
        )
    ]


def _retrieval_ranked_candidate_entries(candidate) -> list[tuple[Any, str | None]]:
    candidate_origins = _retrieval_candidate_origins(candidate)
    candidate_ids = _metadata_value(candidate, "candidate_ids", [])
    if not isinstance(candidate_ids, list):
        candidate_ids = []
    origin_by_id = {
        str(knowledge_id or "").strip(): candidate_origins[index]
        for index, knowledge_id in enumerate(candidate_ids)
        if (
            index < len(candidate_origins)
            and candidate_origins[index] is not None
            and str(knowledge_id or "").strip()
        )
    }
    return [
        (
            item,
            origin_by_id.get(item.knowledge_id)
            or (
                candidate_origins[source_index]
                if source_index < len(candidate_origins)
                else None
            ),
        )
        for source_index, item in sorted(
            enumerate(candidate.candidates),
            key=lambda pair: pair[1].rank,
        )
    ]


def _retrieval_candidate_snapshot(candidate) -> list[dict]:
    if candidate.candidates:
        return [
            {
                "knowledge_id": item.knowledge_id,
                "rank": item.rank,
                "title": item.title,
                "embedding_score": item.embedding_score,
                "rerank_score": item.rerank_score,
                "final_score": item.final_score,
                "selected": item.selected,
                "knowledge_origin": knowledge_origin,
            }
            for item, knowledge_origin in _retrieval_ranked_candidate_entries(candidate)
        ]

    candidate_origins = _retrieval_candidate_origins(candidate)
    candidate_ids = _metadata_value(candidate, "candidate_ids", [])
    if not isinstance(candidate_ids, list):
        candidate_ids = []
    selected_id = candidate.selected_knowledge_id or _metadata_value(
        candidate,
        "selected_knowledge_id",
    )
    selected_rank = candidate.selected_candidate_rank or _metadata_value(
        candidate,
        "selected_candidate_rank",
    )
    snapshot = []
    for index, knowledge_id in enumerate(candidate_ids[: candidate.candidate_count], start=1):
        normalized_id = str(knowledge_id or "").strip()
        if not normalized_id:
            continue
        snapshot.append(
            {
                "knowledge_id": normalized_id[:64],
                "rank": index,
                "title": "",
                "embedding_score": None,
                "rerank_score": candidate.top_rerank_score if index == 1 else None,
                "final_score": candidate.top_rerank_score if index == 1 else None,
                "selected": (
                    normalized_id == selected_id
                    or (selected_rank is not None and index == int(selected_rank))
                ),
                "knowledge_origin": (
                    candidate_origins[index - 1]
                    if index - 1 < len(candidate_origins)
                    else None
                ),
            }
        )
    if not snapshot and candidate.top_knowledge_id:
        snapshot.append(
            {
                "knowledge_id": candidate.top_knowledge_id,
                "rank": 1,
                "title": "",
                "embedding_score": None,
                "rerank_score": candidate.top_rerank_score,
                "final_score": candidate.top_rerank_score,
                "selected": bool(candidate.selected),
                "knowledge_origin": (
                    candidate_origins[0] if candidate_origins else None
                ),
            }
        )
    return snapshot


def _retrieval_selected_pool_rank(
    candidate,
    selected_knowledge_id: str | None,
    reported_rank: int | None,
) -> int | None:
    selected_id = str(selected_knowledge_id or "").strip()
    if not selected_id:
        return reported_rank

    entries: list[tuple[str, str | None]] = []
    if candidate.candidates:
        entries = [
            (item.knowledge_id, knowledge_origin)
            for item, knowledge_origin in _retrieval_ranked_candidate_entries(candidate)
        ]
    else:
        candidate_ids = _metadata_value(candidate, "candidate_ids", [])
        if isinstance(candidate_ids, list):
            candidate_origins = _retrieval_candidate_origins(candidate)
            entries = [
                (
                    str(knowledge_id or "").strip(),
                    candidate_origins[index]
                    if index < len(candidate_origins)
                    else None,
                )
                for index, knowledge_id in enumerate(candidate_ids)
            ]

    selected_index = next(
        (
            index
            for index, (knowledge_id, _) in enumerate(entries)
            if knowledge_id == selected_id
        ),
        None,
    )
    if selected_index is None:
        return reported_rank
    selected_origin = entries[selected_index][1]
    if selected_origin not in STANDARD_SEARCH_KNOWLEDGE_ORIGINS:
        return reported_rank
    return sum(
        1
        for _, knowledge_origin in entries[: selected_index + 1]
        if knowledge_origin == selected_origin
    )


def _retrieval_review_candidate_snapshot(event: RetrievalQualityEvent) -> list[dict]:
    candidate_origins = (
        (event.event_metadata or {}).get("candidate_origins", [])
        if isinstance(event.event_metadata, dict)
        else []
    )
    if not isinstance(candidate_origins, list):
        candidate_origins = []

    snapshot: list[dict] = []
    for index, item in enumerate(event.candidate_snapshot or []):
        if not isinstance(item, dict):
            continue
        candidate = dict(item)
        origin = str(candidate.get("knowledge_origin") or "").strip()
        if (
            origin not in STANDARD_SEARCH_KNOWLEDGE_ORIGINS
            and index < len(candidate_origins)
        ):
            origin = str(candidate_origins[index] or "").strip()
        candidate["knowledge_origin"] = (
            origin if origin in STANDARD_SEARCH_KNOWLEDGE_ORIGINS else None
        )
        snapshot.append(candidate)
    return snapshot


def _retrieval_event_sort_key(
    event: RetrievalQualityEvent,
) -> tuple[bool, datetime | None, str]:
    return (
        event.created_at is not None,
        event.created_at,
        str(event.id or ""),
    )


def _retrieval_request_group_key(
    event: RetrievalQualityEvent,
) -> tuple[str, str, str]:
    conversation_id = str(event.conversation_id or "").strip()
    request_id = str(event.request_id or "").strip()
    if conversation_id and request_id:
        return ("request", conversation_id, request_id)
    return ("event", str(event.id or ""), "")


def _retrieval_request_event_groups(
    events: list[RetrievalQualityEvent],
) -> list[list[RetrievalQualityEvent]]:
    grouped: dict[tuple[str, str, str], list[RetrievalQualityEvent]] = {}
    for event in events:
        grouped.setdefault(_retrieval_request_group_key(event), []).append(event)
    return [
        sorted(group, key=_retrieval_event_sort_key, reverse=True)
        for group in grouped.values()
    ]


# The retrieval analytics view reads every column of retrieval_quality_events except
# this one.  It is 111 bytes per row, so leaving it out keeps ~10MB off the wire on a
# 95k-event response.  All remaining columns are selected under their own names, so the
# payload builders below keep reading the same attributes they always did.
_RETRIEVAL_ANALYTICS_SKIPPED_COLUMNS = frozenset({"idempotency_key"})


def _retrieval_analytics_event_columns() -> list:
    """Event columns for the analytics view, without the unused wide ones.

    These rows go through plain ``select()`` instead of the ORM: materialising 95k
    ORM entities costs several seconds of Python object construction, and the analytics
    path never needs identity, change tracking or relationships.
    """

    return [
        getattr(RetrievalQualityEvent, column.name).label(column.name)
        for column in RetrievalQualityEvent.__table__.columns
        if column.name not in _RETRIEVAL_ANALYTICS_SKIPPED_COLUMNS
    ]


def _retrieval_summary_events_stmt(requested_event_ids):
    """Select the analytics event rows ordered by their request grouping key.

    ``_retrieval_request_payload_pages`` builds one payload per request and closes a
    request's group as soon as the stream moves on, so the row order is part of this
    query's contract: it has to return the events of one request together.  Without
    the explicit ``ORDER BY`` PostgreSQL is free to hand back another request's event
    in between (measured on production data: 49,056 rows for 24,528 requests, with no
    two events of a request adjacent), which produced 49,056 payloads instead of
    24,528 - and the endpoint counts, filters, paginates and takes percentiles over
    exactly that list, so every number on the retrieval analytics view doubled while
    each payload only carried one source pool's candidates.

    The ordering keys are the first two components of ``_retrieval_request_group_key``;
    ``created_at``/``id`` only make the row order inside a group deterministic (the
    payload builders sort their own input anyway).
    """

    return (
        select(*_retrieval_analytics_event_columns())
        .where(RetrievalQualityEvent.id.in_(requested_event_ids))
        .order_by(
            RetrievalQualityEvent.conversation_id,
            RetrievalQualityEvent.request_id,
            RetrievalQualityEvent.created_at.desc(),
            RetrievalQualityEvent.id.desc(),
        )
    )


def _retrieval_request_payload_pages(
    rows,
    batch_size: int = 2000,
):
    """Build request payloads while walking the event rows in batches.

    The analytics view builds one payload per request out of every event of that
    request, and the event table stores a candidate snapshot per row.  Loading the
    whole window with ``.all()`` therefore keeps every wide JSONB of the window
    alive in the process at once, which is what pushed the resident set of the
    backend up by hundreds of megabytes per call.  Walking the rows in batches
    instead lets the driver stream them, so only the events of the request currently
    being built are materialised; the merged candidate snapshot is discarded as soon
    as its payload has been handed to the caller.

    ``rows`` must be ordered by the request grouping key (see
    ``_retrieval_summary_events_stmt``), because a group is closed when a different
    key shows up.  A stream that violates that contract - a request whose events are
    split by another request - would emit one payload per event instead of one per
    request, and the endpoint's totals, risk list and rates would all be wrong, so
    this helper raises instead of silently splitting a request.
    """

    current_key: tuple[str, str, str] | None = None
    current_events: list[RetrievalQualityEvent] = []
    closed_keys: set[tuple[str, str, str]] = set()
    for row in rows.yield_per(batch_size):
        event: RetrievalQualityEvent = row
        key = _retrieval_request_group_key(event)
        if key == current_key:
            current_events.append(event)
            continue
        if current_key is not None:
            closed_keys.add(current_key)
            yield _retrieval_request_payload(current_events)
        if key in closed_keys:
            raise RuntimeError(
                "retrieval analytics event rows must be ordered by "
                "(conversation_id, request_id); request "
                f"{key[1]}/{key[2]} reappeared after its payload was built"
            )
        current_key = key
        current_events = [event]
    if current_key is not None:
        yield _retrieval_request_payload(current_events)


def _retrieval_candidate_score(candidate: dict) -> float | None:
    for key in ("final_score", "rerank_score", "embedding_score"):
        value = candidate.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    return None


def _retrieval_request_candidate_snapshot(
    events: list[RetrievalQualityEvent],
) -> list[dict]:
    source_order = {
        "standard": 0,
        "reply": 1,
        "combined": 2,
    }
    merged: list[dict] = []
    seen_knowledge_ids: set[str] = set()
    ordered_events = sorted(
        events,
        key=_retrieval_event_sort_key,
        reverse=True,
    )
    ordered_events.sort(
        key=lambda event: source_order.get(
            str(event.source_kind or ""),
            3,
        )
    )
    for event in ordered_events:
        fallback_origin = {
            "standard": "headquarters_standard",
            "reply": "business_accumulation",
        }.get(str(event.source_kind or ""))
        candidates = sorted(
            _retrieval_review_candidate_snapshot(event),
            key=lambda candidate: (
                int(candidate.get("rank") or 0),
                str(candidate.get("knowledge_id") or ""),
            ),
        )
        for candidate in candidates:
            normalized = dict(candidate)
            if (
                normalized.get("knowledge_origin")
                not in STANDARD_SEARCH_KNOWLEDGE_ORIGINS
            ):
                normalized["knowledge_origin"] = fallback_origin
            knowledge_id = str(normalized.get("knowledge_id") or "").strip()
            if knowledge_id and knowledge_id in seen_knowledge_ids:
                continue
            if knowledge_id:
                seen_knowledge_ids.add(knowledge_id)
            merged.append(normalized)
    return merged


def _retrieval_request_payload(
    events: list[RetrievalQualityEvent],
) -> dict[str, Any]:
    ordered_events = sorted(
        events,
        key=_retrieval_event_sort_key,
        reverse=True,
    )
    representative = ordered_events[0]
    state_event = next(
        (
            event
            for event in ordered_events
            if (
                event.review_status != "unreviewed"
                or event.expected_knowledge_id
                or event.training_eligible
            )
        ),
        representative,
    )
    observed_events = [
        event
        for event in ordered_events
        if _retrieval_selection_observed(event)
    ]
    selection_observed = bool(observed_events)
    selection_event = next(
        (
            event
            for event in observed_events
            if (
                event.selected_knowledge_id
                or event.selected
                or event.feedback_type != "none"
            )
        ),
        observed_events[0] if observed_events else None,
    )
    selected_knowledge_id = (
        str(
            selection_event.selected_knowledge_id
            or (
                selection_event.top_knowledge_id
                if selection_event.selected
                else ""
            )
            or ""
        ).strip()
        or None
        if selection_event is not None
        else None
    )
    candidates = _retrieval_request_candidate_snapshot(ordered_events)
    selected_index = next(
        (
            index
            for index, candidate in enumerate(candidates)
            if str(candidate.get("knowledge_id") or "").strip()
            == selected_knowledge_id
        ),
        None,
    )
    selected_candidate_rank = (
        selection_event.selected_candidate_rank
        if selection_event is not None
        else None
    )
    if selected_index is not None:
        selected_origin = candidates[selected_index].get("knowledge_origin")
        if selected_origin in STANDARD_SEARCH_KNOWLEDGE_ORIGINS:
            selected_candidate_rank = sum(
                1
                for candidate in candidates[: selected_index + 1]
                if candidate.get("knowledge_origin") == selected_origin
            )
        else:
            selected_candidate_rank = selected_index + 1

    statuses = {
        str(event.request_status or "")
        for event in ordered_events
    }
    if candidates:
        if "success" in statuses:
            request_status = "success"
        elif "fallback" in statuses:
            request_status = "fallback"
        else:
            request_status = representative.request_status
    elif "no_match" in statuses:
        request_status = "no_match"
    elif "success" in statuses:
        request_status = "success"
    elif "fallback" in statuses:
        request_status = "fallback"
    else:
        request_status = representative.request_status

    score_threshold = float(representative.score_threshold or 0)
    scored_candidates = [
        (candidate, _retrieval_candidate_score(candidate))
        for candidate in candidates
    ]
    scored_candidates = [
        (candidate, score)
        for candidate, score in scored_candidates
        if score is not None
    ]
    top_candidate = (
        max(scored_candidates, key=lambda item: item[1])[0]
        if scored_candidates
        else (candidates[0] if candidates else None)
    )
    event_top_scores = [
        float(event.top_rerank_score)
        for event in ordered_events
        if event.top_rerank_score is not None
    ]
    candidate_top_score = (
        _retrieval_candidate_score(top_candidate)
        if top_candidate
        else None
    )
    top_rerank_score = max(
        [
            score
            for score in (candidate_top_score, *event_top_scores)
            if score is not None
        ],
        default=None,
    )
    if candidates:
        threshold_status = (
            "below"
            if (
                top_rerank_score is not None
                and top_rerank_score < score_threshold
            )
            else "passed"
        )
        if not selection_observed:
            selection_status = "not_evaluated"
        elif selected_knowledge_id:
            selection_status = (
                "top_selected"
                if selected_candidate_rank == 1
                else "alternative_selected"
            )
        else:
            selection_status = "none_selected"
    else:
        threshold_status = "not_applicable"
        selection_status = "not_evaluated"

    if (
        not candidates
        and statuses.intersection(_RETRIEVAL_TECHNICAL_FAILURES)
    ):
        outcome = "technical_failure"
    elif not candidates:
        outcome = "no_candidates"
    elif threshold_status == "below":
        outcome = "low_score"
    elif selection_status == "not_evaluated" and not selection_observed:
        outcome = _RETRIEVAL_SELECTION_PENDING
    elif selection_status == "top_selected":
        outcome = "accepted"
    elif selection_status == "alternative_selected":
        outcome = "accepted_alternative"
    else:
        outcome = "not_selected"

    source_kinds = {
        str(event.source_kind or "")
        for event in ordered_events
        if str(event.source_kind or "")
    }
    source_kind = (
        next(iter(source_kinds))
        if len(source_kinds) == 1
        else "combined"
    )

    def latest_text(attribute: str) -> str:
        return next(
            (
                str(getattr(event, attribute) or "")
                for event in ordered_events
                if str(getattr(event, attribute) or "")
            ),
            "",
        )

    def maximum_number(attribute: str) -> float | None:
        values = [
            float(value)
            for event in ordered_events
            if (value := getattr(event, attribute)) is not None
        ]
        return max(values) if values else None

    return {
        "id": representative.id,
        "source_system": representative.source_system,
        "conversation_id": representative.conversation_id,
        "request_id": representative.request_id,
        "source_kind": source_kind,
        "query": representative.query_text,
        "candidate_count": len(candidates),
        "top_knowledge_id": (
            top_candidate.get("knowledge_id")
            if top_candidate
            else None
        ),
        "top_rerank_score": top_rerank_score,
        "score_threshold": score_threshold,
        "selected": selection_status == "top_selected",
        "outcome": outcome,
        "schema_version": max(
            int(event.schema_version or 1)
            for event in ordered_events
        ),
        "request_status": request_status,
        "threshold_status": threshold_status,
        "selection_status": selection_status,
        "selection_observed": selection_observed,
        "selected_knowledge_id": selected_knowledge_id,
        "selected_candidate_rank": selected_candidate_rank,
        "expected_knowledge_id": state_event.expected_knowledge_id,
        "feedback_type": state_event.feedback_type,
        "failure_reason": state_event.failure_reason,
        "event_metadata": _public_retrieval_event_metadata(state_event.event_metadata),
        "candidates": candidates,
        "embedding_model": latest_text("embedding_model"),
        "reranker_model": latest_text("reranker_model"),
        "prompt_version": latest_text("prompt_version"),
        "retrieval_latency_ms": maximum_number("retrieval_latency_ms"),
        "rerank_latency_ms": maximum_number("rerank_latency_ms"),
        "total_latency_ms": maximum_number("total_latency_ms"),
        "training_eligible": state_event.training_eligible,
        "review_status": state_event.review_status,
        "created_at": representative.created_at,
    }


def _retrieval_feedback_dimensions(candidate) -> dict:
    selection_observed = _retrieval_selection_observed(candidate)
    selected_knowledge_id = (
        candidate.selected_knowledge_id
        or _metadata_value(candidate, "selected_knowledge_id")
        or (candidate.top_knowledge_id if candidate.selected else None)
    )
    selected_candidate_rank = (
        candidate.selected_candidate_rank
        or _metadata_value(candidate, "selected_candidate_rank")
        or (1 if candidate.selected else None)
    )
    if not selection_observed:
        selected_knowledge_id = None
        selected_candidate_rank = None
    selected_pool_rank = _retrieval_selected_pool_rank(
        candidate,
        selected_knowledge_id,
        selected_candidate_rank,
    )

    if candidate.request_status in _RETRIEVAL_TECHNICAL_FAILURES:
        threshold_status = "not_applicable"
        selection_status = "not_evaluated"
        outcome = "technical_failure"
    elif candidate.candidate_count == 0:
        threshold_status = "not_applicable"
        selection_status = "not_evaluated"
        outcome = "no_candidates"
    else:
        threshold_status = (
            "below"
            if candidate.top_rerank_score < candidate.score_threshold
            else "passed"
        )
        if not _retrieval_selection_observed(candidate):
            selection_status = "not_evaluated"
        elif selected_knowledge_id:
            selection_status = (
                "top_selected"
                if (
                    selected_knowledge_id == candidate.top_knowledge_id
                    or selected_pool_rank == 1
                )
                else "alternative_selected"
            )
        else:
            selection_status = "none_selected"

        if threshold_status == "below":
            outcome = "low_score"
        elif selection_status == "not_evaluated":
            outcome = _RETRIEVAL_SELECTION_PENDING
        elif selection_status == "top_selected":
            outcome = "accepted"
        elif selection_status == "alternative_selected":
            outcome = "accepted_alternative"
        else:
            outcome = "not_selected"

    return {
        "selected_knowledge_id": selected_knowledge_id,
        "selected_candidate_rank": selected_candidate_rank,
        "threshold_status": threshold_status,
        "selection_status": selection_status,
        "outcome": outcome,
    }


def _resolve_retrieval_outcome(candidate) -> str:
    return _retrieval_feedback_dimensions(candidate)["outcome"]


def _retrieval_source_kind(candidate) -> str:
    metadata = (
        candidate.metadata
        if isinstance(candidate.metadata, dict)
        else {}
    )
    source_kind = str(metadata.get("source_kind") or "").strip().lower()
    return (
        source_kind
        if source_kind in {"reply", "standard"}
        else "combined"
    )


def _standard_search_event_idempotency_key(
    conversation_id: str,
    request_id: str,
    source_kind: str,
) -> str:
    """Build a stable, bounded key for automatic standard-search telemetry."""

    digest = hashlib.sha256(
        "\x1f".join((conversation_id, request_id, source_kind)).encode("utf-8")
    ).hexdigest()
    return f"knowledge-kb:standard-search:{digest}"


_SERVER_REPLAY_SCOPE_KEY = "server_replay_scope_v1"


@dataclass
class _ReplayScopeAttempt:
    scope: dict[str, Any] | None = None
    rejection: ReplayScopeOutcome | None = None


def _capture_blind_replay_scope_for(conversation_id: str, *, now: datetime | None = None) -> bool:
    """Fail closed unless a bounded sampling window is active for this conversation."""
    if not settings.BLIND_REPLAY_SCOPE_CAPTURE_ENABLED:
        return False
    configured_bps = settings.BLIND_REPLAY_SCOPE_CAPTURE_PILOT_BPS
    if not (1 <= len(configured_bps) <= 3 and configured_bps.isascii() and configured_bps.isdecimal()):
        return False
    basis_points = int(configured_bps)
    if not 1 <= basis_points <= 100:
        return False
    try:
        start = datetime.fromisoformat(settings.BLIND_REPLAY_SCOPE_CAPTURE_PILOT_START_UTC)
        end = datetime.fromisoformat(settings.BLIND_REPLAY_SCOPE_CAPTURE_PILOT_END_UTC)
    except ValueError:
        return False
    if start.utcoffset() != timedelta(0) or end.utcoffset() != timedelta(0):
        return False
    now = datetime.now(timezone.utc) if now is None else now
    if not start <= now < end or end - start > timedelta(hours=24):
        return False
    digest = hashlib.sha256(f"blind-replay-pilot-v1:{conversation_id}".encode("ascii")).digest()
    return int.from_bytes(digest[:8], "big") % 10_000 < basis_points


_REPLAY_SCOPE_LAYERS = ("categories", "brands", "models")
_UNTRUSTED_OUTCOMES = {
    "categories": ReplayScopeOutcome.UNTRUSTED_CATEGORY,
    "brands": ReplayScopeOutcome.UNTRUSTED_BRAND,
    "models": ReplayScopeOutcome.UNTRUSTED_MODEL,
}
_EVENT_QUERY_LIMIT = 1000


def _public_retrieval_event_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(metadata, dict):
        return {}
    return {
        key: value for key, value in metadata.items()
        if key != _SERVER_REPLAY_SCOPE_KEY
    }


def _build_server_replay_scope(
    body: IntegrationStandardSearchRequest,
    business_type: str,
    applicability_scope: dict[str, set[str]],
    trusted_keys: dict[str, set[str]],
    top_k_by_origin: dict[str, int],
    score_threshold: float,
) -> _ReplayScopeAttempt:
    """Capture only a complete, catalogue-backed scope; never retain raw input."""
    if not 0 < len(body.normalized_question) <= _EVENT_QUERY_LIMIT:
        return _ReplayScopeAttempt(rejection=ReplayScopeOutcome.QUESTION_LENGTH)
    if not math.isfinite(score_threshold):
        return _ReplayScopeAttempt(rejection=ReplayScopeOutcome.NONFINITE_THRESHOLD)
    for layer in _REPLAY_SCOPE_LAYERS:
        keys = applicability_scope[layer]
        if len(keys) > 64 or any(len(key) > 128 for key in keys):
            return _ReplayScopeAttempt(rejection=ReplayScopeOutcome.KEY_LIMIT)
        if not keys <= trusted_keys.get(layer, set()):
            # Dropping unknown keys would give the replay a different filter;
            # retaining them could persist arbitrary caller text or identifiers.
            return _ReplayScopeAttempt(rejection=_UNTRUSTED_OUTCOMES[layer])
    return _ReplayScopeAttempt(scope={
        "business_type": business_type,
        "applicability": {layer: sorted(applicability_scope[layer]) for layer in _REPLAY_SCOPE_LAYERS},
        "top_k_by_origin": dict(top_k_by_origin),
        "score_threshold": score_threshold,
    })


def _record_standard_search_events(
    db: Session,
    *,
    body: IntegrationStandardSearchRequest,
    candidates_by_origin: dict[str, list[tuple[Knowledge, float]]],
    score_threshold: float,
    request_status: str = "success",
    failure_reason: str = "",
    server_replay_scope: dict[str, Any] | None = None,
) -> RetrievalQualityEventBatchResponse | None:
    """Persist one idempotent quality event for each standard-search pool.

    The QA plugin historically called ``standard-search`` without the separate
    telemetry endpoint. Recording here keeps the analytics page connected while
    retaining the existing two-pool contract: headquarters uses ``standard`` and
    business accumulation uses ``reply`` so the analytics merger can preserve
    both pools and their independent ranks. Telemetry is best effort and must
    never turn a successful retrieval into a failed request.
    """

    source_kind_by_origin = {
        "headquarters_standard": "standard",
        "business_accumulation": "reply",
    }
    payloads: list[RetrievalQualityEventPayload] = []
    try:
        for knowledge_origin in STANDARD_SEARCH_KNOWLEDGE_ORIGINS:
            source_kind = source_kind_by_origin[knowledge_origin]
            idempotency_key = _standard_search_event_idempotency_key(
                body.conversation_id,
                body.request_id,
                source_kind,
            )
            ranked = candidates_by_origin.get(knowledge_origin) or []
            pool_candidates = [
                (item, float(score))
                for item, score in ranked
                if (
                    item.status == KnowledgeStatus.PUBLISHED
                    and float(score) >= score_threshold
                )
            ]
            candidates = [
                RetrievalQualityCandidatePayload(
                    knowledge_id=item.id,
                    rank=index,
                    title=str(item.title or ""),
                    embedding_score=score,
                    rerank_score=score,
                    final_score=score,
                    selected=False,
                )
                for index, (item, score) in enumerate(pool_candidates, start=1)
            ]
            payloads.append(
                RetrievalQualityEventPayload(
                    idempotency_key=idempotency_key,
                    source_system="knowledge-kb-standard-search",
                    query=body.normalized_question[:_EVENT_QUERY_LIMIT],
                    conversation_id=body.conversation_id,
                    question_form_id=body.question_form_id,
                    conversation_id_kind=body.conversation_id_kind,
                    request_id=body.request_id,
                    schema_version=2,
                    request_status=request_status,
                    candidate_count=len(candidates),
                    top_knowledge_id=(
                        candidates[0].knowledge_id if candidates else None
                    ),
                    top_rerank_score=(
                        candidates[0].final_score if candidates else None
                    ),
                    score_threshold=score_threshold,
                    selected=False,
                    candidates=candidates,
                    embedding_model=settings.EMBEDDING_MODEL,
                    failure_reason=failure_reason,
                    metadata={
                        "source_kind": source_kind,
                        "candidate_origins": [knowledge_origin] * len(candidates),
                        "auto_recorded": True,
                        "telemetry_only": True,
                        "selection_observed": False,
                    },
                )
            )
        if payloads:
            return _store_retrieval_quality_events(
                RetrievalQualityEventBatch(items=payloads),
                db,
                server_replay_scope=server_replay_scope,
            )
    except Exception as exc:  # pragma: no cover - telemetry must not break retrieval
        logger.warning(
            "Unable to record standard-search retrieval telemetry: conversation_id=%s request_id=%s error=%s",
            body.conversation_id,
            body.request_id,
            exc,
        )
        try:
            db.rollback()
        except Exception:
            pass
    return None


def _replay_scope_write_outcome(result: RetrievalQualityEventBatchResponse | None) -> ReplayScopeOutcome:
    expected = len(STANDARD_SEARCH_KNOWLEDGE_ORIGINS)
    if result is None or result.recorded + result.reused != expected:
        return ReplayScopeOutcome.TELEMETRY_FAILED
    if result.recorded == expected:
        return ReplayScopeOutcome.STORED
    if result.reused == expected:
        return ReplayScopeOutcome.REUSED
    return ReplayScopeOutcome.PARTIALLY_REUSED


def _telemetry_candidate_event(
    db: Session,
    *,
    conversation_id: str,
    request_id: str,
    source_kind: str,
) -> RetrievalQualityEvent | None:
    """Find the latest automatic event carrying a candidate snapshot."""

    events = (
        db.query(RetrievalQualityEvent)
        .filter(
            RetrievalQualityEvent.conversation_id == conversation_id,
            RetrievalQualityEvent.request_id == request_id,
            RetrievalQualityEvent.source_kind == source_kind,
        )
        .order_by(
            RetrievalQualityEvent.created_at.desc(),
            RetrievalQualityEvent.id.desc(),
        )
        .limit(20)
        .all()
    )
    for event in events:
        if (
            not _retrieval_selection_observed(event)
            and event.candidate_snapshot
        ):
            return event
    return None


def _inherit_telemetry_candidate_snapshot(
    db: Session,
    candidate: RetrievalQualityEventPayload,
    source_kind: str,
) -> RetrievalQualityEventPayload:
    """Fill a feedback event that omitted candidates from auto telemetry.

    The browser feedback path historically sent only the selected ID/rank.
    Keeping the automatic snapshot on the later event prevents the latest
    source-pool row from hiding the candidates in request-level analytics.
    """

    if not _retrieval_selection_observed(candidate) or candidate.candidates:
        return candidate
    telemetry_event = _telemetry_candidate_event(
        db,
        conversation_id=candidate.conversation_id,
        request_id=candidate.request_id,
        source_kind=source_kind,
    )
    if telemetry_event is None:
        return candidate
    snapshot = _retrieval_review_candidate_snapshot(telemetry_event)
    if not snapshot:
        return candidate

    inherited_candidates: list[RetrievalQualityCandidatePayload] = []
    origins: list[str] = []
    selected_id = str(candidate.selected_knowledge_id or "").strip()
    selected_rank = candidate.selected_candidate_rank
    for index, item in enumerate(snapshot, start=1):
        try:
            inherited_data = dict(item)
            inherited_data["selected"] = bool(
                inherited_data.get("selected")
                or (
                    selected_id
                    and str(inherited_data.get("knowledge_id") or "").strip()
                    == selected_id
                )
                or (selected_rank is not None and index == selected_rank)
            )
            inherited = RetrievalQualityCandidatePayload.model_validate(
                inherited_data
            )
        except Exception:
            continue
        inherited_candidates.append(inherited)
        origin = str(item.get("knowledge_origin") or "").strip()
        origins.append(origin)
    if not inherited_candidates:
        return candidate

    metadata = dict(candidate.metadata or {})
    existing_origins = metadata.get("candidate_origins")
    if not isinstance(existing_origins, list) or len(existing_origins) != len(
        inherited_candidates
    ):
        metadata["candidate_origins"] = origins
    metadata["candidate_snapshot_inherited"] = True
    metadata["candidate_snapshot_source_event_id"] = telemetry_event.id
    return candidate.model_copy(
        update={
            "candidate_count": len(inherited_candidates),
            "top_knowledge_id": candidate.top_knowledge_id
            or inherited_candidates[0].knowledge_id,
            "top_rerank_score": (
                candidate.top_rerank_score
                if candidate.top_rerank_score is not None
                else inherited_candidates[0].final_score
            ),
            "candidates": inherited_candidates,
            "metadata": metadata,
        }
    )


def _standard_search_strings(values, *, limit: int = 100) -> list[str]:
    result: list[str] = []
    for value in values or []:
        normalized = str(value).strip()
        if normalized and normalized not in result:
            result.append(normalized)
        if len(result) >= limit:
            break
    return result


def _to_standard_search_candidate(
    item: Knowledge,
    score: float,
) -> IntegrationStandardSearchCandidate:
    applicable_categories = _standard_search_strings(item.applicable_categories)
    keywords = _standard_search_strings(
        [*(item.subtitles or []), *(item.applicable_scenes or [])]
    )
    category = getattr(item, "category", None)
    normalized_score = max(0.0, min(1.0, float(score)))
    return IntegrationStandardSearchCandidate(
        id=item.id,
        title=item.title,
        text=_content_to_text(item.content),
        recommended_reply=(
            item.content.get("recommended_reply", "")
            if isinstance(item.content, dict)
            and isinstance(item.content.get("recommended_reply", ""), str)
            else ""
        ),
        score=normalized_score,
        final_score=normalized_score,
        status="published",
        knowledge_origin=getattr(
            item,
            "knowledge_origin",
            "business_accumulation",
        ),
        business_type=item.business_type,
        category_id=item.category_id,
        level1_label=str(getattr(category, "name", "") or ""),
        product_type=applicable_categories[0] if applicable_categories else "",
        models=_standard_search_strings(item.applicable_models),
        keywords=keywords,
        source_ref=f"knowledge-kb://knowledge/{item.id}",
    )


def _model_configuration_source_field(
    item: Knowledge,
    field: str,
) -> str:
    source_fields = (
        item.source_fields if isinstance(item.source_fields, dict) else {}
    )
    return str(source_fields.get(field) or "").strip()


def _to_model_configuration_result(
    match: ModelConfigurationMatch | None,
) -> IntegrationModelConfigurationResult:
    if match is None:
        return IntegrationModelConfigurationResult(
            status="no_match",
            match_mode="none",
            item=None,
        )
    item = match.item
    return IntegrationModelConfigurationResult(
        status="success",
        match_mode=match.match_mode,
        item=IntegrationModelConfigurationItem(
            knowledge_id=item.id,
            category_id=_model_configuration_source_field(item, "品类ID"),
            category=_model_configuration_source_field(item, "品类"),
            brand_id=_model_configuration_source_field(item, "品牌ID"),
            brand=_model_configuration_source_field(item, "品牌"),
            model_id=_model_configuration_source_field(item, "型号ID"),
            model=_model_configuration_source_field(item, "型号"),
            title=item.title,
            content=_content_to_text(item.content),
            source_ref=f"knowledge-kb://knowledge/{item.id}",
        ),
    )


def _request_identity_mismatch_response(
    body: Any,
    *,
    x_conversation_id: str,
    x_request_id: str,
) -> JSONResponse | None:
    """校验插件 Header 与正文中的请求身份是否完全一致。"""

    if (
        x_conversation_id == body.conversation_id
        and x_request_id == body.request_id
    ):
        return None
    logger.warning(
        "Integration request identity mismatch: "
        "body_conversation_id=%s body_request_id=%s "
        "header_conversation_id=%s header_request_id=%s",
        body.conversation_id,
        body.request_id,
        x_conversation_id,
        x_request_id,
    )
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={
            "conversationId": body.conversation_id,
            "requestId": body.request_id,
            "code": "REQUEST_IDENTITY_MISMATCH",
            "message": (
                "请求 Header 与正文中的 conversationId/requestId "
                "必须完全一致"
            ),
        },
    )


def _find_model_configuration_for_request(
    db: Session,
    body: IntegrationStandardSearchRequest,
) -> IntegrationModelConfigurationResult:
    """按独立机型配置请求执行一次严格匹配。"""

    try:
        match = find_exact_model_configuration(
            db,
            category_id=(
                body.category_id
                or body.order_info.category_id
            ),
            category_name=(
                body.product_type
                or body.order_info.category
            ),
            brand_id=(
                body.brand_id
                or body.order_info.brand_id
            ),
            brand_name=(
                body.brand
                or body.order_info.brand
            ),
            model_id=(
                body.model_id
                or body.order_info.model_id
            ),
            model_name=(
                body.model
                or body.order_info.model
            ),
        )
    except ModelConfigurationAmbiguousError as exc:
        logger.warning(
            "%s conversation_id=%s request_id=%s match_mode=%s "
            "category=%s model=%s match_count=%s knowledge_ids=%s",
            exc.code,
            body.conversation_id,
            body.request_id,
            exc.match_mode,
            exc.category_value,
            exc.model_value,
            exc.match_count,
            ",".join(exc.knowledge_ids),
        )
        match = None
    return _to_model_configuration_result(match)


@router.post(
    "/standard-search",
    response_model=IntegrationStandardSearchResponse,
    summary="为答疑智能推荐助手检索已发布知识",
)
def search_standard_provider_knowledge(
    body: IntegrationStandardSearchRequest,
    x_conversation_id: str = Header(..., alias="X-Conversation-Id"),
    x_request_id: str = Header(..., alias="X-Request-Id"),
    db: Session = Depends(get_db),
    _: None = Depends(require_retrieval_key),
):
    identity_error = _request_identity_mismatch_response(
        body,
        x_conversation_id=x_conversation_id,
        x_request_id=x_request_id,
    )
    if identity_error is not None:
        return identity_error
    if body.request_mode == "model_configuration":
        model_configuration = _find_model_configuration_for_request(db, body)
        return IntegrationStandardSearchResponse(
            conversation_id=body.conversation_id,
            request_id=body.request_id,
            provider="knowledge-kb",
            status=model_configuration.status,
            retrieval_mode="model_configuration_exact",
            knowledge_version=settings.VERSION,
            score_threshold=0,
            candidates=[],
            model_configuration=model_configuration,
        )
    runtime_config = get_active_runtime_values(db)
    capture = _ReplayScopeAttempt() if _capture_blind_replay_scope_for(body.conversation_id) else None
    try:
        ranked_by_origin, returned_by_origin, score_threshold = rank_standard_semantic_request(
            db, body, runtime_config=runtime_config, capture_attempt=capture,
        )
    except EmbeddingServiceUnavailable as exc:
        if capture is not None:
            record_replay_scope_outcome(ReplayScopeOutcome.EMBEDDING_UNAVAILABLE)
        _record_standard_search_events(
            db,
            body=body,
            candidates_by_origin={},
            score_threshold=_retrieval_score_threshold(runtime_config),
            request_status="error",
            failure_reason="technical_failure",
        )
        logger.warning(
            "Embedding unavailable during standard provider search: "
            "conversation_id=%s request_id=%s error=%s",
            body.conversation_id,
            body.request_id,
            exc,
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "conversationId": body.conversation_id,
                "requestId": body.request_id,
                "code": "EMBEDDING_SERVICE_UNAVAILABLE",
                "message": "Embedding 服务不可用，无法完成语义检索",
            },
        )

    candidates = [
        _to_standard_search_candidate(item, score)
        for origin in STANDARD_SEARCH_KNOWLEDGE_ORIGINS
        for item, score in returned_by_origin[origin]
    ]
    # A search that crosses the pilot deadline must not emit new scope evidence.
    if (
        capture is not None
        and capture.scope is not None
        and not _capture_blind_replay_scope_for(body.conversation_id)
    ):
        capture = _ReplayScopeAttempt(rejection=ReplayScopeOutcome.WINDOW_CLOSED)
    recorded = _record_standard_search_events(
        db,
        body=body,
        candidates_by_origin=ranked_by_origin,
        score_threshold=score_threshold,
        request_status="success" if candidates else "no_match",
        server_replay_scope=capture.scope if capture is not None else None,
    )
    if capture is not None:
        record_replay_scope_outcome(capture.rejection or _replay_scope_write_outcome(recorded))
    return IntegrationStandardSearchResponse(
        conversation_id=body.conversation_id,
        request_id=body.request_id,
        provider="knowledge-kb",
        status="success" if candidates else "no_match",
        retrieval_mode="semantic_pgvector",
        knowledge_version=settings.VERSION,
        score_threshold=score_threshold,
        candidates=candidates,
        model_configuration=_to_model_configuration_result(None),
    )


def resolve_standard_semantic_search_scope(
    body: IntegrationStandardSearchRequest, *, runtime_config: dict[str, Any],
    trusted_keys_out: dict[str, set[str]] | None = None,
) -> dict[str, Any]:
    """Return the exact effective scope used by the semantic provider."""
    top_k_by_origin = _standard_search_top_k_by_origin(
        runtime_config,
        request_limit=body.limit,
        candidate_pool_limit=body.candidate_pool_limit,
    )
    score_threshold = _retrieval_score_threshold(runtime_config)
    inferred_business_type = body.business_type
    if not inferred_business_type:
        inferred_business_type = (
            "aggregated"
            if any(
                hint.strip() == "聚合回收"
                for hint in (
                    body.product_type,
                    body.order_info.category,
                )
            )
            else "self_operated"
        )
    try:
        manhattan_cache = _read_manhattan_cache()
    except (OSError, ValueError) as exc:
        logger.warning("Unable to read Manhattan applicability cache: %s", exc)
        manhattan_cache = {}
    applicability_scope = resolve_applicability_scope(
        manhattan_cache,
        inferred_business_type,
        category_values=(
            body.category_id,
            body.product_type,
            body.order_info.category_id,
            body.order_info.category,
        ),
        brand_values=(
            body.brand_id,
            body.brand,
            body.order_info.brand_id,
            body.order_info.brand,
        ),
        model_values=(
            body.model_id,
            body.model,
            body.order_info.model_id,
            body.order_info.model,
        ),
        trusted_keys_out=trusted_keys_out,
    )
    return {
        "business_type": inferred_business_type,
        "applicability": {key: sorted(values) for key, values in applicability_scope.items()},
        "top_k_by_origin": top_k_by_origin,
        "score_threshold": score_threshold,
    }


class StandardSemanticScopeMismatch(ValueError):
    """The effective scope no longer matches the historical request."""


def rank_standard_semantic_request(
    db: Session, body: IntegrationStandardSearchRequest, *, runtime_config: dict[str, Any],
    expected_scope: dict[str, Any] | None = None,
    capture_attempt: _ReplayScopeAttempt | None = None,
) -> tuple[dict[str, list[tuple[Knowledge, float]]], dict[str, list[tuple[Knowledge, float]]], float]:
    """Shared ranking and filtering only; never records retrieval events."""
    trusted = {} if capture_attempt is not None else None
    scope = resolve_standard_semantic_search_scope(
        body, runtime_config=runtime_config, trusted_keys_out=trusted,
    )
    if expected_scope is not None and scope != expected_scope:
        raise StandardSemanticScopeMismatch
    applicability_scope = {key: set(values) for key, values in scope["applicability"].items()}
    top_k_by_origin = scope["top_k_by_origin"]
    score_threshold = scope["score_threshold"]
    ranked_by_origin = {
        origin: search_embeddings(
            db,
            query=body.normalized_question,
            business_type=scope["business_type"],
            knowledge_origin=origin,
            applicable_category_keys=applicability_scope["categories"],
            applicable_brand_keys=applicability_scope["brands"],
            applicable_model_keys=applicability_scope["models"],
            top_k=top_k_by_origin[origin],
        )
        for origin in STANDARD_SEARCH_KNOWLEDGE_ORIGINS
    }
    returned_by_origin = {
        origin: [
            (item, score)
            for item, score in ranked
            if item.status == KnowledgeStatus.PUBLISHED and float(score) >= score_threshold
        ][:top_k_by_origin[origin]]
        for origin, ranked in ranked_by_origin.items()
    }
    if capture_attempt is not None and trusted is not None:
        built = _build_server_replay_scope(
            body, scope["business_type"], applicability_scope, trusted,
            top_k_by_origin, score_threshold,
        )
        capture_attempt.scope = built.scope
        capture_attempt.rejection = built.rejection
    return ranked_by_origin, returned_by_origin, score_threshold


@router.post(
    "/retrieval-events:batch",
    response_model=RetrievalQualityEventBatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def submit_retrieval_quality_events(
    body: RetrievalQualityEventBatch,
    db: Session = Depends(get_db),
    _: None = Depends(require_retrieval_key),
):
    return _store_retrieval_quality_events(body, db)


def _store_retrieval_quality_events(
    body: RetrievalQualityEventBatch,
    db: Session,
    *,
    server_replay_scope: dict[str, Any] | None = None,
) -> RetrievalQualityEventBatchResponse:
    results: list[RetrievalQualityEventResult] = []
    recorded = reused = 0
    seen_events: dict[str, RetrievalQualityEvent] = {}
    seen_manual_feedback: dict[
        tuple[str, str, str, str],
        RetrievalQualityEvent,
    ] = {}
    score_threshold = _active_retrieval_score_threshold(db)

    for candidate in body.items:
        candidate_source_kind = _retrieval_source_kind(candidate)
        existing = seen_events.get(candidate.idempotency_key)
        if existing is None:
            existing = (
                db.query(RetrievalQualityEvent)
                .filter(
                    RetrievalQualityEvent.idempotency_key
                    == candidate.idempotency_key
                )
                .first()
            )
        if existing:
            if (
                existing.conversation_id != candidate.conversation_id
                or existing.request_id != candidate.request_id
                or existing.source_kind != candidate_source_kind
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "IDEMPOTENCY_IDENTITY_CONFLICT",
                        "message": (
                            "同一 idempotency_key 不得关联不同的 "
                            "conversation_id/request_id/source_kind"
                        ),
                    },
                )
            reused += 1
            results.append(
                RetrievalQualityEventResult(
                    idempotency_key=existing.idempotency_key,
                    conversation_id=existing.conversation_id,
                    request_id=existing.request_id,
                    status="reused",
                    outcome=existing.outcome,
                    event_id=existing.id,
                )
            )
            continue
        manual_feedback_key: tuple[str, str, str, str] | None = None
        if (
            candidate_source_kind == "reply"
            and candidate.feedback_type in ("helpful", "unhelpful")
        ):
            metadata = candidate.metadata if isinstance(candidate.metadata, dict) else {}
            manual_feedback_key = (
                str(metadata.get("operator_name") or "").strip(),
                str(candidate.query or "").strip(),
                str(metadata.get("recommended_reply") or "").strip(),
                str(candidate.conversation_id or "").strip(),
            )
            if not all(manual_feedback_key):
                manual_feedback_key = None

        if manual_feedback_key is not None:
            existing = seen_manual_feedback.get(manual_feedback_key)
            if existing is None:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(
                        text(
                            "SELECT pg_advisory_xact_lock("
                            "hashtextextended(:dedupe_key, 0)"
                            ")"
                        ),
                        {"dedupe_key": "\x1f".join(manual_feedback_key)},
                    )
                operator_name, question, recommended_reply, work_order_id = (
                    manual_feedback_key
                )
                existing = (
                    db.query(RetrievalQualityEvent)
                    .filter(
                        RetrievalQualityEvent.source_kind == "reply",
                        RetrievalQualityEvent.feedback_type.in_(
                            ("helpful", "unhelpful")
                        ),
                        func.trim(RetrievalQualityEvent.conversation_id)
                        == work_order_id,
                        func.trim(RetrievalQualityEvent.query_text) == question,
                        func.trim(
                            RetrievalQualityEvent.event_metadata[
                                "operator_name"
                            ].as_string()
                        )
                        == operator_name,
                        func.trim(
                            RetrievalQualityEvent.event_metadata[
                                "recommended_reply"
                            ].as_string()
                        )
                        == recommended_reply,
                    )
                    .order_by(
                        RetrievalQualityEvent.created_at.asc(),
                        RetrievalQualityEvent.id.asc(),
                    )
                    .first()
                )
            if existing is not None:
                seen_manual_feedback[manual_feedback_key] = existing
                reused += 1
                results.append(
                    RetrievalQualityEventResult(
                        idempotency_key=candidate.idempotency_key,
                        conversation_id=candidate.conversation_id,
                        request_id=candidate.request_id,
                        status="reused",
                        outcome=existing.outcome,
                        event_id=existing.id,
                    )
                )
                continue

        evaluated_candidate = _inherit_telemetry_candidate_snapshot(
            db,
            candidate,
            candidate_source_kind,
        ).model_copy(
            update={"score_threshold": score_threshold}
        )
        dimensions = _retrieval_feedback_dimensions(evaluated_candidate)
        outcome = dimensions["outcome"]
        candidate_snapshot = _retrieval_candidate_snapshot(evaluated_candidate)
        latency_ms = _metadata_value(evaluated_candidate, "latency_ms")
        metadata = _public_retrieval_event_metadata(evaluated_candidate.metadata)
        if server_replay_scope is not None:
            metadata[_SERVER_REPLAY_SCOPE_KEY] = server_replay_scope
        event = RetrievalQualityEvent(
            id=f"rqe-{uuid.uuid4().hex[:12]}",
            idempotency_key=candidate.idempotency_key,
            source_system=candidate.source_system,
            conversation_id=candidate.conversation_id,
            question_form_id=candidate.question_form_id,
            conversation_id_kind=candidate.conversation_id_kind,
            request_id=candidate.request_id,
            source_kind=candidate_source_kind,
            query_text=candidate.query,
            candidate_count=evaluated_candidate.candidate_count,
            top_knowledge_id=evaluated_candidate.top_knowledge_id,
            top_rerank_score=evaluated_candidate.top_rerank_score,
            score_threshold=score_threshold,
            selected=evaluated_candidate.selected,
            outcome=outcome,
            schema_version=max(
                evaluated_candidate.schema_version,
                2 if evaluated_candidate.candidates else 1,
            ),
            request_status=evaluated_candidate.request_status,
            threshold_status=dimensions["threshold_status"],
            selection_status=dimensions["selection_status"],
            selected_knowledge_id=dimensions["selected_knowledge_id"],
            selected_candidate_rank=dimensions["selected_candidate_rank"],
            expected_knowledge_id=evaluated_candidate.expected_knowledge_id,
            feedback_type=evaluated_candidate.feedback_type,
            failure_reason=evaluated_candidate.failure_reason,
            candidate_snapshot=candidate_snapshot,
            embedding_model=evaluated_candidate.embedding_model,
            reranker_model=evaluated_candidate.reranker_model,
            prompt_version=evaluated_candidate.prompt_version,
            retrieval_latency_ms=evaluated_candidate.retrieval_latency_ms,
            rerank_latency_ms=evaluated_candidate.rerank_latency_ms,
            total_latency_ms=(
                evaluated_candidate.total_latency_ms
                if evaluated_candidate.total_latency_ms is not None
                else (
                    max(0.0, float(latency_ms))
                    if latency_ms is not None
                    else None
                )
            ),
            training_eligible=False,
            review_status="unreviewed",
            event_metadata=metadata,
        )
        try:
            with db.begin_nested():
                db.add(event)
                db.flush()
        except IntegrityError:
            existing = (
                db.query(RetrievalQualityEvent)
                .filter(
                    RetrievalQualityEvent.idempotency_key
                    == candidate.idempotency_key
                )
                .first()
            )
            if existing is None:
                raise
            if (
                existing.conversation_id != candidate.conversation_id
                or existing.request_id != candidate.request_id
                or existing.source_kind != candidate_source_kind
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "IDEMPOTENCY_IDENTITY_CONFLICT",
                        "message": (
                            "同一 idempotency_key 不得关联不同的 "
                            "conversation_id/request_id/source_kind"
                        ),
                    },
                )
            seen_events[candidate.idempotency_key] = existing
            reused += 1
            results.append(
                RetrievalQualityEventResult(
                    idempotency_key=existing.idempotency_key,
                    conversation_id=existing.conversation_id,
                    request_id=existing.request_id,
                    status="reused",
                    outcome=existing.outcome,
                    event_id=existing.id,
                )
            )
            continue
        seen_events[candidate.idempotency_key] = event
        if manual_feedback_key is not None:
            seen_manual_feedback[manual_feedback_key] = event
        recorded += 1
        results.append(
            RetrievalQualityEventResult(
                idempotency_key=event.idempotency_key,
                conversation_id=event.conversation_id,
                request_id=event.request_id,
                status="recorded",
                outcome=outcome,
                event_id=event.id,
            )
        )

    db.commit()
    return RetrievalQualityEventBatchResponse(
        recorded=recorded,
        reused=reused,
        results=results,
    )


def _feedback_record_candidate(event: RetrievalQualityEvent) -> dict[str, Any]:
    metadata = event.event_metadata if isinstance(event.event_metadata, dict) else {}
    candidates = [
        item
        for item in (event.candidate_snapshot or [])
        if isinstance(item, dict)
    ]
    recommendation_id = str(
        event.selected_knowledge_id
        or metadata.get("selected_reply_knowledge_id")
        or metadata.get("selected_knowledge_id")
        or metadata.get("feedback_target_knowledge_id")
        or ""
    ).strip()
    selected = next(
        (
            item
            for item in candidates
            if str(item.get("knowledge_id") or "").strip() == recommendation_id
        ),
        candidates[0] if candidates else {},
    )
    recommended_reply = str(
        metadata.get("recommended_reply")
        or selected.get("recommended_reply")
        or selected.get("content")
        or selected.get("title")
        or ""
    ).strip()
    return {
        "id": event.id,
        "uploaded_at": (
            f"{event.created_at.isoformat()}Z"
            if event.created_at is not None
            else None
        ),
        "operator_name": str(metadata.get("operator_name") or "").strip(),
        "feedback_type": event.feedback_type,
        "question": event.query_text,
        "recommended_reply": recommended_reply,
        "recommendation_title": str(selected.get("title") or "").strip(),
        "work_order_id": str(event.conversation_id or "").strip(),
        "recommendation_id": recommendation_id,
    }


@router.get("/feedback-records")
def get_feedback_records(
    db: Session = Depends(get_db),
    _: User = Depends(require_permission("knowledge:view")),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    start_date: date | None = None,
    end_date: date | None = None,
    operator_name: str | None = Query(default=None, max_length=128),
    feedback_type: str | None = Query(default=None),
):
    if feedback_type not in (None, "", "helpful", "unhelpful"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="反馈类型只支持 helpful 或 unhelpful",
        )
    if start_date is not None and end_date is not None and start_date > end_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="开始日期不能晚于结束日期",
        )

    operator_expr = func.trim(
        func.coalesce(
            RetrievalQualityEvent.event_metadata["operator_name"].as_string(),
            "",
        )
    )
    question_expr = func.trim(
        func.coalesce(RetrievalQualityEvent.query_text, "")
    )
    reply_expr = func.trim(
        func.coalesce(
            RetrievalQualityEvent.event_metadata["recommended_reply"].as_string(),
            "",
        )
    )
    work_order_expr = func.trim(
        func.coalesce(RetrievalQualityEvent.conversation_id, "")
    )
    complete_business_key = and_(
        operator_expr != "",
        question_expr != "",
        reply_expr != "",
        work_order_expr != "",
    )
    incomplete_guard = case(
        (complete_business_key, ""),
        else_=RetrievalQualityEvent.id,
    )
    deduplicated = (
        db.query(
            RetrievalQualityEvent.id.label("event_id"),
            func.row_number()
            .over(
                partition_by=(
                    operator_expr,
                    question_expr,
                    reply_expr,
                    work_order_expr,
                    incomplete_guard,
                ),
                order_by=(
                    RetrievalQualityEvent.created_at.asc(),
                    RetrievalQualityEvent.id.asc(),
                ),
            )
            .label("dedupe_rank"),
        )
        .filter(
            RetrievalQualityEvent.source_kind == "reply",
            RetrievalQualityEvent.feedback_type.in_(("helpful", "unhelpful")),
        )
        .subquery()
    )
    base_query = (
        db.query(RetrievalQualityEvent)
        .join(
            deduplicated,
            RetrievalQualityEvent.id == deduplicated.c.event_id,
        )
        .filter(deduplicated.c.dedupe_rank == 1)
    )
    query = base_query
    if start_date is not None:
        query = query.filter(
            RetrievalQualityEvent.created_at >= datetime.combine(start_date, time.min)
        )
    if end_date is not None:
        query = query.filter(
            RetrievalQualityEvent.created_at
            < datetime.combine(end_date + timedelta(days=1), time.min)
        )
    # 上传人下拉只统计当前日期范围内出现过的上传人，避免历史脏值一直出现；
    # 刻意不受上传人/反馈类型筛选影响，否则选中一项后下拉会塌缩成一项。
    operator_scope = query
    normalized_operator = str(operator_name or "").strip()
    if normalized_operator:
        query = query.filter(
            RetrievalQualityEvent.event_metadata["operator_name"].as_string()
            == normalized_operator
        )
    if feedback_type:
        query = query.filter(RetrievalQualityEvent.feedback_type == feedback_type)

    total = query.count()
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, total_pages)
    events = (
        query.order_by(
            RetrievalQualityEvent.created_at.desc(),
            RetrievalQualityEvent.id.desc(),
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    # 上传人下拉曾经把整个日期范围内每条事件的 event_metadata JSONB 全部拉进
    # Python 再去重（实测 24 万行 / 约 0.5 GB 常驻），进程 RSS 会被抬到几百 MB
    # 且不再归还操作系统。改由数据库做去重与排序，Python 只接收字符串。
    operator_rows = (
        operator_scope.with_entities(operator_expr.label("operator_name"))
        .filter(operator_expr != "")
        .distinct()
        .order_by(operator_expr)
        .all()
    )
    operators = [
        str(name).strip()
        for (name,) in operator_rows
        if str(name or "").strip()
    ]
    return {
        "items": [_feedback_record_candidate(event) for event in events],
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        },
        "filters": {
            "operators": operators,
            "feedback_types": [
                {"value": "helpful", "label": "可参考"},
                {"value": "unhelpful", "label": "不可参考"},
            ],
        },
    }


@router.get("/retrieval-analytics")
def get_retrieval_analytics(
    db: Session = Depends(get_db),
    _: User = Depends(require_permission("knowledge:view")),
    page: int = 1,
    page_size: int = 20,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    pending_only: bool = False,
):
    page = max(1, int(page or 1))
    page_size = max(1, min(100, int(page_size or 20)))
    start_at = (
        start_at.astimezone(timezone.utc).replace(tzinfo=None)
        if start_at is not None and start_at.tzinfo is not None
        else start_at
    )
    end_at = (
        end_at.astimezone(timezone.utc).replace(tzinfo=None)
        if end_at is not None and end_at.tzinfo is not None
        else end_at
    )
    if start_at is not None and end_at is not None and start_at >= end_at:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="开始时间必须早于结束时间",
        )
    summary = {
        "total": 0,
        "accepted": 0,
        "accepted_alternative": 0,
        "low_score": 0,
        "no_candidates": 0,
        "selection_pending": 0,
        "not_selected": 0,
        "technical_failure": 0,
        "successful_requests": 0,
        "candidate_requests": 0,
        "candidate_queries": 0,
        "near_threshold": 0,
        "clear_threshold": 0,
        "threshold_below": 0,
        "top_selected": 0,
        "alternative_selected": 0,
        "none_selected": 0,
        "selection_observed_requests": 0,
        "selection_pending_requests": 0,
        "reviewed": 0,
        "training_eligible": 0,
    }
    requested_event_ids = latest_retrieval_quality_request_event_ids(
        start_at=start_at,
        end_at=end_at,
    )
    # 全窗口统计、风险筛选、排序和当前页内容都按完整事件计算，但事件行按批流式
    # 读取（见 _retrieval_request_payload_pages）：旧实现用 .all() 一次性把 7 天窗口
    # 的全部事件行（含每行 candidate_snapshot 这个最宽的 JSONB）物化进进程，实测
    # 单次调用把 RSS 推高数百 MB，glibc 释放后不归还操作系统，于是 40 多小时的
    # 高负载 + 偶发大窗口查询把常驻内存抬到 2.6GB。取行语句必须按请求分组键排序
    # （见 _retrieval_summary_events_stmt），否则分页器会把一个请求拆成多个 payload。
    summary_events = db.execute(_retrieval_summary_events_stmt(requested_event_ids))
    summary_payloads = list(_retrieval_request_payload_pages(summary_events))
    summary_payloads.sort(
        key=lambda item: (
            item["created_at"] is not None,
            item["created_at"],
            str(item["id"] or ""),
        ),
        reverse=True,
    )
    for item in summary_payloads:
        outcome = str(item["outcome"] or "")
        if outcome in summary:
            summary[outcome] += 1
        if item["request_status"] in ("success", "no_match", "fallback"):
            summary["successful_requests"] += 1
        if (
            item["candidate_count"] > 0
            and item["request_status"] in ("success", "fallback")
        ):
            summary["candidate_requests"] += 1
            if item.get("selection_observed"):
                summary["selection_observed_requests"] += 1
            elif item["outcome"] == _RETRIEVAL_SELECTION_PENDING:
                summary["selection_pending_requests"] += 1
            top_score = item["top_rerank_score"]
            if top_score is not None:
                score_margin = round(
                    float(top_score) - float(item["score_threshold"]),
                    10,
                )
                if score_margin < 0:
                    summary["threshold_below"] += 1
                elif score_margin < RETRIEVAL_NEAR_THRESHOLD_MARGIN:
                    summary["near_threshold"] += 1
                else:
                    summary["clear_threshold"] += 1
        if item["selection_status"] == "top_selected":
            summary["top_selected"] += 1
        elif item["selection_status"] == "alternative_selected":
            summary["alternative_selected"] += 1
        elif item["selection_status"] == "none_selected":
            summary["none_selected"] += 1
        if item["review_status"] == "confirmed":
            summary["reviewed"] += 1
        if item["training_eligible"]:
            summary["training_eligible"] += 1
    summary["candidate_queries"] = summary["candidate_requests"]
    summary["total"] = len(summary_payloads)

    risk_items = [
        item
        for item in summary_payloads
        if (
            (item["review_status"] == "unreviewed")
            if pending_only
            else (
                item["outcome"] not in ("accepted", "accepted_alternative")
                or item["review_status"] == "unreviewed"
            )
        )
    ]
    risk_total = len(risk_items)
    risk_total_pages = max(1, (risk_total + page_size - 1) // page_size)
    page = min(page, risk_total_pages)
    page_items = risk_items[
        (page - 1) * page_size : page * page_size
    ]

    risks = page_items[:page_size]

    def rate(numerator: int, denominator: int) -> float:
        return round(numerator / denominator, 4) if denominator else 0.0

    rates = {
        "candidate_coverage_rate": rate(
            summary["candidate_queries"],
            summary["successful_requests"],
        ),
        "near_threshold_rate": rate(
            summary["near_threshold"],
            summary["candidate_queries"],
        ),
        "any_selection_rate": rate(
            summary["top_selected"] + summary["alternative_selected"],
            summary["selection_observed_requests"],
        ),
        "top1_selection_rate": rate(
            summary["top_selected"],
            summary["selection_observed_requests"],
        ),
        "alternative_selection_rate": rate(
            summary["alternative_selected"],
            summary["selection_observed_requests"],
        ),
        "no_selection_rate": rate(
            summary["none_selected"],
            summary["selection_observed_requests"],
        ),
        "selection_observation_rate": rate(
            summary["selection_observed_requests"],
            summary["candidate_queries"],
        ),
        "review_coverage_rate": rate(summary["reviewed"], summary["total"]),
    }

    latencies = sorted(
        float(item["total_latency_ms"])
        for item in summary_payloads[:5000]
        if item["total_latency_ms"] is not None
    )

    def percentile(values: list[float], percentile_value: float) -> float | None:
        if not values:
            return None
        index = min(len(values) - 1, max(0, round((len(values) - 1) * percentile_value)))
        return round(values[index], 2)

    latency = {
        "count": len(latencies),
        "average_ms": round(sum(latencies) / len(latencies), 2) if latencies else None,
        "p50_ms": percentile(latencies, 0.5),
        "p95_ms": percentile(latencies, 0.95),
    }

    return {
        "summary": summary,
        "rates": rates,
        "latency": latency,
        "definitions": {
            "candidate_coverage_rate": "成功请求中至少返回一条候选知识的比例",
            "near_threshold_rate": (
                "状态为成功或回退且有候选的请求中，"
                "最高分达到当次阈值、但高出不足 0.05 的比例"
            ),
            "top1_selection_rate": (
                "已收到选择结果的有候选请求中最终采用所属候选池第一名的比例"
            ),
            "alternative_selection_rate": (
                "已收到选择结果的有候选请求中最终采用所属候选池第二至第五名的比例"
            ),
            "no_selection_rate": (
                "已收到选择结果的有候选请求中最终没有采用任何候选的比例"
            ),
            "selection_observation_rate": (
                "有候选请求中已经收到明确选择状态的比例；自动召回事件尚待反馈"
            ),
            "review_coverage_rate": "已由人工明确原因和正确目标的请求比例",
        },
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total": risk_total,
            "total_pages": risk_total_pages,
        },
        "time_range": {
            "start_at": start_at,
            "end_at": end_at,
        },
        "risks": risks,
    }


@router.get("/taxonomy", response_model=IntegrationTaxonomyResponse)
def get_taxonomy(
    db: Session = Depends(get_db),
    _: None = Depends(require_integration_key),
):
    categories = db.query(Category).order_by(Category.level, Category.sort_order).all()
    dimensions = db.query(TagDimension).all()
    return IntegrationTaxonomyResponse(
        version=TAXONOMY_VERSION,
        knowledge_origins=[
            KnowledgeOriginOption(
                value="headquarters_standard",
                label="总部标准",
            ),
            KnowledgeOriginOption(
                value="business_accumulation",
                label="业务沉淀",
            ),
            KnowledgeOriginOption(
                value="model_configuration",
                label="机型配置信息",
            ),
        ],
        business_types=[
            BusinessTypeOption(value="self_operated", label="自营回收"),
            BusinessTypeOption(value="aggregated", label="聚合回收"),
        ],
        categories=[CategoryResponse.model_validate(item) for item in categories],
        tag_dimensions=[
            TagDimensionResponse(
                id=dimension.id,
                name=dimension.name,
                values=[
                    TagValueResponse(
                        id=value.id,
                        dimension_id=value.dimension_id,
                        value=value.value,
                    )
                    for value in dimension.values
                ],
            )
            for dimension in dimensions
        ],
    )


@router.post(
    "/knowledge-dedup:check",
    response_model=IntegrationDedupResponse,
)
def check_knowledge_deduplication(
    body: IntegrationDedupCheckRequest,
    db: Session = Depends(get_db),
    _: None = Depends(require_integration_key),
):
    """Optional upstream pre-check. Final deduplication is always repeated on submission."""
    try:
        decision = check_duplicate(
            db,
            title=body.knowledge.title,
            subtitles=body.knowledge.subtitles,
            content=_normalize_content(body.knowledge.content),
            scene_tags=body.knowledge.scene_tags,
            knowledge_origin=body.knowledge.knowledge_origin,
            business_type=body.knowledge.business_type,
            applicable_categories=body.knowledge.applicable_categories,
            exclude_knowledge_id=body.exclude_knowledge_id,
        )
        db.commit()
    except EmbeddingServiceUnavailable as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Embedding service is unavailable; deduplication cannot be completed: {exc}",
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    return _to_dedup_response(decision)


@router.post(
    "/knowledge-candidates:batch",
    response_model=IntegrationCandidateBatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def submit_knowledge_candidates(
    body: IntegrationCandidateBatch,
    db: Session = Depends(get_db),
    _: None = Depends(require_integration_key),
):
    results: list[IntegrationCandidateResult] = []
    accepted = review_required = rejected = reused = 0

    for candidate in body.items:
        from app.services.feishu_matching import sources_for_knowledge
        if sources_for_knowledge(db, candidate.knowledge.model_dump(mode="json")):
            queued_result = queue_knowledge_review_candidates(
                IntegrationCandidateBatch(items=[candidate]), db=db, _=None,
            ).results[0]
            review_required += 1
            results.append(IntegrationCandidateResult(
                event_id=candidate.event_id, idempotency_key=candidate.idempotency_key,
                status="review_required", ingestion_id=queued_result.ingestion_id,
                error_code="FEISHU_ROUTED", error_message="已转统一匹配与飞书草稿路径；无需中台人工审核。",
            ))
            continue
        existing = (
            db.query(IntegrationIngestion)
            .filter(IntegrationIngestion.idempotency_key == candidate.idempotency_key)
            .first()
        )
        if existing:
            reused += 1
            results.append(
                IntegrationCandidateResult(
                    event_id=candidate.event_id,
                    idempotency_key=candidate.idempotency_key,
                    status="reused",
                    ingestion_id=existing.id,
                    knowledge_id=existing.knowledge_id,
                    error_code=existing.error_code,
                    error_message=existing.error_message,
                )
            )
            continue

        category = (
            db.query(Category)
            .filter(Category.id == candidate.knowledge.category_id)
            .first()
        )
        if not category:
            rejected += 1
            results.append(
                IntegrationCandidateResult(
                    event_id=candidate.event_id,
                    idempotency_key=candidate.idempotency_key,
                    status="rejected",
                    error_code="CATEGORY_NOT_FOUND",
                    error_message="category_id does not exist in the current taxonomy.",
                )
            )
            continue

        draft_blockers = draft_blocking_reasons(
            candidate.knowledge.model_dump(mode="json")
        )
        if draft_blockers:
            rejected += 1
            results.append(
                IntegrationCandidateResult(
                    event_id=candidate.event_id,
                    idempotency_key=candidate.idempotency_key,
                    status="rejected",
                    error_code="DRAFT_INCOMPLETE",
                    error_message="；".join(draft_blockers),
                )
            )
            continue

        if not candidate.selection.eligible:
            rejected += 1
            results.append(
                IntegrationCandidateResult(
                    event_id=candidate.event_id,
                    idempotency_key=candidate.idempotency_key,
                    status="rejected",
                    error_code="CANDIDATE_NOT_ELIGIBLE",
                    error_message="Candidate was marked ineligible by the upstream selector.",
                )
            )
            continue

        normalized_payload = _candidate_payload_with_taxonomy_defaults(
            candidate.model_dump(mode="json")
        )[0]
        candidate = IntegrationCandidate.model_validate(normalized_payload)
        try:
            decision = check_duplicate(
                db,
                title=candidate.knowledge.title,
                subtitles=candidate.knowledge.subtitles,
                content=_normalize_content(candidate.knowledge.content),
                scene_tags=candidate.knowledge.scene_tags,
                knowledge_origin=candidate.knowledge.knowledge_origin,
                business_type=candidate.knowledge.business_type,
                applicable_categories=candidate.knowledge.applicable_categories,
            )
        except EmbeddingServiceUnavailable as exc:
            rejected += 1
            results.append(
                IntegrationCandidateResult(
                    event_id=candidate.event_id,
                    idempotency_key=candidate.idempotency_key,
                    status="rejected",
                    error_code="DEDUP_UNAVAILABLE",
                    error_message=f"Embedding service is unavailable; candidate was not ingested: {exc}",
                )
            )
            continue
        except ValueError as exc:
            rejected += 1
            results.append(
                IntegrationCandidateResult(
                    event_id=candidate.event_id,
                    idempotency_key=candidate.idempotency_key,
                    status="rejected",
                    error_code="DEDUP_INVALID_CONTENT",
                    error_message=str(exc),
                )
            )
            continue

        deduplication = _to_dedup_response(decision)
        if decision.action == "block_duplicate":
            rejected += 1
            results.append(
                IntegrationCandidateResult(
                    event_id=candidate.event_id,
                    idempotency_key=candidate.idempotency_key,
                    status="rejected",
                    error_code="DUPLICATE_BLOCKED",
                    error_message="Candidate matches an existing knowledge item and was not ingested.",
                    deduplication=deduplication,
                )
            )
            continue
        if decision.action == "review_duplicate":
            ingestion = _queue_duplicate_candidate(db, candidate, deduplication)
            db.add(ingestion)
            review_required += 1
            results.append(
                IntegrationCandidateResult(
                    event_id=candidate.event_id,
                    idempotency_key=candidate.idempotency_key,
                    status="review_required",
                    ingestion_id=ingestion.id,
                    error_code="DUPLICATE_REVIEW_REQUIRED",
                    error_message=_deduplication_review_message(deduplication),
                    deduplication=deduplication,
                )
            )
            continue

        knowledge = Knowledge(
            id=_generate_knowledge_id(db),
            title=candidate.knowledge.title,
            subtitles=candidate.knowledge.subtitles,
            content=_normalize_content(candidate.knowledge.content),
            knowledge_origin=candidate.knowledge.knowledge_origin,
            business_type=candidate.knowledge.business_type,
            category_id=candidate.knowledge.category_id,
            status=KnowledgeStatus.REVIEW,
            source="automation",
            source_session_id=candidate.source.conversation_id,
            quality_score=candidate.selection.confidence,
            applicable_scenes=candidate.knowledge.scene_tags,
            applicable_categories=candidate.knowledge.applicable_categories,
            applicable_brands=candidate.knowledge.applicable_brands,
            applicable_models=candidate.knowledge.applicable_models,
            related_standard_items=candidate.knowledge.related_standard_items,
            deduplication_metadata=deduplication.model_dump(mode="json"),
            created_by=f"automation:{candidate.source.system}"[:128],
        )
        db.add(knowledge)
        db.flush()
        if decision.embedding:
            save_embedding(
                db,
                knowledge=knowledge,
                content_hash=decision.content_hash,
                embedding=decision.embedding,
                title_embedding=decision.title_embedding,
                content_embedding=decision.content_embedding,
            )
        ensure_search_embeddings(db, knowledge)

        ingestion = IntegrationIngestion(
            id=f"ing-{uuid.uuid4().hex[:12]}",
            event_id=candidate.event_id,
            idempotency_key=candidate.idempotency_key,
            source_system=candidate.source.system,
            source_conversation_id=candidate.source.conversation_id,
            source_conversation_url=candidate.source.conversation_url,
            source_message_ids=candidate.source.message_ids,
            redaction_status=candidate.source.redaction_status,
            processing_metadata=candidate.processing.model_dump(mode="json"),
            selection_metadata={
                **candidate.selection.model_dump(mode="json"),
                "evidence_excerpt": candidate.knowledge.evidence_excerpt,
                "deduplication": deduplication.model_dump(mode="json"),
            },
            status="review_submitted",
            knowledge_id=knowledge.id,
        )
        db.add(ingestion)
        accepted += 1
        results.append(
            IntegrationCandidateResult(
                event_id=candidate.event_id,
                idempotency_key=candidate.idempotency_key,
                status="review_submitted",
                ingestion_id=ingestion.id,
                knowledge_id=knowledge.id,
                deduplication=deduplication,
            )
        )

    db.commit()
    return IntegrationCandidateBatchResponse(
        accepted=accepted,
        review_required=review_required,
        rejected=rejected,
        reused=reused,
        results=results,
    )


@router.post(
    "/knowledge-review-candidates:batch",
    response_model=IntegrationCandidateQueueBatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def queue_knowledge_review_candidates(
    body: IntegrationCandidateBatch,
    db: Session = Depends(get_db),
    _: None = Depends(require_integration_key),
):
    results: list[IntegrationCandidateQueueResult] = []
    queued = ready = rejected = reused = 0
    seen_ingestions: dict[str, IntegrationIngestion] = {}

    for candidate in body.items:
        payload, selection, review_metadata, review_status = _candidate_queue_state(
            candidate
        )
        existing = seen_ingestions.get(candidate.idempotency_key)
        if existing is None:
            existing = (
                db.query(IntegrationIngestion)
                .filter(IntegrationIngestion.idempotency_key == candidate.idempotency_key)
                .first()
            )
        if existing:
            _refresh_unreviewed_candidate(
                existing,
                candidate,
                payload=payload,
                selection=selection,
                review_metadata=review_metadata,
                review_status=review_status,
            )
            seen_ingestions[candidate.idempotency_key] = existing
            reused += 1
            results.append(
                IntegrationCandidateQueueResult(
                    event_id=candidate.event_id,
                    idempotency_key=candidate.idempotency_key,
                    status="reused",
                    ingestion_id=existing.id,
                    review_status=(
                        existing.review_status
                        or ("submitted" if existing.knowledge_id else "pending")
                    ),
                )
            )
            continue

        ingestion = IntegrationIngestion(
            id=f"ing-{uuid.uuid4().hex[:12]}",
            event_id=candidate.event_id,
            idempotency_key=candidate.idempotency_key,
            source_system=candidate.source.system,
            source_conversation_id=candidate.source.conversation_id,
            source_conversation_url=candidate.source.conversation_url,
            source_message_ids=candidate.source.message_ids,
            redaction_status=candidate.source.redaction_status,
            processing_metadata=candidate.processing.model_dump(mode="json"),
            selection_metadata=selection,
            candidate_payload=payload,
            review_metadata=review_metadata,
            review_status=review_status,
            status=f"candidate_{review_status}",
        )
        try:
            with db.begin_nested():
                db.add(ingestion)
                db.flush()
        except IntegrityError:
            existing = (
                db.query(IntegrationIngestion)
                .filter(IntegrationIngestion.idempotency_key == candidate.idempotency_key)
                .first()
            )
            if existing is None:
                raise
            _refresh_unreviewed_candidate(
                existing,
                candidate,
                payload=payload,
                selection=selection,
                review_metadata=review_metadata,
                review_status=review_status,
            )
            seen_ingestions[candidate.idempotency_key] = existing
            reused += 1
            results.append(
                IntegrationCandidateQueueResult(
                    event_id=candidate.event_id,
                    idempotency_key=candidate.idempotency_key,
                    status="reused",
                    ingestion_id=existing.id,
                    review_status=(
                        existing.review_status
                        or ("submitted" if existing.knowledge_id else "pending")
                    ),
                )
            )
            continue
        seen_ingestions[candidate.idempotency_key] = ingestion
        from app.services.feishu_matching import queue_ingestion
        queue_ingestion(db, ingestion)
        if review_status == "ready":
            ready += 1
            result_status = "ready"
        elif review_status == "rejected":
            rejected += 1
            result_status = "rejected"
        else:
            queued += 1
            result_status = "queued"
        results.append(
            IntegrationCandidateQueueResult(
                event_id=candidate.event_id,
                idempotency_key=candidate.idempotency_key,
                status=result_status,
                ingestion_id=ingestion.id,
                review_status=review_status,
            )
        )

    db.commit()
    return IntegrationCandidateQueueBatchResponse(
        queued=queued,
        ready=ready,
        rejected=rejected,
        reused=reused,
        results=results,
    )


# The candidate review list never reads these ingestion columns.  They are only ever
# written by the ingestion pipeline, and they are the widest payloads on a 123MB table:
# fetching them for every review page, together with full ORM entity construction, was
# the bulk of the endpoint's runtime.
_CANDIDATE_REVIEW_SKIPPED_COLUMNS = frozenset(
    {
        "source_message_ids",
        "processing_metadata",
    }
)

_CANDIDATE_REVIEW_BASE_FILTERS = (
    IntegrationIngestion.review_status.isnot(None),
    IntegrationIngestion.source_system != "excel",
    ~IntegrationIngestion.status.like("feishu_%"),
)

# 这些状态直接对应 review_status 列，可以在 SQL 侧一次算出计数，
# 不必为了统计而解析每一行的 JSON。
_CANDIDATE_REVIEW_STATUS_COUNTERS = (
    "pending",
    "pending_model_annotation",
    "draft_incomplete",
    "hold_for_evidence",
    "discard_review",
    "revision_required",
    "ready",
    "rejected",
    "submitted",
    "failed",
)


def _candidate_review_rows_query():
    return (
        select(
            *[
                getattr(IntegrationIngestion, column.name).label(column.name)
                for column in IntegrationIngestion.__table__.columns
                if column.name not in _CANDIDATE_REVIEW_SKIPPED_COLUMNS
            ]
        )
        .where(*_CANDIDATE_REVIEW_BASE_FILTERS)
        .order_by(IntegrationIngestion.created_at.desc())
    )


def _candidate_review_full_items(
    db: Session,
    item_ids: list[str],
) -> list[CandidateReviewListItem]:
    """按给定 id 顺序取回整行并构造完整条目。

    只有当前页（最多 limit 条）需要完整字段，列表统计与筛选走窄投影。
    """

    if not item_ids:
        return []
    rows = {
        row.id: row
        for row in db.execute(
            _candidate_review_rows_query().where(IntegrationIngestion.id.in_(item_ids))
        ).all()
    }
    return [
        _candidate_review_item(rows[item_id]) for item_id in item_ids if item_id in rows
    ]


def _candidate_review_light_query(
    *,
    with_keyword_fields: bool,
    review_status: str = "",
):
    """列表统计与筛选需要的窄投影查询。

    这两列现在都是 jsonb，`->` 可以直接按键定位，不再需要先 CAST 整列，
    也不需要为阻止 CAST 内联而嵌套子查询（那两层子查询会各自物化 3 万行，
    是当前剩余耗时的主要来源）。这里直接投影子文档，只把需要的部分传回
    应用层（整列约 538MB，子文档合计约 18MB）。

    带 ``review_status`` 时把状态过滤下推。状态是普通列，SQL 侧先筛掉不需要
    解析的行（平台默认进入候选页就带 pending），可把 3 万行降到 1 万行左右；
    不带状态时才退化为全量，语义与原来逐项过滤完全一致。
    """

    # 列已是 jsonb，`->` 只解析一次且可按键定位；直接投影子文档，
    # 不再把整列 payload/metadata 传回应用层（3 万行约 538MB，
    # 实测整列传输 6.3s，只传需要的子文档 2.3s）。
    payload = IntegrationIngestion.candidate_payload
    metadata = IntegrationIngestion.review_metadata
    base_filters = list(_CANDIDATE_REVIEW_BASE_FILTERS)
    if review_status:
        base_filters.append(IntegrationIngestion.review_status == review_status)
    return (
        select(
            IntegrationIngestion.id.label("id"),
            IntegrationIngestion.event_id.label("event_id"),
            IntegrationIngestion.source_conversation_id.label("source_conversation_id"),
            IntegrationIngestion.review_status.label("review_status"),
            IntegrationIngestion.updated_at.label("updated_at"),
            IntegrationIngestion.created_at.label("created_at"),
            payload["model_review"].label("candidate_model_review"),
            metadata["model_review"].label("metadata_model_review"),
            payload["human_review"].label("candidate_human_review"),
            metadata["human_review"].label("metadata_human_review"),
            metadata["deduplication"].label("deduplication"),
            metadata["deduplication_confirmation"].label(
                "deduplication_confirmation"
            ),
            payload["knowledge"]["applicable_categories"].label(
                "applicable_categories"
            ),
            func.length(func.trim(
                payload["knowledge"]["evidence_excerpt"].as_string()
            )).label("evidence_length"),
            *(
                [
                    payload["knowledge"]["title"].label("title"),
                    payload["knowledge"]["evidence_excerpt"].label(
                        "evidence_excerpt"
                    ),
                ]
                if with_keyword_fields
                else []
            ),
        )
        .where(*base_filters)
        .order_by(IntegrationIngestion.created_at.desc())
    )


def _candidate_review_light_rows(
    db: Session,
    *,
    keyword: str,
    review_status: str = "",
) -> Iterator[Row]:
    """用固定大小的缓冲流式读取，避免无状态筛选时一次加载全部候选。"""

    query = _candidate_review_light_query(
        with_keyword_fields=bool(keyword.strip()),
        review_status=review_status,
    ).execution_options(yield_per=256)
    with db.execute(query) as result:
        yield from result


def _candidate_review_status_counts(db: Session) -> dict[str, int]:
    """按 review_status 分组计数，供摘要卡片使用。

    摘要描述的是全部候选的分布，必须与当前筛选解耦。状态是普通列，
    分组计数不需要解析任何 JSON，3 万行约 35 ms，而按行解析要 8 秒。
    """

    rows = db.execute(
        select(
            IntegrationIngestion.review_status,
            func.count().label("total"),
        )
        .where(*_CANDIDATE_REVIEW_BASE_FILTERS)
        .group_by(IntegrationIngestion.review_status)
    ).all()
    counts: dict[str, int] = {}
    for row in rows:
        counts[str(row.review_status or "")] = int(row.total or 0)
    counts["total"] = sum(counts.values())
    return counts


def _candidate_review_light_item(row) -> CandidateReviewListItem:
    """`_candidate_review_item` 的窄投影版本，只填列表统计/筛选读取的字段。

    这里刻意复用与完整版本相同的派生逻辑（`normalize_human_review`、
    `IntegrationDedupResponse` 校验、去重确认比对），只有 title / evidence_excerpt
    在关键词搜索之外不做投影。
    """

    raw_model_review = row.candidate_model_review or row.metadata_model_review or {}
    model_review = raw_model_review if isinstance(raw_model_review, dict) else {}
    priority_reasons = model_priority_reasons(
        model_review,
        knowledge={"evidence_excerpt": "present" if getattr(row, "evidence_length", 0) else ""},
    )
    deduplication = None
    raw_deduplication = row.deduplication
    if isinstance(raw_deduplication, dict):
        try:
            deduplication = IntegrationDedupResponse.model_validate(raw_deduplication)
        except ValueError:
            logger.warning(
                "Ignoring malformed deduplication metadata for candidate review %s",
                row.id,
            )
    confirmation = dict(row.deduplication_confirmation or {})
    return CandidateReviewListItem.model_construct(
        id=row.id,
        event_id=row.event_id,
        source_conversation_id=row.source_conversation_id,
        review_status=row.review_status or "pending",
        title=str(getattr(row, "title", "") or ""),
        evidence_excerpt=getattr(row, "evidence_excerpt", None),
        applicable_categories=list(row.applicable_categories or []),
        model_review=model_review,
        human_review=normalize_human_review(
            row.candidate_human_review or row.metadata_human_review or {}
        ),
        priority_review=bool(priority_reasons)
        and row.review_status not in {"submitted", "rejected"},
        priority_reasons=priority_reasons,
        deduplication=deduplication,
        deduplication_confirmed=(
            _deduplication_confirmation_matches_response(confirmation, deduplication)
            if deduplication
            else False
        ),
        updated_at=row.updated_at,
    )


@router.get(
    "/candidate-reviews",
    response_model=CandidateReviewListResponse,
)
def list_candidate_reviews(
    keyword: str = Query("", max_length=200),
    review_status: str = Query(""),
    priority_only: bool = Query(False),
    deduplication_required: bool = Query(False),
    product_category: str = Query("", max_length=128),
    annotation_status: str = Query("", pattern="^(|annotated|unannotated)$"),
    model_knowledge_value: str = Query("", pattern="^(|worthy|unworthy|pending)$"),
    updated_from: date | None = Query(None),
    updated_to: date | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    _: User = Depends(require_permission("knowledge:submit")),
):
    if updated_from and updated_to and updated_from > updated_to:
        raise HTTPException(status_code=400, detail="更新时间开始日期不能晚于结束日期。")
    # 摘要卡片描述的是「全部候选」的分布，不能随状态筛选缩小。
    status_counts = _candidate_review_status_counts(db)
    normalized_keyword = keyword.strip().lower()
    normalized_product_category = product_category.strip().lower()
    category_keys = (
        "categoryName", "category_name", "name", "label",
        "categoryId", "category_id", "id", "value",
    )
    product_categories: dict[str, dict[str, str]] = {}
    page_ids: list[str] = []
    total = priority = needs_deduplication = 0
    # 扫描时累计统计和筛选计数，只保留本页 ID；完整条目等游标关闭后再查。
    for row in _candidate_review_light_rows(
        db, keyword=keyword, review_status=review_status
    ):
        item = _candidate_review_light_item(row)
        needs_dedup = bool(
            item.deduplication
            and item.deduplication.action == "review_duplicate"
            and not item.deduplication_confirmed
        )
        priority += bool(item.priority_review)
        needs_deduplication += needs_dedup
        category_matches = not normalized_product_category
        for raw_category in item.applicable_categories:
            raw_values = (
                (raw_category.get(key) for key in category_keys)
                if isinstance(raw_category, dict)
                else (raw_category,)
            )
            values = [str(value or "").strip() for value in raw_values]
            value = next((value for value in values if value), "")
            if value:
                product_categories.setdefault(
                    value.lower(), {"value": value, "label": value}
                )
            if not category_matches:
                category_matches = any(
                    value.lower() == normalized_product_category for value in values
                )
        if not category_matches or (
            review_status and item.review_status != review_status
        ):
            continue
        if priority_only and not item.priority_review:
            continue
        if deduplication_required and not needs_dedup:
            continue
        if updated_from and item.updated_at.date() < updated_from:
            continue
        if updated_to and item.updated_at.date() > updated_to:
            continue
        if normalized_keyword and normalized_keyword not in " ".join(
            (
                item.title, item.event_id, item.source_conversation_id,
                item.evidence_excerpt or "",
            )
        ).lower():
            continue
        if annotation_status:
            review = item.human_review or {}
            annotated = bool(
                review.get("knowledge_value") not in (None, "", "pending")
                or review.get("usability") not in (None, "", "pending")
                or str(review.get("decision") or "").strip()
            )
            if annotated != (annotation_status == "annotated"):
                continue
        if model_knowledge_value and normalize_knowledge_value(
            (item.model_review or {}).get("knowledge_value")
        ) != model_knowledge_value:
            continue
        if total >= offset and len(page_ids) < limit:
            page_ids.append(item.id)
        total += 1

    summary = {
        "total": status_counts.get("total", 0),
        **{
            status: status_counts.get(status, 0)
            for status in _CANDIDATE_REVIEW_STATUS_COUNTERS
        },
        # human_pending 与 pending 语义相同（人工待复核），保持并列字段。
        "human_pending": status_counts.get("pending", 0),
        "priority": priority,
        "model_priority": priority,
        "deduplication_required": needs_deduplication,
    }
    return CandidateReviewListResponse(
        total=total,
        summary=summary,
        product_categories=sorted(product_categories.values(), key=lambda category: category["label"]),
        items=_candidate_review_full_items(db, page_ids),
    )


@router.get(
    "/candidate-reviews/{ingestion_id}",
    response_model=CandidateReviewListItem,
)
def get_candidate_review(
    ingestion_id: str,
    db: Session = Depends(get_db),
    _: User = Depends(require_permission("knowledge:submit")),
):
    """Read one candidate for cross-page investigation without changing its review."""

    item = (
        db.query(IntegrationIngestion)
        .filter(
            IntegrationIngestion.id == ingestion_id,
            IntegrationIngestion.review_status.isnot(None),
            IntegrationIngestion.source_system != "excel",
        )
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="候选复核记录不存在。")
    return _candidate_review_item(item)
@router.post(
    "/candidate-reviews:batch-annotate",
    response_model=CandidateReviewBatchAnnotateResponse,
)
def annotate_candidate_reviews(
    body: CandidateReviewBatchAnnotate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:submit")),
):
    updated = failed = 0
    results: list[CandidateReviewAnnotateResult] = []
    reviewed_at = datetime.utcnow()
    unique_ids = list(dict.fromkeys(body.ingestion_ids))

    for ingestion_id in unique_ids:
        item = (
            db.query(IntegrationIngestion)
            .filter(
                IntegrationIngestion.id == ingestion_id,
                IntegrationIngestion.review_status.isnot(None),
                IntegrationIngestion.source_system != "excel",
            )
            .first()
        )
        if not item:
            failed += 1
            results.append(
                CandidateReviewAnnotateResult(
                    ingestion_id=ingestion_id,
                    status="failed",
                    error_code="CANDIDATE_NOT_FOUND",
                    error_message="候选复核记录不存在。",
                )
            )
            continue
        from app.services.knowledge_governance import require_local_candidate
        try:
            require_local_candidate(db, item)
        except HTTPException as exc:
            failed += 1
            results.append(CandidateReviewAnnotateResult(
                ingestion_id=ingestion_id, status="failed", error_code="FEISHU_CANDIDATE_MANAGED",
                error_message=exc.detail["message"],
            ))
            continue
        if _candidate_is_locked(item):
            failed += 1
            results.append(
                CandidateReviewAnnotateResult(
                    ingestion_id=ingestion_id,
                    status="failed",
                    review_status=item.review_status,
                    error_code="CANDIDATE_LOCKED",
                    error_message="该候选已进入知识发布审核，不能再次标注。",
                )
            )
            continue

        payload, _knowledge = _candidate_payload_with_taxonomy_defaults(
            item.candidate_payload
        )
        review_metadata = dict(item.review_metadata or {})
        human_review = dict(
            payload.get("human_review")
            or review_metadata.get("human_review")
            or {}
        )
        human_review.update(
            build_quick_human_review(
                body.knowledge_value,
                include_in_training=body.include_in_training,
                notes=human_review.get("notes"),
            )
        )
        human_review["reviewer"] = current_user.username
        human_review["reviewed_at"] = reviewed_at.isoformat()
        human_review = normalize_human_review(human_review)

        payload["human_review"] = human_review
        selection = dict(payload.get("selection") or item.selection_metadata or {})
        selection["upstream_eligible"] = False
        payload["selection"] = selection
        review_metadata.pop("batch_model_admission", None)
        review_metadata["model_review"] = dict(
            payload.get("model_review")
            or review_metadata.get("model_review")
            or {}
        )
        review_metadata["human_review"] = human_review
        review_metadata["human_review_draft_version"] = current_draft_version(review_metadata)
        item.error_code = None
        item.error_message = None
        state = _persist_candidate_state(item, payload, review_metadata)
        item.reviewed_by = current_user.username
        item.reviewed_at = reviewed_at
        updated += 1
        results.append(
            CandidateReviewAnnotateResult(
                ingestion_id=ingestion_id,
                status="updated",
                review_status=state["review_status"],
            )
        )

    db.commit()
    return CandidateReviewBatchAnnotateResponse(
        updated=updated,
        failed=failed,
        results=results,
    )


def _model_annotate_candidate_review_once(
    ingestion_id: str,
    db: Session,
    current_user: User,
) -> CandidateReviewAnnotateResult:
    item = db.query(IntegrationIngestion).filter(
        IntegrationIngestion.id == ingestion_id,
        IntegrationIngestion.review_status.isnot(None),
        IntegrationIngestion.source_system != "excel",
    ).first()
    if not item:
        return CandidateReviewAnnotateResult(
            ingestion_id=ingestion_id,
            status="failed",
            error_code="CANDIDATE_NOT_FOUND",
            error_message="候选复核记录不存在。",
        )
    if _candidate_is_locked(item):
        return CandidateReviewAnnotateResult(
            ingestion_id=ingestion_id,
            status="failed",
            review_status=item.review_status,
            error_code="CANDIDATE_LOCKED",
            error_message="该候选已进入知识发布审核，不能再次模型标注。",
        )
    payload, knowledge = _candidate_payload_with_taxonomy_defaults(item.candidate_payload)
    draft = {
        "title": str(knowledge.get("title") or ""),
        "content": knowledge.get("content"),
        "recommended_reply": knowledge.get("recommended_reply"),
        "category_id": knowledge.get("category_id"),
        "business_type": knowledge.get("business_type"),
    }
    blockers = _model_annotation_blockers(knowledge)
    metadata = dict(item.review_metadata or {})
    if blockers:
        state = _persist_candidate_state(item, payload, metadata)
        return CandidateReviewAnnotateResult(
            ingestion_id=ingestion_id,
            status="failed",
            review_status=state["review_status"],
            error_code="DRAFT_INCOMPLETE",
            error_message="；".join(blockers),
        )
    active_prompt, active_prompt_version = get_confidence_prompt_for_candidate(
        item.created_at,
        db=db,
    )
    draft_version = current_draft_version(metadata)
    try:
        _complete_missing_reply_for_annotation(
            knowledge,
            metadata,
            actor=current_user.username,
        )
        draft["recommended_reply"] = knowledge.get("recommended_reply")
        draft_version = current_draft_version(metadata)
        model_review = annotate_transcribed_candidate(
            {
                "event_id": item.event_id,
                "draft": draft,
                "evidence_excerpt": str(knowledge.get("evidence_excerpt") or ""),
                "topic_evidence": _candidate_topic_evidence(item, payload),
                "source_conversation_id": item.source_conversation_id,
                "previous_model_review": dict(payload.get("model_review") or {}),
            },
            review_prompt=active_prompt,
            prompt_version=active_prompt_version,
        )
    except ModelAnnotationError as exc:
        metadata["model_annotation"] = {
            **dict(metadata.get("model_annotation") or {}),
            "status": "failed",
            "reason": str(exc),
            "draft_version": draft_version,
            "annotated_by": current_user.username,
        }
        state = _persist_candidate_state(item, payload, metadata)
        return CandidateReviewAnnotateResult(
            ingestion_id=ingestion_id,
            status="failed",
            review_status=state["review_status"],
            error_code=exc.error_code,
            error_message=str(exc),
        )
    _preserve_previous_candidate_model_review(payload, metadata)
    payload["model_review"] = model_review
    metadata["model_review"] = model_review
    metadata["model_annotation"] = {
        "status": "completed",
        "annotated_by": current_user.username,
        "requested_model": model_review.get("requested_model"),
        "resolved_model_version": model_review.get("resolved_model_version"),
        "prompt_version": active_prompt_version,
        "batch": True,
        "draft_version": draft_version,
        "annotated_at": datetime.utcnow().isoformat(),
    }
    state = _persist_candidate_state(item, payload, metadata)
    revision = _generate_pending_model_draft_revision(
        item,
        knowledge,
        model_review,
        requested_by=current_user.username,
    )
    return CandidateReviewAnnotateResult(
        ingestion_id=ingestion_id,
        status="updated",
        review_status=state["review_status"],
        model_draft_revision_status=revision.get("status"),
        error_code=revision.get("error_code"),
        error_message=revision.get("error_message"),
    )


@router.get("/candidate-model-automation")
def get_candidate_model_automation(
    task_page: int = Query(1, ge=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:submit")),
    task_filter: Literal["all", "failures"] = "all",
    include_results: bool = True,
):
    config = automation_settings(db)
    query = db.query(CandidateModelTask)
    total = query.count()
    if db.get_bind().dialect.name == "postgresql":
        failure_predicate = text(
            "EXISTS (SELECT 1 FROM json_array_elements(candidate_model_tasks.results) AS entry "
            "WHERE COALESCE((entry->>'failed')::int,0)>0 "
            "OR COALESCE((entry->>'submission_failed')::int,0)>0)"
        )
    else:
        failure_predicate = text(
            "EXISTS (SELECT 1 FROM json_each(candidate_model_tasks.results) AS entry "
            "WHERE json_extract(entry.value,'$.failed')>0 "
            "OR json_extract(entry.value,'$.submission_failed')>0)"
        )
    failures = query.filter(or_(CandidateModelTask.status == "failed", failure_predicate))
    failed_total = failures.count()
    selected = failures if task_filter == "failures" else query
    tasks = selected.order_by(CandidateModelTask.created_at.desc(), CandidateModelTask.id.desc()).offset(
        max(0, task_page - 1) * 10
    ).limit(10).all() if task_page else []
    active_query = query.filter(CandidateModelTask.status.in_(("queued", "running")))
    active = active_query.order_by(CandidateModelTask.created_at, CandidateModelTask.id).first()
    return {
        "enabled": config.enabled,
        "service_paused": bool(config.paused_at),
        "pause_reason": config.pause_reason,
        "paused_at": config.paused_at,
        "active_task": task_snapshot(active, include_results=False) if active else None,
        "active_task_total": active_query.count(),
        "failed_task_total": failed_total,
        "history_total": total,
        "tasks": [task_snapshot(task, include_results=include_results) for task in tasks],
        "task_total": failed_total if task_filter == "failures" else total, "task_page": task_page,
    }


@router.post("/candidate-model-automation:resume")
def resume_candidate_model_processing(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:submit")),
):
    config = automation_settings(db, lock=True)
    config.paused_at = None
    config.pause_reason = ""
    config.consecutive_network_failures = 0
    db.commit()
    return {"service_paused": False}


@router.put("/candidate-model-automation")
def update_candidate_model_automation(
    body: CandidateModelAutomationUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:submit")),
):
    config = automation_settings(db, lock=True)
    config.enabled = body.enabled
    config.requested_by = current_user.id
    config.updated_at = datetime.utcnow()
    db.commit()
    return {"enabled": config.enabled}


@router.post("/candidate-model-tasks", status_code=status.HTTP_202_ACCEPTED)
def create_candidate_model_task(
    body: CandidateModelTaskCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:submit")),
):
    if automation_settings(db, lock=True).paused_at:
        raise HTTPException(409, "模型服务异常，候选任务已暂停；请确认网关恢复后点击“恢复处理”。")
    task = enqueue_task(db, body.ingestion_ids, current_user.id)
    if task is None:
        raise HTTPException(409, "所选候选已在后台任务中，请查看已有任务进度。")
    db.commit()
    return task_snapshot(task)


@router.get("/candidate-model-tasks/{task_id}")
def get_candidate_model_task(
    task_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:submit")),
):
    task = db.get(CandidateModelTask, task_id)
    if not task:
        raise HTTPException(404, "模型后台任务不存在。")
    return task_snapshot(task)


@router.post(
    "/candidate-reviews:batch-model-annotate",
    response_model=CandidateReviewBatchAnnotateResponse,
)
def guarded_model_annotate_candidate_reviews(
    body: CandidateReviewBatchModelAnnotate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:submit")),
):
    """Keep the legacy synchronous endpoint within the worker's service gate."""
    with candidate_model_execution_slot(db.get_bind()) as locked:
        if not locked:
            raise HTTPException(409, "已有候选模型任务正在处理；请改用后台任务接口。")
        return _run_guarded_candidate_model_batch(body, db, current_user)


def _run_guarded_candidate_model_batch(
    body: CandidateReviewBatchModelAnnotate, db: Session, current_user: User,
) -> CandidateReviewBatchAnnotateResponse:
    config = automation_settings(db)
    if config.paused_at:
        raise HTTPException(409, config.pause_reason or "候选模型服务已保护性暂停。")
    db.commit()
    totals = {key: 0 for key in (
        "updated", "failed", "revisions_applied", "reannotated",
        "submitted", "reused", "submission_failed",
    )}
    results: list[CandidateReviewAnnotateResult] = []
    for ingestion_id in dict.fromkeys(body.ingestion_ids):
        config = automation_settings(db)
        if config.paused_at:
            raise HTTPException(409, config.pause_reason or "候选模型服务已保护性暂停。")
        db.commit()
        outcome = model_annotate_candidate_reviews(
            CandidateReviewBatchModelAnnotate(
                ingestion_ids=[ingestion_id],
                apply_model_revisions=body.apply_model_revisions,
                submit_ready=body.submit_ready,
            ), db, current_user,
        )
        for key in totals:
            totals[key] += getattr(outcome, key)
        results.extend(outcome.results)
        item = db.get(IntegrationIngestion, ingestion_id)
        if item:
            _mark_model_workflow_attempt(item, None)
        _record_service_outcome(automation_settings(db, lock=True), outcome.model_dump(mode="json"))
        db.commit()
        if automation_settings(db).paused_at:
            raise HTTPException(
                503,
                f"模型服务异常，已完成 {len(results)} 条；其余候选未处理。"
                "请确认网关恢复后使用后台任务继续，不要重复提交已处理项。",
            )
    return CandidateReviewBatchAnnotateResponse(**totals, results=results)


def model_annotate_candidate_reviews(
    body: CandidateReviewBatchModelAnnotate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:submit")),
):
    """Use the Prompt approved for each candidate's creation time."""
    updated = failed = 0
    results: list[CandidateReviewAnnotateResult] = []
    for ingestion_id in list(dict.fromkeys(body.ingestion_ids)):
        try:
            result = _model_annotate_candidate_review_once(
                ingestion_id,
                db,
                current_user,
            )
            db.commit()
        except Exception:
            db.rollback()
            logger.exception(
                "Unexpected batch model annotation failure for candidate %s",
                ingestion_id,
            )
            result = CandidateReviewAnnotateResult(
                ingestion_id=ingestion_id,
                status="failed",
                error_code="BATCH_MODEL_ANNOTATION_FAILED",
                error_message="批量模型初标发生异常，请重试该候选。",
            )
        results.append(result)
        if result.status == "updated":
            updated += 1
        else:
            failed += 1

    revisions_applied = reannotated = 0
    if getattr(body, "apply_model_revisions", False):
        for result in results:
            if result.status != "updated":
                continue
            if result.model_draft_revision_status == "generation_failed":
                result.status = "failed"
                updated -= 1
                failed += 1
                continue
            if result.model_draft_revision_status != "pending_human_apply":
                continue
            try:
                apply_candidate_review_model_revision(
                    result.ingestion_id,
                    db,
                    current_user,
                )
                result.revision_applied = True
                revisions_applied += 1
                refreshed = annotate_candidate_review_draft(
                    result.ingestion_id,
                    db,
                    current_user,
                )
            except Exception as exc:
                db.rollback()
                logger.exception(
                    "Batch model revision workflow failed for candidate %s",
                    result.ingestion_id,
                )
                result.status = "failed"
                model_error = exc.__cause__ if isinstance(exc.__cause__, ModelAnnotationError) else None
                result.error_code = model_error.error_code if model_error else "MODEL_REVISION_WORKFLOW_FAILED"
                result.error_message = (
                    str(exc.detail)
                    if isinstance(exc, HTTPException)
                    else "模型修订或重新初标发生异常，请重试该候选。"
                )
                updated -= 1
                failed += 1
                continue
            result.reannotated = True
            result.review_status = refreshed.review_status
            result.model_draft_revision_status = (
                refreshed.model_draft_revision or {}
            ).get("status")
            reannotated += 1
            if result.model_draft_revision_status == "generation_failed":
                revision = refreshed.model_draft_revision or {}
                result.status = "failed"
                result.error_code = revision.get("error_code")
                result.error_message = revision.get("error_message")
                updated -= 1
                failed += 1

        for result in results:
            if (
                result.status != "updated"
                or result.model_draft_revision_status == "pending_human_apply"
            ):
                continue
            try:
                item = db.query(IntegrationIngestion).filter(
                    IntegrationIngestion.id == result.ingestion_id,
                ).first()
                if not item:
                    raise ValueError("CANDIDATE_NOT_FOUND")
                state = _record_batch_model_admission(
                    item,
                    actor=current_user.username,
                )
                db.commit()
                result.review_status = state["review_status"]
            except Exception:
                db.rollback()
                logger.exception(
                    "Batch model admission failed for candidate %s",
                    result.ingestion_id,
                )
                result.status = "failed"
                result.error_code = "MODEL_AUTO_ADMISSION_FAILED"
                result.error_message = "模型自动准入计算异常，请重试该候选。"
                updated -= 1
                failed += 1

    submitted = reused = submission_failed = 0
    if getattr(body, "submit_ready", False):
        ready_ids = [
            result.ingestion_id
            for result in results
            if result.status == "updated" and result.review_status == "ready"
        ]
        result_by_id = {result.ingestion_id: result for result in results}
        for ingestion_id in ready_ids:
            result = result_by_id[ingestion_id]
            try:
                submission = submit_candidate_reviews(
                    CandidateReviewBatchSubmit(ingestion_ids=[ingestion_id]),
                    db,
                    current_user,
                )
                for submission_result in submission.results:
                    result.submission_status = submission_result.status
                    result.knowledge_id = submission_result.knowledge_id
                    if submission_result.status in {"submitted", "reused"}:
                        result.review_status = "submitted"
                    elif submission_result.status == "failed":
                        if submission_result.error_code == "DUPLICATE_REVIEW_REQUIRED":
                            result.review_status = "ready"
                        elif submission_result.error_code != "REVIEW_NOT_READY":
                            result.review_status = "failed"
                        result.error_code = submission_result.error_code
                        result.error_message = submission_result.error_message
                submitted += submission.submitted
                reused += submission.reused
                submission_failed += submission.failed
            except Exception:
                db.rollback()
                logger.exception(
                    "Batch candidate submission failed for candidate %s",
                    ingestion_id,
                )
                submission_failed += 1
                result.submission_status = "failed"
                result.error_code = "BATCH_SUBMISSION_FAILED"
                result.error_message = "候选送审发生异常，请单独重试。"
                continue

    return CandidateReviewBatchAnnotateResponse(
        updated=updated,
        failed=failed,
        revisions_applied=revisions_applied,
        reannotated=reannotated,
        submitted=submitted,
        reused=reused,
        submission_failed=submission_failed,
        results=results,
    )


@router.patch(
    "/candidate-reviews/{ingestion_id}",
    response_model=CandidateReviewListItem,
)
def update_candidate_review(
    ingestion_id: str,
    body: CandidateReviewUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:submit")),
):
    item = (
        db.query(IntegrationIngestion)
        .filter(
            IntegrationIngestion.id == ingestion_id,
            IntegrationIngestion.review_status.isnot(None),
            IntegrationIngestion.source_system != "excel",
        )
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Candidate review item not found.")
    from app.services.knowledge_governance import require_local_candidate
    require_local_candidate(db, item)
    # 受管来源先拒绝，避免在历史候选中继续触碰审核状态/草稿字段。
    raw_knowledge = (item.candidate_payload or {}).get("knowledge") or {}
    try:
        _ensure_candidate_origin_is_writable(raw_knowledge)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="机型配置信息由飞书专用同步维护，历史候选不能人工修改。",
        ) from exc
    if _candidate_is_locked(item):
        raise HTTPException(status_code=409, detail="Submitted candidate cannot be edited.")

    payload, knowledge = _candidate_payload_with_taxonomy_defaults(
        item.candidate_payload
    )
    draft_before = _candidate_draft_snapshot(knowledge)
    try:
        _ensure_candidate_origin_is_writable(knowledge)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="机型配置信息由飞书专用同步维护，历史候选不能人工修改。",
        ) from exc
    updates = body.model_dump(exclude_unset=True)
    if "knowledge_value" in updates:
        quick_review = build_quick_human_review(
            updates["knowledge_value"], include_in_training=False,
        )
        for field in ("usability", "decision"):
            updates.setdefault(field, quick_review[field])
        selection = dict(payload.get("selection") or item.selection_metadata or {})
        selection["upstream_eligible"] = False
        payload["selection"] = selection
    confirm_dedup_review = updates.pop("confirm_dedup_review", None)
    deduplication_sensitive_changed = False
    business_type_changed = False
    for field, payload_key in (
        ("title", "title"),
        ("subtitles", "subtitles"),
        ("content", "content"),
        ("evidence_excerpt", "evidence_excerpt"),
        ("knowledge_origin", "knowledge_origin"),
        ("business_type", "business_type"),
        ("category_id", "category_id"),
        ("applicable_scenes", "scene_tags"),
        ("applicable_categories", "applicable_categories"),
        ("applicable_brands", "applicable_brands"),
        ("applicable_models", "applicable_models"),
        ("related_standard_items", "related_standard_items"),
        ("recommended_reply", "recommended_reply"),
    ):
        if field in updates:
            value = updates.pop(field)
            if knowledge.get(payload_key) != value:
                deduplication_sensitive_changed = True
                if field == "business_type":
                    business_type_changed = True
            knowledge[payload_key] = value
    if business_type_changed:
        # 只有人工真正改过业务类型才记为人工结论。前端保存任意字段都会带上
        # 现有 business_type，若按「字段出现即人工」会把这个旧值冻结住，
        # 导致后续按品类纠正和源端回放都无法再修正。
        knowledge["business_type_source"] = "human"
    # 显式业务类型优先；只把“自营 + 非上门 12 类”纠正为聚合回收。
    # 聚合回收的品类库本来就包含手机等上门品类。
    normalized_business_type = _candidate_business_type(knowledge, payload)
    if knowledge.get("business_type") != normalized_business_type:
        knowledge["business_type"] = normalized_business_type
        selection = dict(payload.get("selection") or item.selection_metadata or {})
        reasons = [
            str(value)
            for value in (selection.get("reasons") or [])
            if str(value).strip()
        ]
        note = (
            "适用品类不在上门 12 类内，业务类型已按规则校正为聚合回收。"
            if normalized_business_type == "aggregated"
            else "业务类型已按适用品类校正为自营回收。"
        )
        if note not in reasons:
            reasons.append(note)
        selection["reasons"] = reasons
        payload["selection"] = selection
    payload["knowledge"] = knowledge

    review_metadata = dict(item.review_metadata or {})
    if {"knowledge_value", "usability", "decision"} & updates.keys():
        review_metadata.pop("batch_model_admission", None)
    draft_after = _candidate_draft_snapshot(knowledge)
    draft_changed = draft_before != draft_after
    _append_draft_revision_history(
        review_metadata,
        source="human_edit",
        before=draft_before,
        after=draft_after,
        actor=current_user.username,
    )
    if draft_changed:
        _invalidate_pending_model_revision(
            review_metadata,
            reason="候选草稿版本已变化，该修订稿基于旧草稿。",
        )
        payload.pop("model_review", None)
        review_metadata["model_review"] = {}
        review_metadata["model_annotation"] = {
            "status": "stale_after_draft_revision",
            "reason": "候选草稿或来源证据已修改，需要重新执行模型初标。",
            "draft_version": review_metadata.get("draft_version"),
        }
    if deduplication_sensitive_changed or confirm_dedup_review is False:
        review_metadata.pop("deduplication_confirmation", None)
    elif confirm_dedup_review is True:
        raw_deduplication = review_metadata.get("deduplication")
        try:
            deduplication = IntegrationDedupResponse.model_validate(raw_deduplication)
        except ValueError as exc:
            raise HTTPException(
                status_code=409,
                detail="当前候选尚未生成疑似重复命中，不能确认查重结果。",
            ) from exc
        if deduplication.action != "review_duplicate":
            raise HTTPException(
                status_code=409,
                detail="当前候选不存在需人工确认的疑似重复命中。",
            )
        review_metadata["deduplication_confirmation"] = _deduplication_confirmation(
            deduplication,
            current_user.username,
        )
    human_review = dict(
        payload.get("human_review")
        or review_metadata.get("human_review")
        or {}
    )
    human_review.update(updates)
    if {"knowledge_value", "usability", "decision"} & updates.keys():
        review_metadata["human_review_draft_version"] = current_draft_version(review_metadata)
    human_review["reviewer"] = current_user.username
    human_review["reviewed_at"] = datetime.utcnow().isoformat()
    human_review = normalize_human_review(human_review)

    payload["human_review"] = human_review

    review_metadata["human_review"] = human_review
    review_metadata["model_review"] = dict(
        payload.get("model_review")
        or review_metadata.get("model_review")
        or {}
    )
    item.error_code = None
    item.error_message = None
    _persist_candidate_state(item, payload, review_metadata)
    item.reviewed_by = current_user.username
    item.reviewed_at = datetime.utcnow()
    db.commit()
    db.refresh(item)
    return _candidate_review_item(item)


@router.post(
    "/candidate-reviews/{ingestion_id}/model-annotate",
    response_model=CandidateReviewListItem,
)
def annotate_candidate_review_draft(
    ingestion_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:submit")),
):
    """Annotate one saved draft and persist its recalculated candidate state.

    The annotation never writes the human review or creates a publication item.
    """
    item = (
        db.query(IntegrationIngestion)
        .filter(
            IntegrationIngestion.id == ingestion_id,
            IntegrationIngestion.review_status.isnot(None),
            IntegrationIngestion.source_system != "excel",
        )
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="候选复核记录不存在。")
    if _candidate_is_locked(item):
        raise HTTPException(status_code=409, detail="已送审候选不能重新模型标注。")
    payload, knowledge = _candidate_payload_with_taxonomy_defaults(item.candidate_payload)
    draft = {
        "title": str(knowledge.get("title") or ""),
        "content": knowledge.get("content"),
        "recommended_reply": knowledge.get("recommended_reply"),
        "category_id": knowledge.get("category_id"),
        "business_type": knowledge.get("business_type"),
    }
    blockers = _model_annotation_blockers(knowledge)
    metadata = dict(item.review_metadata or {})
    if blockers:
        _persist_candidate_state(item, payload, metadata)
        db.commit()
        raise HTTPException(
            409,
            "草稿完整性门禁未通过，暂不能模型标注：" + "；".join(blockers),
        )
    current_model_review = dict(
        payload.get("model_review") or metadata.get("model_review") or {}
    )
    if current_model_review and str(knowledge.get("recommended_reply") or "").strip():
        current_state = _candidate_state(item, payload, metadata)
        if current_state["next_action"] != "annotate_model":
            raise HTTPException(
                409,
                "当前模型初标已给出下一步动作，请先按候选状态修订草稿、补充证据或完成人工复核；"
                "修改草稿后保存即可重新模型标注。",
            )
    draft_version = current_draft_version(metadata)
    candidate = {
        "event_id": item.event_id,
        "draft": draft,
        "evidence_excerpt": str(knowledge.get("evidence_excerpt") or ""),
        "topic_evidence": _candidate_topic_evidence(item, payload),
        "source_conversation_id": item.source_conversation_id,
        "previous_model_review": dict(payload.get("model_review") or {}),
    }
    try:
        active_prompt, active_prompt_version = get_confidence_prompt_for_candidate(
            item.created_at,
            db=db,
        )
        _complete_missing_reply_for_annotation(
            knowledge, metadata, actor=current_user.username,
        )
        draft["recommended_reply"] = knowledge.get("recommended_reply")
        draft_version = current_draft_version(metadata)
        model_review = annotate_transcribed_candidate(
            candidate,
            review_prompt=active_prompt,
            prompt_version=active_prompt_version,
        )
    except ModelAnnotationError as exc:
        metadata["model_annotation"] = {
            **dict(metadata.get("model_annotation") or {}),
            "status": "failed",
            "reason": str(exc),
            "draft_version": draft_version,
            "annotated_by": current_user.username,
        }
        _persist_candidate_state(item, payload, metadata)
        db.commit()
        raise HTTPException(503, str(exc)) from exc
    _preserve_previous_candidate_model_review(payload, metadata)
    payload["model_review"] = model_review
    metadata["model_review"] = model_review
    metadata["model_annotation"] = {
        "status": "completed",
        "annotated_by": current_user.username,
        "requested_model": model_review.get("requested_model"),
        "resolved_model_version": model_review.get("resolved_model_version"),
        "prompt_version": model_review.get("prompt_version"),
        "draft_version": draft_version,
        "annotated_at": datetime.utcnow().isoformat(),
    }
    _persist_candidate_state(item, payload, metadata)
    _generate_pending_model_draft_revision(
        item,
        knowledge,
        model_review,
        requested_by=current_user.username,
    )
    db.commit()
    db.refresh(item)
    return _candidate_review_item(item)


@router.post(
    "/candidate-reviews/{ingestion_id}/model-revise",
    response_model=CandidateReviewListItem,
)
def revise_candidate_review_draft(
    ingestion_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:submit")),
):
    item = (
        db.query(IntegrationIngestion)
        .filter(
            IntegrationIngestion.id == ingestion_id,
            IntegrationIngestion.review_status.isnot(None),
            IntegrationIngestion.source_system != "excel",
        )
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="候选复核记录不存在。")
    from app.services.knowledge_governance import require_local_candidate
    require_local_candidate(db, item)
    if _candidate_is_locked(item):
        raise HTTPException(status_code=409, detail="已送审候选不能生成模型修订稿。")
    payload, knowledge = _candidate_payload_with_taxonomy_defaults(item.candidate_payload)
    metadata = dict(item.review_metadata or {})
    model_review = dict(payload.get("model_review") or metadata.get("model_review") or {})
    draft_version = current_draft_version(metadata)
    annotation = dict(metadata.get("model_annotation") or {})
    try:
        annotation_is_current = int(annotation.get("draft_version")) == draft_version
    except (TypeError, ValueError):
        annotation_is_current = (
            not metadata.get("draft_revision_history")
            and annotation.get("status") == "completed"
        )
    if not annotation_is_current:
        raise HTTPException(status_code=409, detail="模型初标已过期，请先重新标注当前草稿。")
    if model_draft_disposition(model_review) != "revision_required":
        raise HTTPException(status_code=409, detail="当前模型初标未要求修改知识草稿。")
    blockers = draft_blocking_reasons(knowledge)
    if blockers:
        raise HTTPException(
            status_code=409,
            detail="草稿完整性门禁未通过，暂不能生成模型修订稿：" + "；".join(blockers),
        )
    revision = _generate_pending_model_draft_revision(
        item,
        knowledge,
        model_review,
        requested_by=current_user.username,
    )
    db.commit()
    if revision.get("status") == "generation_failed":
        status_code = (
            502
            if revision.get("error_code") == "INCOMPLETE_REVISION"
            else 503
        )
        raise HTTPException(
            status_code,
            revision.get("error_message") or "模型修订稿生成失败。",
        )
    db.refresh(item)
    return _candidate_review_item(item)


@router.post(
    "/candidate-reviews/{ingestion_id}/model-revision:apply",
    response_model=CandidateReviewListItem,
)
def apply_candidate_review_model_revision(
    ingestion_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:submit")),
):
    item = (
        db.query(IntegrationIngestion)
        .filter(
            IntegrationIngestion.id == ingestion_id,
            IntegrationIngestion.review_status.isnot(None),
            IntegrationIngestion.source_system != "excel",
        )
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="候选复核记录不存在。")
    from app.services.knowledge_governance import require_local_candidate
    require_local_candidate(db, item)
    if _candidate_is_locked(item):
        raise HTTPException(status_code=409, detail="已送审候选不能采用模型修订稿。")
    payload, knowledge = _candidate_payload_with_taxonomy_defaults(item.candidate_payload)
    metadata = dict(item.review_metadata or {})
    revision = dict(metadata.get("model_draft_revision") or {})
    revised_draft = dict(revision.get("revised_draft") or {})
    if revision.get("status") != "pending_human_apply" or not revised_draft:
        raise HTTPException(status_code=409, detail="当前没有待人工采用的模型修订稿。")
    draft_version = current_draft_version(metadata)
    if int(revision.get("base_draft_version") or 0) != draft_version:
        raise HTTPException(status_code=409, detail="该修订稿基于旧草稿版本，不能采用；请重新生成修订稿。")
    before = _candidate_draft_snapshot(knowledge)
    knowledge["content"] = deepcopy(revised_draft.get("content") or knowledge.get("content"))
    knowledge["recommended_reply"] = str(revised_draft.get("recommended_reply") or "")
    payload["knowledge"] = knowledge
    payload.pop("model_review", None)
    next_draft_version = _append_draft_revision_history(
        metadata,
        source="model_revision_accepted",
        before=before,
        after=_candidate_draft_snapshot(knowledge),
        actor=current_user.username,
    )
    human_review = dict(
        payload.get("human_review")
        or metadata.get("human_review")
        or {}
    )
    human_review_version = metadata.get("human_review_draft_version")
    try:
        human_review_is_current = int(human_review_version) == draft_version
    except (TypeError, ValueError):
        human_review_is_current = False
    if (
        human_review_is_current
        and normalize_knowledge_value(human_review.get("knowledge_value")) == "worthy"
    ):
        # Human review owns the topic's value decision; the model owns draft quality.
        metadata["human_review_draft_version"] = next_draft_version
    revision.update({
        "status": "applied",
        "applied_by": current_user.username,
        "applied_at": datetime.utcnow().isoformat(),
    })
    metadata["model_draft_revision"] = revision
    metadata["model_draft_revisions"] = [
        {**entry, **revision}
        if isinstance(entry, dict) and entry.get("revision_id") == revision.get("revision_id")
        else entry
        for entry in metadata.get("model_draft_revisions", [])
    ]
    metadata["model_review"] = {}
    metadata["model_annotation"] = {
        "status": "stale_after_draft_revision",
        "reason": "模型修订稿已采用，需要重新执行模型初标。",
        "draft_version": next_draft_version,
    }
    item.candidate_payload = payload
    item.review_metadata = metadata
    _persist_candidate_state(item, payload, metadata)
    db.commit()
    db.refresh(item)
    return _candidate_review_item(item)


@router.post(
    "/candidate-reviews:batch-submit",
    response_model=CandidateReviewBatchSubmitResponse,
)
def submit_candidate_reviews(
    body: CandidateReviewBatchSubmit,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("knowledge:submit")),
):
    submitted = failed = reused = 0
    results: list[CandidateReviewSubmitResult] = []

    for ingestion_id in body.ingestion_ids:
        item = (
            db.query(IntegrationIngestion)
            .filter(
                IntegrationIngestion.id == ingestion_id,
                IntegrationIngestion.source_system != "excel",
            )
            .first()
        )
        if not item:
            failed += 1
            results.append(
                CandidateReviewSubmitResult(
                    ingestion_id=ingestion_id,
                    status="failed",
                    error_code="CANDIDATE_NOT_FOUND",
                    error_message="Candidate review item not found.",
                )
            )
            continue
        if item.knowledge_id:
            reused += 1
            results.append(
                CandidateReviewSubmitResult(
                    ingestion_id=item.id,
                    status="reused",
                    knowledge_id=item.knowledge_id,
                )
            )
            continue
        payload, _ = _candidate_payload_with_taxonomy_defaults(
            item.candidate_payload
        )
        from app.services.feishu_matching import queue_ingestion
        if queue_ingestion(db, item):
            db.commit()
            failed += 1
            results.append(CandidateReviewSubmitResult(
                ingestion_id=item.id, status="failed", error_code="FEISHU_ROUTED",
                error_message="该品类已走统一匹配与飞书草稿流程，请在草稿跟踪查看；无需中台提交审核。",
            ))
            continue
        review_metadata = dict(item.review_metadata or {})
        try:
            _ensure_candidate_origin_is_writable(payload["knowledge"])
        except ValueError:
            item.review_status = "failed"
            item.status = "candidate_failed"
            item.error_code = "KNOWLEDGE_ORIGIN_MANAGED"
            item.error_message = (
                "机型配置信息由飞书专用同步维护，历史候选不能提交入库。"
            )
            db.commit()
            failed += 1
            results.append(
                CandidateReviewSubmitResult(
                    ingestion_id=item.id,
                    status="failed",
                    error_code="KNOWLEDGE_ORIGIN_MANAGED",
                    error_message=item.error_message,
                )
            )
            continue
        state = _persist_candidate_state(item, payload, review_metadata)
        if not state["eligible"]:
            db.commit()
            failed += 1
            results.append(
                CandidateReviewSubmitResult(
                    ingestion_id=item.id,
                    status="failed",
                    error_code="REVIEW_NOT_READY",
                    error_message=(
                        "候选未通过送审门禁："
                        + "；".join(state["blocking_reasons"])
                    ),
                )
            )
            continue

        try:
            normalized_payload = payload
            _ensure_candidate_origin_is_writable(
                normalized_payload["knowledge"]
            )
            candidate = IntegrationCandidate.model_validate(normalized_payload)
            category = (
                db.query(Category)
                .filter(Category.id == candidate.knowledge.category_id)
                .first()
            )
            if not category:
                raise ValueError("CATEGORY_NOT_FOUND")
            content = _candidate_content(candidate.knowledge.model_dump(mode="json"))
            decision = check_duplicate(
                db,
                title=candidate.knowledge.title,
                subtitles=candidate.knowledge.subtitles,
                content=content,
                scene_tags=candidate.knowledge.scene_tags,
                knowledge_origin=candidate.knowledge.knowledge_origin,
                business_type=candidate.knowledge.business_type,
                applicable_categories=candidate.knowledge.applicable_categories,
            )
            deduplication = _to_dedup_response(decision)
            if decision.action == "block_duplicate":
                raise ValueError("DUPLICATE_BLOCKED")
            if not _deduplication_confirmation_matches(
                dict((item.review_metadata or {}).get("deduplication_confirmation") or {}),
                decision,
            ):
                review_metadata = dict(item.review_metadata or {})
                review_metadata["deduplication"] = deduplication.model_dump(mode="json")
                review_metadata.pop("deduplication_confirmation", None)
                item.review_metadata = review_metadata
                item.review_status = "ready"
                item.status = "candidate_ready"
                item.error_code = "DUPLICATE_REVIEW_REQUIRED"
                item.error_message = _deduplication_review_message(deduplication)
                db.commit()
                failed += 1
                results.append(
                    CandidateReviewSubmitResult(
                        ingestion_id=item.id,
                        status="failed",
                        error_code="DUPLICATE_REVIEW_REQUIRED",
                        error_message=item.error_message,
                    )
                )
                continue

            deduplication_metadata = deduplication.model_dump(mode="json")
            deduplication_metadata["candidate_review"] = {
                "ingestion_id": item.id,
                "model_review": dict((item.review_metadata or {}).get("model_review") or {}),
                "human_review": dict((item.review_metadata or {}).get("human_review") or {}),
                "deduplication_confirmation": dict(
                    (item.review_metadata or {}).get("deduplication_confirmation") or {}
                ),
            }
            knowledge = Knowledge(
                id=_generate_knowledge_id(db),
                title=candidate.knowledge.title,
                subtitles=candidate.knowledge.subtitles,
                content=content,
                knowledge_origin=candidate.knowledge.knowledge_origin,
                business_type=candidate.knowledge.business_type,
                category_id=candidate.knowledge.category_id,
                status=KnowledgeStatus.REVIEW,
                source="automation",
                source_session_id=candidate.source.conversation_id,
                quality_score=candidate.selection.confidence,
                applicable_scenes=candidate.knowledge.scene_tags,
                applicable_categories=candidate.knowledge.applicable_categories,
                applicable_brands=candidate.knowledge.applicable_brands,
                applicable_models=candidate.knowledge.applicable_models,
                related_standard_items=candidate.knowledge.related_standard_items,
                deduplication_metadata=deduplication_metadata,
                created_by=current_user.username,
                updated_by=current_user.username,
            )
            db.add(knowledge)
            db.flush()
            if decision.embedding:
                save_embedding(
                    db,
                    knowledge=knowledge,
                    content_hash=decision.content_hash,
                    embedding=decision.embedding,
                    title_embedding=decision.title_embedding,
                    content_embedding=decision.content_embedding,
                )
            ensure_search_embeddings(db, knowledge)
            item.knowledge_id = knowledge.id
            item.review_status = "submitted"
            item.status = (
                "review_duplicate"
                if decision.action == "review_duplicate"
                else "review_submitted"
            )
            item.submitted_at = datetime.utcnow()
            item.error_code = None
            item.error_message = None
            _persist_candidate_state(
                item,
                normalized_payload,
                dict(item.review_metadata or {}),
            )
            db.commit()
            submitted += 1
            results.append(
                CandidateReviewSubmitResult(
                    ingestion_id=item.id,
                    status="submitted",
                    knowledge_id=knowledge.id,
                )
            )
        except EmbeddingServiceUnavailable as exc:
            db.rollback()
            item = db.query(IntegrationIngestion).filter(IntegrationIngestion.id == ingestion_id).first()
            if item:
                item.review_status = "failed"
                item.status = "candidate_failed"
                item.error_code = "DEDUP_UNAVAILABLE"
                item.error_message = str(exc)[:512]
                db.commit()
            failed += 1
            results.append(
                CandidateReviewSubmitResult(
                    ingestion_id=ingestion_id,
                    status="failed",
                    error_code="DEDUP_UNAVAILABLE",
                    error_message=str(exc),
                )
            )
        except ValueError as exc:
            db.rollback()
            raw_error = str(exc)
            error_code = (
                raw_error
                if raw_error
                in {
                    "CATEGORY_NOT_FOUND",
                    "DUPLICATE_BLOCKED",
                    "KNOWLEDGE_ORIGIN_MANAGED",
                }
                else "CANDIDATE_PAYLOAD_INVALID"
            )
            error_message = {
                "CATEGORY_NOT_FOUND": "category_id does not exist in the current taxonomy.",
                "DUPLICATE_BLOCKED": "Candidate matches an existing knowledge item and was not ingested.",
                "KNOWLEDGE_ORIGIN_MANAGED": (
                    "机型配置信息由飞书专用同步维护，历史候选不能提交入库。"
                ),
            }.get(error_code, raw_error)
            item = db.query(IntegrationIngestion).filter(IntegrationIngestion.id == ingestion_id).first()
            if item:
                item.review_status = "failed"
                item.status = "candidate_failed"
                item.error_code = error_code
                item.error_message = error_message[:512]
                db.commit()
            failed += 1
            results.append(
                CandidateReviewSubmitResult(
                    ingestion_id=ingestion_id,
                    status="failed",
                    error_code=error_code,
                    error_message=error_message,
                )
            )
        except Exception:
            db.rollback()
            logger.exception(
                "Unexpected error while submitting candidate review %s",
                ingestion_id,
            )
            error_code = "CANDIDATE_SUBMIT_FAILED"
            error_message = "Unexpected error while creating knowledge from candidate."
            item = db.query(IntegrationIngestion).filter(IntegrationIngestion.id == ingestion_id).first()
            if item:
                item.review_status = "failed"
                item.status = "candidate_failed"
                item.error_code = error_code
                item.error_message = error_message
                db.commit()
            failed += 1
            results.append(
                CandidateReviewSubmitResult(
                    ingestion_id=ingestion_id,
                    status="failed",
                    error_code=error_code,
                    error_message=error_message,
                )
            )

    return CandidateReviewBatchSubmitResponse(
        submitted=submitted,
        failed=failed,
        reused=reused,
        results=results,
    )


@router.get(
    "/ingestions/{ingestion_id}",
    response_model=IntegrationIngestionResponse,
)
def get_ingestion(
    ingestion_id: str,
    db: Session = Depends(get_db),
    _: None = Depends(require_integration_key),
):
    item = db.query(IntegrationIngestion).filter(IntegrationIngestion.id == ingestion_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Ingestion not found.")
    return _to_ingestion_response(item)
