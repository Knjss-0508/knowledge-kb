import json
from datetime import date, datetime, time, timedelta
from inspect import signature
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, func, update
from sqlalchemy.orm import selectinload, sessionmaker

from app.models.blind_labeling import (
    POOL_STATE_ACTIVE,
    POOL_STATE_RETIRED,
    BlindLabelAnnotation,
    BlindLabelArbitration,
    BlindLabelAssignment,
    BlindLabelBatch,
    BlindLabelLearningReview,
    BlindLabelWorkOrder,
)
from app.models.integration import RetrievalQualityEvent
from app.models.knowledge import Category, Knowledge, KnowledgeStatus
from app.models.user import User
from app.routes.blind_labeling import (
    _as_date,
    _as_datetime,
    _resolve_date_range,
    arbitrate_work_order,
    get_my_batch,
    list_my_assignments,
    release_assignment_compat,
    release_my_assignment,
    require_blind_annotator,
    require_blind_label_release_access,
)
from app.schemas.blind_labeling import BlindLabelClaimRequest, BlindLabelReleaseRequest
from app.services.blind_labeling import (
    BLIND_LABEL_AUTO_RELEASE_REASON,
    BLIND_LABEL_BATCH_SIZE,
    BLIND_LABEL_MAX_ASSIGNMENTS,
    BLIND_LABEL_MAX_TOP1_SCORE_EXCLUSIVE,
    _choose_assignments,
    _assignment_matches_activity_range,
    annotation_ranking,
    annotation_counts_for,
    assignment_activity_range_condition,
    batch_summary,
    claim_batch,
    consensus_for_work_order,
    current_batch,
    ensure_work_orders,
    is_session_number,
    mark_assignment_started,
    overview,
    public_assignment_detail,
    release_expired_assignments,
    release_assignment,
    retire_session_work_orders,
    session_number_snapshot,
    submit_assignment,
    work_order_status,
)
from app.services.work_order_log_verdicts import VERDICT_SESSION


_QUESTION_FORM_ID_UNSET = object()


def _build_threshold_event(
    *,
    event_id: str,
    conversation_id: str,
    source_kind: str,
    top_rerank_score: float,
    candidate_snapshot: list[dict],
    candidate_origins: list[str],
    question_form_id: str | None | object = _QUESTION_FORM_ID_UNSET,
) -> RetrievalQualityEvent:
    return RetrievalQualityEvent(
        id=event_id,
        idempotency_key=f"key-{event_id}",
        source_system="test",
        conversation_id=conversation_id,
        question_form_id=(
            conversation_id
            if question_form_id is _QUESTION_FORM_ID_UNSET
            else question_form_id
        ),
        request_id=f"request-{event_id}",
        source_kind=source_kind,
        query_text="分数门槛测试",
        candidate_count=len(candidate_snapshot),
        top_knowledge_id=str(candidate_snapshot[0]["knowledge_id"]),
        top_rerank_score=top_rerank_score,
        score_threshold=0.42,
        outcome="accepted",
        request_status="success",
        candidate_snapshot=candidate_snapshot,
        event_metadata={"candidate_origins": candidate_origins},
        created_at=datetime.utcnow(),
    )


@pytest.fixture()
def db():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    tables = [
        User.__table__,
        Category.__table__,
        Knowledge.__table__,
        RetrievalQualityEvent.__table__,
        BlindLabelBatch.__table__,
        BlindLabelWorkOrder.__table__,
        BlindLabelAssignment.__table__,
        BlindLabelAnnotation.__table__,
        BlindLabelArbitration.__table__,
        BlindLabelLearningReview.__table__,
    ]
    for table in tables:
        table.create(engine)
    session = sessionmaker(bind=engine)()
    category = Category(id="cat-phone", name="手机", level=1)
    session.add(category)
    for index in range(1, 4):
        session.add(
            Knowledge(
                id=f"biz-{index}",
                knowledge_origin="business_accumulation",
                business_type="aggregated",
                title=f"业务知识 {index}",
                content={"type": "text", "value": f"正文 {index}"},
                category_id=category.id,
                status=KnowledgeStatus.PUBLISHED,
                created_by="seed",
            )
        )
    session.add(
        Knowledge(
            id="std-1",
            knowledge_origin="headquarters_standard",
            business_type="aggregated",
            title="总部知识",
            content={"type": "text", "value": "总部正文"},
            category_id=category.id,
            status=KnowledgeStatus.PUBLISHED,
            created_by="seed",
        )
    )
    for user_id in ("u1", "u2", "u3", "u4", "u5", "u6"):
        session.add(
            User(
                id=user_id,
                username=user_id,
                password_hash="unused",
                role="junior_support",
                is_active=True,
            )
        )
    session.add(
        RetrievalQualityEvent(
            id="event-1",
            idempotency_key="event-key-1",
            source_system="test",
            conversation_id="conversation-1",
            question_form_id="question-form-1",
            request_id="request-1",
            source_kind="reply",
            query_text="手机屏幕问题",
            candidate_count=4,
            top_knowledge_id="biz-1",
            top_rerank_score=0.79,
            score_threshold=0.42,
            outcome="accepted",
            request_status="success",
            candidate_snapshot=[
                {
                    "knowledge_id": f"biz-{index}",
                    "rank": index,
                    "title": f"业务知识 {index}",
                    "final_score": 0.79 - index * 0.01,
                    "knowledge_origin": "business_accumulation",
                }
                for index in range(1, 4)
            ],
            event_metadata={"candidate_origins": ["business_accumulation"] * 3},
            created_at=datetime.utcnow(),
        )
    )
    session.add(
        RetrievalQualityEvent(
            id="event-standard",
            idempotency_key="event-key-standard",
            source_system="test",
            conversation_id="conversation-standard",
            question_form_id="question-form-standard",
            request_id="request-standard",
            source_kind="standard",
            query_text="总部问题",
            candidate_count=1,
            top_knowledge_id="std-1",
            top_rerank_score=0.9,
            score_threshold=0.42,
            outcome="accepted",
            request_status="success",
            candidate_snapshot=[
                {
                    "knowledge_id": "std-1",
                    "rank": 1,
                    "title": "总部知识",
                    "knowledge_origin": "headquarters_standard",
                }
            ],
            event_metadata={"candidate_origins": ["headquarters_standard"]},
            created_at=datetime.utcnow(),
        )
    )
    session.commit()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _all_refs(assignment):
    return [item["candidate_ref"] for item in assignment.work_order.candidate_snapshot]


def _finish_for_sample_preview(db, work_order, *, choice=None, task_reasons=()):
    annotations = []
    for index, user_id in enumerate(("u1", "u2", "u3"), start=0):
        assignment = BlindLabelAssignment(
            id=f"{work_order.id}-assignment-{index}",
            batch_id=f"{work_order.id}-batch-{index}",
            work_order_id=work_order.id,
            user_id=user_id,
            status="completed",
            task_reason_code=task_reasons[index] if index < len(task_reasons) else "",
        )
        db.add(BlindLabelBatch(id=assignment.batch_id, user_id=user_id, status="completed"))
        db.add(assignment)
        for candidate in work_order.candidate_snapshot:
            if choice is not None and candidate["candidate_ref"] != choice:
                continue
            annotation = BlindLabelAnnotation(
                id=f"{assignment.id}-{candidate['candidate_ref']}",
                assignment_id=assignment.id,
                work_order_id=work_order.id,
                user_id=user_id,
                candidate_ref=candidate["candidate_ref"],
                verdict="referable" if choice else "not_referable",
                reason_code="" if choice else "topic_irrelevant",
                reason="私人标注说明",
            )
            db.add(annotation)
            annotations.append(annotation)
    return annotations


def _work_order_for_sample_preview(db, identifier, *, pool_state=POOL_STATE_ACTIVE):
    candidates = []
    for index, knowledge_id in enumerate(("biz-1", "biz-2", "biz-3"), start=1):
        knowledge = db.get(Knowledge, knowledge_id)
        candidates.append({
            "candidate_ref": f"c{index}",
            "knowledge_id": knowledge.id,
            "rank": index,
            "title": knowledge.title,
            "content": knowledge.content,
        })
    order = BlindLabelWorkOrder(
        id=identifier,
        conversation_id=f"private-conversation-{identifier}",
        query_text="私人问题原文",
        category_id="cat-phone",
        assignment_limit=3,
        candidate_snapshot=candidates,
        pool_state=pool_state,
    )
    db.add(order)
    return order


def test_learning_preview_keeps_unselected_candidates_unknown_and_hides_raw_data(db):
    from app.services.blind_label_learning import preview_learning_samples

    order = _work_order_for_sample_preview(db, "learning-1")
    _finish_for_sample_preview(db, order, choice="c2")
    db.commit()
    result = preview_learning_samples(db, category_id="cat-phone")
    sample, = result["items"]
    assert sample["suggested_track"] == "ranking_review"
    assert sample["review_status"] == "pending_review"
    assert [item["verdict"] for item in sample["candidates"]] == [None, "referable", None]
    assert sample["candidates"][1]["knowledge_state"] == "snapshot_matches"
    assert "私人" not in json.dumps(result, ensure_ascii=False)
    assert "private-conversation" not in json.dumps(result)
    assert "reason" not in sample["candidates"][0]

    db.get(Knowledge, "biz-2").content = {"type": "text", "value": "新版本"}
    db.commit()
    changed, = preview_learning_samples(db)["items"]
    assert changed["suggested_track"] == "knowledge_review"
    assert changed["candidates"][1]["knowledge_state"] == "snapshot_differs"
    assert changed["evidence_version"] != sample["evidence_version"]


def test_learning_preview_is_bounded_and_distinguishes_missing_signals_from_proof(db):
    from app.services.blind_label_learning import preview_learning_samples

    first = _work_order_for_sample_preview(db, "learning-1")
    second = _work_order_for_sample_preview(db, "learning-2")
    third = _work_order_for_sample_preview(db, "learning-3", pool_state=POOL_STATE_RETIRED)
    fourth = _work_order_for_sample_preview(db, "learning-4")
    _finish_for_sample_preview(db, first)
    _finish_for_sample_preview(db, second, task_reasons=["knowledge_missing"] * 3)
    _finish_for_sample_preview(db, third, choice="c2")
    fourth_votes = _finish_for_sample_preview(db, fourth, task_reasons=["knowledge_exists_not_recalled"] * 3)
    # One annotator disagrees with the other two on the fourth order.
    fourth_votes[0].verdict = "referable"
    db.commit()

    page = preview_learning_samples(db, scan_limit=1)
    assert page["scanned"] == 1
    assert page["items"][0]["suggested_track"] == "evidence_review"
    assert page["next_cursor"] == "learning-1"
    page = preview_learning_samples(db, cursor=page["next_cursor"])
    assert [item["work_order_id"] for item in page["items"]] == ["learning-2", "learning-4"]
    assert page["items"][1]["consensus_status"] == "majority"
    assert page["items"][1]["verdict"] == "not_referable"
    assert page["items"][0]["suggested_track"] == "knowledge_gap_review"
    assert page["items"][0]["review_status"] == "pending_review"
    assert page["next_cursor"] is None


def test_learning_preview_uses_arbitration_without_turning_unknowns_into_negatives(db):
    from app.services.blind_label_learning import preview_learning_samples

    order = _work_order_for_sample_preview(db, "learning-1")
    votes = _finish_for_sample_preview(db, order, choice="c2")
    votes[0].candidate_ref = "c1"
    db.commit()
    majority, = preview_learning_samples(db)["items"]
    assert majority["consensus_status"] == "majority"
    assert majority["verdict"] == "referable"
    assert majority["review_status"] == "pending_review"
    assert not majority["replay_eligible"]
    assert [(row["verdict"], row["verdict_source"]) for row in majority["candidates"]] == [
        (None, None), ("referable", "majority"), (None, None),
    ]

    for ref, verdict in (("c1", "not_referable"), ("c2", "referable")):
        db.add(BlindLabelArbitration(
            id=f"arb-{ref}", work_order_id=order.id, candidate_ref=ref,
            verdict=verdict, reason="仲裁原文", arbitrated_by="private-admin",
        ))
    db.commit()
    sample, = preview_learning_samples(db)["items"]
    assert sample["consensus_status"] == "arbitrated"
    assert [(row["verdict"], row["verdict_source"]) for row in sample["candidates"]] == [
        ("not_referable", "arbitration"), ("referable", "arbitration"), (None, None),
    ]
    assert "仲裁原文" not in json.dumps(sample, ensure_ascii=False)
    assert "private-admin" not in json.dumps(sample)


def test_learning_preview_does_not_nominate_candidate_when_votes_are_split(db):
    from app.services.blind_label_learning import preview_learning_samples

    order = _work_order_for_sample_preview(db, "learning-1")
    votes = _finish_for_sample_preview(db, order, choice="c2")
    votes[0].candidate_ref, votes[1].candidate_ref = "c1", "c3"
    db.commit()

    sample, = preview_learning_samples(db)["items"]
    assert sample["consensus_status"] == "majority"
    assert sample["verdict"] == "referable"
    assert sample["referable_count"] == 3
    assert sample["not_referable_count"] == 0
    assert sample["suggested_track"] == "evidence_review"
    assert all(item["verdict"] is None for item in sample["candidates"])
    assert not sample["replay_eligible"]


