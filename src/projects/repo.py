"""SQL библиотеки и outbox; JSON преобразуется в DTO только на границе БД."""

from collections.abc import Sequence
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from pydantic import TypeAdapter
from sqlalchemy import delete, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.db.models import GitHubReportJob, GitHubReportState, ImportedProject
from src.projects.dto import (
    RESULT_ACCEPTING_STATUSES,
    ClaimUpdate,
    ReportProgress,
    RepositoryMetadata,
    Unset,
)
from src.projects.messaging import request_payload_hash
from src.projects.ml_protocol import CoreResultV2, MLJobProgress
from src.projects.schemas import CoreResult, ProjectInput


async def lock_state(db: AsyncSession, user_id: int) -> GitHubReportState:
    """Создаёт состояние при первом обращении и сериализует изменения одного пользователя."""
    await db.execute(
        insert(GitHubReportState)
        .values(user_id=user_id, library_revision=0, selected_repo_ids=[])
        .on_conflict_do_nothing(index_elements=["user_id"])
    )
    row = await db.scalar(
        select(GitHubReportState)
        .where(GitHubReportState.user_id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def state(db: AsyncSession, user_id: int) -> GitHubReportState | None:
    return await db.scalar(
        select(GitHubReportState).where(GitHubReportState.user_id == user_id)
    )


async def projects(
    db: AsyncSession, user_id: int, repo_ids: Sequence[str] | None = None
) -> list[ImportedProject]:
    query = select(ImportedProject).where(ImportedProject.user_id == user_id)
    if repo_ids is not None:
        query = query.where(ImportedProject.repo_id.in_(repo_ids))
    return list((await db.scalars(query.order_by(ImportedProject.created_at))).all())


def project_metadata(project: ImportedProject) -> RepositoryMetadata:
    """Старые записи могут содержать evidence: в DTO метаданных он не попадает."""
    return TypeAdapter(RepositoryMetadata).validate_python(project.data)


async def save_project(
    db: AsyncSession,
    user_id: int,
    values: ProjectInput,
    metadata: RepositoryMetadata,
    existing: ImportedProject | None,
) -> None:
    # Единственная работа с сырым JSON проекта находится здесь. Старый evidence сохраняется.
    stored = TypeAdapter(RepositoryMetadata).dump_python(metadata, mode="json")
    if existing is not None:
        stored = existing.data | stored
    statement = insert(ImportedProject).values(
        user_id=user_id,
        repo_id=values.repo_id,
        data=stored,
        github_username=values.github_username,
        declared_role=values.declared_role,
        started_at=values.started_at,
        ended_at=values.ended_at,
    )
    # Mapping здесь нужен SQLAlchemy для SET, между слоями передаются dataclass DTO.
    await db.execute(
        statement.on_conflict_do_update(
            index_elements=["user_id", "repo_id"],
            set_={
                ImportedProject.data: statement.excluded.data,
                ImportedProject.github_username: statement.excluded.github_username,
                ImportedProject.declared_role: statement.excluded.declared_role,
                ImportedProject.started_at: statement.excluded.started_at,
                ImportedProject.ended_at: statement.excluded.ended_at,
                ImportedProject.updated_at: datetime.now(UTC),
            },
        )
    )


async def delete_project(db: AsyncSession, user_id: int, repo_id: str) -> int:
    result = await db.execute(
        delete(ImportedProject)
        .where(ImportedProject.user_id == user_id, ImportedProject.repo_id == repo_id)
        .returning(ImportedProject.repo_id)
    )
    return 1 if result.scalar_one_or_none() is not None else 0


async def find_request(
    db: AsyncSession, user_id: int, request_id: UUID
) -> GitHubReportJob | None:
    return await db.scalar(
        select(GitHubReportJob).where(
            GitHubReportJob.user_id == user_id,
            GitHubReportJob.request_id == str(request_id),
        )
    )


async def job(
    db: AsyncSession,
    job_id: UUID | str,
    user_id: int | None = None,
    *,
    lock: bool = False,
) -> GitHubReportJob | None:
    query = select(GitHubReportJob).where(GitHubReportJob.id == str(job_id))
    if user_id is not None:
        query = query.where(GitHubReportJob.user_id == user_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


async def structured_result(
    db: AsyncSession, job_id: UUID, user_id: int
) -> CoreResultV2 | None:
    return await db.scalar(
        select(GitHubReportJob.result_payload_v2).where(
            GitHubReportJob.id == str(job_id), GitHubReportJob.user_id == user_id
        )
    )


def update_progress(job: GitHubReportJob, event: MLJobProgress) -> None:
    job.progress = ReportProgress(
        stage=event.stage,
        processed_repositories=event.processed_repositories,
        total_repositories=event.total_repositories,
        repo_id=event.repo_id,
        attempt=event.attempt,
        sequence=event.sequence,
        received_at=datetime.now(UTC),
    )


async def job_by_payload_hash(db: AsyncSession, digest: str) -> GitHubReportJob | None:
    active = select(GitHubReportJob).where(
        GitHubReportJob.status.in_(RESULT_ACCEPTING_STATUSES),
        GitHubReportJob.request_payload.is_not(None),
    )
    row = await db.scalar(
        active.where(GitHubReportJob.request_payload_sha256 == digest)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is not None:
        return row
    # Запросы, отправленные до миграции, ещё могут получить сообщение в DLQ.
    older = await db.scalars(
        active.where(GitHubReportJob.request_payload_sha256.is_(None))
    )
    for candidate in older:
        payload = candidate.request_payload
        if payload is None or request_payload_hash(payload) != digest:
            continue
        row = await job(db, candidate.id, lock=True)
        if (
            row
            and row.request_payload
            and request_payload_hash(row.request_payload) == digest
        ):
            return row
    return None


async def report_jobs(
    db: AsyncSession,
    user_id: int,
    limit: int,
    before: GitHubReportJob | None = None,
) -> list[GitHubReportJob]:
    """Читает только задания владельца с устойчивым порядком страниц."""
    query = select(GitHubReportJob).where(GitHubReportJob.user_id == user_id)
    if before is not None:
        query = query.where(
            tuple_(GitHubReportJob.created_at, GitHubReportJob.id)
            < tuple_(before.created_at, before.id)
        )
    return list(
        (
            await db.scalars(
                query.order_by(
                    GitHubReportJob.created_at.desc(), GitHubReportJob.id.desc()
                ).limit(limit)
            )
        ).all()
    )


async def claim(db: AsyncSession, lease_seconds: int) -> GitHubReportJob | None:
    """Забирает новое задание или восстанавливает захват после падения процесса."""
    now = datetime.now(UTC)
    row = await db.scalar(
        select(GitHubReportJob)
        .where(
            GitHubReportJob.available_at <= now,
            or_(
                GitHubReportJob.status == "queued",
                (GitHubReportJob.status == "preparing")
                & (GitHubReportJob.lease_until < now),
            ),
        )
        .order_by(GitHubReportJob.created_at)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if row:
        row.status = "preparing"
        row.attempts += 1
        row.lease_token = str(uuid4())
        row.lease_until = now + timedelta(seconds=lease_seconds)
    return row


async def update_claim(
    db: AsyncSession, job_id: str, token: str, changes: ClaimUpdate
) -> bool:
    """Обновляет только живой lease; Unset сохраняет поле, None явно очищает его."""
    # Это адаптация DTO в SQL SET, а не словарь с бизнес-данными.
    columns = {
        getattr(GitHubReportJob, item.name): getattr(changes, item.name)
        for item in fields(changes)
        if getattr(changes, item.name) is not Unset.VALUE
    }
    result = await db.execute(
        update(GitHubReportJob)
        .where(
            GitHubReportJob.id == job_id,
            GitHubReportJob.status == "preparing",
            GitHubReportJob.lease_token == token,
            GitHubReportJob.lease_until > datetime.now(UTC),
        )
        .values(columns)
        .returning(GitHubReportJob.id)
    )
    return result.scalar_one_or_none() is not None


async def expire(db: AsyncSession) -> None:
    """Завершает ожидание ML по таймауту, не удаляя предыдущий общий отчёт."""
    now = datetime.now(UTC)
    await db.execute(
        update(GitHubReportJob)
        .where(GitHubReportJob.status == "waiting", GitHubReportJob.deadline_at < now)
        .values(status="timed_out", error="ML-сервис не вернул отчёт вовремя")
    )


def supersede_job(job: GitHubReportJob) -> Literal["superseded"]:
    job.status = "superseded"
    return "superseded"


def fail_job(job: GitHubReportJob, event: CoreResult) -> Literal["failed"]:
    job.result_message_id = str(event.message_id)
    job.status = "failed"
    job.error = event.error
    return "failed"


def complete_report(
    job: GitHubReportJob,
    state: GitHubReportState,
    projects: list[ImportedProject],
    event: CoreResult,
) -> Literal["completed"]:
    """Записывает все отчёты в текущую транзакцию: частичного обновления не будет."""
    now = datetime.now(UTC)
    by_id = {item.repo_id: item for item in event.repositories}
    for project in projects:
        result = by_id.get(project.repo_id)
        if result is None:
            # Частичный ответ v2 не должен затирать старый отчёт проекта.
            continue
        project.report_text = result.report_text
        project.summary_ru = result.summary_ru
        project.report_sha = result.commit_sha
        project.report_context_hash = result.context_hash
        project.report_updated_at = now
    state.report_text = event.report_text
    state.summary_ru = event.summary_ru
    state.report_job_id = job.id
    state.report_revision = job.input_revision
    job.result_message_id = str(event.message_id)
    job.status = "completed"
    job.error = None
    return "completed"
