"""飞书步骤任务；数据库保存重试与租约，外部写入按稳定键恢复。"""

import hashlib
import json
import uuid
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import aliased
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.feishu_knowledge import FeishuKnowledgeDraft, FeishuKnowledgeSource, FeishuSyncTask
from app.models.knowledge import Knowledge
from app.services.feishu_client import get_feishu_client


class TaskWaiting(RuntimeError):
    """依赖未完成或已保存写入意图；等待不消耗故障重试次数。"""

    def __init__(self, message, seconds=5):
        super().__init__(message)
        self.seconds = seconds


class TaskSuperseded(RuntimeError):
    """自动任务的接管条件已撤销；终止本次任务，不作故障重试。"""


def source_allows_automatic_sync(source):
    config = (source.config or {}) if source is not None else {}
    return bool(
        config.get("enabled", True)
        and config.get("verified_at")
        and config.get("takeover_enabled")
        and config.get("baseline_status") == "complete"
        and config.get("baseline_confirmed_at")
    )


def _sync_task_trigger(task_type, target_key, payload, draft_id=None):
    if task_type == "pull" and draft_id:
        return "publication"
    target_key = str(target_key or "")
    # 兼容未记录 trigger 的旧计划：pull 使用 schedule: 前缀，poll 使用数字时间桶。
    if target_key.startswith("schedule:") or (task_type == "poll" and target_key.isdecimal()):
        return "automatic"
    return (payload or {}).get("trigger") or "manual"


def enqueue_task(db, source_id, task_type, identity, payload=None, *, draft_id=None):
    key = hashlib.sha256(json.dumps(
        [source_id, task_type, identity], ensure_ascii=False, sort_keys=True,
    ).encode("utf-8")).hexdigest()
    task = db.query(FeishuSyncTask).filter_by(idempotency_key=key).first()
    if task is None:
        if task_type in {"poll", "pull"}:
            payload = {
                **(payload or {}),
                "trigger": _sync_task_trigger(task_type, identity, payload, draft_id),
            }
        task = FeishuSyncTask(
            id="fst-" + uuid.uuid4().hex, source_id=source_id, task_type=task_type,
            idempotency_key=key, target_key=str(identity)[:160], payload=payload or {},
            draft_id=draft_id, status="queued", attempt_count=0, next_attempt_at=datetime.utcnow(),
        )
        try:
            with db.begin_nested():
                db.add(task)
                db.flush()
        except IntegrityError:
            task = db.query(FeishuSyncTask).filter_by(idempotency_key=key).first()
            if task is None:
                raise
    return task


def retry_task(db, task):
    if task.status == "running":
        raise ValueError("任务正在执行，不能重复领取。")
    if task.status != "success":
        task.status = "queued"
        task.attempt_count = 0
        task.next_attempt_at = datetime.utcnow()
        task.lease_expires_at = None
        task.last_error = ""


def _backfill(db, source, task, client):
    from app.services.feishu_sync import _write_formal_cell, FeishuSyncError
    from app.services.feishu_formal_tables import read_formal_tables, table_rows, require_unique_identity

    item = db.get(Knowledge, task.payload["knowledge_id"])
    if item is None or item.feishu_source_id != source.id:
        raise FeishuSyncError("回填目标不存在或不属于该来源。")
    tables = read_formal_tables(client, source)
    all_rows = table_rows(tables)
    require_unique_identity(all_rows)
    rows = [r for r in all_rows if r["知识关联键"] == item.feishu_record_key]
    if len(rows) != 1 or rows[0]["答疑中台知识ID"] not in {"", item.id}:
        raise FeishuSyncError("回填目标重复、缺失或中台 ID 冲突，等待对账。")
    table = next(table for table in tables if table["name"] == rows[0]["_sheet"])
    token, sheet, indexes = table["token"], table["sheet"], table["indexes"]
    if rows[0]["答疑中台知识ID"] != item.id:
        _write_formal_cell(client, token, sheet, rows[0]["_row"], indexes["答疑中台知识ID"], item.id)
    verified_rows = table_rows(read_formal_tables(client, source))
    require_unique_identity(verified_rows)
    verified = [r for r in verified_rows if r["知识关联键"] == item.feishu_record_key]
    if len(verified) != 1 or verified[0]["答疑中台知识ID"] != item.id:
        raise FeishuSyncError("回填后读回不一致。")
    item.feishu_metadata = {**(item.feishu_metadata or {}), "backfill_status": "success"}