def test_learning_preview_http_denies_annotators_and_rejects_large_pages():
    from fastapi import FastAPI

    from app.routes.auth import get_current_user
    from app.routes.blind_labeling import router

    app = FastAPI()
    app.include_router(router)
    path = "/blind-labeling/learning-samples/preview"
    app.dependency_overrides[get_current_user] = lambda: User(role="junior_support")
    with TestClient(app) as client:
        assert client.get(path).status_code == 403
        assert client.put("/blind-labeling/learning-samples/wo-1/review", json={}).status_code == 403
        app.dependency_overrides[get_current_user] = lambda: User(role="super_admin")
        assert client.get(path, params={"scan_limit": 101}).status_code == 422


def test_learning_review_saves_versioned_reference_and_invalidates_when_it_changes(db):
    from app.routes.blind_labeling import get_learning_sample_review, put_learning_sample_review
    from app.schemas.blind_labeling import BlindLabelLearningReviewInput
    from app.services.blind_label_learning import preview_learning_samples

    order = _work_order_for_sample_preview(db, "learning-review")
    _finish_for_sample_preview(db, order, choice="c2")
    external = Knowledge(
        id="correct-outside-pool", title="漏召回知识", category_id="cat-phone",
        content={"value": "原版"}, status=KnowledgeStatus.PUBLISHED, created_by="test",
        knowledge_origin="business_accumulation", business_type="aggregated",
    )
    db.add(external)
    db.commit()
    actor = User(id="u1", role="super_admin")
    preview, = preview_learning_samples(db)["items"]
    body = BlindLabelLearningReviewInput(
        issue_type="retrieval_missed", evidence_version=preview["evidence_version"],
        previous_review_id=None, knowledge_id=external.id,
    )
    saved = put_learning_sample_review(order.id, body, db, actor)
    assert saved["review_status"] == "confirmed"
    assert saved["replay_eligible"] is True
    assert get_learning_sample_review(order.id, db, actor)["review"]["knowledge_id"] == external.id
    with pytest.raises(HTTPException) as exc:
        put_learning_sample_review(order.id, body, db, actor)
    assert exc.value.status_code == 409

    external.content = {"value": "已修订"}
    db.commit()
    stale, = preview_learning_samples(db)["items"]
    assert stale["review_status"] == "stale"
    assert stale["replay_eligible"] is False
    body = body.model_copy(update={"previous_review_id": saved["review"]["id"], "issue_type": "exclude", "knowledge_id": None})
    assert put_learning_sample_review(order.id, body, db, actor)["review_status"] == "excluded"
    assert db.query(BlindLabelLearningReview).count() == 2


def test_learning_review_rejects_changed_evidence_and_retired_orders(db):
    from app.routes.blind_labeling import put_learning_sample_review
    from app.schemas.blind_labeling import BlindLabelLearningReviewInput
    from app.services.blind_label_learning import preview_learning_samples

    order = _work_order_for_sample_preview(db, "learning-review")
    _finish_for_sample_preview(db, order, choice="c2")
    db.commit()
    preview, = preview_learning_samples(db)["items"]
    actor = User(id="u1", role="super_admin")
    body = BlindLabelLearningReviewInput(
        issue_type="ranking", evidence_version=preview["evidence_version"],
        previous_review_id=None, knowledge_id="biz-2",
    )
    db.get(Knowledge, "biz-2").content = {"value": "已修订"}
    db.commit()
    with pytest.raises(HTTPException) as exc:
        put_learning_sample_review(order.id, body, db, actor)
    assert exc.value.status_code == 409

    order.pool_state = POOL_STATE_RETIRED
    db.commit()
    with pytest.raises(HTTPException) as exc:
        put_learning_sample_review(order.id, body, db, actor)
    assert exc.value.status_code == 409
    assert db.query(BlindLabelLearningReview).count() == 0


def test_content_review_binds_explicit_same_snapshot_without_enabling_replay(db):
    from app.routes.blind_labeling import put_learning_sample_review
    from app.schemas.blind_labeling import BlindLabelLearningReviewInput
    from app.services.blind_label_learning import preview_learning_samples

    order = _work_order_for_sample_preview(db, "content-review")
    _finish_for_sample_preview(db, order, choice="c2")
    db.add(Knowledge(id="outside", title="无关知识", category_id="cat-phone",
                     knowledge_origin="business_accumulation", business_type="aggregated",
                     content={"value": "示例"}, status=KnowledgeStatus.PUBLISHED, created_by="test"))
    db.commit()
    actor = User(id="u1", role="super_admin")
    preview, = preview_learning_samples(db)["items"]
    body = BlindLabelLearningReviewInput(
        issue_type="knowledge_issue", evidence_version=preview["evidence_version"], previous_review_id=None,
        knowledge_id="outside",
    )
    with pytest.raises(HTTPException) as exc:
        put_learning_sample_review(order.id, body, db, actor)
    assert exc.value.status_code == 422

    candidate = next(row for row in preview["candidates"] if row["knowledge_state"] == "snapshot_matches")
    saved = put_learning_sample_review(order.id, body.model_copy(update={"knowledge_id": candidate["knowledge_id"]}), db, actor)
    assert saved["review_status"] == "confirmed"
    assert saved["replay_eligible"] is False
    review = db.get(BlindLabelLearningReview, saved["review"]["id"])
    assert (review.knowledge_id, review.knowledge_version) == (candidate["knowledge_id"], candidate["knowledge_version"])


def test_learning_review_can_record_ranking_for_an_original_candidate_outside_frozen_three(db):
    from app.routes.blind_labeling import put_learning_sample_review
    from app.schemas.blind_labeling import BlindLabelLearningReviewInput
    from app.services.blind_label_learning import preview_learning_samples

    order = _work_order_for_sample_preview(db, "learning-original-window")
    _finish_for_sample_preview(db, order, choice="c2")
    for knowledge_id in ("ranked-fourth", "different-request"):
        db.add(Knowledge(
            id=knowledge_id, title=knowledge_id, category_id="cat-phone",
            content={}, status=KnowledgeStatus.PUBLISHED, created_by="test",
            knowledge_origin="business_accumulation", business_type="aggregated",
        ))
        event = _build_threshold_event(
            event_id=knowledge_id, conversation_id=order.conversation_id, source_kind="reply",
            top_rerank_score=0.7, candidate_snapshot=[{"knowledge_id": knowledge_id, "rank": 4}],
            candidate_origins=["business_accumulation"],
        )
        db.add(event)
    db.flush()
    order.source_event_id = "ranked-fourth"
    db.commit()
    preview, = preview_learning_samples(db)["items"]
    body = BlindLabelLearningReviewInput(
        issue_type="ranking", evidence_version=preview["evidence_version"],
        previous_review_id=None, knowledge_id="ranked-fourth",
    )
    actor = User(id="u1", role="super_admin")
    for change in (
        {"knowledge_id": "different-request"},
        {"issue_type": "retrieval_missed"},
        {"issue_type": "retrieval_missed", "knowledge_id": "biz-2"},
    ):
        with pytest.raises(HTTPException) as exc:
            put_learning_sample_review(order.id, body.model_copy(update=change), db, actor)
        assert exc.value.status_code == 422
    saved = put_learning_sample_review(order.id, body, db, actor)
    assert saved["review"]["issue_type"] == "ranking"
    assert saved["review"]["knowledge_id"] == "ranked-fourth"
    assert saved["replay_eligible"] is True


def test_learning_review_answer_points_stay_out_of_preview_and_require_source_query(db):
    from app.routes.blind_labeling import put_learning_sample_review
    from app.schemas.blind_labeling import BlindLabelLearningReviewInput
    from app.services.blind_label_answer_replay import AnswerReplayManifest, build_review_references, run_answer_replay
    from app.services.blind_label_learning import preview_learning_samples

    order = _work_order_for_sample_preview(db, "learning-answer")
    _finish_for_sample_preview(db, order, choice="c2")
    db.commit()
    preview, = preview_learning_samples(db)["items"]
    fields = dict(
        issue_type="answer_issue", evidence_version=preview["evidence_version"],
        previous_review_id=None, knowledge_id="biz-2",
    )
    with pytest.raises(ValidationError):
        BlindLabelLearningReviewInput(**fields)
    actor = User(id="u1", role="super_admin")
    body = BlindLabelLearningReviewInput(**fields, expected_answer="先说明适用条件")
    saved = put_learning_sample_review(order.id, body, db, actor)
    assert saved["review"]["expected_answer"] == "先说明适用条件"
    assert "expected_answer" not in preview_learning_samples(db)["items"][0]["review"]
    manifest = AnswerReplayManifest.model_validate({
        "baseline_version": "v1", "candidate_version": "v2",
        "cases": [{
            "work_order_id": str(order.id), "review_id": saved["review"]["id"],
            "baseline": {"generation": "answered", "answer": "直接处理。", "verdict": "incorrect"},
            "candidate": {"generation": "answered", "answer": "先说明适用条件，再处理。", "verdict": "correct"},
        }],
    })
    expected = build_review_references(db, manifest)["cases"][0]
    assert expected["expected_answer"] == "先说明适用条件"
    assert run_answer_replay(db, manifest)["summary"]["paired"]["improved"] == 1

    order.query_text = ""
    db.commit()
    stale, = preview_learning_samples(db)["items"]
    assert stale["review_status"] == "stale"
    assert stale["replay_eligible"] is False
    replay = run_answer_replay(db, manifest)
    assert replay["cases"][0]["status"] == "review_changed_or_ineligible"
    assert replay["summary"]["paired"]["evaluated"] == 0
    body = body.model_copy(update={"evidence_version": stale["evidence_version"], "previous_review_id": saved["review"]["id"]})
    with pytest.raises(HTTPException) as exc:
        put_learning_sample_review(order.id, body, db, actor)
    assert exc.value.status_code == 422


def _seed_extra_business_events(db, count=2):
    """补齐合格业务事件，使 ``ensure_work_orders`` 能物化出 ``1 + count`` 条工单。

    默认 fixture 只种了一条合格业务事件（``event-1``）。需要多条工单的用例
    必须自己补齐 —— 否则断言会依赖错误的种子假设（这正是 2026-10-10 之前
    这批用例残留 ``== 3`` 却一直没被执行到的原因）。
    """

    for index in range(1, count + 1):
        db.add(
            _build_threshold_event(
                event_id=f"event-extra-{index}",
                conversation_id=f"conversation-extra-{index}",
                source_kind="reply",
                top_rerank_score=0.79,
                candidate_snapshot=[
                    {
                        "knowledge_id": f"biz-{index}",
                        "rank": 1,
                        "title": f"业务知识 {index}",
                        "final_score": 0.79 - index * 0.01,
                        "knowledge_origin": "business_accumulation",
                    }
                ],
                candidate_origins=["business_accumulation"],
            )
        )
    db.commit()


def _labels(assignment, verdict="referable"):
    refs = _all_refs(assignment)
    if verdict == "referable":
        # The new workflow records only the one selected best candidate.
        refs = refs[:1]
    return [
        {
            "candidate_ref": ref,
            "verdict": verdict,
            "reason_code": "topic_irrelevant" if verdict == "not_referable" else "",
            "reason": "测试" if verdict == "not_referable" else "",
        }
        for ref in refs
    ]


def test_claim_materializes_business_top3_and_reuses_active_batch(db):
    assert ensure_work_orders(db, 1) == 1
    batch, assignments = claim_batch(db, "u1", target_count=1)
    db.commit()
    assert batch.status == "active"
    assert batch.target_count == BLIND_LABEL_BATCH_SIZE
    assert len(assignments) == 1
    assert len(assignments[0].work_order.candidate_snapshot) == 3
    assert assignments[0].work_order.conversation_id == "conversation-1"
    assert assignments[0].work_order.question_form_id == "question-form-1"
    assert db.query(BlindLabelWorkOrder).filter_by(conversation_id="conversation-standard").count() == 0

    reused, same_assignments = claim_batch(db, "u1", target_count=1)
    assert reused.id == batch.id
    assert [item.id for item in same_assignments] == [assignments[0].id]


def test_event_without_question_form_id_is_recorded_but_never_materialized(db):
    """严格口径：没有工单号的事件照常入库，但绝不进入盲标池。"""

    db.add(
        _build_threshold_event(
            event_id="event-no-question-form",
            conversation_id="conversation-no-question-form",
            source_kind="reply",
            top_rerank_score=0.79,
            candidate_snapshot=[
                {
                    "knowledge_id": f"biz-{index}",
                    "rank": index,
                    "title": f"业务知识 {index}",
                    "final_score": 0.79 - index * 0.01,
                    "knowledge_origin": "business_accumulation",
                }
                for index in range(1, 4)
            ],
            candidate_origins=["business_accumulation"] * 3,
            question_form_id=None,
        )
    )
    db.commit()

    ensure_work_orders(db, 0)
    db.commit()
    assert (
        db.query(BlindLabelWorkOrder)
        .filter_by(conversation_id="conversation-no-question-form")
        .count()
        == 0
    )
    assert (
        db.query(BlindLabelWorkOrder)
        .filter_by(question_form_id="conversation-no-question-form")
        .count()
        == 0
    )
    recorded = db.get(RetrievalQualityEvent, "event-no-question-form")
    assert recorded is not None
    assert recorded.question_form_id is None


