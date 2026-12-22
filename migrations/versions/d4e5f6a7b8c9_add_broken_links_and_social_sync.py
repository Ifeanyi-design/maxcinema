"""add broken_link_report, social_sync_lock, and social_video review columns

Revision ID: d4e5f6a7b8c9
Revises: c7f8a9b0d1e2
Create Date: 2026-12-22
"""
import sqlalchemy as sa
from alembic import op


revision = "d4e5f6a7b8c9"
down_revision = "c7f8a9b0d1e2"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "broken_link_report",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("video_id", sa.Integer(), nullable=False),
        sa.Column("episode_id", sa.Integer(), nullable=True),
        sa.Column("season_number", sa.Integer(), nullable=True),
        sa.Column("episode_number", sa.Integer(), nullable=True),
        sa.Column("reason", sa.String(length=64), nullable=False, server_default="broken_link"),
        sa.Column("details", sa.Text(), nullable=True),
        sa.Column("page_url", sa.String(length=500), nullable=True),
        sa.Column("reporter_ip", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="open"),
        sa.Column("report_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("resolved_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["episode_id"], ["episode.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["video_id"], ["all_video.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_broken_link_report_video_id", "broken_link_report", ["video_id"])
    op.create_index("ix_broken_link_report_episode_id", "broken_link_report", ["episode_id"])
    op.create_index("ix_broken_link_report_status", "broken_link_report", ["status"])
    op.create_index("ix_broken_link_report_created_at", "broken_link_report", ["created_at"])

    op.create_table(
        "social_sync_lock",
        sa.Column("job", sa.String(length=80), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="idle"),
        sa.Column("locked_by", sa.String(length=120), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_summary", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("job"),
    )

    with op.batch_alter_table("social_video") as batch_op:
        batch_op.add_column(
            sa.Column("review_status", sa.String(length=20), nullable=False, server_default="approved")
        )
        batch_op.add_column(sa.Column("match_confidence", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("suggested_video_id", sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column("is_short", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch_op.add_column(sa.Column("duration_seconds", sa.Integer(), nullable=True))
        batch_op.create_index("ix_social_video_review_status", ["review_status"])
        batch_op.create_index("ix_social_video_suggested_video_id", ["suggested_video_id"])
        batch_op.create_foreign_key(
            "fk_social_video_suggested_video_id",
            "all_video",
            ["suggested_video_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    fk_names = [
        fk.get("name")
        for fk in inspector.get_foreign_keys("social_video")
        if "suggested_video_id" in (fk.get("constrained_columns") or [])
        and fk.get("name")
    ]

    with op.batch_alter_table("social_video") as batch_op:
        for fk_name in fk_names:
            batch_op.drop_constraint(fk_name, type_="foreignkey")
        batch_op.drop_index("ix_social_video_suggested_video_id")
        batch_op.drop_index("ix_social_video_review_status")
        batch_op.drop_column("duration_seconds")
        batch_op.drop_column("is_short")
        batch_op.drop_column("suggested_video_id")
        batch_op.drop_column("match_confidence")
        batch_op.drop_column("review_status")

    op.drop_table("social_sync_lock")

    op.drop_index("ix_broken_link_report_created_at", table_name="broken_link_report")
    op.drop_index("ix_broken_link_report_status", table_name="broken_link_report")
    op.drop_index("ix_broken_link_report_episode_id", table_name="broken_link_report")
    op.drop_index("ix_broken_link_report_video_id", table_name="broken_link_report")
    op.drop_table("broken_link_report")