def execute_task(db, task, *, client=None):
    source = db.get(FeishuKnowledgeSource, task.source_id)
    if (
        task.task_type in {"poll", "pull"}
        and _sync_task_trigger(task.task_type, task.target_key, task.payload, task.draft_id) == "automatic"
        and not source_allows_automatic_sync(source)
    ):
        raise TaskSuperseded("自动同步来源不再满足已验证、启用、接管和基线完成条件，已取消本次任务。")
    if source is None or not (source.config or {}).get("enabled", True):
        raise ValueError("来源不存在或已停用。")
    from app.services.feishu_sync import deliver_draft, poll_reviews, sync_source, _publish_to_formal

    client = client or get_feishu_client()
    draft = db.get(FeishuKnowledgeDraft, task.draft_id) if task.draft_id else None
    actor = (task.payload or {}).get("actor", "feishu-worker")
    if task.task_type == "deliver":
        if not draft:
            raise ValueError("投递草稿不存在。")
        deliver_draft(db, draft, client=client)
    elif task.task_type == "poll":
        from app.models.feishu_knowledge import FeishuSyncRun
        started = datetime.utcnow()
        result = poll_reviews(db, source, client=client, actor=actor, defer_publish=True)
        db.add(FeishuSyncRun(
            id="fsr-" + uuid.uuid4().hex, source_id=source.id, trigger="task", mode="poll_reviews",
            status="partial" if result["counts"]["blocked"] else "success", counts=result["counts"],
            error_summary="；".join(result["errors"])[:2048], started_at=started, finished_at=datetime.utcnow(),
        ))
    elif task.task_type == "publish":
        if not (source.config or {}).get("publish_enabled", True):
            raise ValueError("该来源自动发布已关闭。")
        if not draft:
            raise ValueError("发布草稿不存在。")
        intent = (draft.feishu_draft_ref or {}).get("publish_intent") or {}
        if intent.get("approval_hash") != (draft.approval_snapshot or {}).get("hash"):
            _publish_to_formal(db, source, draft, client=client, actor=actor, prepare_only=True)
            raise TaskWaiting("已保存发布意图，等待执行写入。", seconds=0)
        _publish_to_formal(db, source, draft, client=client, actor=actor, defer_sync=True)
        draft.status, draft.published_at = "published_pending_sync", datetime.utcnow()
        draft.note = "飞书正式库已发布，等待中台回流、ID 回填和索引。"
    elif task.task_type == "pull":
        result = sync_source(db, source, client=client, actor=actor, trigger="task", commit=False, defer_backfill=True)
        if result["errors"]:
            raise ValueError("；".join(result["errors"])[:1024])
        if draft:
            enqueue_task(db, source.id, "finalize", draft.id, {}, draft_id=draft.id)
    elif task.task_type == "backfill":
        _backfill(db, source, task, client)
    elif task.task_type == "match":
        from app.services.feishu_matching import match_ingestion
        match_ingestion(db, source, task.payload["ingestion_id"], max_chunks=1)
    elif task.task_type == "baseline":
        from app.services.feishu_baseline import apply_baseline
        apply_baseline(db, source, task.payload, client=client)
    elif task.task_type == "baseline_finalize":
        from app.services.feishu_baseline import finalize_baseline
        finalize_baseline(db, source, task.payload)
    elif task.task_type == "finalize":
        item = db.query(Knowledge).filter_by(
            feishu_source_id=source.id, feishu_record_key=draft.correlation_key,
        ).first()
        if item is None or (item.feishu_metadata or {}).get("backfill_status") != "success":
            raise TaskWaiting("正文或中台 ID 回填尚未就绪。")
        from app.routes.knowledge import _vector_task_for_current_content
        from app.models.knowledge import KnowledgeStatus
        index = _vector_task_for_current_content(db, item)
        if item.status == KnowledgeStatus.PUBLISHED and (item.feishu_metadata or {}).get("audience") in {"answer", "both"} and (not index or index.status != "completed"):
            if index and index.status == "failed":
                raise ValueError("检索索引失败，请先重试向量任务。")
            raise TaskWaiting("检索索引尚未完成，请查看向量任务。")
        draft.status, draft.synced_at = "synced", datetime.utcnow()
        draft.note = "已发布、回流并确认 ID 回填与检索索引。"
    else:
        raise ValueError("未知飞书任务类型。")