def test_event_with_question_form_id_is_materialized_with_the_upstream_number(db):
    """有工单号的事件仍然照常物化，并把工单号写进工单记录。"""

    db.add(
        _build_threshold_event(
            event_id="event-with-question-form",
            conversation_id="conversation-with-question-form",
            source_kind="reply",
            top_rerank_score=0.79,
            candidate_snapshot=[
                {
                    "knowledge_id": f"biz-{index}",
                    "rank": index,
                    "title": f"业务知识 {index}",
                    "final_score": 0.79 - index * 0.01,
                    "knowledge_origin": "business_accumulation",
                }
                for index in range(1, 4)
            ],
            candidate_origins=["business_accumulation"] * 3,
            question_form_id="2092919668271485492",
        )
    )
    db.commit()

    ensure_work_orders(db, 0)
    db.commit()
    work_order = (
        db.query(BlindLabelWorkOrder)
        .filter_by(question_form_id="2092919668271485492")
        .one()
    )
    assert work_order.conversation_id == "conversation-with-question-form"


def test_top1_score_below_eighty_percent_is_materialized_but_boundary_and_above_are_not(db):
    for event_id, conversation_id, score in (
        ("event-low-score", "conversation-low-score", 0.59),
        (
            "event-near-boundary-score",
            "conversation-near-boundary-score",
            BLIND_LABEL_MAX_TOP1_SCORE_EXCLUSIVE - 0.000001,
        ),
        (
            "event-boundary-score",
            "conversation-boundary-score",
            BLIND_LABEL_MAX_TOP1_SCORE_EXCLUSIVE,
        ),
        (
            "event-high-score",
            "conversation-high-score",
            BLIND_LABEL_MAX_TOP1_SCORE_EXCLUSIVE + 0.000001,
        ),
    ):
        db.add(
            _build_threshold_event(
                event_id=event_id,
                conversation_id=conversation_id,
                source_kind="reply",
                top_rerank_score=score,
                candidate_snapshot=[
                    {
                        "knowledge_id": "biz-1",
                        "rank": 1,
                        "title": "业务知识",
                        "final_score": score,
                        "knowledge_origin": "business_accumulation",
                    }
                ],
                candidate_origins=["business_accumulation"],
            )
        )
    db.add(
        _build_threshold_event(
            event_id="event-reply-fallback-score",
            conversation_id="conversation-reply-fallback-score",
            source_kind="reply",
            top_rerank_score=BLIND_LABEL_MAX_TOP1_SCORE_EXCLUSIVE - 0.000001,
            candidate_snapshot=[
                {
                    "knowledge_id": "biz-2",
                    "rank": 1,
                    "title": "历史业务知识",
                    "knowledge_origin": "business_accumulation",
                }
            ],
            candidate_origins=["business_accumulation"],
        )
    )
    db.commit()

    assert ensure_work_orders(db, 10) == 4
    assert db.query(BlindLabelWorkOrder).filter_by(conversation_id="conversation-low-score").count() == 1
    assert db.query(BlindLabelWorkOrder).filter_by(conversation_id="conversation-near-boundary-score").count() == 1
    assert db.query(BlindLabelWorkOrder).filter_by(conversation_id="conversation-boundary-score").count() == 0
    assert db.query(BlindLabelWorkOrder).filter_by(conversation_id="conversation-high-score").count() == 0
    assert db.query(BlindLabelWorkOrder).filter_by(conversation_id="conversation-reply-fallback-score").count() == 1


def test_existing_high_score_work_order_is_not_assigned_to_new_batch(db):
    db.query(RetrievalQualityEvent).filter_by(id="event-1").update({"source_kind": "standard"})
    db.add(
        BlindLabelWorkOrder(
            id="wo-high-score",
            conversation_id="conversation-high-work-order",
            query_text="历史高分工单",
            candidate_snapshot=[
                {
                    "candidate_ref": "candidate-high-score",
                    "knowledge_id": "biz-1",
                    "rank": 1,
                    "title": "高分业务知识",
                    "content": {"type": "text", "value": "正文"},
                    "final_score": BLIND_LABEL_MAX_TOP1_SCORE_EXCLUSIVE,
                    "knowledge_origin": "business_accumulation",
                }
            ],
        )
    )
    db.commit()

    _, assignments = claim_batch(db, "u1", target_count=1)

    assert assignments == []


def test_combined_event_does_not_use_global_score_for_business_top1(db):
    db.add(
        RetrievalQualityEvent(
            id="event-combined-missing-business-score",
            idempotency_key="key-combined-missing-business-score",
            source_system="test",
            conversation_id="conversation-combined-missing-business-score",
            question_form_id="question-form-combined-missing-business-score",
            request_id="request-combined-missing-business-score",
            source_kind="combined",
            query_text="组合池分数测试",
            candidate_count=2,
            top_knowledge_id="std-1",
            top_rerank_score=0.95,
            score_threshold=0.42,
            outcome="accepted",
            request_status="success",
            candidate_snapshot=[
                {
                    "knowledge_id": "std-1",
                    "rank": 1,
                    "title": "总部知识",
                    "final_score": 0.95,
                    "knowledge_origin": "headquarters_standard",
                },
                {
                    "knowledge_id": "biz-1",
                    "rank": 2,
                    "title": "业务知识",
                    "knowledge_origin": "business_accumulation",
                },
            ],
            event_metadata={
                "candidate_origins": ["headquarters_standard", "business_accumulation"]
            },
            created_at=datetime.utcnow(),
        )
    )
    db.commit()

    assert ensure_work_orders(db, 10) == 1
    assert db.query(BlindLabelWorkOrder).filter_by(
        conversation_id="conversation-combined-missing-business-score"
    ).count() == 0


def test_ensure_work_orders_materializes_newest_eligible_event_first(db):
    now = datetime.utcnow()
    db.query(RetrievalQualityEvent).filter_by(id="event-1").update(
        {"created_at": now - timedelta(days=2)}
    )
    db.add(
        RetrievalQualityEvent(
            id="event-newest",
            idempotency_key="event-key-newest",
            source_system="test",
            conversation_id="conversation-newest",
            question_form_id="question-form-newest",
            request_id="request-newest",
            source_kind="reply",
            query_text="最新手机问题",
            candidate_count=3,
            top_knowledge_id="biz-1",
            top_rerank_score=0.79,
            score_threshold=0.42,
            outcome="accepted",
            request_status="success",
            candidate_snapshot=[
                {
                    "knowledge_id": f"biz-{index}",
                    "rank": index,
                    "title": f"业务知识 {index}",
                    "final_score": 0.79 - index * 0.01,
                    "knowledge_origin": "business_accumulation",
                }
                for index in range(1, 4)
            ],
            event_metadata={"candidate_origins": ["business_accumulation"] * 3},
            created_at=now,
        )
    )
    db.flush()

    assert ensure_work_orders(db, 1) == 1
    work_order = db.query(BlindLabelWorkOrder).one()

    assert work_order.source_event_id == "event-newest"
    assert work_order.source_created_at == now


def test_choose_assignments_fills_existing_work_orders_before_newest_fresh_items(db):
    now = datetime.utcnow()
    db.add(
        User(
            id="u7",
            username="u7",
            password_hash="unused",
            role="junior_support",
            is_active=True,
        )
    )
    work_orders = {
        "two-old": BlindLabelWorkOrder(
            id="wo-two-old",
            conversation_id="priority-two-old",
            query_text="已有两人标注的旧工单",
                candidate_snapshot=[{"candidate_ref": "cand-two-old", "final_score": 0.79}],
            source_created_at=now - timedelta(days=3),
        ),
        "one-new": BlindLabelWorkOrder(
            id="wo-one-new",
            conversation_id="priority-one-new",
            query_text="已有一人标注的新工单",
                candidate_snapshot=[{"candidate_ref": "cand-one-new", "final_score": 0.79}],
            source_created_at=now - timedelta(days=1),
        ),
        "one-old": BlindLabelWorkOrder(
            id="wo-one-old",
            conversation_id="priority-one-old",
            query_text="已有一人标注的旧工单",
                candidate_snapshot=[{"candidate_ref": "cand-one-old", "final_score": 0.79}],
            source_created_at=now - timedelta(days=2),
        ),
        "fresh": BlindLabelWorkOrder(
            id="wo-fresh",
            conversation_id="priority-fresh",
            query_text="尚未分配的最新工单",
                candidate_snapshot=[{"candidate_ref": "cand-fresh", "final_score": 0.79}],
            source_created_at=now,
        ),
    }
    db.add_all(work_orders.values())
    batches = {
        user_id: BlindLabelBatch(
            id=f"priority-batch-{user_id}",
            user_id=user_id,
            target_count=BLIND_LABEL_BATCH_SIZE,
            status="active",
        )
        for user_id in ("u1", "u2", "u4", "u5", "u6", "u7")
    }
    db.add_all(batches.values())
    db.flush()
    db.add_all(
        [
            BlindLabelAssignment(
                id="priority-two-u1",
                batch_id=batches["u1"].id,
                work_order_id=work_orders["two-old"].id,
                user_id="u1",
                status="assigned",
            ),
            BlindLabelAssignment(
                id="priority-two-u2",
                batch_id=batches["u2"].id,
                work_order_id=work_orders["two-old"].id,
                user_id="u2",
                status="assigned",
            ),
            BlindLabelAssignment(
                id="priority-one-new-u1",
                batch_id=batches["u1"].id,
                work_order_id=work_orders["one-new"].id,
                user_id="u1",
                status="assigned",
            ),
            BlindLabelAssignment(
                id="priority-one-old-u1",
                batch_id=batches["u1"].id,
                work_order_id=work_orders["one-old"].id,
                user_id="u1",
                status="assigned",
            ),
        ]
    )
    db.flush()

    first = _choose_assignments(db, batches["u4"], "u4", needed=1)
    db.flush()
    assert [item.work_order_id for item in first] == [work_orders["two-old"].id]
    assert (
        db.query(BlindLabelAssignment)
        .filter_by(work_order_id=work_orders["two-old"].id)
        .count()
        == 3
    )

    second = _choose_assignments(db, batches["u5"], "u5", needed=1)
    assert [item.work_order_id for item in second] == [work_orders["two-old"].id]
    third = _choose_assignments(db, batches["u6"], "u6", needed=1)
    assert [item.work_order_id for item in third] == [work_orders["two-old"].id]
    fourth = _choose_assignments(db, batches["u7"], "u7", needed=1)
    assert [item.work_order_id for item in fourth] == [work_orders["one-new"].id]


def test_claim_path_tolerates_a_work_order_that_already_has_a_completed_assignment(db):
    """回归（2026-10-14 生产事故）：领单路径不得把「单列投影行」当完整分配行。

    ``work_order_status`` 在没有预加载分配时用的是
    ``db.query(BlindLabelAssignment.status)`` 的单列投影；#194 之后这份投影被
    无条件透传给 ``consensus_for_work_order``，``_completed_assignments`` 于是
    读 ``item.completed_at`` 抛 ``AttributeError: completed_at``。只要候选工单有
    至少一条已完成分配，``POST /api/v1/blind-labeling/my-batch:claim`` 就整体 500。
    """

    now = datetime.utcnow()
    work_order = BlindLabelWorkOrder(
        id="wo-already-completed",
        conversation_id="priority-already-completed",
        query_text="已有一人完成标注的工单",
        candidate_snapshot=[
            {"candidate_ref": "cand-already-completed", "final_score": 0.79}
        ],
        source_created_at=now - timedelta(days=1),
    )
    db.add(work_order)
    batches = {
        user_id: BlindLabelBatch(
            id=f"completed-batch-{user_id}",
            user_id=user_id,
            target_count=BLIND_LABEL_BATCH_SIZE,
            status="active",
        )
        for user_id in ("u1", "u4")
    }
    db.add_all(batches.values())
    db.flush()
    db.add(
        BlindLabelAssignment(
            id="completed-assign-u1",
            batch_id=batches["u1"].id,
            work_order_id=work_order.id,
            user_id="u1",
            status="completed",
            completed_at=now,
        )
    )
    db.flush()

    # 1) 直接调用判定：应返回 partial，而不是抛 AttributeError: completed_at
    resolved_status, _ = work_order_status(db, work_order)
    assert resolved_status == "partial"

    # 2) 真实领单路径：另一名标注员仍然能领到这张尚未满员的工单
    chosen = _choose_assignments(db, batches["u4"], "u4", needed=1)
    assert [item.work_order_id for item in chosen] == [work_order.id]


def test_claim_batch_is_fixed_to_50_and_normalizes_legacy_active_batch(db):
    legacy_batch = BlindLabelBatch(
        id="legacy-batch",
        user_id="u1",
        target_count=1,
        status="active",
    )
    db.add(legacy_batch)
    db.commit()

    batch, rows = claim_batch(db, "u1", target_count=500)

    assert batch.id == legacy_batch.id
    assert batch.target_count == BLIND_LABEL_BATCH_SIZE
    assert batch_summary(db, batch)["total"] == BLIND_LABEL_BATCH_SIZE
    assert len(rows) == 1


def test_current_batch_does_not_auto_claim_after_a_completed_batch(db):
    completed = BlindLabelBatch(
        id="completed-batch",
        user_id="u1",
        target_count=BLIND_LABEL_BATCH_SIZE,
        status="completed",
        completed_at=datetime.utcnow(),
    )
    db.add(completed)
    db.flush()

    visible, visible_rows = current_batch(db, "u1")

    assert visible.id == completed.id
    assert visible.status == "completed"
    assert visible_rows == []
    assert db.query(BlindLabelBatch).filter_by(user_id="u1").count() == 1

    next_batch, _ = claim_batch(db, "u1")

    assert next_batch.id != completed.id
    assert next_batch.status == "active"
    assert db.query(BlindLabelBatch).filter_by(user_id="u1").count() == 2


