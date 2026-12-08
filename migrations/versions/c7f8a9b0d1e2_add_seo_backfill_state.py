"""add seo_backfill_state for one-shot SEO maintenance jobs

Revision ID: c7f8a9b0d1e2
Revises: b83f21d7c904
Create Date: 2026-12-08
"""
import sqlalchemy as sa
from alembic import op


revision = "c7f8a9b0d1e2"
down_revision = "b83f21d7c904"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "seo_backfill_state",
        sa.Column("job", sa.String(length=80), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("details", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("job"),
    )


def downgrade():
    op.drop_table("seo_backfill_state")
