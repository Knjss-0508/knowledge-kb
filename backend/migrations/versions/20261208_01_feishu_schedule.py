"""飞书统一知识库共享循环计划。

Revision ID: 20261208_01_feishu_schedule
Revises: 20261207_01_feishu
"""
import sqlalchemy as sa
from alembic import op

revision = "20261208_01_feishu_schedule"
down_revision = "20261207_01_feishu"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "feishu_sync_schedule",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("next_run_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by", sa.String(128), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )


def downgrade():
    op.drop_table("feishu_sync_schedule")
