from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.blind_labeling import BlindLabelWorkOrder
from app.models.integration import RetrievalQualityEvent
from app.models.knowledge import Category, Knowledge, KnowledgeStatus
from app.routes.integration import _standard_search_event_idempotency_key
from scripts import intake_captured_blind_orders
from scripts.intake_captured_blind_orders import intake_captured_orders


START = datetime(2026, 1, 1, tzinfo=timezone.utc)
END = START + timedelta(hours=24)
CONVERSATION = "100001"
SCOPE = {
    "business_type": "self_operated",
    "applicability": {"categories": [], "brands": [], "models": []},
    "score_threshold": 0.4,
    "top_k_by_origin": {"business_accumulation": 3, "headquarters_standard": 3},
}


@pytest.fixture()
def db():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    for model in (Category, Knowledge, RetrievalQualityEvent, BlindLabelWorkOrder):
        model.__table__.create(engine)
    with Session(engine) as session:
        session.add(Category(id="cat", name="测试品类", level=1))
        for idx in range(2):
            session.add(Knowledge(
                id=f"target-{idx}", title=f"合成知识 {idx}", content={"value": "仅测试"},
                knowledge_origin="business_accumulation", business_type="self_operated", category_id="cat",
                status=KnowledgeStatus.PUBLISHED, created_by="test",
                updated_at=START.replace(tzinfo=None) - timedelta(seconds=1),
                created_at=START.replace(tzinfo=None) - timedelta(seconds=1),
            ))
        session.commit()
        yield session
    engine.dispose()


def _pair(db, request, offset=0, *, mutate_reply=None, mutate_standard=None):
    for kind, update in (("reply", mutate_reply), ("standard", mutate_standard)):
        row = RetrievalQualityEvent(
            id=f"{request}-{kind}", source_system="knowledge-kb-standard-search",
            idempotency_key=_standard_search_event_idempotency_key(CONVERSATION, request, kind),
            conversation_id=CONVERSATION, request_id=request, question_form_id=CONVERSATION,
            conversation_id_kind="workorder", work_order_verified=True, source_kind=kind,
            query_text="本地合成问题", candidate_count=2, top_rerank_score=0.7, score_threshold=0.4,
            outcome="accepted", request_status="success",
            candidate_snapshot=[
                {"knowledge_id": f"target-{idx}", "title": f"合成知识 {idx}",
                 "rank": idx + 1, "final_score": 0.7 - idx * 0.02}
                for idx in range(2)
            ] if kind == "reply" else [],
            event_metadata={"server_replay_scope_v1": deepcopy(SCOPE)},
            created_at=START.replace(tzinfo=None) + timedelta(seconds=offset),
        )
        for field, value in (update or {}).items():
            setattr(row, field, value)
        db.add(row)
    db.flush()


def test_preview_then_apply_chooses_one_exact_older_captured_request(db):
    _pair(db, "old", 30)
    _pair(db, "new", 40)
    _pair(db, "later-uncaptured", 50, mutate_reply={"event_metadata": {}})
    before = intake_captured_orders(db, START, END)
    assert before["counts"] == {"another_request_for_selected_order": 1, "selected": 1}
    assert before["read_only"] and not db.query(BlindLabelWorkOrder).count()
    assert all(secret not in str(before) for secret in (CONVERSATION, "合成问题", "target-1", "new-reply"))
    result = intake_captured_orders(db, START, END, apply=True)
    assert result["counts"]["created"] == 1
    order = db.query(BlindLabelWorkOrder).one()
    assert order.source_event_id == "new-reply" and order.assignment_limit == 5
    assert len(order.candidate_snapshot) == 2
    assert intake_captured_orders(db, START, END, apply=True)["counts"] == {"existing_blind_order": 2}


@pytest.mark.parametrize(("side", "change", "pairs", "expected"), [
    ("standard", {"query_text": "不同问题"}, 0, {}),
    ("standard", {"event_metadata": {"server_replay_scope_v1": {**SCOPE, "score_threshold": 0.6}}}, 0, {}),
    ("standard", {"idempotency_key": "client-key"}, 0, {}),
    ("standard", {"created_at": END.replace(tzinfo=None)}, 0, {}),
    ("reply", {"work_order_verified": None}, 1, {"identity_not_verified": 1}),
    ("reply", {"work_order_verified": False}, 1, {"identity_not_verified": 1}),
    ("standard", {"work_order_verified": False}, 1, {"identity_not_verified": 1}),
    ("reply", {"request_status": "no_match"}, 1, {"not_successful": 1}),
    ("reply", {"candidate_snapshot": []}, 1, {"candidate_gate_failed": 1}),
    ("reply", {"candidate_snapshot": [
        {"knowledge_id": "target-0", "title": "合成知识 0", "rank": 1, "final_score": 0.8},
        {"knowledge_id": "target-1", "title": "合成知识 1", "rank": 2, "final_score": 0.6},
    ]}, 1, {"candidate_gate_failed": 1}),
])
def test_pair_or_gate_failure_stays_closed(db, side, change, pairs, expected):
    _pair(db, "request", **{f"mutate_{side}": change})
    report = intake_captured_orders(db, START, END, apply=True)
    assert report["valid_pairs"] == pairs
    assert report["counts"] == expected
    assert not db.query(BlindLabelWorkOrder).count()


def test_knowledge_edited_since_capture_is_rejected(db):
    _pair(db, "request", 30)
    db.get(Knowledge, "target-1").updated_at = START.replace(tzinfo=None) + timedelta(seconds=31)
    db.flush()
    assert intake_captured_orders(db, START, END, apply=True)["counts"] == {"candidate_version_unverifiable": 1}


def test_existing_other_source_for_same_order_does_not_get_replaced(db):
    _pair(db, "request", 30)
    db.add(BlindLabelWorkOrder(id="already", conversation_id="other", question_form_id=CONVERSATION))
    db.flush()
    assert intake_captured_orders(db, START, END, apply=True)["counts"] == {"existing_blind_order": 1}
    assert db.query(BlindLabelWorkOrder).one().id == "already"


@pytest.mark.parametrize("start,end,limit", [
    (START.replace(tzinfo=None), END, 1), (START, START, 1),
    (START, END + timedelta(seconds=1), 1), (START, END, 0), (START, END, 26),
])
def test_invalid_input_is_rejected_before_database_access(start, end, limit):
    with pytest.raises(ValueError):
        intake_captured_orders(None, start, end, limit=limit)


def test_isolated_write_requires_dedicated_database_and_loopback_only(monkeypatch):
    class NetworkDirectory:
        def __init__(self, path):
            assert path == "/sys/class/net"

        def iterdir(self):
            yield SimpleNamespace(name="lo")

    monkeypatch.setattr(intake_captured_blind_orders, "Path", NetworkDirectory)
    check = intake_captured_blind_orders._require_isolated_write
    for name in ("blind_real_intake_20261130", "blind_replay_intake_test"):
        check(SimpleNamespace(database=name))
    with pytest.raises(ValueError):
        check(SimpleNamespace(database="knowledge_kb"))
    monkeypatch.setattr(NetworkDirectory, "iterdir", lambda self: [SimpleNamespace(name="eth0")])
    with pytest.raises(ValueError):
        check(SimpleNamespace(database="blind_real_intake_20261130"))
