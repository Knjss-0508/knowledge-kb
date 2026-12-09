from datetime import datetime

from sqlalchemy import (
    Column, DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint,
)

from app.core.database import Base


class FeishuKnowledgeSource(Base):
    """一个品类 × 业务类型的飞书知识库来源配置。

    config 保存来源绑定、状态值和运行检查点：
      draft_url / draft_sheet / formal_url / formal_sheet / nonstandard_sheet / inactive_sheet
      active_status / inactive_status / approval_status / pending_status
    字段名按系统表头约定解析；技术列名称由全局配置指定。
    本期不提供每个来源独立的任意字段映射。
    """

    __tablename__ = "feishu_knowledge_sources"

    id = Column(String(64), primary_key=True)
    name = Column(String(128), nullable=False)
    business_type = Column(String(32), nullable=False)
    product_name = Column(String(128), nullable=False)
    config = Column(JSON, nullable=False, default=dict)
    updated_by = Column(String(128), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    last_synced_at = Column(DateTime, nullable=True)


class FeishuKnowledgeDraft(Base):
    """飞书草稿箱的镜像与发布任务载体。"""

    __tablename__ = "feishu_knowledge_drafts"

    id = Column(String(64), primary_key=True)
    source_id = Column(
        String(64), ForeignKey("feishu_knowledge_sources.id"), nullable=False,
        index=True,
    )
    target_knowledge_id = Column(
        String(64), ForeignKey("knowledge_items.id"), nullable=True, index=True,
    )
    # 草稿与正式表共用的「知识关联键」；不可变，不从标题/行号/中台ID计算。
    correlation_key = Column(String(64), nullable=False, index=True)
    # 修订/停用/恢复草稿必填：目标正式知识的内容版本（或内容哈希）。
    base_version = Column(String(64), nullable=False, default="")
    request_key = Column(String(64), nullable=False)
    # 新增/修改/融合/停用/恢复（飞书口径）
    change_type = Column(String(16), nullable=False)
    fields = Column(JSON, nullable=False, default=dict)
    # 待投递/已投递/待审核/已审核待发布/已发布待同步/同步完成/失败/待处理/已驳回
    status = Column(String(32), nullable=False, default="pending_delivery")
    feishu_draft_ref = Column(JSON, nullable=True)
    approval_snapshot = Column(JSON, nullable=True)
    published_at = Column(DateTime, nullable=True)
    synced_at = Column(DateTime, nullable=True)
    note = Column(Text, nullable=False, default="")
    created_by = Column(String(128), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("source_id", "request_key", name="uq_feishu_draft_request"),
    )


class FeishuKnowledgeLink(Base):
    """来源记录关联：知识关联键 ↔ 中台知识 / 正式记录 / 百晓生 ID。"""

    __tablename__ = "feishu_knowledge_links"

    id = Column(String(64), primary_key=True)
    source_id = Column(
        String(64), ForeignKey("feishu_knowledge_sources.id"), nullable=False,
    )
    correlation_key = Column(String(64), nullable=False)
    knowledge_id = Column(String(64), nullable=True, index=True)
    baixiaosheng_knowledge_id = Column(String(128), nullable=True)
    formal_record_ref = Column(JSON, nullable=True)
    read_version = Column(String(128), nullable=True)
    applied_version = Column(String(128), nullable=True)
    approval_hash = Column(String(128), nullable=True)
    status = Column(String(24), nullable=False, default="active")
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            "source_id", "correlation_key", name="uq_feishu_link_source_key"
        ),
    )


class FeishuSyncTask(Base):
    """持久任务：投递/发布/回流/回填/索引，步骤级可重试。"""

    __tablename__ = "feishu_sync_tasks"

    id = Column(String(64), primary_key=True)
    source_id = Column(
        String(64), ForeignKey("feishu_knowledge_sources.id"), nullable=False,
    )
    draft_id = Column(
        String(64), ForeignKey("feishu_knowledge_drafts.id"), nullable=True,
    )
    task_type = Column(String(24), nullable=False)
    idempotency_key = Column(String(160), nullable=False, unique=True)
    target_key = Column(String(160), nullable=True)
    payload = Column(JSON, nullable=False, default=dict)
    status = Column(String(16), nullable=False, default="queued")
    attempt_count = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    lease_expires_at = Column(DateTime, nullable=True)
    last_error = Column(String(1024), nullable=False, default="")
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class FeishuSyncRun(Base):
    """一次同步/发布/回填运行的审计记录。"""

    __tablename__ = "feishu_sync_runs"

    id = Column(String(64), primary_key=True)
    source_id = Column(
        String(64), ForeignKey("feishu_knowledge_sources.id"), nullable=True,
    )
    trigger = Column(String(16), nullable=False)
    mode = Column(String(24), nullable=False)
    revision_before = Column(String(128), nullable=True)
    revision_after = Column(String(128), nullable=True)
    status = Column(String(16), nullable=False)
    counts = Column(JSON, nullable=False, default=dict)
    error_summary = Column(String(2048), nullable=False, default="")
    started_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    finished_at = Column(DateTime, nullable=True)


class FeishuSyncSchedule(Base):
    """所有启用来源共用的北京时间循环计划。"""

    __tablename__ = "feishu_sync_schedule"
    id = Column(String(32), primary_key=True)
    config = Column(JSON, nullable=False, default=dict)
    next_run_at = Column(DateTime, nullable=True)
    updated_by = Column(String(128), nullable=False)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)
