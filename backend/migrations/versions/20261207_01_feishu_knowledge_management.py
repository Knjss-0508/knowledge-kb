"""飞书统一知识库接入：来源、草稿、关联、任务、运行记录。

Revision ID: 20261207_01_feishu
Revises: 20261123_01_blind_review

一期只做机制：来源配置、草稿镜像、知识关联键映射、持久任务与运行记录。
知识内容本阶段不处理（原样透传），后续清洗后再灌入。
"""

import sqlalchemy as sa
from alembic import op

revision = "20261207_01_feishu"
down_revision = "20261123_01_blind_review"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ---- 来源配置 ----
    op.create_table(
        "feishu_knowledge_sources",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("business_type", sa.String(32), nullable=False),
        sa.Column("product_name", sa.String(128), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("updated_by", sa.String(128), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("last_synced_at", sa.DateTime(), nullable=True),
    )

    # ---- 草稿 / 变更记录（飞书草稿箱镜像）----
    op.create_table(
        "feishu_knowledge_drafts",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "source_id",
            sa.String(64),
            sa.ForeignKey("feishu_knowledge_sources.id"),
            nullable=False,
        ),
        sa.Column(
            "target_knowledge_id",
            sa.String(64),
            sa.ForeignKey("knowledge_items.id"),
            nullable=True,
        ),
        sa.Column("correlation_key", sa.String(64), nullable=False, index=True),
        sa.Column("base_version", sa.String(64), nullable=False, server_default=""),
        sa.Column("request_key", sa.String(64), nullable=False),
        sa.Column("change_type", sa.String(16), nullable=False),
        sa.Column("fields", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("feishu_draft_ref", sa.JSON(), nullable=True),
        sa.Column("approval_snapshot", sa.JSON(), nullable=True),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("synced_at", sa.DateTime(), nullable=True),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_by", sa.String(128), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "source_id", "request_key", name="uq_feishu_draft_request"
        ),
    )
    op.create_index(
        "ix_feishu_knowledge_drafts_source_id",
        "feishu_knowledge_drafts",
        ["source_id"],
    )
    op.create_index(
        "ix_feishu_knowledge_drafts_target_knowledge_id",
        "feishu_knowledge_drafts",
        ["target_knowledge_id"],
    )

    # ---- 来源记录关联（当前正式记录 + 知识关联键）----
    op.create_table(
        "feishu_knowledge_links",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "source_id",
            sa.String(64),
            sa.ForeignKey("feishu_knowledge_sources.id"),
            nullable=False,
        ),
        sa.Column("correlation_key", sa.String(64), nullable=False),
        sa.Column("knowledge_id", sa.String(64), nullable=True),
        sa.Column("baixiaosheng_knowledge_id", sa.String(128), nullable=True),
        sa.Column("formal_record_ref", sa.JSON(), nullable=True),
        sa.Column("read_version", sa.String(128), nullable=True),
        sa.Column("applied_version", sa.String(128), nullable=True),
        sa.Column("approval_hash", sa.String(128), nullable=True),
        sa.Column("status", sa.String(24), nullable=False, server_default="active"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "source_id", "correlation_key", name="uq_feishu_link_source_key"
        ),
    )
    op.create_index(
        "ix_feishu_knowledge_links_knowledge_id",
        "feishu_knowledge_links",
        ["knowledge_id"],
    )

    # ---- 持久任务（投递/发布/回流/回填/索引）----
    op.create_table(
        "feishu_sync_tasks",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "source_id",
            sa.String(64),
            sa.ForeignKey("feishu_knowledge_sources.id"),
            nullable=False,
        ),
        sa.Column(
            "draft_id",
            sa.String(64),
            sa.ForeignKey("feishu_knowledge_drafts.id"),
            nullable=True,
        ),
        sa.Column("task_type", sa.String(24), nullable=False),
        sa.Column("idempotency_key", sa.String(160), nullable=False, unique=True),
        sa.Column("target_key", sa.String(160), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(1024), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_feishu_sync_tasks_source_status",
        "feishu_sync_tasks",
        ["source_id", "status", "next_attempt_at"],
    )

    # ---- 运行记录 ----
    op.create_table(
        "feishu_sync_runs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "source_id",
            sa.String(64),
            sa.ForeignKey("feishu_knowledge_sources.id"),
            nullable=True,
        ),
        sa.Column("trigger", sa.String(16), nullable=False),
        sa.Column("mode", sa.String(24), nullable=False),
        sa.Column("revision_before", sa.String(128), nullable=True),
        sa.Column("revision_after", sa.String(128), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("counts", sa.JSON(), nullable=False),
        sa.Column("error_summary", sa.String(2048), nullable=False, server_default=""),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_feishu_sync_runs_source_started",
        "feishu_sync_runs",
        ["source_id", "started_at"],
    )

    # ---- knowledge_items 飞书标记列 ----
    op.add_column(
        "knowledge_items",
        sa.Column("feishu_source_id", sa.String(64), nullable=True),
    )
    op.add_column(
        "knowledge_items",
        sa.Column("feishu_record_key", sa.String(256), nullable=True),
    )
    op.add_column(
        "knowledge_items",
        sa.Column("feishu_metadata", sa.JSON(), nullable=True),
    )
    op.create_index(
        "ix_knowledge_items_feishu_source_id",
        "knowledge_items",
        ["feishu_source_id"],
    )
    op.create_unique_constraint(
        "uq_knowledge_feishu_record",
        "knowledge_items",
        ["feishu_source_id", "feishu_record_key"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_knowledge_feishu_record", "knowledge_items", type_="unique"
    )
    op.drop_index(
        "ix_knowledge_items_feishu_source_id", table_name="knowledge_items"
    )
    for name in ("feishu_metadata", "feishu_record_key", "feishu_source_id"):
        op.drop_column("knowledge_items", name)

    op.drop_index(
        "ix_feishu_sync_runs_source_started", table_name="feishu_sync_runs"
    )
    op.drop_table("feishu_sync_runs")

    op.drop_index(
        "ix_feishu_sync_tasks_source_status", table_name="feishu_sync_tasks"
    )
    op.drop_table("feishu_sync_tasks")

    op.drop_index(
        "ix_feishu_knowledge_links_knowledge_id",
        table_name="feishu_knowledge_links",
    )
    op.drop_table("feishu_knowledge_links")

    op.drop_index(
        "ix_feishu_knowledge_drafts_target_knowledge_id",
        table_name="feishu_knowledge_drafts",
    )
    op.drop_index(
        "ix_feishu_knowledge_drafts_source_id",
        table_name="feishu_knowledge_drafts",
    )
    op.drop_table("feishu_knowledge_drafts")

    op.drop_table("feishu_knowledge_sources")
