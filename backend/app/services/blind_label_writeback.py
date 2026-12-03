"""Apply one pre-approved text correction to the isolated knowledge snapshot."""

from copy import deepcopy
from datetime import datetime, timezone
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy.orm import Session

from app.models.blind_labeling import BlindLabelLearningReview
from app.models.knowledge import Knowledge, KnowledgeChangeLog, KnowledgeVectorTask
from app.models.user import User
from app.routes.auth import has_permission
from app.routes.knowledge import (
    _change_log_from_snapshots, _enqueue_manual_vectorization, _invalidate_knowledge_vectors,
    _knowledge_vector_content_hash, _vector_task_table_available,
)
from app.services.blind_label_learning import LearningReviewError, _knowledge_version, _review_context

SHA256 = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Identity = Annotated[str, StringConstraints(min_length=1, max_length=64)]
Quote = Annotated[str, StringConstraints(min_length=1, max_length=3000)]


class ApprovedCorrection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    schema_version: Literal[1]
    work_order_id: Identity
    review_id: int = Field(gt=0)
    evidence_version: SHA256
    knowledge_id: Identity
    knowledge_version: SHA256
    approved_by_user_id: Identity
    proof_sha256: SHA256
    # The separately retained proof is an independently reviewed source/contrast,
    # not the ranking model's metrics or its self-reported reasoning.
    proof_kind: Literal["authoritative_rule_checked", "independent_case_comparison"]
    verdict: Literal["exact_change_verified"]
    before: Quote
    after: Quote

    @model_validator(mode="after")
    def validate_literal_change(self):
        if not self.before.strip() or not self.after.strip() or self.before.strip() == self.after.strip():
            raise ValueError("a non-empty, substantive edit is required")
        # Reject common high-risk tokens. This is defense in depth, not redaction approval.
        if re.search(r"(?i)https?://|\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|(?<!\d)\d{11,}(?!\d)|[\x00-\x08\x0b\x0c\x0e-\x1f]", self.after):
            raise ValueError("unsupported sensitive or external literal")
        return self


