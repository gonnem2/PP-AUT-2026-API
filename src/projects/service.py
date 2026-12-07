"""Сценарии библиотеки GitHub и обработки отчётов; SQL находится в repo."""

from dataclasses import replace
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.db.models import GitHubReportJob
from src.projects import repo
from src.projects.dto import (
    RESULT_ACCEPTING_STATUSES,
    CurrentReport,
    GitHubGateway,
    LibraryProject,
    PreparationJob,
    ReportJob,
    ReportJobPage,
    RepositoryMetadata,
    ResultDisposition,
)
from src.projects.exception import (
    EmptyGitHubRepository,
    EmptyGitHubSelection,
    InvalidCoreResult,
    ProjectNotFound,
    ReportConflict,
    ReportJobNotFound,
)
from src.projects.github_client import GitHubClient
from src.projects.messaging import InvalidReportReference, request_payload_hash
from src.projects.ml_protocol import (
    CoreRequestV2,
    CoreResultV2,
    MLJobProgress,
    WireResult,
    report_from_v2,
)
from src.projects.schemas import (
    CachedReport,
    CoreRepository,
    CoreRequest,
    CoreResult,
    GenerateReport,
    LibrarySave,
)
from src.projects.utils import (
    TERMINAL_STATUSES,
    context_hash,
    context_values,
    is_current_progress,
    is_latest_job,
    job_view,
    library_view,
    prepared_request,
    project_snapshot,
    projects_match_request,
    validate_core_result,
)


