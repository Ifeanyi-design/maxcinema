"""add composite indexes for season and episode lookups

Revision ID: b83f21d7c904
Revises: e7c4a91b2d60
Create Date: 2026-12-04
"""
from alembic import op


revision = "b83f21d7c904"
down_revision = "e7c4a91b2d60"
branch_labels = None
depends_on = None


def upgrade():
    # These indexes match the application's common lookup patterns:
    # Season(series_id, season_number) and Episode(season_id, episode_number).
    # IF NOT EXISTS keeps the migration safe if either index was created
    # manually before this migration is applied.
    op.create_index(
        "ix_season_series_season",
        "season",
        ["series_id", "season_number"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_episode_season_episode",
        "episode",
        ["season_id", "episode_number"],
        unique=False,
        if_not_exists=True,
    )


def downgrade():
    op.drop_index(
        "ix_episode_season_episode",
        table_name="episode",
        if_exists=True,
    )
    op.drop_index(
        "ix_season_series_season",
        table_name="season",
        if_exists=True,
    )
