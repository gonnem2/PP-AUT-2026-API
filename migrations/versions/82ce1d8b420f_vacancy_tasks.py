"""Добавляем чек-лист задач отклика."""

import sqlalchemy as sa
from alembic import op

revision = "82ce1d8b420f"
down_revision = "7e1d35a2cb19"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "vacancy_tasks",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("vacancy_id", sa.String(36), nullable=False),
        sa.Column("text", sa.String(300), nullable=False),
        sa.Column("completed", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["vacancy_id"], ["vacancies.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_vacancy_tasks_vacancy_id", "vacancy_tasks", ["vacancy_id"])


def downgrade() -> None:
    op.drop_index("ix_vacancy_tasks_vacancy_id", table_name="vacancy_tasks")
    op.drop_table("vacancy_tasks")