def test_submitting_the_last_item_completes_batch_and_next_claim_is_explicit(db):
    ensure_work_orders(db, 1)
    batch, rows = claim_batch(db, "u1", target_count=1)
    # Use a one-item target to exercise the same completion transition without
    # manufacturing fifty fixture work orders; normal claims remain fixed at
    # BLIND_LABEL_BATCH_SIZE.
    batch.target_count = 1
    assignment = rows[0]

    submit_assignment(db, assignment, _labels(assignment))
    db.commit()

    assert batch.status == "completed"
    assert batch.completed_at is not None
    visible, visible_rows = current_batch(db, "u1")
    assert visible.id == batch.id
    assert visible_rows == []

    next_batch, next_rows = claim_batch(db, "u1")
    assert next_batch.id != batch.id
    assert next_batch.status == "active"
    assert next_batch.target_count == BLIND_LABEL_BATCH_SIZE
    assert next_rows == []


def test_get_my_batch_is_read_only_after_completion(db):
    completed = BlindLabelBatch(
        id="completed-readonly-batch",
        user_id="u1",
        target_count=BLIND_LABEL_BATCH_SIZE,
        status="completed",
        completed_at=datetime.utcnow(),
    )
    db.add(completed)
    db.commit()

    response = get_my_batch(target_count=BLIND_LABEL_BATCH_SIZE, db=db, current_user=db.get(User, "u1"))

    assert response["batch"]["id"] == completed.id
    assert response["batch"]["status"] == "completed"
    assert response["items"] == []
    assert db.query(BlindLabelBatch).filter_by(user_id="u1").count() == 1


def test_claim_request_rejects_non_fixed_batch_size():
    assert BlindLabelClaimRequest().target_count == BLIND_LABEL_BATCH_SIZE
    assert BlindLabelClaimRequest(targetCount=BLIND_LABEL_BATCH_SIZE).target_count == BLIND_LABEL_BATCH_SIZE
    with pytest.raises(ValidationError):
        BlindLabelClaimRequest(targetCount=1)
    with pytest.raises(ValidationError):
        BlindLabelClaimRequest(targetCount=500)


def test_claim_routes_reject_client_attempts_to_change_batch_size(db):
    from app.core.database import get_db
    from app.main import app
    from app.routes.auth import get_current_user

    current_user = db.get(User, "u1")

    def override_get_db():
        yield MagicMock()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: current_user
    client = TestClient(app)
    try:
        assert client.get("/api/v1/blind-labeling/my-batch?target_count=1").status_code == 422
        assert (
            client.post(
                "/api/v1/blind-labeling/my-batch:claim?target_count=500"
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/v1/blind-labeling/my-batch:claim", json={"targetCount": 1}
            ).status_code
            == 422
        )
    finally:
        client.close()
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize("positive_votes", [3, 4])
def test_majority_of_five_auto_completes_without_legacy_write(db, positive_votes):
    ensure_work_orders(db, 1)
    assignments = []
    for user_id in ("u1", "u2", "u3", "u4", "u5"):
        _, rows = claim_batch(db, user_id, target_count=1)
        assignments.append(rows[0])
    for index, assignment in enumerate(assignments):
        verdict = "referable" if index < positive_votes else "not_referable"
        submit_assignment(
            db,
            assignment,
            _labels(assignment, verdict),
            task_reason_code="knowledge_missing" if verdict == "not_referable" else "",
        )
    db.commit()
    work_order = assignments[0].work_order
    consensus = consensus_for_work_order(db, work_order)
    assert consensus["status"] == "majority"
    assert consensus["needs_arbitration"] is False
    assert consensus["required_annotators"] == BLIND_LABEL_MAX_ASSIGNMENTS == 5
    assert consensus["verdict"] == "referable"
    assert (consensus["referable_count"], consensus["not_referable_count"]) == (positive_votes, 5 - positive_votes)
    assert consensus["candidate_results"][0]["consensus_verdict"] == "referable"
    assert consensus["candidate_results"][0]["status"] == "majority"
    assert consensus["candidate_results"][0]["needs_arbitration"] is False
    assert db.query(RetrievalQualityEvent).filter_by(id="event-1").one().review_status == "unreviewed"
    assert db.query(BlindLabelAssignment).filter_by(work_order_id=work_order.id).count() == 5
    assert db.query(BlindLabelArbitration).count() == 0
    consensus_overview = overview(db, status_filter="completed", dimension="final_referable")
    assert consensus_overview["summary"]["disputed"] == 0
    assert consensus_overview["summary"]["majority_count"] == 1
    assert consensus_overview["summary"]["completed"] == 1
    assert consensus_overview["summary"]["resolution_rate"] == 1
    assert consensus_overview["summary"]["consensus_rate"] == 0
    assert consensus_overview["work_orders"][0]["dimension"] == "referable"
    assert overview(db, dimension="final_not_referable")["summary"]["total"] == 0
    assert overview(db, status_filter="majority")["summary"]["total"] == 1
    assert overview(db, status_filter="disputed")["summary"]["total"] == 0

    _, sixth_rows = claim_batch(db, "u6", target_count=1)
    assert sixth_rows == []


def test_five_of_five_same_choice_reaches_unanimous_consensus(db):
    ensure_work_orders(db, 1)
    assignments = []
    for user_id in ("u1", "u2", "u3", "u4", "u5"):
        _, rows = claim_batch(db, user_id, target_count=1)
        assignments.append(rows[0])
    for assignment in assignments:
        submit_assignment(db, assignment, _labels(assignment, "referable"))
    db.commit()

    consensus = consensus_for_work_order(db, assignments[0].work_order)

    assert consensus["status"] == "unanimous"
    assert consensus["needs_arbitration"] is False
    assert consensus["candidate_results"][0]["status"] == "unanimous"
    assert consensus["candidate_results"][0]["consensus_verdict"] == "referable"
    assert all(
        result["status"] == "not_selected"
        for result in consensus["candidate_results"][1:]
    )


@pytest.mark.parametrize("negative_vote", [False, True])
def test_question_majority_does_not_require_a_candidate_majority(db, negative_vote):
    ensure_work_orders(db, 1)
    assignments = []
    for user_id in ("u1", "u2", "u3", "u4", "u5"):
        _, rows = claim_batch(db, user_id, target_count=1)
        assignments.append(rows[0])

    refs = _all_refs(assignments[0])
    for index, assignment in enumerate(assignments):
        if index == 4 and negative_vote:
            submit_assignment(db, assignment, _labels(assignment, "not_referable"))
        else:
            ref = refs[index % 2]
            # 5 votes split 2:2:1; or 4 affirmative votes split 2:2 plus a negative.
            if index == 4:
                ref = refs[2]
            submit_assignment(db, assignment, [{"candidate_ref": ref, "verdict": "referable"}])
    db.commit()

    consensus = consensus_for_work_order(db, assignments[0].work_order)

    assert consensus["status"] == "majority"
    assert consensus["verdict"] == "referable"
    assert consensus["referable_count"] == 5 - int(negative_vote)
    assert consensus["not_referable_count"] == int(negative_vote)
    assert consensus["needs_arbitration"] is False
    assert [result["referable_count"] for result in consensus["candidate_results"]] == [2, 2, 1 - int(negative_vote)]
    assert all(
        result["not_referable_count"] == int(negative_vote)
        and result["consensus_verdict"] is None
        and not result["needs_arbitration"]
        for result in consensus["candidate_results"]
    )


def test_four_of_five_all_not_referable_auto_completes(db):
    ensure_work_orders(db, 1)
    assignments = []
    for user_id in ("u1", "u2", "u3", "u4", "u5"):
        _, rows = claim_batch(db, user_id, target_count=1)
        assignments.append(rows[0])

    for index, assignment in enumerate(assignments):
        verdict = "not_referable" if index < 4 else "referable"
        submit_assignment(
            db,
            assignment,
            _labels(assignment, verdict),
            task_reason_code="knowledge_missing" if verdict == "not_referable" else "",
        )
    db.commit()

    consensus = consensus_for_work_order(db, assignments[0].work_order)

    assert consensus["status"] == "majority"
    assert consensus["verdict"] == "not_referable"
    assert consensus["needs_arbitration"] is False
    assert [r["not_referable_count"] for r in consensus["candidate_results"]] == [4, 4, 4]
    assert all(
        result["status"] == "majority" and result["consensus_verdict"] == "not_referable"
        for result in consensus["candidate_results"]
    )
    assert overview(db, dimension="final_not_referable")["summary"]["total"] == 1


def test_votes_do_not_mix_different_questions_of_the_same_upstream_order(db):
    ensure_work_orders(db, 1)
    first = db.query(BlindLabelWorkOrder).one()
    second = BlindLabelWorkOrder(
        id="wo-other-question",
        conversation_id="conversation-other-question",
        question_form_id=first.question_form_id,
        query_text="另一个问题",
        candidate_snapshot=first.candidate_snapshot,
        assignment_limit=5,
    )
    db.add(second)
    db.flush()
    for index in range(5):
        user_id = f"u{index + 1}"
        batch, rows = claim_batch(db, user_id, target_count=2)
        assert {row.work_order_id for row in rows} == {first.id, second.id}
        for row in rows:
            referable = (row.work_order_id == first.id) == (index < 4)
            submit_assignment(db, row, _labels(row, "referable" if referable else "not_referable"))
    db.commit()

    assert consensus_for_work_order(db, first)["verdict"] == "referable"
    assert consensus_for_work_order(db, second)["verdict"] == "not_referable"


def test_even_legacy_quorum_tie_completes_without_inventing_a_verdict(db):
    ensure_work_orders(db, 1)
    assignments = [claim_batch(db, f"u{i}", target_count=1)[1][0] for i in range(1, 5)]
    work_order = assignments[0].work_order
    work_order.assignment_limit = 4
    for index, assignment in enumerate(assignments):
        submit_assignment(db, assignment, _labels(assignment, "referable" if index < 2 else "not_referable"))
    db.commit()

    status, consensus = work_order_status(db, work_order)
    assert status == "completed"
    assert consensus["status"] == "no_majority"
    assert consensus["verdict"] is None
    assert not consensus["needs_arbitration"]
    assert consensus["candidate_results"][0]["consensus_verdict"] is None
    summary = overview(db, status_filter="no_majority")["summary"]
    assert (summary["no_majority_count"], summary["completed"], summary["resolved_count"]) == (1, 1, 0)


def test_fewer_than_five_completed_annotations_remain_pending(db):
    ensure_work_orders(db, 1)
    assignments = []
    for user_id in ("u1", "u2", "u3"):
        _, rows = claim_batch(db, user_id, target_count=1)
        assignments.append(rows[0])

    for assignment in assignments:
        submit_assignment(db, assignment, _labels(assignment, "referable"))
    db.commit()

    consensus = consensus_for_work_order(db, assignments[0].work_order)

    assert consensus["status"] == "pending"
    assert consensus["completed_annotators"] == 3
    assert consensus["verdict"] is None
    assert consensus["needs_arbitration"] is False


def test_expired_assignment_is_automatically_reclaimed_and_frees_its_slot(db):
    ensure_work_orders(db, 1)
    _, rows = claim_batch(db, "u1", target_count=1)
    assignment = rows[0]
    now = datetime.utcnow()
    assignment.assigned_at = now - timedelta(hours=24)
    assert release_expired_assignments(db, now=now, timeout_seconds=24 * 60 * 60) == 1
    db.commit()
    assert assignment.status == "released"
    assert assignment.release_reason == BLIND_LABEL_AUTO_RELEASE_REASON
    listed = list_my_assignments(
        batch_id=None,
        assignment_status=None,
        include_released=False,
        page=1,
        page_size=50,
        db=db,
        current_user=db.get(User, "u1"),
    )
    assert listed["batch"]["released_count"] == 1
    with pytest.raises(ValueError, match="超时自动回收"):
        submit_assignment(db, assignment, _labels(assignment))
    with pytest.raises(ValueError, match="超时自动回收"):
        mark_assignment_started(db, assignment)
    assert assignment.status == "released"
    _, again = claim_batch(db, "u1", target_count=1)
    assert again == []
    # 其他标注员可以占用系统回收后释放的工单名额。
    _, another = claim_batch(db, "u2", target_count=1)
    assert len(another) == 1


def test_auto_release_keeps_unexpired_and_completed_assignments(db):
    ensure_work_orders(db, 1)
    _, rows = claim_batch(db, "u1", target_count=1)
    assignment = rows[0]
    now = datetime.utcnow()
    assignment.assigned_at = now - timedelta(hours=24) + timedelta(seconds=1)
    assert release_expired_assignments(db, now=now, timeout_seconds=24 * 60 * 60) == 0
    submit_assignment(db, assignment, _labels(assignment))
    assignment.assigned_at = now - timedelta(days=2)
    assert release_expired_assignments(db, now=now, timeout_seconds=24 * 60 * 60) == 0
    assert assignment.status == "completed"