class ProjectService:
    def __init__(
        self, db_session: AsyncSession, github_client: GitHubGateway | None = None
    ) -> None:
        self.db = db_session
        self.github = github_client or GitHubClient()

    async def discover(self, username: str) -> list[RepositoryMetadata]:
        # Авторизация могла открыть транзакцию: закрываем её перед HTTP к GitHub.
        await self.db.rollback()
        return await self.github.repositories(username)

    async def library(self, user_id: int) -> list[LibraryProject]:
        return [
            library_view(project) for project in await repo.projects(self.db, user_id)
        ]

    async def save_library(
        self, user_id: int, data: LibrarySave
    ) -> list[LibraryProject]:
        await self.db.rollback()
        # Публичность проверяем до записи. Метаданные клиента не принимаются.
        remotes = [
            await self.github.repository(project.repo_id) for project in data.projects
        ]
        state = await repo.lock_state(self.db, user_id)
        existing = await repo.projects(
            self.db, user_id, [project.repo_id for project in data.projects]
        )
        changed_selected = False
        for project, remote in zip(data.projects, remotes, strict=True):
            old = next(
                (item for item in existing if item.repo_id == project.repo_id), None
            )
            changed = old is None or context_hash(context_values(old)) != context_hash(
                context_values(project)
            )
            if project.repo_id in state.selected_repo_ids and changed:
                changed_selected = True
            await repo.save_project(
                self.db, user_id, project, GitHubClient.metadata(remote), old
            )
        if changed_selected:
            state.library_revision += 1
        await self.db.commit()
        self.db.expire_all()
        return await self.library(user_id)

    async def remove(self, user_id: int, repo_id: str) -> None:
        state = await repo.lock_state(self.db, user_id)
        if not await repo.delete_project(self.db, user_id, repo_id):
            raise ProjectNotFound()
        if repo_id in state.selected_repo_ids:
            state.library_revision += 1
            state.selected_repo_ids = [
                item for item in state.selected_repo_ids if item != repo_id
            ]
        await self.db.commit()

    async def generate(self, user_id: int, data: GenerateReport) -> ReportJob:
        state = await repo.lock_state(self.db, user_id)
        previous = await repo.find_request(self.db, user_id, data.request_id)
        if previous is not None:
            if sorted(data.repo_ids) != sorted(
                item.repo_id for item in previous.input_snapshot
            ):
                raise ReportConflict(
                    "request_id уже использован для другого набора проектов"
                )
            return job_view(previous)
        projects = await repo.projects(self.db, user_id, data.repo_ids)
        if len(projects) != len(data.repo_ids):
            raise ProjectNotFound()
        try:
            snapshots = [project_snapshot(project) for project in projects]
        except ValueError:
            raise HTTPException(
                422,
                "Укажите GitHub-аккаунт для каждого проекта",
            ) from None
        # Снимок и указатель на последнее задание сохраняются одной транзакцией.
        job = GitHubReportJob(
            id=str(uuid4()),
            user_id=user_id,
            request_id=str(data.request_id),
            message_id=str(uuid4()),
            status="queued",
            input_revision=state.library_revision,
            input_snapshot=snapshots,
            attempts=0,
            available_at=datetime.now(UTC),
        )
        self.db.add(job)
        state.latest_job_id = job.id
        state.selected_repo_ids = list(data.repo_ids)
        await self.db.commit()
        await self.db.refresh(job)
        return job_view(job)

    async def get_job(self, user_id: int, job_id: UUID | str) -> ReportJob:
        job = await repo.job(self.db, job_id, user_id)
        if job is None:
            raise ReportJobNotFound()
        return job_view(job)

    async def get_structured_result(self, user_id: int, job_id: UUID) -> CoreResultV2:
        result = await repo.structured_result(self.db, job_id, user_id)
        if result is None:
            raise HTTPException(404, "Структурированный результат не найден")
        return result

    async def list_jobs(
        self, user_id: int, limit: int, cursor: UUID | None
    ) -> ReportJobPage:
        before = await repo.job(self.db, cursor, user_id) if cursor else None
        if cursor and before is None:
            raise ReportJobNotFound()
        rows = await repo.report_jobs(self.db, user_id, limit + 1, before)
        return ReportJobPage(
            items=[job_view(row) for row in rows[:limit]],
            next_cursor=rows[limit - 1].id if len(rows) > limit else None,
        )

    async def current_report(self, user_id: int) -> CurrentReport:
        state = await repo.state(self.db, user_id)
        if state is None:
            return CurrentReport()
        latest = (
            await repo.job(self.db, state.latest_job_id, user_id)
            if state.latest_job_id
            else None
        )
        completed = (
            await repo.job(self.db, state.report_job_id, user_id)
            if state.report_job_id
            else None
        )
        return CurrentReport(
            report_text=state.report_text,
            summary_ru=state.summary_ru,
            is_current=state.report_text is not None
            and state.report_job_id == state.latest_job_id
            and state.report_revision == state.library_revision,
            report_job_id=state.report_job_id,
            report_repo_ids=(
                list(completed.ml_report_repo_sources)
                if completed and completed.ml_report_repo_sources is not None
                else [item.repo_id for item in completed.request_payload.repositories]
                if completed and completed.request_payload is not None
                else [item.repo_id for item in completed.input_snapshot]
                if completed
                else []
            ),
            selected_repo_ids=state.selected_repo_ids,
            latest_job=job_view(latest) if latest else None,
        )


