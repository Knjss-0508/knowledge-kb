"""飞书业务短编号；数据库序列分配，已有身份始终沿用。"""

from collections.abc import Collection

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.feishu_knowledge import FeishuKnowledgeDraft, FeishuKnowledgeLink
from app.models.knowledge import Knowledge


_SEQUENCES = {
    "D": "feishu_draft_number_seq",
    "K": "feishu_correlation_number_seq",
}


def _next_number(db: Session, prefix: str) -> int:
    return db.execute(
        text("SELECT nextval(CAST(:sequence_name AS regclass))"),
        {"sequence_name": _SEQUENCES[prefix]},
    ).scalar_one()


def new_draft_id(db: Session, reserved: Collection[str] = ()) -> str:
    reserved = set(reserved)
    while True:
        value = f"D-{_next_number(db, 'D'):05d}"
        if value not in reserved and db.get(FeishuKnowledgeDraft, value) is None:
            return value


def new_correlation_key(db: Session, reserved: Collection[str] = ()) -> str:
    reserved = set(reserved)
    while True:
        value = f"K-{_next_number(db, 'K'):05d}"
        if value in reserved:
            continue
        if any(
            db.query(column).filter(column == value).first() is not None
            for column in (
                Knowledge.feishu_record_key,
                FeishuKnowledgeDraft.correlation_key,
                FeishuKnowledgeLink.correlation_key,
            )
        ):
            continue
        return value