class ReviewedCorrectionProof(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    schema_version: Literal[1]
    work_order_id: Identity
    review_id: int = Field(gt=0)
    evidence_version: SHA256
    knowledge_id: Identity
    knowledge_version: SHA256
    approved_by_user_id: Identity
    proof_kind: Literal["authoritative_rule_checked", "independent_case_comparison"]
    verdict: Literal["exact_change_verified"]
    before: Quote
    after: Quote
    reviewed_source_reference: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    reviewed_rationale: Quote

    def matches(self, plan: ApprovedCorrection) -> bool:
        return (bool(self.reviewed_source_reference.strip() and self.reviewed_rationale.strip())
                and self.model_dump(exclude={"reviewed_source_reference", "reviewed_rationale"})
                == plan.model_dump(exclude={"proof_sha256"}))


class CorrectionRefused(Exception):
    """A stable machine-readable, non-sensitive rejection reason."""


def _patched_content(content, before: str, after: str) -> dict:
    if not isinstance(content, dict) or not isinstance(content.get("blocks"), list):
        raise CorrectionRefused("unsupported_content_shape")
    change = deepcopy(content)
    count = 0
    for block in change["blocks"]:
        if not isinstance(block, dict) or block.get("type") != "text" or not isinstance(block.get("value"), str):
            continue
        value = block["value"]
        first = value.find(before)
        if first < 0:
            continue
        # Also count overlapping repetitions as ambiguous.
        if count or value.find(before, first + 1) >= 0:
            raise CorrectionRefused("ambiguous_old_quote")
        block["value"] = value[:first] + after + value[first + len(before):]
        count += 1
    if count != 1:
        raise CorrectionRefused("old_quote_not_found")
    return change


def apply_approved_correction(db: Session, plan: ApprovedCorrection, plan_digest: str, *, apply: bool) -> dict:
    """Preview or apply under caller isolation; no commit and no embedding calls here."""
    if not re.fullmatch(r"[a-f0-9]{64}", plan_digest):
        raise CorrectionRefused("invalid_plan_digest")
    reviewer = db.get(User, plan.approved_by_user_id)
    if not reviewer or not reviewer.is_active or not has_permission(reviewer, "knowledge:edit_published"):
        raise CorrectionRefused("approver_not_authorized")
    item_query = db.query(Knowledge).filter(Knowledge.id == plan.knowledge_id)
    item = item_query.one_or_none()
    if item is None or item.knowledge_origin != "business_accumulation" or not _knowledge_version(item):
        raise CorrectionRefused("knowledge_not_published_business_article")
    audit_id = "kcl-br-" + plan_digest[:54]
    old = db.get(KnowledgeChangeLog, audit_id)
    if old is not None:
        expected_content = old.after_data.get("content") if isinstance(old.after_data, dict) else None
        if old.knowledge_id != item.id or not isinstance(expected_content, dict) or expected_content != item.content:
            raise CorrectionRefused("applied_revision_no_longer_current")
        entries = db.query(KnowledgeVectorTask.status).filter(
            KnowledgeVectorTask.knowledge_id == item.id,
            KnowledgeVectorTask.content_hash == _knowledge_vector_content_hash(item),
            KnowledgeVectorTask.status != "superseded",
        ).order_by(KnowledgeVectorTask.created_at.desc()).limit(1).all()
        if not entries:
            raise CorrectionRefused("applied_revision_vector_task_missing")
        return {"status": "already_applied", "vector_task_status": entries[0][0]}
    if _knowledge_version(item) != plan.knowledge_version:
        raise CorrectionRefused("knowledge_version_changed")
    try:
        evidence, review, _ = _review_context(db, plan.work_order_id, lock=apply)
    except LearningReviewError as exc:
        if exc.status_code == 409:
            raise CorrectionRefused("review_unavailable") from None
        raise
    if (not isinstance(review, BlindLabelLearningReview) or review.id != plan.review_id
            or review.issue_type != "knowledge_issue" or review.evidence_version != plan.evidence_version
            or evidence["evidence_version"] != plan.evidence_version):
        raise CorrectionRefused("review_or_evidence_changed")
    if review.knowledge_id != item.id or review.knowledge_version != plan.knowledge_version:
        raise CorrectionRefused("review_target_mismatch")
    if plan.approved_by_user_id == review.reviewer_id:
        raise CorrectionRefused("independent_reviewer_required")
    if not any(row["knowledge_id"] == item.id and row["knowledge_state"] == "snapshot_matches"
               and row["knowledge_version"] == plan.knowledge_version for row in evidence["candidates"]):
        raise CorrectionRefused("knowledge_not_supported_by_frozen_case")
    content = _patched_content(item.content, plan.before, plan.after)
    if not _vector_task_table_available(db):
        raise CorrectionRefused("vector_queue_unavailable")
    if not apply:
        return {"status": "ready", "vector_task_status": None}
    # Follow review saving's order (work order, then knowledge). Under SERIALIZABLE,
    # a concurrent knowledge update either conflicts or is already in the working snapshot.
    item = item_query.with_for_update().populate_existing().one()
    if _knowledge_version(item) != plan.knowledge_version:
        raise CorrectionRefused("knowledge_version_changed")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    actor = reviewer.username
    audit = _change_log_from_snapshots(item, changed_by=actor, before_data={"content": item.content},
                                       after_data={"content": content}, created_at=now)
    if audit is None:
        raise CorrectionRefused("no_content_change")
    audit.id = audit_id
    db.add(audit)
    item.content, item.updated_at, item.updated_by = content, now, actor
    _invalidate_knowledge_vectors(db, item.id)
    task = _enqueue_manual_vectorization(db, item, requested_by=actor)
    return {"status": "applied", "vector_task_status": task.status}