class ReportProcessingService:
    def __init__(self, github_client: GitHubGateway | None = None) -> None:
        self.github = github_client or GitHubClient()

    async def receive_progress(self, db: AsyncSession, event: MLJobProgress) -> None:
        # Та же блокировка, что у финального результата и новой попытки.
        job = await repo.job(db, event.job_id, lock=True)
        if job is not None and is_current_progress(job, event):
            repo.update_progress(job, event)

    async def retry_invalid_result(
        self, db: AsyncSession, reference: InvalidReportReference
    ) -> bool:
        """Применяет DLQ-событие только к текущей попытке задания v2."""
        if reference.payload_sha256:
            job = await repo.job_by_payload_hash(db, reference.payload_sha256)
        elif reference.job_id and (reference.request_id or reference.result_id):
            job = await repo.job(db, reference.job_id, lock=True)
        else:
            return False
        if job is None or job.status not in RESULT_ACCEPTING_STATUSES:
            return False
        request = job.request_payload
        if not isinstance(request, CoreRequestV2):
            return False
        if reference.payload_sha256 is None:
            # Core v2 детерминированно формирует ID результата даже при повторной доставке.
            result_id = uuid5(
                NAMESPACE_URL, f"resumehub.ml.v2:{request.message_id}:{job.id}"
            )
            if (
                reference.request_id != request.message_id
                and reference.result_id != result_id
            ):
                return False

        state = await repo.lock_state(db, job.user_id)
        if not is_latest_job(job, state):
            repo.supersede_job(job)
            return True
        job.lease_until = None
        job.lease_token = None
        job.deadline_at = None
        if job.ml_attempt >= 3:
            job.status = "failed"
            job.error = "ML Core вернул некорректный результат после трёх попыток"
            return True

        next_id = uuid4()
        job.ml_attempt += 1
        job.message_id = str(next_id)
        job.request_payload = replace(request, message_id=next_id)
        job.progress = None
        job.request_payload_sha256 = request_payload_hash(job.request_payload)
        job.attempts = 0
        job.available_at = datetime.now(UTC)
        job.status = "queued"
        job.error = None
        return True

    async def prepare(self, job: PreparationJob) -> CoreRequest:
        """Выбирает кеш отдельно для каждого проекта и собирает один запрос к ML."""
        repositories: list[CoreRepository] = []
        for item in job.input_snapshot:
            try:
                remote = await self.github.head(item.repo_id)
            except EmptyGitHubRepository:
                continue
            usable = (
                item.cached_report_text is not None
                and item.cached_sha == remote.commit_sha
                and item.cached_context_hash == item.context_hash
            )
            cached = (
                CachedReport(
                    report_text=item.cached_report_text,
                    summary_ru=item.cached_summary_ru,
                )
                if usable and item.cached_report_text is not None
                else None
            )
            repositories.append(
                CoreRepository(
                    repo_id=item.repo_id,
                    repository_url=remote.repository_url,
                    github_username=item.github_username,
                    declared_role=item.declared_role,
                    started_at=item.started_at,
                    ended_at=item.ended_at,
                    commit_sha=remote.commit_sha,
                    context_hash=item.context_hash,
                    source="cache" if usable else "github",
                    cached_report=cached,
                )
            )
        if not repositories:
            raise EmptyGitHubSelection()
        return CoreRequest(
            message_id=UUID(job.message_id),
            job_id=UUID(job.id),
            input_revision=job.input_revision,
            repositories=repositories,
        )

    async def receive(self, db: AsyncSession, event: WireResult) -> ResultDisposition:
        """Проверяет ответ и применяет его; транзакцию завершает вызывающий воркер."""
        job = await repo.job(db, event.job_id, lock=True)
        if job is None:
            raise InvalidCoreResult("Неизвестное задание")
        if job.status in TERMINAL_STATUSES:
            return "duplicate_or_terminal"

        request = prepared_request(job)
        if isinstance(request, CoreRequestV2) and isinstance(event, CoreResultV2):
            report = report_from_v2(request, event)
        elif isinstance(request, CoreRequest) and isinstance(event, CoreResult):
            validate_core_result(request, event)
            report = event
        else:
            raise InvalidCoreResult("Версия результата ML не соответствует запросу")
        state = await repo.lock_state(db, job.user_id)
        if not is_latest_job(job, state):
            return repo.supersede_job(job)

        if report.type == "github.report.failed":
            if isinstance(event, CoreResultV2):
                job.result_payload_v2 = event
                job.ml_status = event.status
            return repo.fail_job(job, report)
        projects = await repo.projects(
            db, job.user_id, [item.repo_id for item in request.repositories]
        )
        if not projects_match_request(projects, request):
            return repo.supersede_job(job)
        if isinstance(event, CoreResultV2):
            job.result_payload_v2 = event
            job.ml_status = event.status
            job.ml_report_repo_sources = {
                item.repo_id: "cache" if item.cache_hit else "github"
                for item in event.repositories
                if item.status != "failed"
            }
        return repo.complete_report(job, state, projects, report)
