import calendar
from datetime import datetime, timedelta, timezone

from app.core.config import settings
from app.models.feishu_knowledge import FeishuKnowledgeSource, FeishuSyncSchedule
from app.services.feishu_tasks import enqueue_task, source_allows_automatic_sync


SHANGHAI = timezone(timedelta(hours=8))


def next_run(config, after=None):
    """每月不足 29～31 日时在月末执行；数据库统一存 UTC。"""
    after = after or datetime.utcnow()
    local = after.replace(tzinfo=timezone.utc).astimezone(SHANGHAI)
    hour, minute = map(int, config.get("time", "22:00").split(":"))
    for offset in range(370):
        candidate = (local + timedelta(days=offset)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= local:
            continue
        frequency = config.get("frequency", "daily")
        if frequency == "weekly" and candidate.isoweekday() != int(config.get("weekday", 1)):
            continue
        if frequency == "monthly":
            last_day = calendar.monthrange(candidate.year, candidate.month)[1]
            day = last_day if config.get("month_end") else min(int(config.get("monthday", 1)), last_day)
            if candidate.day != day:
                continue
        return candidate.astimezone(timezone.utc).replace(tzinfo=None)
    raise ValueError("无法计算下次同步时间。")


def schedule_due(db, *, now=None):
    now = now or datetime.utcnow()
    sources = db.query(FeishuKnowledgeSource).all()
    eligible = [s for s in sources if source_allows_automatic_sync(s)]
    # 草稿审核跟踪不等待正式库的日/周/月同步计划。
    interval = max(10, settings.FEISHU_SYNC_POLL_SECONDS)
    bucket = int(now.timestamp() // interval)
    for source in eligible:
        enqueue_task(db, source.id, "poll", str(bucket), {"trigger": "automatic"})
    schedule = db.query(FeishuSyncSchedule).filter_by(id="shared").with_for_update().first()
    if schedule and schedule.config.get("enabled"):
        if schedule.next_run_at is None:
            schedule.next_run_at = next_run(schedule.config, now)
        elif schedule.next_run_at <= now:
            for source in eligible:
                enqueue_task(db, source.id, "pull", "schedule:" + schedule.next_run_at.isoformat(),
                             {"trigger": "automatic"})
            # 停机跨过多次时补偿一次完整同步，之后计算下一次，避免补跑风暴。
            schedule.next_run_at = next_run(schedule.config, now)
