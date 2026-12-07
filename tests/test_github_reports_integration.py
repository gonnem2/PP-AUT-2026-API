"""Только изолированная мигрированная PostgreSQL: RUN_REPORT_INTEGRATION=1."""

import json
import os
import unittest
from dataclasses import is_dataclass, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import aio_pika
from pydantic import TypeAdapter
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from test_github_reports import INPUT, SHA, result_for

from src.common.broker import RabbitMQService
from src.common.db.models import GitHubReportJob, ImportedProject, User
from src.common.demo_core import consume_demo
from src.common.worker import ReportWorker
from src.projects import repo
from src.projects.dto import (
    ClaimUpdate,
    CurrentReport,
    LibraryProject,
    RemoteRepository,
    ReportJob,
    RepositoryHead,
    RepositoryMetadata,
)
from src.projects.exception import (
    EmptyGitHubRepository,
    ReportConflict,
    ReportJobNotFound,
)
from src.projects.messaging import ReportBroker, request_payload_hash
from src.projects.ml_protocol import (
    CoreRequestV2,
    CoreResultV2,
    MLJobProgress,
    MLRepositoryResult,
)
from src.projects.schemas import (
    CoreRequest,
    CoreResult,
    GenerateReport,
    LibrarySave,
    ProjectInput,
)
from src.projects.service import ProjectService, ReportProcessingService
from src.settings import settings


class FakeGitHub:
    def __init__(self) -> None:
        self.sha = SHA

    async def repository(self, repo_id: str) -> RemoteRepository:
        return RemoteRepository(
            id=int(repo_id),
            name="project",
            full_name="team/project",
            html_url="https://github.com/team/project",
            private=False,
            description="Описание GitHub",
        )

    async def repositories(self, username: str) -> list[RepositoryMetadata]:
        return []

    async def head(self, repo_id: str) -> RepositoryHead:
        return RepositoryHead(
            commit_sha=self.sha,
            repository_url="https://github.com/team/project",
            default_branch="main",
        )


