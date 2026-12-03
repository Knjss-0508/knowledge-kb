"""Preview captured pilot events, or create blind orders only on an isolated replica."""

import argparse
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import or_, text
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.blind_labeling import BlindLabelWorkOrder
from app.models.integration import RetrievalQualityEvent
from app.models.knowledge import Knowledge, KnowledgeStatus
from app.routes.integration import _SERVER_REPLAY_SCOPE_KEY, _standard_search_event_idempotency_key
from app.services.blind_labeling import (
    _business_candidate_rows, _top1_score_is_eligible, build_blind_work_order, freeze_work_order_snapshot,
)
from app.services.blind_label_replay import CapturedReplayScope
from scripts._blind_replay_io import local_database, readonly_engine


_MAX_EVENTS = 2000
_MAX_ORDERS = 25
_INTAKE_DB = r"(?:blind_real_intake_[0-9]{8}|blind_replay_intake_[a-z0-9_]{1,40})"


def _require_isolated_write(database) -> None:
    if (not re.fullmatch(_INTAKE_DB, database.database or "")
            or {interface.name for interface in Path("/sys/class/net").iterdir()} != {"lo"}):
        raise ValueError("not a dedicated loopback-only intake database")


def _window(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    if (start.utcoffset() != timedelta(0) or end.utcoffset() != timedelta(0)
            or not timedelta(0) < end - start <= timedelta(hours=24)
            or start >= datetime.now(timezone.utc)):
        raise ValueError("invalid capture window")
    return start.replace(tzinfo=None), end.replace(tzinfo=None)


def _captured_pairs(db: Session, start: datetime, end: datetime):
    event = RetrievalQualityEvent
    scope_filter = (
        text("event_metadata::jsonb ? 'server_replay_scope_v1'")
        if db.get_bind().dialect.name == "postgresql"
        else text("json_type(event_metadata, '$.server_replay_scope_v1') IS NOT NULL")
    )
    rows = (
        db.query(event)
        .filter(event.source_system == "knowledge-kb-standard-search", event.created_at >= start,
                event.created_at < end, event.source_kind.in_(("reply", "standard")), scope_filter)
        .order_by(event.created_at.desc(), event.id.desc())
        .limit(_MAX_EVENTS + 1)
        .all()
    )
    if len(rows) > _MAX_EVENTS:
        raise ValueError("captured event limit exceeded")
    same_request = defaultdict(list)
    for row in rows:
        if row.conversation_id and row.request_id:
            same_request[row.conversation_id, row.question_form_id, row.request_id].append(row)
    pairs = []
    for (conversation, _, request), group in same_request.items():
        by_kind = {row.source_kind: row for row in group}
        if len(group) != 2 or set(by_kind) != {"reply", "standard"} or any(
            row.request_status not in {"success", "no_match"}
            or row.idempotency_key != _standard_search_event_idempotency_key(conversation, request, row.source_kind)
            or not isinstance(row.event_metadata, dict) for row in group
        ):
            continue
        reply, standard = by_kind["reply"], by_kind["standard"]
        if not reply.query_text or reply.query_text != standard.query_text:
            continue
        try:
            scopes = [CapturedReplayScope.model_validate(row.event_metadata.get(_SERVER_REPLAY_SCOPE_KEY))
                      for row in (reply, standard)]
        except ValidationError:
            continue
        if scopes[0] == scopes[1]:
            pairs.append((reply, standard))
    return sorted(pairs, key=lambda pair: (pair[0].created_at, pair[0].id), reverse=True)


def _intake_status(db: Session, reply: RetrievalQualityEvent, standard: RetrievalQualityEvent) -> str:
    # Never promote a self-reported identity or a historic missing upstream decision.
    if (reply.conversation_id_kind != "workorder" or standard.conversation_id_kind != "workorder"
            or reply.conversation_id != reply.question_form_id
            or not re.fullmatch(r"[0-9]{1,64}", reply.question_form_id or "")
            or reply.work_order_verified is not True or standard.work_order_verified is False):
        return "identity_not_verified"
    if reply.request_status != "success":
        return "not_successful"
    candidates = _business_candidate_rows(reply)
    if len(candidates) < 2 or not _top1_score_is_eligible(candidates, reply.top_rerank_score):
        return "candidate_gate_failed"
    knowledge = {row.id: row for row in db.query(
        Knowledge.id, Knowledge.title, Knowledge.status, Knowledge.updated_at, Knowledge.created_at,
        Knowledge.knowledge_origin,
    ).filter(Knowledge.id.in_([item["knowledge_id"] for item in candidates])).all()}
    for candidate in candidates:
        row = knowledge.get(candidate["knowledge_id"])
        if (row is None or row.status != KnowledgeStatus.PUBLISHED
                or row.knowledge_origin != "business_accumulation"
                or not row.updated_at or not row.created_at
                or max(row.updated_at, row.created_at) > reply.created_at
                or str(row.title or "")[:256] != candidate["title"]):
            return "candidate_version_unverifiable"
    return "ready"


def intake_captured_orders(db: Session, start: datetime, end: datetime, *, limit: int = 1, apply: bool = False) -> dict:
    """Only aggregate results leave the database; never assign or vote for an order."""
    if not 1 <= limit <= _MAX_ORDERS:
        raise ValueError("invalid order limit")
    start, end = _window(start, end)
    if apply and db.get_bind().dialect.name == "postgresql":
        # The isolated replica must not have another active intake/dispatch writer.
        db.execute(text("LOCK TABLE blind_label_work_orders IN SHARE ROW EXCLUSIVE MODE NOWAIT"))
    pairs = _captured_pairs(db, start, end)
    counts = Counter()
    selected = set()
    for reply, standard in pairs:
        if reply.question_form_id in selected:
            counts["another_request_for_selected_order"] += 1
            continue
        order = BlindLabelWorkOrder
        exists = db.query(order.id).filter(or_(
            order.conversation_id == reply.conversation_id,
            (order.question_form_id == reply.question_form_id) if reply.question_form_id else False,
        )).first()
        if exists:
            counts["existing_blind_order"] += 1
            continue
        status = _intake_status(db, reply, standard)
        if status != "ready":
            counts[status] += 1
            continue
        if len(selected) >= limit:
            counts["over_order_limit"] += 1
            continue
        selected.add(reply.question_form_id)
        counts["selected"] += 1
        if apply:
            snapshot = freeze_work_order_snapshot(db, reply)
            if snapshot is None or not _top1_score_is_eligible(snapshot["candidates"]):
                raise ValueError("candidate snapshot gate changed")
            db.add(build_blind_work_order(reply, snapshot))
            db.flush()
            counts["created"] += 1
    return {"scope": "targeted_blind_order_intake_not_replay", "read_only": not apply,
            "valid_pairs": len(pairs), "counts": dict(sorted(counts.items()))}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-utc", required=True, type=datetime.fromisoformat)
    parser.add_argument("--end-utc", required=True, type=datetime.fromisoformat)
    parser.add_argument("--limit", type=int, default=1)
    parser.add_argument("--confirm-isolated-replica", action="store_true")
    parser.add_argument("--apply-isolated", action="store_true", help="仅写入专用隔离接收库的盲标工单表")
    args = parser.parse_args()
    if not args.confirm_isolated_replica:
        parser.error("必须确认是隔离副本；不允许生产隧道。")
    try:
        database = local_database()
        if args.apply_isolated:
            _require_isolated_write(database)
        engine = readonly_engine(database)
        try:
            with engine.begin() as connection:
                connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ " + (
                    "READ WRITE" if args.apply_isolated else "READ ONLY"
                )))
                connection.execute(text("SET LOCAL lock_timeout = '1s'"))
                with Session(bind=connection, autoflush=False) as db:
                    result = intake_captured_orders(
                        db, args.start_utc, args.end_utc, limit=args.limit, apply=args.apply_isolated,
                    )
        finally:
            engine.dispose()
    except (ArgumentError, SQLAlchemyError, OSError, ValueError):
        parser.error("定向入池失败；未输出数据库连接、事件或工单内容。")
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