def test_starting_a_stale_assignment_cannot_revive_an_auto_released_task(db):
    ensure_work_orders(db, 1)
    _, rows = claim_batch(db, "u1", target_count=1)
    assignment = rows[0]
    db.execute(
        update(BlindLabelAssignment)
        .where(BlindLabelAssignment.id == assignment.id)
        .values(
            status="released",
            release_reason=BLIND_LABEL_AUTO_RELEASE_REASON,
            released_at=datetime.utcnow(),
        )
        .execution_options(synchronize_session=False)
    )
    assert assignment.status == "assigned"
    with pytest.raises(ValueError, match="超时自动回收"):
        mark_assignment_started(db, assignment)
    assert assignment.status == "released"


def test_public_detail_does_not_leak_ids_scores_or_other_annotations(db):
    ensure_work_orders(db, 1)
    _, rows = claim_batch(db, "u1", target_count=1)
    assignment = rows[0]
    detail = public_assignment_detail(db, assignment)
    assert detail["candidates"][0]["candidate_ref"]
    assert "knowledge_id" not in detail["candidates"][0]
    assert "final_score" not in detail["candidates"][0]
    assert "knowledge_origin" not in detail["candidates"][0]
    assert "selected" not in detail["candidates"][0]


def test_historical_arbitration_keeps_its_verdict_and_is_read_only(db):
    ensure_work_orders(db, 1)
    assignments = []
    for user_id in ("u1", "u2", "u3", "u4", "u5"):
        _, rows = claim_batch(db, user_id, target_count=1)
        assignments.append(rows[0])
    for index, assignment in enumerate(assignments):
        verdict = "referable" if index < 3 else "not_referable"
        submit_assignment(
            db,
            assignment,
            _labels(assignment, verdict),
            task_reason_code="knowledge_missing" if verdict == "not_referable" else "",
        )
    db.commit()
    work_order = assignments[0].work_order
    before_arbitration = consensus_for_work_order(db, work_order)
    assert before_arbitration["status"] == "majority"
    assert before_arbitration["verdict"] == "referable"
    assert not before_arbitration["needs_arbitration"]
    for index, candidate in enumerate(work_order.candidate_snapshot, start=1):
        db.add(
            BlindLabelArbitration(
                id=f"arb-{index}",
                work_order_id=work_order.id,
                candidate_ref=candidate["candidate_ref"],
                verdict="not_referable",
                reason="仲裁",
                arbitrated_by="admin",
            )
        )
    db.commit()
    history = consensus_for_work_order(db, work_order)
    assert history["status"] == "arbitrated"
    assert history["verdict"] == "not_referable"
    with pytest.raises(HTTPException) as disabled:
        arbitrate_work_order(work_order.id, current_user=User(username="admin", role="super_admin"))
    assert disabled.value.status_code == 410
    assert {row.verdict for row in db.query(BlindLabelArbitration)} == {"not_referable"}
    assert all(
        result["status"] == "arbitrated"
        for result in consensus_for_work_order(db, work_order)["candidate_results"]
    )
    result = overview(db, dimension="disputed")
    assert result["summary"]["total"] == 0


def test_legacy_arbitration_http_endpoint_cannot_create_a_new_decision():
    from app.main import app
    from app.routes.auth import get_current_user

    admin = User(id="admin", username="admin", role="super_admin", is_active=True)
    app.dependency_overrides[get_current_user] = lambda: admin
    client = TestClient(app)
    try:
        res = client.post(
            "/api/v1/blind-labeling/work-orders/wo-example/arbitrate",
            json={"decisions": [{"candidateRef": "ref1", "verdict": "referable"}]},
        )
        assert res.status_code == 410
        assert "自动多数表决" in res.json()["detail"]
    finally:
        client.close()
        app.dependency_overrides.pop(get_current_user, None)


def test_five_annotators_can_agree_on_positive_and_negative_without_inferred_votes(db):
    ensure_work_orders(db, 1)
    for index, user_id in enumerate(("u1", "u2", "u3", "u4", "u5")):
        _, rows = claim_batch(db, user_id, target_count=1)
        assignment = rows[0]
        first, second, third = _all_refs(assignment)
        if index < 4:
            labels = [
                {"candidate_ref": first, "verdict": "referable"},
                {"candidate_ref": second, "verdict": "not_referable", "reason_code": "conditions_not_met"},
            ]
        else:
            labels = _labels(assignment, "not_referable")
        submit_assignment(db, assignment, labels)

    consensus = consensus_for_work_order(db, assignment.work_order)
    results = {item["candidate_ref"]: item for item in consensus["candidate_results"]}
    assert consensus["verdict"] == "referable"
    assert not consensus["needs_arbitration"]
    assert (consensus["referable_count"], consensus["not_referable_count"]) == (4, 1)
    assert results[first]["consensus_verdict"] == "referable"
    assert results[second]["consensus_verdict"] == "not_referable"
    assert results[third]["not_referable_count"] == 1
    assert results[third]["consensus_verdict"] is None


def test_legacy_multi_choice_counts_one_question_vote_per_user(db):
    ensure_work_orders(db, 1)
    assignments = []
    for user_id in ("u1", "u2", "u3"):
        _, rows = claim_batch(db, user_id, target_count=1)
        assignments.append(rows[0])
    work_order = assignments[0].work_order
    work_order.assignment_limit = 3
    work_order.candidate_snapshot = work_order.candidate_snapshot[:2]
    first_ref, second_ref = _all_refs(assignments[0])
    for assignment in assignments:
        submit_assignment(db, assignment, _labels(assignment, "referable"))
    for index, assignment in enumerate(assignments):
        verdict = "referable" if index < 2 else "not_referable"
        db.add(
            BlindLabelAnnotation(
                id=f"legacy-multi-choice-{index}",
                assignment_id=assignment.id,
                work_order_id=work_order.id,
                user_id=assignment.user_id,
                candidate_ref=second_ref,
                verdict=verdict,
                reason_code="topic_irrelevant" if verdict == "not_referable" else "",
                reason="历史多选测试" if verdict == "not_referable" else "",
            )
        )
    db.commit()

    consensus = consensus_for_work_order(db, work_order)
    results = {item["candidate_ref"]: item for item in consensus["candidate_results"]}

    assert consensus["status"] == "majority"
    assert not consensus["needs_arbitration"]
    assert consensus["verdict"] == "referable"
    assert consensus["referable_count"] == 3
    assert results[first_ref]["status"] == "unanimous"
    assert results[first_ref]["needs_arbitration"] is False
    assert results[second_ref]["status"] == "majority"
    assert results[second_ref]["consensus_verdict"] == "referable"
    assert not results[second_ref]["needs_arbitration"]


def test_legacy_three_annotator_arbitration_remains_terminal_after_five_vote_upgrade(db):
    ensure_work_orders(db, 1)
    assignments = []
    for user_id in ("u1", "u2", "u3"):
        _, rows = claim_batch(db, user_id, target_count=1)
        assignments.append(rows[0])
    work_order = assignments[0].work_order
    work_order.assignment_limit = 3
    for index, assignment in enumerate(assignments):
        verdict = "referable" if index < 2 else "not_referable"
        submit_assignment(
            db,
            assignment,
            _labels(assignment, verdict),
            task_reason_code="knowledge_missing" if verdict == "not_referable" else "",
        )
    for index, candidate in enumerate(work_order.candidate_snapshot, start=1):
        db.add(
            BlindLabelArbitration(
                id=f"legacy-arb-{index}",
                work_order_id=work_order.id,
                candidate_ref=candidate["candidate_ref"],
                verdict="not_referable",
                reason="历史仲裁",
                arbitrated_by="admin",
            )
        )
    db.commit()

    consensus = consensus_for_work_order(db, work_order)

    assert consensus["status"] == "arbitrated"
    assert consensus["completed_annotators"] == 3
    assert consensus["needs_arbitration"] is False


def test_legacy_three_annotator_consensus_stays_completed_and_is_not_reassigned(db):
    ensure_work_orders(db, 1)
    assignments = []
    for user_id in ("u1", "u2", "u3"):
        _, rows = claim_batch(db, user_id, target_count=1)
        assignments.append(rows[0])
    work_order = assignments[0].work_order
    work_order.assignment_limit = 3
    for assignment in assignments:
        submit_assignment(db, assignment, _labels(assignment, "referable"))
    db.commit()

    consensus = consensus_for_work_order(db, work_order)

    assert consensus["status"] == "unanimous"
    assert consensus["required_annotators"] == 3
    assert consensus["needs_arbitration"] is False

    _, fourth_rows = claim_batch(db, "u4", target_count=1)
    assert fourth_rows == []


def test_referable_reason_is_optional_but_not_referable_reason_is_required(db):
    ensure_work_orders(db, 1)
    _, rows = claim_batch(db, "u1", target_count=1)
    assignment = rows[0]
    refs = _all_refs(assignment)
    annotations = [
        {"candidate_ref": refs[0], "verdict": "referable", "reason_code": "", "reason": ""},
        {"candidate_ref": refs[1], "verdict": "not_referable", "reason_code": "content_outdated", "reason": ""},
    ]

    created = submit_assignment(db, assignment, annotations, note="整体补充说明")

    assert [item.reason_code for item in created] == ["", "content_outdated"]
    assert assignment.note == "整体补充说明"
    assert assignment.task_reason_code == ""
    assert consensus_for_work_order(db, assignment.work_order)["status"] == "pending"


def test_all_not_referable_requires_three_candidate_reasons_but_not_task_reason(db):
    ensure_work_orders(db, 1)
    _, rows = claim_batch(db, "u1", target_count=1)
    assignment = rows[0]
    annotations = _labels(assignment, "not_referable")

    created = submit_assignment(
        db,
        assignment,
        annotations,
    )

    assert len(created) == len(_all_refs(assignment))
    assert assignment.task_reason_code == ""


def test_partial_all_not_referable_submission_is_rejected_atomically(db):
    ensure_work_orders(db, 1)
    _, rows = claim_batch(db, "u1", target_count=1)
    assignment = rows[0]
    refs = _all_refs(assignment)
    partial = [
        {"candidate_ref": refs[0], "verdict": "not_referable", "reason_code": "topic_irrelevant"},
        {"candidate_ref": refs[1], "verdict": "not_referable", "reason_code": "content_outdated"},
    ]

    with pytest.raises(ValueError, match="分别选择每条候选的原因"):
        submit_assignment(db, assignment, partial)

    assert assignment.status != "completed"
    assert db.query(BlindLabelAnnotation).filter_by(assignment_id=assignment.id).count() == 0


def test_multiple_referable_candidates_are_rejected(db):
    ensure_work_orders(db, 1)
    _, rows = claim_batch(db, "u1", target_count=1)
    assignment = rows[0]
    refs = _all_refs(assignment)
    duplicate_best = [
        {"candidate_ref": refs[0], "verdict": "referable"},
        {"candidate_ref": refs[1], "verdict": "referable"},
    ]

    with pytest.raises(ValueError, match="只能选择一条可参考"):
        submit_assignment(db, assignment, duplicate_best)

    assert assignment.status != "completed"
    assert db.query(BlindLabelAnnotation).filter_by(assignment_id=assignment.id).count() == 0


def test_reason_codes_reject_invalid_combinations_and_allow_legacy_task_reason(db):
    ensure_work_orders(db, 1)
    _, rows = claim_batch(db, "u1", target_count=1)
    assignment = rows[0]
    refs = _all_refs(assignment)
    invalid = [
        {"candidate_ref": refs[0], "verdict": "referable", "reason_code": "topic_irrelevant", "reason": ""},
        {"candidate_ref": refs[1], "verdict": "referable", "reason_code": "", "reason": ""},
        {"candidate_ref": refs[2], "verdict": "referable", "reason_code": "", "reason": ""},
    ]
    with pytest.raises(ValueError, match="可参考原因"):
        submit_assignment(db, assignment, invalid)

    mixed = [
        {"candidate_ref": refs[0], "verdict": "referable", "reason_code": "", "reason": ""},
        {"candidate_ref": refs[1], "verdict": "not_referable", "reason_code": "topic_irrelevant", "reason": ""},
    ]
    created = submit_assignment(db, assignment, mixed, task_reason_code="knowledge_missing")
    assert len(created) == 2


def test_post_claim_and_overview_compatibility_fields(db):
    ensure_work_orders(db, 1)
    batch, rows = claim_batch(db, "u1", target_count=1)
    summary = batch_summary(db, batch)
    assert summary["total"] == BLIND_LABEL_BATCH_SIZE
    assert summary["assigned"] == 1
    assert summary["pending"] == BLIND_LABEL_BATCH_SIZE - 1
    assert rows[0].id

    result = overview(db, dimension="consensus")
    assert "work_orders" in result
    assert "people" in result
    assert result["summary"]["consensus_rate"] == 0
    assert result["summary"]["resolution_rate"] == 0


def test_admin_is_not_auto_assigned_a_personal_batch():
    checker = require_blind_annotator()
    with pytest.raises(Exception) as raised:
        checker(User(id="admin", username="admin", role="super_admin", is_active=True))
    assert getattr(raised.value, "status_code", None) == 403

    support = User(
        id="support",
        username="support",
        role="junior_support",
        is_active=True,
    )
    assert checker(support) is support