@unittest.skipUnless(
    os.getenv("RUN_REPORT_INTEGRATION") == "1", "Нужна изолированная PostgreSQL"
)
class ReportIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine(settings.db_settings.dsn, poolclass=NullPool)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions() as db, db.begin():
            users = [
                User(
                    name="Тест",
                    email=f"{uuid4()}@example.com",
                    hashed_password="test-only",
                )
                for _ in range(2)
            ]
            db.add_all(users)
            await db.flush()
            self.user_id, self.other_id = [u.id for u in users]
        self.github = FakeGitHub()
        self.worker = ReportWorker(
            self.sessions,
            ReportProcessingService(self.github),
            settings.reports.model_copy(update={"report_protocol_version": 1}),
        )
        self.broker = SimpleNamespace(publish=AsyncMock())
        await self.save([INPUT])

    async def asyncTearDown(self) -> None:
        async with self.sessions() as db, db.begin():
            await db.execute(
                delete(User).where(User.id.in_([self.user_id, self.other_id]))
            )
        await self.engine.dispose()

    async def save(self, projects: list[ProjectInput]) -> list[LibraryProject]:
        async with self.sessions() as db:
            return await ProjectService(db, self.github).save_library(
                self.user_id, LibrarySave(projects=projects)
            )

    async def generate(
        self, ids: list[str] | None = None, request_id: UUID | None = None
    ) -> ReportJob:
        async with self.sessions() as db:
            return await ProjectService(db, self.github).generate(
                self.user_id,
                GenerateReport(
                    repo_ids=ids or ["123"], request_id=request_id or uuid4()
                ),
            )

    async def current(self) -> CurrentReport:
        async with self.sessions() as db:
            return await ProjectService(db).current_report(self.user_id)

    async def test_progress_order_retry_and_terminal_result(self) -> None:
        self.worker.config = self.worker.config.model_copy(
            update={"report_protocol_version": 2}
        )
        job = await self.generate()
        self.assertTrue(await self.worker.dispatch_one(self.broker))
        request = self.broker.publish.await_args.args[0]
        self.assertIsInstance(request, CoreRequestV2)
        event = MLJobProgress(
            message_id=uuid4(),
            job_id=UUID(job.id),
            request_message_id=request.message_id,
            input_revision=request.input_revision,
            attempt=1,
            sequence=3,
            stage="analyzing_repository",
            message="Analyzing repository",
            processed_repositories=0,
            total_repositories=1,
            repo_id="123",
        )

        async def deliver(
            progress: MLJobProgress, *, invalid_header: bool = False
        ) -> None:
            message = SimpleNamespace(
                body=TypeAdapter(MLJobProgress).dump_json(progress),
                correlation_id=str(progress.job_id),
                message_id=str(uuid4() if invalid_header else progress.message_id),
                type=progress.type,
                ack=AsyncMock(),
                nack=AsyncMock(),
                reject=AsyncMock(),
            )
            await self.worker.consume_progress(message)
            if invalid_header:
                message.reject.assert_awaited_once_with(requeue=False)
                message.ack.assert_not_awaited()
            else:
                message.ack.assert_awaited_once()
                message.reject.assert_not_awaited()
            message.nack.assert_not_awaited()

        for update_ in (
            event,
            event,
            replace(event, message_id=uuid4(), sequence=2),
            replace(event, message_id=uuid4(), sequence=8, input_revision=99),
            replace(event, message_id=uuid4(), sequence=9, total_repositories=2),
        ):
            await deliver(update_)
        await deliver(replace(event, sequence=10), invalid_header=True)
        snapshot = (await self.current()).latest_job
        assert snapshot is not None and snapshot.progress is not None
        self.assertEqual((snapshot.status, snapshot.progress.sequence), ("waiting", 3))

        await deliver(replace(event, message_id=uuid4(), attempt=2, sequence=1))
        snapshot = (await self.current()).latest_job
        assert snapshot is not None and snapshot.progress is not None
        self.assertEqual(
            (snapshot.progress.attempt, snapshot.progress.sequence), (2, 1)
        )

        invalid = SimpleNamespace(
            body=json.dumps(
                {
                    "type": "ml.input.invalid",
                    "payload_sha256": request_payload_hash(request),
                }
            ).encode(),
            correlation_id=None,
            message_id=None,
            ack=AsyncMock(),
            nack=AsyncMock(),
        )
        await self.worker.consume_invalid(invalid)
        await deliver(replace(event, message_id=uuid4(), attempt=3))
        snapshot = (await self.current()).latest_job
        assert snapshot is not None
        self.assertEqual(snapshot.status, "queued")
        self.assertIsNone(snapshot.progress)
        async with self.sessions() as db:
            row = await repo.job(db, job.id)
            assert row is not None
            request = row.request_payload
            assert isinstance(request, CoreRequestV2)
        retry = replace(
            event, request_message_id=request.message_id, message_id=uuid4(), sequence=1
        )
        await deliver(retry)
        async with self.sessions() as db:
            view = await ProjectService(db).get_job(self.user_id, job.id)
            self.assertIsNotNone(view.progress)
            with self.assertRaises(ReportJobNotFound):
                await ProjectService(db).get_job(self.other_id, job.id)
        repository = request.repositories[0]
        result = CoreResultV2(
            type="github.report.failed",
            message_id=uuid4(),
            job_id=request.job_id,
            request_message_id=request.message_id,
            input_revision=request.input_revision,
            status="failed",
            error="Ошибка тестового ML",
            repositories=[
                MLRepositoryResult(
                    repo_id=repository.repo_id,
                    repository_url=repository.repository_url,
                    commit_sha=repository.commit_sha,
                    context_hash=repository.context_hash,
                    status="failed",
                )
            ],
        )
        async with self.sessions() as db, db.begin():
            await self.worker.processor.receive(db, result)
        await deliver(replace(retry, message_id=uuid4(), sequence=9))
        async with self.sessions() as db:
            row = await repo.job(db, job.id)
            assert row is not None and row.progress is not None
            self.assertEqual(row.progress.sequence, 1)
            view = await ProjectService(db).get_job(self.user_id, job.id)
            self.assertEqual(view.status, "failed")
            self.assertIsNone(view.progress)

    async def test_invalid_results_retry_three_attempts_without_replaying_duplicates(
        self,
    ):
        self.worker.config = self.worker.config.model_copy(
            update={"report_protocol_version": 2}
        )
        job = await self.generate()
        published_ids = set()
        for attempt in range(1, 4):
            self.assertTrue(await self.worker.dispatch_one(self.broker))
            payload = self.broker.publish.await_args.args[0]
            self.assertIsInstance(payload, CoreRequestV2)
            self.assertEqual(str(payload.job_id), job.id)
            self.assertNotIn(payload.message_id, published_ids)
            published_ids.add(payload.message_id)
            message = SimpleNamespace(
                correlation_id=None, message_id=None, ack=AsyncMock(), nack=AsyncMock()
            )
            if attempt == 1:
                # Старый запрос без сохранённого хэша.
                async with self.sessions() as db, db.begin():
                    await db.execute(
                        update(GitHubReportJob)
                        .where(GitHubReportJob.id == job.id)
                        .values(request_payload_sha256=None)
                    )
            if attempt < 3:
                # Диагностика ML не содержит UUID.
                message.body = json.dumps(
                    {
                        "type": "ml.input.invalid",
                        "reason": "oversized_response",
                        "payload_sha256": request_payload_hash(payload),
                    }
                ).encode()
            else:
                message.body = b"malformed result"
                message.correlation_id = job.id
                message.message_id = str(
                    uuid5(
                        NAMESPACE_URL,
                        f"resumehub.ml.v2:{payload.message_id}:{job.id}",
                    )
                )
            await self.worker.consume_invalid(message)
            await self.worker.consume_invalid(message)  # повтор после потери ACK
            self.assertEqual(message.ack.await_count, 2)
            message.nack.assert_not_awaited()
            async with self.sessions() as db:
                stored = await repo.job(db, job.id)
                assert stored is not None
                self.assertEqual(stored.status, "queued" if attempt < 3 else "failed")
                self.assertEqual(stored.ml_attempt, min(3, attempt + 1))
                self.assertIsNone(stored.deadline_at)
                if attempt == 3:
                    self.assertIn("трёх попыток", stored.error or "")
        self.assertFalse(await self.worker.dispatch_one(self.broker))
        self.assertEqual(self.broker.publish.await_count, 3)

    async def message(self, event: CoreResult) -> SimpleNamespace:
        message = SimpleNamespace(
            body=TypeAdapter(CoreResult).dump_json(event),
            ack=AsyncMock(),
            nack=AsyncMock(),
            reject=AsyncMock(),
        )
        await self.worker.consume(message)
        return message

    async def test_empty_repository_is_skipped_before_dispatch(self) -> None:
        await self.save([replace(INPUT, repo_id="456")])

        async def head(repo_id: str) -> RepositoryHead:
            if repo_id == "456":
                raise EmptyGitHubRepository("team/empty")
            return await self.github.head(repo_id)

        self.worker.processor.github = SimpleNamespace(head=head)
        job = await self.generate(ids=["456", "123"])
        self.assertTrue(await self.worker.dispatch_one(self.broker))
        payload = self.broker.publish.await_args.args[0]
        self.assertEqual([item.repo_id for item in payload.repositories], ["123"])
        (await self.message(result_for(payload))).ack.assert_awaited_once()
        current = await self.current()
        self.assertEqual(current.report_repo_ids, ["123"])
        self.assertEqual(current.selected_repo_ids, ["456", "123"])
        assert current.latest_job is not None
        self.assertEqual(current.latest_job.id, job.id)
        self.assertEqual(current.latest_job.status, "completed")
        self.assertEqual(
            {
                item.repo_id: item.skipped_reason
                for item in current.latest_job.repositories
            },
            {"456": "empty_repository", "123": None},
        )

        await self.generate(ids=["456"])
        self.assertTrue(await self.worker.dispatch_one(self.broker))
        self.broker.publish.assert_awaited_once()
        current = await self.current()
        assert current.latest_job is not None
        self.assertEqual(current.latest_job.status, "failed")
        self.assertIn("нет коммитов", current.latest_job.error or "")
        self.assertEqual(current.report_repo_ids, ["123"])

    async def test_checkbox_selection_and_owner_scoped_job_history(self) -> None:
        minimal = ProjectInput(repo_id="123", github_username="octocat")
        await self.save([minimal, replace(minimal, repo_id="456")])
        first = await self.generate(ids=["123", "456"])
        self.assertEqual(first.repositories[0].name, "project")
        await self.worker.dispatch_one(self.broker)
        payload = self.broker.publish.call_args.args[0]
        self.assertIsNone(payload.repositories[0].declared_role)
        self.assertIsNone(payload.repositories[0].started_at)
        await self.message(result_for(payload))
        second = await self.generate(ids=["456"])
        await self.worker.dispatch_one(self.broker)
        cached = self.broker.publish.call_args.args[0]
        self.assertEqual([item.repo_id for item in cached.repositories], ["456"])
        self.assertEqual(cached.repositories[0].source, "cache")
        await self.message(result_for(cached, "Отчёт только по 456"))
        current = await self.current()
        self.assertTrue(current.is_current)
        self.assertEqual(current.report_repo_ids, ["456"])
        self.assertEqual(current.selected_repo_ids, ["456"])
        async with self.sessions() as db:
            service = ProjectService(db)
            library = await service.library(self.user_id)
            self.assertEqual(len(library), 2)
            self.assertTrue(all(project.report_text for project in library))
            page = await service.list_jobs(self.user_id, 1, None)
            self.assertEqual(page.items[0].id, second.id)
            self.assertEqual(page.next_cursor, second.id)
            older = await service.list_jobs(self.user_id, 1, UUID(page.next_cursor))
            self.assertEqual(older.items[0].id, first.id)
            self.assertIsNone(older.next_cursor)
            self.assertEqual(
                (await service.list_jobs(self.other_id, 20, None)).items, []
            )
            with self.assertRaises(ReportJobNotFound):
                await service.list_jobs(self.other_id, 20, UUID(second.id))

    async def test_roundtrip_cache_inputs_new_repositories_and_owner_isolation(
        self,
    ) -> None:
        request_id = uuid4()
        first = await self.generate(request_id=request_id)
        same = await self.generate(request_id=request_id)
        self.assertEqual(first.id, same.id)
        async with self.sessions() as db:
            with self.assertRaises(ReportJobNotFound):
                await ProjectService(db).get_job(self.other_id, first.id)
        await self.worker.dispatch_one(self.broker)
        payload = self.broker.publish.call_args.args[0]
        self.assertEqual(payload.repositories[0].source, "github")
        message = await self.message(result_for(payload))
        message.ack.assert_awaited_once()
        duplicate = await self.message(result_for(payload, "Запоздалый дубль"))
        duplicate.ack.assert_awaited_once()
        self.assertEqual((await self.current()).report_text, "Итоговый отчёт")
        self.assertTrue((await self.current()).is_current)
        async with self.sessions() as db:
            other = await ProjectService(db).library(self.other_id)
            self.assertEqual(other, [])
        await self.generate()
        self.assertFalse((await self.current()).is_current)
        self.assertEqual((await self.current()).report_text, "Итоговый отчёт")
        await self.worker.dispatch_one(self.broker)
        cached = self.broker.publish.call_args.args[0]
        self.assertEqual(cached.repositories[0].source, "cache")
        self.assertEqual(
            cached.repositories[0].cached_report.report_text,
            "# Отчёт\nПроизвольный текст без разбора",
        )
        await self.message(result_for(cached))
        await self.save([INPUT, replace(INPUT, repo_id="456")])
        with self.assertRaises(ReportConflict):
            await self.generate(ids=["123", "456"], request_id=request_id)
        await self.generate(ids=["123", "456"])
        await self.worker.dispatch_one(self.broker)
        mixed = self.broker.publish.call_args.args[0]
        self.assertEqual(
            [(r.repo_id, r.source) for r in mixed.repositories],
            [("123", "cache"), ("456", "github")],
        )
        await self.message(result_for(mixed))
        self.github.sha = "b" * 40
        await self.generate()
        await self.worker.dispatch_one(self.broker)
        self.assertEqual(
            self.broker.publish.call_args.args[0].repositories[0].source, "github"
        )
        await self.message(result_for(self.broker.publish.call_args.args[0]))
        await self.save([replace(INPUT, declared_role="Теперь отвечал за CI")])
        self.assertFalse((await self.current()).is_current)
        await self.generate()
        await self.worker.dispatch_one(self.broker)
        self.assertEqual(
            self.broker.publish.call_args.args[0].repositories[0].source, "github"
        )

    async def test_stale_results_bad_sha_and_failed_regeneration_preserve_report(
        self,
    ) -> None:
        await self.generate()
        await self.worker.dispatch_one(self.broker)
        first = self.broker.publish.call_args.args[0]
        await self.message(result_for(first, "Сохранённый отчёт"))
        await self.generate()
        await self.worker.dispatch_one(self.broker)
        stale = self.broker.publish.call_args.args[0]
        await self.save([replace(INPUT, declared_role="Другая роль")])
        await self.message(result_for(stale, "Устаревший отчёт"))
        self.assertEqual((await self.current()).report_text, "Сохранённый отчёт")
        self.assertEqual((await self.current()).latest_job.status, "superseded")
        await self.generate()
        await self.worker.dispatch_one(self.broker)
        payload = self.broker.publish.call_args.args[0]
        invalid = result_for(payload)
        invalid.repositories[0].commit_sha = "b" * 40
        message = await self.message(invalid)
        message.reject.assert_awaited_once_with(requeue=False)
        self.assertEqual((await self.current()).latest_job.status, "waiting")
        failure = CoreResult(
            type="github.report.failed",
            message_id=uuid4(),
            job_id=payload.job_id,
            error="ML недоступен",
        )
        await self.message(failure)
        self.assertEqual((await self.current()).report_text, "Сохранённый отчёт")
        self.assertFalse((await self.current()).is_current)

    async def test_publisher_retry_reuses_snapshot_and_expired_lease_recovers(
        self,
    ) -> None:
        job = await self.generate()
        self.broker.publish.side_effect = RuntimeError("Имитируем потерю подтверждения")
        await self.worker.dispatch_one(self.broker)
        original = self.broker.publish.call_args.args[0]
        self.github.sha = "b" * 40
        async with self.sessions() as db, db.begin():
            await db.execute(
                update(GitHubReportJob)
                .where(GitHubReportJob.id == job.id)
                .values(
                    status="preparing",
                    lease_token=str(uuid4()),
                    lease_until=datetime.now(UTC) - timedelta(seconds=1),
                    available_at=datetime.now(UTC),
                )
            )
        self.broker.publish.side_effect = None
        await self.worker.dispatch_one(self.broker)
        self.assertEqual(original, self.broker.publish.call_args.args[0])
        async with self.sessions() as db, db.begin():
            self.assertFalse(
                await repo.update_claim(
                    db, job.id, "lost-token", changes=ClaimUpdate(status="failed")
                )
            )
            await db.execute(
                update(GitHubReportJob)
                .where(GitHubReportJob.id == job.id)
                .values(deadline_at=datetime.now(UTC) - timedelta(seconds=1))
            )
        await self.worker.dispatch_one(self.broker)
        self.assertEqual((await self.current()).latest_job.status, "timed_out")
        late = await self.message(result_for(original))
        late.ack.assert_awaited_once()
        self.assertIsNone((await self.current()).report_text)

    async def test_reads_existing_json_snapshot_as_dataclass_without_migration(
        self,
    ) -> None:
        job = await self.generate()
        # Имитируем уже существующую JSON-запись, записанную прежней версией бэкенда.
        async with self.sessions() as db, db.begin():
            raw = await db.scalar(
                text(
                    "SELECT input_snapshot::text FROM github_report_jobs WHERE id = :job_id"
                ),
                {"job_id": job.id},
            )
            await db.execute(
                text(
                    "UPDATE github_report_jobs SET input_snapshot = CAST(:payload AS JSON) WHERE id = :job_id"
                ),
                {"payload": raw, "job_id": job.id},
            )
        async with self.sessions() as db:
            restored = await repo.job(db, job.id)
            self.assertTrue(is_dataclass(restored.input_snapshot[0]))
            self.assertEqual(restored.input_snapshot[0].started_at, INPUT.started_at)
        await self.worker.dispatch_one(self.broker)
        async with self.sessions() as db:
            restored = await repo.job(db, job.id)
            self.assertIsInstance(restored.request_payload, CoreRequest)
            self.assertEqual(
                restored.request_payload, self.broker.publish.call_args.args[0]
            )

    async def test_response_after_lost_confirm_and_before_retry_is_accepted(
        self,
    ) -> None:
        await self.generate()
        self.broker.publish.side_effect = RuntimeError("Потеря confirm")
        await self.worker.dispatch_one(self.broker)
        payload = self.broker.publish.call_args.args[0]
        message = await self.message(result_for(payload))
        message.ack.assert_awaited_once()
        self.assertTrue((await self.current()).is_current)
        self.assertEqual((await self.current()).latest_job.status, "completed")

    async def test_fast_result_and_deleting_selected_repository(self) -> None:
        await self.generate()

        async def fast_result(payload: CoreRequest) -> None:
            await self.message(result_for(payload))

        self.broker.publish.side_effect = fast_result
        await self.worker.dispatch_one(self.broker)
        self.assertEqual((await self.current()).latest_job.status, "completed")
        async with self.sessions() as db:
            await ProjectService(db).remove(self.user_id, "123")
        self.assertFalse((await self.current()).is_current)
        self.assertEqual((await self.current()).selected_repo_ids, [])
        async with self.sessions() as db:
            self.assertIsNone(
                await db.scalar(
                    select(ImportedProject).where(
                        ImportedProject.user_id == self.user_id
                    )
                )
            )

    @unittest.skipUnless(
        os.getenv("RUN_RABBIT_INTEGRATION") == "1", "Нужен отдельный RabbitMQ"
    )
    async def test_demo_core_real_transport_mixed_cache_and_failure(self) -> None:
        prefix = "resumehub.test.demo." + uuid4().hex
        config = settings.reports.model_copy(
            update={
                "ml_exchange": prefix,
                "ml_request_queue": prefix + ".requests",
                "ml_result_queue": prefix + ".results",
                "ml_dead_letter_queue": prefix + ".invalid",
            }
        )
        async with RabbitMQService(config) as transport:
            queues = await transport.setup()

            async def roundtrip(*, fail: bool = False) -> CoreRequest:
                await self.worker.dispatch_one(ReportBroker(transport))
                incoming = await queues.requests.get(timeout=10)
                assert incoming is not None
                payload = TypeAdapter(CoreRequest).validate_json(incoming.body)
                await consume_demo(incoming, transport, 0, fail)
                response = await queues.responses.get(timeout=10)
                assert response is not None
                await self.worker.consume(response)
                return payload

            try:
                minimal = ProjectInput(repo_id="123", github_username="octocat")
                await self.save([minimal, replace(minimal, repo_id="456")])
                await self.generate(ids=["123", "456"])
                await roundtrip()
                self.assertIn("заглушка Core", (await self.current()).report_text)
                await self.save([replace(minimal, repo_id="789")])
                await self.generate(ids=["456", "789"])
                mixed = await roundtrip()
                self.assertEqual(
                    [(r.repo_id, r.source) for r in mixed.repositories],
                    [("456", "cache"), ("789", "github")],
                )
                saved = await self.current()
                self.assertTrue(saved.is_current)
                self.assertEqual(saved.report_repo_ids, ["456", "789"])
                await self.generate(ids=["789"])
                await roundtrip(fail=True)
                failed = await self.current()
                self.assertEqual(failed.latest_job.status, "failed")
                self.assertFalse(failed.is_current)
                self.assertEqual(failed.report_text, saved.report_text)
                self.assertEqual(failed.report_repo_ids, ["456", "789"])
            finally:
                # Удаляем только временную топологию этого теста.
                for queue in (queues.requests, queues.responses, queues.rejected):
                    await queue.delete(if_unused=False, if_empty=False)
                exchange = await transport._channel.get_exchange(prefix)
                await exchange.delete()
                dead = await transport._channel.get_exchange(prefix + ".dlx")
                await dead.delete()

    @unittest.skipUnless(
        os.getenv("RUN_RABBIT_INTEGRATION") == "1", "Нужен отдельный RabbitMQ"
    )
    async def test_real_rabbit_roundtrip_with_fake_core(self) -> None:
        # Тест создаёт собственную топологию и удаляет только её.
        prefix = "resumehub.test." + uuid4().hex
        config = settings.reports.model_copy(
            update={
                "ml_exchange": prefix,
                "ml_request_queue": prefix + ".requests",
                "ml_result_queue": prefix + ".results",
                "ml_dead_letter_queue": prefix + ".invalid",
            }
        )
        async with RabbitMQService(config) as transport:
            queues = await transport.setup()
            try:
                await self.generate()
                await self.worker.dispatch_one(ReportBroker(transport))
                request = await queues.requests.get(timeout=10)
                assert request is not None
                payload = TypeAdapter(CoreRequest).validate_json(request.body)
                event = result_for(payload)
                # Имитируем независимый Core, публикующий ответ через собственное соединение.
                connection = await aio_pika.connect_robust(config.rabbitmq_url)
                async with connection:
                    channel = await connection.channel(
                        publisher_confirms=True, on_return_raises=True
                    )
                    exchange = await channel.get_exchange(config.ml_exchange)
                    await exchange.publish(
                        aio_pika.Message(
                            body=TypeAdapter(CoreResult).dump_json(event),
                            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                        ),
                        routing_key=config.ml_completed_key,
                        mandatory=True,
                        timeout=10,
                    )
                    await request.ack()
                    message = await queues.responses.get(timeout=10)
                    assert message is not None
                    await self.worker.consume(message)
                    self.assertTrue((await self.current()).is_current)
                    await exchange.publish(
                        aio_pika.Message(body=b"invalid"),
                        routing_key=config.ml_completed_key,
                        timeout=10,
                    )
                    message = await queues.responses.get(timeout=10)
                    assert message is not None
                    await self.worker.consume(message)
                    rejected = await queues.rejected.get(timeout=10)
                    assert rejected is not None
                    self.assertEqual(rejected.body, b"invalid")
                    await rejected.ack()
                    dead = await channel.get_exchange(config.ml_exchange + ".dlx")
                    await dead.delete()
                    await exchange.delete()
            finally:
                # При аварии удаляем только собственные тестовые очереди.
                for queue in (queues.requests, queues.responses, queues.rejected):
                    await queue.delete(if_unused=False, if_empty=False)
