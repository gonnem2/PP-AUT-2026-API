"""Храним номер попытки ML и хэш отправленного запроса."""

import sqlalchemy as sa
from alembic import op

revision = "6d912784ad3f"
down_revision = "a1b293c71e05"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "github_report_jobs",
        sa.Column("ml_attempt", sa.Integer(), server_default="1", nullable=False),
    )
    op.add_column(
        "github_report_jobs", sa.Column("request_payload_sha256", sa.String(64))
    )
    op.create_index(
        "ix_github_report_jobs_request_payload_sha256",
        "github_report_jobs",
        ["request_payload_sha256"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_github_report_jobs_request_payload_sha256", table_name="github_report_jobs"
    )
    op.drop_column("github_report_jobs", "request_payload_sha256")
    op.drop_column("github_report_jobs", "ml_attempt")