def test_arbitrator_can_release_another_users_assignment_without_personal_batch_access(db):
    ensure_work_orders(db, 1)
    _, rows = claim_batch(db, "u1", target_count=1)
    assignment = rows[0]
    admin = User(
        id="admin",
        username="admin",
        password_hash="unused",
        role="super_admin",
        is_active=True,
    )
    db.add(admin)
    db.commit()

    release_access = require_blind_label_release_access()
    assert release_access(admin) is admin
    assert (
        signature(release_my_assignment).parameters["current_user"].default.dependency(
            admin
        )
        is admin
    )
    assert (
        signature(release_assignment_compat).parameters["current_user"].default.dependency(
            admin
        )
        is admin
    )
    assert (
        signature(arbitrate_work_order).parameters["current_user"].default.dependency(
            admin
        )
        is admin
    )

    response = release_my_assignment(
        assignment.id,
        BlindLabelReleaseRequest(reason="管理员释放"),
        db,
        admin,
    )

    db.refresh(assignment)
    assert response == {"status": "released", "assignment_id": assignment.id}
    assert assignment.status == "released"

    with pytest.raises(HTTPException) as denied:
        release_my_assignment(assignment.id, None, db, db.get(User, "u2"))
    assert denied.value.status_code == 403


def test_blind_label_api_contract_exposes_claim_detail_and_overview_routes():
    from app.main import app

    paths = app.openapi()["paths"]
    assert "/api/v1/blind-labeling/my-batch:claim" in paths
    assert "/api/v1/blind-labeling/overview" in paths
    assert "/api/v1/blind-labeling/work-orders/{work_order_id}" in paths
    assert "post" in paths["/api/v1/blind-labeling/assignments/{assignment_id}/submit"]


def test_batch_summary_reports_target_size_and_items_actually_loaded(db):
    """池子不足时批次被提前装满：total 仍是固定口径 50，真实条数看 assigned。"""

    _seed_extra_business_events(db)
    assert ensure_work_orders(db, BLIND_LABEL_BATCH_SIZE) == 3
    batch, rows = claim_batch(db, "u1")
    assert len(rows) == 3
    assert batch.status == "active"

    summary = batch_summary(db, batch)
    assert summary["total"] == BLIND_LABEL_BATCH_SIZE
    assert summary["assigned"] == 3
    # 前端用 max(completed, assigned) 渲染「当前 N 条批次」，因此 3 条批次显示 3 而不是 50。
    assert max(summary["completed"], summary["assigned"]) == 3

    for assignment in rows:
        submit_assignment(db, assignment, _labels(assignment), task_reason_code="")
    db.commit()

    completed_summary = batch_summary(db, batch)
    # 固定目标 50 未被填满时批次保持 active（现有完成判定要求 assigned/completed 均达标），
    # 但真实条数已经是 3：界面必须显示 3/3 而不是 3/50。
    assert completed_summary["assigned"] == 3
    assert completed_summary["completed"] == 3
    assert max(completed_summary["completed"], completed_summary["assigned"]) == 3
    assert completed_summary["total"] == BLIND_LABEL_BATCH_SIZE


def test_my_assignments_completed_tab_does_not_expose_the_active_batch(db):
    """「我的已标注」拉取历史时必须清空在途批次视图，不能把进行中的批次当成本页上下文。"""

    _seed_extra_business_events(db)
    assert ensure_work_orders(db, BLIND_LABEL_BATCH_SIZE) == 3
    batch, rows = claim_batch(db, "u1")
    assert batch.status == "active"

    completed_response = list_my_assignments(
        batch_id=None,
        assignment_status="completed",
        include_released=False,
        page=1,
        page_size=50,
        db=db,
        current_user=db.get(User, "u1"),
    )
    assert completed_response["items"] == []
    assert completed_response["total"] == 0
    # 后端仍返回批次上下文，由前端在 completed 页签清空；这里锁定它不能是进行中的批次口径。
    assert completed_response["batch"]["status"] == "active"

    for assignment in rows:
        submit_assignment(db, assignment, _labels(assignment), task_reason_code="")
    db.commit()

    done_response = list_my_assignments(
        batch_id=None,
        assignment_status="completed",
        include_released=False,
        page=1,
        page_size=50,
        db=db,
        current_user=db.get(User, "u1"),
    )
    assert done_response["total"] == 3
    assert done_response["batch"]["completed"] == 3
    # 批次未填满 50，不会被自动置为 completed；已完成条目仍能出现在历史页签。
    assert done_response["batch"]["status"] == "active"


def _load_my_assignments(db, user, **overrides):
    kwargs = dict(
        batch_id=None,
        assignment_status="completed",
        include_released=False,
        page=1,
        page_size=50,
        db=db,
        current_user=user,
    )
    kwargs.update(overrides)
    return list_my_assignments(**kwargs)


def test_my_assignments_accepts_annotation_activity_date_range(db):
    """「我的已标注」的时间筛选：日期为闭区间，缺省时保持原有全量行为。"""

    _seed_extra_business_events(db)
    assert ensure_work_orders(db, BLIND_LABEL_BATCH_SIZE) == 3
    _, rows = claim_batch(db, "u1")
    for assignment in rows:
        submit_assignment(db, assignment, _labels(assignment), task_reason_code="")
    db.commit()

    user = db.get(User, "u1")
    today = datetime.utcnow().date()

    # 不带日期（旧行为）：全部历史
    assert _load_my_assignments(db, user)["total"] == 3
    # 当天（前端默认）
    assert _load_my_assignments(db, user, start_date=today)["total"] == 3
    assert _load_my_assignments(db, user, start_date=today, end_date=today)["total"] == 3
    # 结束日期按自然日闭区间处理，明天的零点才是排他上界
    assert _load_my_assignments(db, user, end_date=today)["total"] == 3
    # 过去的区间与未来的区间都取不到今天的活动
    assert (
        _load_my_assignments(
            db,
            user,
            start_date=today - timedelta(days=3),
            end_date=today - timedelta(days=1),
        )["total"]
        == 0
    )
    assert _load_my_assignments(db, user, start_date=today + timedelta(days=1))["total"] == 0
    # 兼容 date_from / date_to 别名
    assert _load_my_assignments(db, user, date_from=today, date_to=today)["total"] == 3


def test_my_assignments_date_filter_follows_activity_time_and_rejects_inverted_range(db):
    """时间筛选按标注活动时间判定（分配/完成/标注提交任一命中即可），并拒绝倒置区间。"""

    _seed_extra_business_events(db)
    assert ensure_work_orders(db, BLIND_LABEL_BATCH_SIZE) == 3
    _, rows = claim_batch(db, "u1")
    for assignment in rows:
        submit_assignment(db, assignment, _labels(assignment), task_reason_code="")
    db.commit()

    three_days_ago = datetime.utcnow() - timedelta(days=3)
    for assignment in rows:
        assignment.assigned_at = three_days_ago
        assignment.started_at = three_days_ago
        assignment.completed_at = three_days_ago
    db.commit()
    db.expire_all()

    user = db.get(User, "u1")
    today = datetime.utcnow().date()

    # 分配与完成时间都在 3 天前，只剩标注提交时间落在今天 → 仍算「今天标注的」
    assert _load_my_assignments(db, user, start_date=today, end_date=today)["total"] == 3
    # 3 天前那一天通过分配/完成时间命中
    assert (
        _load_my_assignments(
            db,
            user,
            start_date=today - timedelta(days=3),
            end_date=today - timedelta(days=3),
        )["total"]
        == 3
    )

    with pytest.raises(HTTPException) as error:
        _load_my_assignments(
            db,
            user,
            start_date=today,
            end_date=today - timedelta(days=1),
        )
    assert error.value.status_code == 422


def test_my_assignments_paginates_beyond_the_first_page(db):
    """「我的已标注」必须能翻到第一页之后的记录：条数取全量 total，且分页不重不漏。"""

    _seed_extra_business_events(db)
    assert ensure_work_orders(db, BLIND_LABEL_BATCH_SIZE) == 3
    _, rows = claim_batch(db, "u1")
    for assignment in rows:
        submit_assignment(db, assignment, _labels(assignment), task_reason_code="")
    db.commit()

    user = db.get(User, "u1")

    first = _load_my_assignments(db, user, page=1, page_size=2)
    assert first["total"] == 3
    assert first["total_pages"] == 2
    assert first["page"] == 1
    assert first["page_size"] == 2
    assert len(first["items"]) == 2

    second = _load_my_assignments(db, user, page=2, page_size=2)
    # 第二页同样返回全量 total，前端才能显示「共 N 条」并算出正确页数。
    assert second["total"] == 3
    assert second["total_pages"] == 2
    assert len(second["items"]) == 1

    first_ids = {item["id"] for item in first["items"]}
    second_ids = {item["id"] for item in second["items"]}
    assert first_ids & second_ids == set()
    assert len(first_ids | second_ids) == 3

    # 超出末页返回空页，但 total 仍是筛选后的全量条数。
    beyond = _load_my_assignments(db, user, page=3, page_size=2)
    assert beyond["items"] == []
    assert beyond["total"] == 3
    assert beyond["total_pages"] == 2


def test_my_assignments_pagination_follows_the_date_filter(db):
    """分页与时间筛选同一口径：页码在筛选后的结果集上生效。"""

    _seed_extra_business_events(db)
    assert ensure_work_orders(db, BLIND_LABEL_BATCH_SIZE) == 3
    _, rows = claim_batch(db, "u1")
    for assignment in rows:
        submit_assignment(db, assignment, _labels(assignment), task_reason_code="")
    db.commit()

    user = db.get(User, "u1")
    today = datetime.utcnow().date()
    past = today - timedelta(days=5)

    # 过去的区间没有活动记录：total 为 0，页数兜底为 1，不会返回上一区间的残留数据。
    empty = _load_my_assignments(db, user, start_date=past, end_date=past, page=1, page_size=2)
    assert empty["items"] == []
    assert empty["total"] == 0
    assert empty["total_pages"] == 1

    filtered = _load_my_assignments(db, user, start_date=today, end_date=today, page=2, page_size=2)
    assert filtered["total"] == 3
    assert filtered["total_pages"] == 2
    assert len(filtered["items"]) == 1


def test_my_assignments_ignores_fastapi_query_placeholders_when_called_directly(db):
    """直接调用路由函数时 Query(None) 占位符不能被当成筛选值。"""

    from fastapi import Query

    assert _as_datetime(Query(None)) is None
    assert _as_date(Query(None)) is None
    assert _resolve_date_range(Query(None), Query(None), Query(None), Query(None)) == (None, None)
    assert _resolve_date_range(None, None, date(2026, 10, 9), date(2026, 10, 9)) == (
        datetime(2026, 10, 9, 0, 0),
        datetime(2026, 10, 10, 0, 0),
    )


class _StubVerifier:
    """替身：按号码给结论，未配置的号码返回 None（无法判定）。"""

    def __init__(self, verdicts: dict[str, bool] | None = None) -> None:
        self.verdicts = dict(verdicts or {})
        self.calls: list[str] = []
        self.stats = {"checks": 0, "present": 0, "missing": 0, "undecided": 0}

    def verify(self, question_form_id: str) -> bool | None:
        self.calls.append(question_form_id)
        self.stats["checks"] += 1
        verdict = self.verdicts.get(question_form_id)
        if verdict is True:
            self.stats["present"] += 1
        elif verdict is False:
            self.stats["missing"] += 1
        else:
            self.stats["undecided"] += 1
        return verdict


def test_ensure_work_orders_skips_numbers_the_upstream_does_not_know(db):
    """上游明确「查不到」的工单号不得建单，并把结论落库以避免重复请求。"""

    verifier = _StubVerifier({"question-form-1": False})
    assert ensure_work_orders(db, 1, verifier=verifier) == 0
    assert verifier.calls == ["question-form-1"]
    db.commit()

    event = db.get(RetrievalQualityEvent, "event-1")
    assert event.work_order_verified is False
    assert db.query(BlindLabelWorkOrder).count() == 0

    # 第二轮即使上游改口也不该再为已判定的事件建单（SQL 层已排除），
    # 且不会重复请求上游。
    retry = _StubVerifier({"question-form-1": True})
    assert ensure_work_orders(db, 1, verifier=retry) == 0
    assert retry.calls == []


def test_ensure_work_orders_skips_events_reported_as_conversation_identity(db):
    """助手自报号码来自会话 ID 的事件直接跳过，连上游都不必请求。"""

    event = db.get(RetrievalQualityEvent, "event-1")
    event.conversation_id_kind = "conversation"
    db.commit()

    verifier = _StubVerifier({"question-form-1": True})
    assert ensure_work_orders(db, 1, verifier=verifier) == 0
    assert verifier.calls == []
    assert db.query(BlindLabelWorkOrder).count() == 0


def test_ensure_work_orders_records_a_verified_work_order(db):
    """上游能查到工单详情时正常建单，并把核验结论写成 True。"""

    verifier = _StubVerifier({"question-form-1": True})
    assert ensure_work_orders(db, 1, verifier=verifier) == 1
    db.commit()

    assert verifier.calls == ["question-form-1"]
    assert db.get(RetrievalQualityEvent, "event-1").work_order_verified is True
    work_order = db.query(BlindLabelWorkOrder).one()
    assert work_order.question_form_id == "question-form-1"


