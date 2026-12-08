from __future__ import annotations

import asyncio
import logging

from app.core.config import settings
from app.core.database import SessionLocal
from app.services.feishu_tasks import process_next_task
from app.services.feishu_schedule import schedule_due


logger = logging.getLogger(__name__)


def _run_once() -> bool:
    """一轮：正式库回流 + 草稿审核轮询。返回本轮是否处理了来源。"""

    if not (settings.FEISHU_MOCK_ENABLED or (settings.FEISHU_APP_ID and settings.FEISHU_APP_SECRET)):
        return False
    db = SessionLocal()
    try:
        if settings.FEISHU_SYNC_ENABLED:
            schedule_due(db)
            db.commit()
    finally:
        db.close()
    return process_next_task()


async def run_feishu_sync_worker(stop_event: asyncio.Event) -> None:
    poll_seconds = max(0.5, min(5.0, settings.FEISHU_SYNC_POLL_SECONDS))
    while not stop_event.is_set():
        try:
            processed = await asyncio.to_thread(_run_once)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Feishu sync worker iteration failed.")
            processed = False
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=0.2 if processed else poll_seconds)
        except TimeoutError:
            continue
