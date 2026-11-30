"""A separate, no-fit gate for a frozen offline reranker and pre-sealed replay evidence."""

import math
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy.orm import Session

from app.services.blind_label_cycle import _collect_retrieval, _normalize, _rank
from app.services.blind_label_learning import LearningReviewError, load_learning_review
from app.services.blind_label_replay import ReplayManifest


MIN_INDEPENDENT_CASES = 10
MIN_INDEPENDENT_TARGETS = 3
RETRIEVAL_ISSUES = {"ranking", "retrieval_missed"}
SHA256 = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class FrozenReranker(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal[1]
    type: Literal["semantic_title_overlap_reranker"]
    similarity_weight: Literal[1.0]
    title_bigram_overlap_weight: float = Field(gt=0, le=1, allow_inf_nan=False)
    scope: Literal["returned_candidates_within_knowledge_origin"]
    production_approved: Literal[False]

    @model_validator(mode="after")
    def valid_fitted_grid(self):
        grid = self.title_bigram_overlap_weight * 20
        if not math.isclose(grid, round(grid), rel_tol=0, abs_tol=1e-10) or round(grid) < 1:
            raise ValueError("invalid fitted weight")
        return self


class CandidateInputs(BaseModel):
    model_config = ConfigDict(strict=True)

    retrieval_manifest_sha256: SHA256
    embedding_model: str = Field(min_length=1, max_length=256)


class TrainingStatus(BaseModel):
    model_config = ConfigDict(strict=True)

    status: Literal["offline_candidate"]


class TrainingReport(BaseModel):
    # The cycle report also contains discovery and internal validation metrics;
    # neither is a source of features or acceptance labels here.
    model_config = ConfigDict(strict=True)

    schema_version: Literal[1]
    scope: Literal["offline_only"]
    published: Literal[False]
    training: TrainingStatus
    candidate: FrozenReranker
    inputs: CandidateInputs


def _review_targets(db: Session, manifest: ReplayManifest) -> set[str] | None:
    targets = set()
    for case in manifest.cases:
        try:
            detail = load_learning_review(db, case.work_order_id)
        except LearningReviewError as exc:
            if exc.status_code != 409:
                raise
            return None
        review = detail["review"] or {}
        if (not detail["replay_eligible"] or review.get("id") != case.review_id
                or review.get("issue_type") not in RETRIEVAL_ISSUES or not review.get("knowledge_id")):
            return None
        targets.add(review["knowledge_id"])
    return targets


def accept_candidate(
    db: Session, candidate: FrozenReranker, development: ReplayManifest, independent: ReplayManifest,
) -> dict:
    """Evaluate, never select or fit weights. Call within one read-only DB snapshot."""
    result = {"schema_version": 1, "scope": "independent_offline_retrieval_only",
              "independent_requested": len(independent.cases), "independent_evaluated": 0,
              "accepted": False, "published": False}

    def stop(status, **fields):
        return {**result, "status": status, **fields}

    if any(case.scope_evidence != "server_capture" for case in independent.cases):
        return stop("server_capture_required")
    old_orders = {case.work_order_id for case in development.cases}
    old_questions = {_normalize(case.request.normalized_question) for case in development.cases}
    new_questions = {_normalize(case.request.normalized_question) for case in independent.cases}
    if old_orders.intersection(case.work_order_id for case in independent.cases) or old_questions & new_questions:
        return stop("development_overlap")
    if len(new_questions) != len(independent.cases):
        return stop("duplicate_independent_questions")
    if len(new_questions) < MIN_INDEPENDENT_CASES:
        return stop("insufficient_independent_evidence")

    old_targets = _review_targets(db, development)
    if old_targets is None:
        return stop("development_review_changed")
    new_targets = _review_targets(db, independent)
    if new_targets is None:
        return stop("independent_review_changed")
    if old_targets & new_targets:
        return stop("development_target_overlap")
    if len(new_targets) < MIN_INDEPENDENT_TARGETS:
        return stop("insufficient_independent_evidence", independent_targets=len(new_targets))

    retrieval, cases = _collect_retrieval(db, independent)
    result.update(independent_evaluated=len(cases), independent_targets=len(new_targets),
                  replay_outcomes=retrieval["summary"]["outcomes"])
    if len(cases) != len(independent.cases):
        return stop("independent_replay_incomplete")
    paired = [(case.baseline_position, _rank(case, candidate.title_bigram_overlap_weight)) for case in cases]
    old_top3 = sum(old is not None and old <= 3 for old, _ in paired)
    new_top3 = sum(new is not None and new <= 3 for _, new in paired)
    regressed = sum(old is not None and (new is None or new > old) for old, new in paired)
    accepted = new_top3 > old_top3 and regressed == 0
    return stop("accepted_offline" if accepted else "independent_gate_failed", accepted=accepted,
                baseline_top3=old_top3, candidate_top3=new_top3, regressed=regressed,
                improved=sum(old is not None and new is not None and new < old for old, new in paired),
                absent_from_baseline_window=sum(old is None for old, _ in paired))