def test_ensure_work_orders_stays_fail_open_when_verification_is_undecided(db):
    """没有 Cookie/上游异常时（None）行为与改造前一致：照常建单。"""

    verifier = _StubVerifier()
    assert ensure_work_orders(db, 1, verifier=verifier) == 1
    db.commit()

    assert verifier.calls == ["question-form-1"]
    assert verifier.stats["undecided"] == 1
    assert db.get(RetrievalQualityEvent, "event-1").work_order_verified is None
    assert db.query(BlindLabelWorkOrder).count() == 1


def test_ensure_work_orders_blocks_numbers_the_access_log_proved_chat_only(db, monkeypatch):
    """Cookie 判定不了时，访问日志证明只当过会话号的号码不得建单。"""

    monkeypatch.setattr(
        "app.services.blind_labeling.log_verdict_for",
        lambda number, **kwargs: "session",
    )
    verifier = _StubVerifier()
    assert ensure_work_orders(db, 1, verifier=verifier) == 0
    db.commit()

    assert verifier.calls == ["question-form-1"]
    assert db.get(RetrievalQualityEvent, "event-1").work_order_verified is False
    assert db.query(BlindLabelWorkOrder).count() == 0

    # 结论已落库，第二轮在 SQL 层就被排除。
    assert ensure_work_orders(db, 1, verifier=_StubVerifier()) == 0
    assert db.query(BlindLabelWorkOrder).count() == 0


def test_ensure_work_orders_allows_numbers_with_work_order_detail_traffic(db, monkeypatch):
    """访问日志里有工单详情流量的号码正常建单，并记 work_order_verified=True。"""

    monkeypatch.setattr(
        "app.services.blind_labeling.log_verdict_for",
        lambda number, **kwargs: "real",
    )
    assert ensure_work_orders(db, 1, verifier=_StubVerifier()) == 1
    db.commit()

    assert db.get(RetrievalQualityEvent, "event-1").work_order_verified is True
    assert db.query(BlindLabelWorkOrder).count() == 1


def test_ensure_work_orders_prefers_the_upstream_verifier_over_the_access_log(db, monkeypatch):
    """上游有结论时不再查日志（日志只是兜底证据）。"""

    calls: list[str] = []

    def _log_verdict(number, **kwargs):
        calls.append(number)
        return "session"

    monkeypatch.setattr("app.services.blind_labeling.log_verdict_for", _log_verdict)
    assert ensure_work_orders(db, 1, verifier=_StubVerifier({"question-form-1": True})) == 1
    assert calls == []


def test_ensure_work_orders_blocks_numbers_proved_chat_only_by_the_log_tail(db, monkeypatch):
    """Cookie 判定不了、状态文件也还没轮到它时，访问日志尾部是最后一道实时防线。

    这正是 2026-10-14 生产上 2110212947606246403 的场景：Cookie 门禁自我禁用后
    整批 fail-open，而号码在建单前 3~5 秒才第一次出现在访问日志里，worker 的
    300 秒轮询状态文件还查不到它。
    """

    monkeypatch.setattr(
        "app.services.blind_labeling.log_verdict_for",
        lambda number, **kwargs: None,
    )
    tail_calls: list[dict] = []

    def _tail(**kwargs):
        tail_calls.append(kwargs)
        return {"question-form-1": VERDICT_SESSION}

    monkeypatch.setattr("app.services.blind_labeling.log_tail_signals", _tail)

    verifier = _StubVerifier()
    assert ensure_work_orders(db, 1, verifier=verifier) == 0
    db.commit()

    # 上游仍然只被问了一次；判定结论落库后第二轮在 SQL 层就被排除。
    assert verifier.calls == ["question-form-1"]
    assert db.get(RetrievalQualityEvent, "event-1").work_order_verified is False
    assert db.query(BlindLabelWorkOrder).count() == 0
    assert len(tail_calls) == 1


def test_ensure_work_orders_scans_the_log_tail_once_per_run(db, monkeypatch):
    """多个候选只允许读一次有界窗口：绝不允许按号码逐个读日志。"""

    _seed_extra_business_events(db)
    monkeypatch.setattr(
        "app.services.blind_labeling.log_verdict_for",
        lambda number, **kwargs: None,
    )
    tail_calls: list[int] = []

    def _tail(**kwargs):
        tail_calls.append(1)
        return {}

    monkeypatch.setattr("app.services.blind_labeling.log_tail_signals", _tail)

    assert ensure_work_orders(db, 3, verifier=_StubVerifier()) == 3
    assert len(tail_calls) == 1


def test_session_number_snapshot_caches_and_never_treats_unknown_as_session(monkeypatch):
    """派发热路径每 60 秒最多读一次；未知号码绝不当成会话号。"""

    loads: list[int] = []

    def _load():
        loads.append(1)
        return frozenset({"2108536379561477121"})

    monkeypatch.setattr("app.services.blind_labeling._load_session_numbers", _load)
    monkeypatch.setattr(
        "app.services.blind_labeling._SESSION_NUMBER_CACHE",
        {"numbers": frozenset(), "expires_at": 0.0},
    )

    assert is_session_number("2108536379561477121") is True
    assert session_number_snapshot() == frozenset({"2108536379561477121"})
    assert len(loads) == 1
    # KB 自己的复核请求不过 zzdy 的 nginx，「日志里完全没这个号」是常见情况。
    assert is_session_number("2108536379561477199") is False
    assert is_session_number("") is False
    assert is_session_number(None) is False


def test_choose_assignments_never_hands_out_proven_session_numbers(db, monkeypatch):
    """派发侧两道防线：SQL 排除 + 逐候选复查，都不再交出会话号工单。"""

    _seed_extra_business_events(db, 1)
    verifier = _StubVerifier({"question-form-1": True, "conversation-extra-1": True})
    assert ensure_work_orders(db, 2, verifier=verifier) == 2

    batch = BlindLabelBatch(
        id="batch-dispatch",
        user_id="u1",
        target_count=BLIND_LABEL_BATCH_SIZE,
        status="active",
    )
    db.add(batch)
    db.commit()

    monkeypatch.setattr(
        "app.services.blind_labeling.session_number_snapshot",
        lambda: frozenset({"question-form-1"}),
    )
    monkeypatch.setattr(
        "app.services.blind_labeling.is_session_number",
        lambda number: str(number or "").strip() == "question-form-1",
    )
    created = _choose_assignments(db, batch, "u1", 2)
    assert [item.work_order.question_form_id for item in created] == [
        "conversation-extra-1"
    ]
    db.commit()

    # 只留 Python 一道防线（模拟会话号集合超出 SQL 参数上限、SQL 未排除的情况）。
    monkeypatch.setattr(
        "app.services.blind_labeling.session_number_snapshot",
        lambda: frozenset(),
    )
    second = _choose_assignments(db, batch, "u2", 2)
    assert [item.work_order.question_form_id for item in second] == [
        "conversation-extra-1"
    ]


def test_retired_work_order_is_not_dispatchable_and_not_re_materialized(db, monkeypatch):
    """退池后：不再派发，也不会被同一条事件重新物化成第二张工单。"""

    assert ensure_work_orders(db, 1, verifier=_StubVerifier({"question-form-1": True})) == 1
    db.commit()

    monkeypatch.setattr(
        "app.services.blind_labeling._load_session_numbers",
        lambda: frozenset({"question-form-1"}),
    )
    assert retire_session_work_orders(db)["retired"] == 1
    db.commit()

    batch = BlindLabelBatch(
        id="batch-retired",
        user_id="u1",
        target_count=BLIND_LABEL_BATCH_SIZE,
        status="active",
    )
    db.add(batch)
    db.commit()
    monkeypatch.setattr(
        "app.services.blind_labeling.session_number_snapshot",
        lambda: frozenset({"question-form-1"}),
    )
    assert _choose_assignments(db, batch, "u1", 1) == []

    # existing_conversations / existing_question_forms 必须保持「不过滤退池」，
    # 否则同一条事件会被重新物化成第二张工单，历史判定也就白做了。
    retry = _StubVerifier({"question-form-1": True})
    assert ensure_work_orders(db, 1, verifier=retry) == 0
    assert retry.calls == []
    assert db.query(BlindLabelWorkOrder).count() == 1
    assert db.query(BlindLabelWorkOrder).one().pool_state == POOL_STATE_RETIRED


def test_retire_session_work_orders_releases_in_flight_and_keeps_completed_annotations(
    db, monkeypatch
):
    """退池只改状态：在途派发被释放，已完成的标注与记录原样保留。"""

    _seed_extra_business_events(db, 1)
    verifier = _StubVerifier({"question-form-1": True, "conversation-extra-1": True})
    assert ensure_work_orders(db, 2, verifier=verifier) == 2
    orders = {order.question_form_id: order for order in db.query(BlindLabelWorkOrder)}
    session_order = orders["question-form-1"]
    control_order = orders["conversation-extra-1"]

    batch = BlindLabelBatch(
        id="batch-retire",
        user_id="u1",
        target_count=BLIND_LABEL_BATCH_SIZE,
        status="active",
    )
    db.add(batch)
    db.flush()
    in_flight = BlindLabelAssignment(
        id="as-in-flight",
        batch_id=batch.id,
        work_order_id=session_order.id,
        user_id="u2",
        status="in_progress",
    )
    to_complete = BlindLabelAssignment(
        id="as-completed",
        batch_id=batch.id,
        work_order_id=session_order.id,
        user_id="u1",
        status="assigned",
    )
    control = BlindLabelAssignment(
        id="as-control",
        batch_id=batch.id,
        work_order_id=control_order.id,
        user_id="u3",
        status="assigned",
    )
    db.add_all([in_flight, to_complete, control])
    db.commit()

    annotations = submit_assignment(
        db, to_complete, _labels(to_complete), task_reason_code=""
    )
    db.commit()
    assert db.get(BlindLabelAssignment, to_complete.id).status == "completed"

    monkeypatch.setattr(
        "app.services.blind_labeling._load_session_numbers",
        lambda: frozenset({"question-form-1"}),
    )
    result = retire_session_work_orders(db)
    db.commit()

    assert result == {"retired": 1, "released": 1, "scanned": 1}
    db.refresh(session_order)
    assert session_order.pool_state == POOL_STATE_RETIRED
    assert session_order.retire_reason == "session_number"
    assert session_order.retired_at is not None

    released = db.get(BlindLabelAssignment, in_flight.id)
    assert released.status == "released"
    assert released.release_reason == "session_number"
    assert released.released_at is not None

    kept = db.get(BlindLabelAssignment, to_complete.id)
    assert kept.status == "completed"
    assert kept.release_reason == ""
    assert db.query(BlindLabelAnnotation).filter_by(assignment_id=kept.id).count() == len(
        annotations
    )
    # 对照：真工单与它的在途派发完全不受影响。
    assert db.get(BlindLabelAssignment, control.id).status == "assigned"
    assert db.get(BlindLabelWorkOrder, control_order.id).pool_state == POOL_STATE_ACTIVE

    # 幂等：第二轮不再计数、不再释放，标注记录一条不少。
    assert retire_session_work_orders(db) == {"retired": 0, "released": 0, "scanned": 0}
    db.commit()
    assert db.query(BlindLabelAnnotation).count() == len(annotations)


def test_overview_hides_retired_work_orders_unless_queried_by_number(db, monkeypatch):
    """池内列表与统计默认排除退池工单，但按号码查证时仍然可读（审计）。"""

    assert ensure_work_orders(db, 1, verifier=_StubVerifier({"question-form-1": True})) == 1
    order = db.query(BlindLabelWorkOrder).one()
    batch = BlindLabelBatch(
        id="batch-overview",
        user_id="u1",
        target_count=BLIND_LABEL_BATCH_SIZE,
        status="active",
    )
    db.add(batch)
    db.flush()
    db.add(
        BlindLabelAssignment(
            id="as-overview",
            batch_id=batch.id,
            work_order_id=order.id,
            user_id="u1",
            status="assigned",
        )
    )
    db.commit()
    assert [item["question_form_id"] for item in overview(db)["work_orders"]] == [
        "question-form-1"
    ]

    monkeypatch.setattr(
        "app.services.blind_labeling._load_session_numbers",
        lambda: frozenset({"question-form-1"}),
    )
    assert retire_session_work_orders(db)["retired"] == 1
    db.commit()

    assert overview(db)["work_orders"] == []
    assert overview(db)["summary"]["work_orders"] == 0
    assert [
        item["question_form_id"]
        for item in overview(db, conversation_id="conversation-1")["work_orders"]
    ] == ["question-form-1"]
    assert [
        item["question_form_id"]
        for item in overview(db, include_retired=True)["work_orders"]
    ] == ["question-form-1"]


def test_starting_an_assignment_released_by_retire_explains_the_reason(db, monkeypatch):
    """标注员手上的单被系统退池释放后，得到的是可理解的提示而不是 500。"""

    assert ensure_work_orders(db, 1, verifier=_StubVerifier({"question-form-1": True})) == 1
    _, rows = claim_batch(db, "u1", target_count=1)
    assignment = rows[0]
    db.commit()

    monkeypatch.setattr(
        "app.services.blind_labeling._load_session_numbers",
        lambda: frozenset({"question-form-1"}),
    )
    assert retire_session_work_orders(db)["released"] == 1
    db.commit()
    db.refresh(assignment)
    assert assignment.status == "released"

    with pytest.raises(ValueError, match="系统退池"):
        mark_assignment_started(db, assignment)
    with pytest.raises(ValueError, match="系统退池"):
        submit_assignment(db, assignment, _labels(assignment), task_reason_code="")