def process_next_task(*, session_factory=SessionLocal, client=None):
    """原子领取；处理时锁定来源，避免多实例同时改同一张表。"""
    db = session_factory()
    now = datetime.utcnow()
    try:
        other = aliased(FeishuSyncTask)
        active = select(other.id).where(
            other.source_id == FeishuSyncTask.source_id, other.id != FeishuSyncTask.id,
            other.status == "running", other.lease_expires_at > now,
        ).exists()
        due = or_(
            and_(FeishuSyncTask.status.in_(["queued", "retry"]), FeishuSyncTask.next_attempt_at <= now),
            and_(FeishuSyncTask.status == "running", FeishuSyncTask.lease_expires_at <= now),
        )
        task = db.query(FeishuSyncTask).filter(due, ~active).order_by(
            FeishuSyncTask.next_attempt_at, FeishuSyncTask.created_at,
        ).with_for_update(skip_locked=True).first()
        if task is None:
            return False
        attempt = (task.attempt_count or 0) + 1
        task.status, task.attempt_count = "running", attempt
        task.lease_expires_at = now + timedelta(minutes=10)
        task.updated_at = now
        task_id = task.id
        db.commit()
        # 锁保留至步骤提交；另一个过期领取也必须等待该来源锁。
        source = db.query(FeishuKnowledgeSource).filter_by(id=task.source_id).with_for_update().one()
        db.refresh(task)
        if task.status != "running" or task.attempt_count != attempt:
            return True
        try:
            execute_task(db, task, client=client)
            task.status, task.last_error = "success", ""
        except TaskSuperseded as exc:
            task.status, task.last_error = "superseded", str(exc)
            task.attempt_count = max(0, attempt - 1)
        except TaskWaiting as exc:
            task.status, task.last_error = "retry", str(exc)
            task.attempt_count = max(0, attempt - 1)
            task.next_attempt_at = datetime.utcnow() + timedelta(seconds=exc.seconds)
        except Exception as exc:
            if isinstance(exc, SQLAlchemyError):
                # 数据库异常后必须先回滚，再用新的事务记录故障。
                db.rollback()
                task = db.get(FeishuSyncTask, task_id)
            # 不丢弃本步骤已登记的身份/检查点；可恢复的外部写入按键回读。
            task.status = "failed" if attempt >= settings.FEISHU_SYNC_MAX_ATTEMPTS else "retry"
            task.last_error = str(exc)[:1024]
            task.next_attempt_at = datetime.utcnow() + timedelta(seconds=min(
                settings.FEISHU_SYNC_RETRY_MAX_SECONDS,
                settings.FEISHU_SYNC_RETRY_BASE_SECONDS * 2 ** min(attempt - 1, 10),
            ))
            if task.draft_id:
                draft = db.get(FeishuKnowledgeDraft, task.draft_id)
                if draft:
                    draft.note = task.last_error
                if draft and task.task_type in {"publish", "deliver"}:
                    draft.status = "delivery_failed" if task.task_type == "deliver" else "publish_failed"
            if task.task_type == "match":
                from app.models.integration import IntegrationIngestion
                item = db.get(IntegrationIngestion, task.payload["ingestion_id"])
                if item:
                    metadata = dict(item.review_metadata or {})
                    item.review_metadata = {**metadata, "feishu": {
                        **metadata.get("feishu", {}), "status": "matching_failed", "last_error": task.last_error,
                    }}
                    item.status = "feishu_matching_failed"
        task.lease_expires_at, task.updated_at = None, datetime.utcnow()
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
