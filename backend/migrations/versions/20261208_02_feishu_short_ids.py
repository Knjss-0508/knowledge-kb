"""飞书草稿与知识关联键使用短编号，保留已有身份。

Revision ID: 20261208_02_feishu_short_ids
Revises: 20261208_01_feishu_schedule
"""

from alembic import op


revision = "20261208_02_feishu_short_ids"
down_revision = "20261208_01_feishu_schedule"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE SEQUENCE feishu_draft_number_seq START WITH 1")
    op.execute("CREATE SEQUENCE feishu_correlation_number_seq START WITH 1")
    op.execute(
        """
        SELECT setval(
            'feishu_draft_number_seq',
            COALESCE((
                SELECT MAX(SUBSTRING(id FROM 3)::bigint)
                FROM feishu_knowledge_drafts
                WHERE id ~ '^D-[0-9]{5,18}$'
            ), 0) + 1,
            false
        )
        """
    )
    op.execute(
        """
        SELECT setval(
            'feishu_correlation_number_seq',
            COALESCE((
                SELECT MAX(SUBSTRING(value FROM 3)::bigint)
                FROM (
                    SELECT feishu_record_key AS value FROM knowledge_items
                    UNION ALL
                    SELECT correlation_key FROM feishu_knowledge_drafts
                    UNION ALL
                    SELECT correlation_key FROM feishu_knowledge_links
                ) AS existing_keys
                WHERE value ~ '^K-[0-9]{5,18}$'
            ), 0) + 1,
            false
        )
        """
    )


def downgrade():
    op.execute("DROP SEQUENCE feishu_correlation_number_seq")
    op.execute("DROP SEQUENCE feishu_draft_number_seq")