def _capture_statements(db, callback) -> list[str]:
    """Return the SQL statements a callback issues on this session."""

    from sqlalchemy import event

    statements: list[str] = []
    engine = db.get_bind()

    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    try:
        callback()
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    return statements


def test_my_assignments_pages_in_sql_instead_of_loading_every_row(db):
    """「我的已标注」必须在 SQL 侧分页：主查询带 LIMIT/OFFSET，标注数一次分组查完。

    旧写法 ``query...all()`` 会把该用户的全部历史派发读进内存、再在 Python 里做
    时间筛选与切片，条目一多就慢；这里把「分页下推」钉成回归守卫。
    """

    _seed_extra_business_events(db)
    assert ensure_work_orders(db, BLIND_LABEL_BATCH_SIZE) == 3
    _, rows = claim_batch(db, "u1")
    for assignment in rows:
        submit_assignment(db, assignment, _labels(assignment), task_reason_code="")
    db.commit()

    user = db.get(User, "u1")

    statements = _capture_statements(
        db, lambda: _load_my_assignments(db, user, page=1, page_size=2)
    )

    # 1) 主查询必须把分页下推到数据库，而不是取回全表再切片。
    page_statements = [
        statement for statement in statements if "FROM blind_label_assignments" in statement
    ]
    assert page_statements, statements
    assert any(
        "LIMIT" in statement.upper() and "OFFSET" in statement.upper()
        for statement in page_statements
    ), page_statements

    # 2) 标注数只能是「一次 IN 分组查询」，不能每条派发再 COUNT 一次（N+1）。
    count_statements = [
        statement
        for statement in statements
        if "count(" in statement.lower() and "blind_label_annotations" in statement
    ]
    assert len(count_statements) == 1, count_statements
    assert " IN (" in count_statements[0].upper()

    # 越界页不发「补 COUNT」语句：没有任何行要序列化。
    beyond = _load_my_assignments(db, user, page=9, page_size=50)
    assert beyond["items"] == []
    assert beyond["total"] == 3


def test_my_assignments_annotation_count_is_loaded_for_the_page_only(db):
    """标注数分组查询只覆盖当前页的派发，且结果与逐条 COUNT 相同。"""

    _seed_extra_business_events(db)
    assert ensure_work_orders(db, BLIND_LABEL_BATCH_SIZE) == 3
    _, rows = claim_batch(db, "u1")
    for assignment in rows:
        submit_assignment(db, assignment, _labels(assignment), task_reason_code="")
    db.commit()

    user = db.get(User, "u1")
    response = _load_my_assignments(db, user, page=1, page_size=2)
    ids = [item["id"] for item in response["items"]]
    assert len(ids) == 2

    counts = annotation_counts_for(db, ids)
    assert set(counts) <= set(ids)
    for item in response["items"]:
        # 接口返回的标注数必须等于单条 COUNT 的结果，批量化不能改变口径。
        expected = db.query(func.count(BlindLabelAnnotation.id)).filter(
            BlindLabelAnnotation.assignment_id == item["id"]
        ).scalar()
        assert item["annotation_count"] == expected
        assert item["annotations"] == expected


def test_activity_range_condition_matches_the_python_predicate(db):
    """下推到 SQL 的活动时间条件必须与 Python 判定完全一致（含标注提交时间）。"""

    _seed_extra_business_events(db)
    assert ensure_work_orders(db, BLIND_LABEL_BATCH_SIZE) == 3
    _, rows = claim_batch(db, "u1")
    for assignment in rows:
        submit_assignment(db, assignment, _labels(assignment), task_reason_code="")
    db.commit()

    # 让分配/开始/完成都退到 3 天前，只有标注提交时间留在今天。
    three_days_ago = datetime.utcnow() - timedelta(days=3)
    for assignment in rows:
        assignment.assigned_at = three_days_ago
        assignment.started_at = three_days_ago
        assignment.completed_at = three_days_ago
    db.commit()
    db.expire_all()

    today = datetime.utcnow().date()
    cases = [
        (None, None),
        (datetime.combine(today, time.min), datetime.combine(today + timedelta(days=1), time.min)),
        (
            datetime.combine(today - timedelta(days=3), time.min),
            datetime.combine(today - timedelta(days=2), time.min),
        ),
        (datetime.combine(today + timedelta(days=1), time.min), None),
        (None, datetime.combine(today - timedelta(days=5), time.min)),
    ]
    for start_at, end_at in cases:
        condition = assignment_activity_range_condition(start_at, end_at)
        query = db.query(BlindLabelAssignment).options(
            selectinload(BlindLabelAssignment.annotations)
        )
        if condition is not None:
            query = query.filter(condition)
        sql_ids = {item.id for item in query.all()}
        python_ids = {
            item.id
            for item in db.query(BlindLabelAssignment).options(
                selectinload(BlindLabelAssignment.annotations)
            )
            if _assignment_matches_activity_range(item, start_at, end_at)
        }
        assert sql_ids == python_ids, (start_at, end_at, sql_ids, python_ids)


# ---------------------------------------------------------------------------
# 标注排行（annotation_ranking）
#
# 需求：在召回盲标页新增「标注排行」页签，按人名分组、从大到小排序。
# 这些用例锁住三件事：分组口径、降序、以及不泄露任何工单/候选内容。
# ---------------------------------------------------------------------------


def _seed_ranking_annotations(db, *, verdicts_by_user, completed_by_user=None):
    """为每个用户造出指定数量的标注，并让派发处于已完成状态。

    ``verdicts_by_user`` 形如 ``{"u1": ["referable", "not_referable"]}``。
    """

    batch = BlindLabelBatch(id="batch-rank", user_id="u1", target_count=50, status="active")
    db.add(batch)
    work_order = BlindLabelWorkOrder(
        id="wo-rank",
        conversation_id="conv-rank",
        question_form_id="qf-rank",
        query_text="排序用例",
        category_name="手机",
        candidate_snapshot=[
            {"candidate_ref": f"cand-{index}", "title": f"候选 {index}", "knowledge_id": f"biz-{index}"}
            for index in range(1, 4)
        ],
        assignment_limit=5,
    )
    db.add(work_order)
    completed_by_user = completed_by_user or {}
    for user_id, verdicts in verdicts_by_user.items():
        assignment = BlindLabelAssignment(
            id=f"as-{user_id}",
            batch_id=batch.id,
            work_order_id=work_order.id,
            user_id=user_id,
            status="completed",
            assigned_at=datetime.utcnow(),
            completed_at=datetime.utcnow() if completed_by_user.get(user_id, True) else None,
        )
        db.add(assignment)
        for index, verdict in enumerate(verdicts, start=1):
            db.add(
                BlindLabelAnnotation(
                    id=f"an-{user_id}-{index}",
                    assignment_id=assignment.id,
                    work_order_id=work_order.id,
                    user_id=user_id,
                    candidate_ref=f"cand-{((index - 1) % 3) + 1}",
                    verdict=verdict,
                    created_at=datetime.utcnow(),
                )
            )
    db.commit()
    return work_order


def test_annotation_ranking_groups_by_annotator_and_sorts_descending(db):
    """按人名分组，并按标注总数从大到小排序；同分再用完成工单数等稳定次序。"""
    _seed_ranking_annotations(
        db,
        verdicts_by_user={
            "u1": ["referable", "not_referable", "referable"],  # 3
            "u2": ["referable"],                                # 1
            "u3": ["referable", "referable"],                   # 2
        },
    )
    result = annotation_ranking(db)
    people = result["people"]

    assert [item["username"] for item in people] == ["u1", "u3", "u2"]
    assert [item["annotation_count"] for item in people] == [3, 2, 1]
    assert [item["rank"] for item in people] == [1, 2, 3]

    top = people[0]
    assert top["user_id"] == "u1"
    assert top["completed_count"] == 1
    assert top["assigned_count"] == 1
    assert top["referable_count"] == 2
    assert top["not_referable_count"] == 1
    assert top["completion_rate"] == 1.0


def test_annotation_ranking_summary_matches_the_rows(db):
    _seed_ranking_annotations(
        db,
        verdicts_by_user={
            "u1": ["referable", "not_referable", "referable"],
            "u2": ["not_referable"],
        },
    )
    result = annotation_ranking(db)

    assert result["summary"]["annotators"] == 2
    assert result["summary"]["annotations"] == 4
    assert result["summary"]["completed_work_orders"] == 2
    assert result["summary"]["referable_count"] == 2
    assert result["summary"]["not_referable_count"] == 2
    # 行内数字与汇总必须自洽，不能一处算人数一处算次数。
    assert result["summary"]["annotations"] == sum(
        item["annotation_count"] for item in result["people"]
    )


def test_annotation_ranking_surfaces_released_count_outside_the_rate_denominator(db):
    """「已回收」要单独给出，且不能混进完成率的分母。

    真实口径：完成率 = 完成工单数 ÷ 实际派发数（不含回收）。所以 100% 不等于
    「一单都没被回收」。实测线上邓志成：663 完成 / 663 派发 = 100%，但另被回收 98 单。
    """

    work_order = _seed_ranking_annotations(db, verdicts_by_user={"u1": ["referable"]})
    # (work_order_id, user_id) 是唯一约束，所以每个回收单要各占一条工单。
    for index in range(3):
        released_order = BlindLabelWorkOrder(
            id=f"wo-rank-released-{index}",
            conversation_id=f"conv-rank-released-{index}",
            query_text="回收用例",
            category_name="手机",
            candidate_snapshot=[{"candidate_ref": "cand-1", "title": "候选 1", "knowledge_id": "biz-1"}],
            assignment_limit=5,
        )
        db.add(released_order)
        db.add(
            BlindLabelAssignment(
                id=f"as-u1-released-{index}",
                batch_id="batch-rank",
                work_order_id=released_order.id,
                user_id="u1",
                status="released",
                assigned_at=datetime.utcnow(),
                released_at=datetime.utcnow(),
                release_reason="系统超时自动回收",
            )
        )
    db.commit()

    result = annotation_ranking(db)
    person = next(item for item in result["people"] if item["user_id"] == "u1")

    assert person["released_count"] == 3
    assert person["assigned_count"] == 1        # 回收不进分母
    assert person["completed_count"] == 1
    assert person["completion_rate"] == 1.0     # 因此仍是 100%
    # 汇总要能看到总量，否则页面无从解释这个 100%。
    assert result["summary"]["released_count"] == 3


def test_annotation_ranking_exposes_no_work_order_or_candidate_content(db):
    """排行榜只暴露产出聚合，不泄露工单内容、候选来源或他人的逐条判断。"""
    _seed_ranking_annotations(db, verdicts_by_user={"u1": ["referable"]})
    result = annotation_ranking(db)

    payload = json.dumps(result, ensure_ascii=False, default=str)
    for leaked in ("排序用例", "conv-rank", "qf-rank", "cand-1", "biz-1", "候选 1"):
        assert leaked not in payload, leaked
    # 允许出现的字段只有这些。
    assert set(result["people"][0]) == {
        "user_id",
        "username",
        "annotation_count",
        "referable_count",
        "not_referable_count",
        "completed_count",
        "assigned_count",
        "released_count",
        "completion_rate",
        "first_assigned_at",
        "last_activity_at",
        "rank",
    }


def test_annotation_ranking_includes_retired_work_orders_by_default(db):
    """默认包含退池工单上的完成记录，与「我的已标注」同口径。

    线上曾出现同一人排行 278、我的已标注 300：差的 22 个正是落在退池工单上
    的已完成派发。「我的已标注」不做退池过滤，排行也不能排除，否则同一个
    概念会给出两个数字。
    """
    work_order = _seed_ranking_annotations(db, verdicts_by_user={"u1": ["referable"]})
    db.add(
        BlindLabelAssignment(
            id="as-u2-released",
            batch_id="batch-rank",
            work_order_id=work_order.id,
            user_id="u2",
            status="released",
            assigned_at=datetime.utcnow(),
            released_at=datetime.utcnow(),
        )
    )
    db.commit()

    by_user = {item["user_id"]: item for item in annotation_ranking(db)["people"]}
    assert by_user["u2"]["annotation_count"] == 0
    assert by_user["u2"]["completed_count"] == 0
    assert by_user["u2"]["assigned_count"] == 0
    assert by_user["u2"]["released_count"] == 1
    assert by_user["u2"]["completion_rate"] == 0.0

    # 退池后默认仍然计入（与「我的已标注」一致）；
    # 显式 include_retired=False 才排除。
    db.execute(
        update(BlindLabelWorkOrder)
        .where(BlindLabelWorkOrder.id == work_order.id)
        .values(pool_state=POOL_STATE_RETIRED)
    )
    db.commit()
    assert annotation_ranking(db)["people"] != []
    assert annotation_ranking(db, include_retired=False)["people"] == []


def test_annotation_ranking_honours_the_activity_date_range(db):
    """时间范围按标注活动时间筛选，与列表页语义一致。"""
    _seed_ranking_annotations(db, verdicts_by_user={"u1": ["referable"]})
    now = datetime.utcnow()

    assert annotation_ranking(db, start_at=now + timedelta(days=1))["people"] == []
    assert annotation_ranking(db, start_at=now - timedelta(days=1))["people"] != []

    by_user = {
        item["user_id"]: item
        for item in annotation_ranking(db, start_at=now - timedelta(days=1))["people"]
    }
    assert by_user["u1"]["annotation_count"] == 1
