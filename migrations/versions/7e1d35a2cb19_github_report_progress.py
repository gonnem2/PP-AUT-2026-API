"""Храним последнее событие прогресса анализа GitHub."""

import sqlalchemy as sa
from alembic import op

revision = "7e1d35a2cb19"
down_revision = "6d912784ad3f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("github_report_jobs", sa.Column("progress", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("github_report_jobs", "progress")
