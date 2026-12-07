"""Фоновый процесс обмена с ML Core; бизнес-правила находятся в projects.service."""

import asyncio
import errno
import logging
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from socket import gaierror
from typing import NoReturn

from aio_pika.abc import AbstractIncomingMessage
from aiormq.exceptions import (
    AMQPConnectionError,
    AuthenticationError,
    ChannelAccessRefused,
    ChannelPreconditionFailed,
    ConnectionNotAllowed,
    IncompatibleProtocolError,
    ProbableAuthenticationError,
)
from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.common.broker import RabbitMQService
from src.common.db.session import Session, async_engine
from src.projects import repo
from src.projects.dto import ClaimedJob, ClaimUpdate, ReportPublisher
from src.projects.exception import (
    EmptyGitHubRepository,
    EmptyGitHubSelection,
    InvalidCoreResult,
)
from src.projects.messaging import (
    ReportBroker,
    encode_payload,
    invalid_report_reference,
)
from src.projects.ml_protocol import (
    MixedGitHubAccounts,
    MLJobProgress,
    PreparedProtocolMismatch,
    WireRequest,
    WireResult,
    request_v2,
)
from src.projects.service import ReportProcessingService
from src.settings import ReportWorkerSettings, settings

logger = logging.getLogger(__name__)


def _broker_failure_reason(error: Exception) -> str:
    """Подбирает сообщение без текста исключения, в котором может быть пароль."""
    match error:
        case AuthenticationError() | ProbableAuthenticationError():
            return "RabbitMQ отклонил аутентификацию, проверьте учётные данные и vhost"
        case ConnectionNotAllowed():
            return "RabbitMQ отклонил подключение, проверьте доступ к vhost"
        case ChannelAccessRefused():
            return "RabbitMQ запретил операцию, проверьте права на очереди и exchanges"
        case ChannelPreconditionFailed():
            return (
                "параметры очереди или exchange отличаются от уже заданных в RabbitMQ"
            )
        case IncompatibleProtocolError():
            return "RabbitMQ не завершил обмен AMQP, проверьте порт и настройки TLS"
        case AMQPConnectionError():
            # aiormq сохраняет исходную сетевую ошибку в __cause__.
            match error.__cause__:
                case ConnectionRefusedError():
                    return "TCP-соединение с RabbitMQ отклонено"
                case TimeoutError():
                    return "истекло время ожидания TCP-соединения с RabbitMQ"
                case gaierror():
                    return "не удалось разрешить имя хоста RabbitMQ"
                case OSError(errno=errno.EHOSTUNREACH | errno.ENETUNREACH):
                    return "нет сетевого маршрута до RabbitMQ"
                case cause if cause is not None:
                    return f"сбой подключения к RabbitMQ ({type(cause).__name__})"
            return "сбой подключения к RabbitMQ"
        case _:
            return "не удалось запустить воркер"


class ReportWorker:
    """Доставляет задания из PostgreSQL и подтверждает сохранённые ответы RabbitMQ."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] = Session,
        processor: ReportProcessingService | None = None,
        config: ReportWorkerSettings | None = None,
    ) -> None:
        self.sessions = session_factory
        self.processor = processor or ReportProcessingService()
        self.config = config or settings.reports

    async def _claim_job(self) -> ClaimedJob | None:
        """Захватывает одно актуальное задание и закрывает транзакцию до сетевых вызовов."""
        async with self.sessions() as db, db.begin():
            await repo.expire(db)
            row = await repo.claim(db, self.config.report_lease_seconds)
            if row is None:
                return None
            state = await repo.state(db, row.user_id)
            if (
                state is None
                or state.latest_job_id != row.id
                or state.library_revision != row.input_revision
            ):
                # Пользователь уже изменил выбор: дорогая подготовка больше не нужна.
                row.status = "superseded"
                return None
            assert row.lease_token is not None
            return ClaimedJob(
                id=row.id,
                message_id=row.message_id,
                input_revision=row.input_revision,
                input_snapshot=row.input_snapshot,
                request_payload=row.request_payload,
                lease_token=row.lease_token,
                attempts=row.attempts,
            )

    async def _prepare_payload(self, job: ClaimedJob) -> WireRequest | None:
        """Возвращает сохранённый запрос либо фиксирует новый перед первой отправкой."""
        if job.request_payload is not None:
            # Повтор обязан иметь прежние SHA и message_id: ML дедуплицирует запросы.
            if (
                job.request_payload.schema_version
                != self.config.report_protocol_version
            ):
                raise PreparedProtocolMismatch(
                    "Задание было подготовлено для другой версии ML. Запустите анализ заново."
                )
            return job.request_payload
        async with asyncio.timeout(self.config.report_prepare_timeout):
            prepared = await self.processor.prepare(job)
        payload = (
            request_v2(prepared)
            if self.config.report_protocol_version == 2
            else prepared
        )
        body = encode_payload(payload, self.config.report_message_bytes)
        async with self.sessions() as db, db.begin():
            saved = await repo.update_claim(
                db,
                job.id,
                job.lease_token,
                changes=ClaimUpdate(
                    request_payload=payload,
                    request_payload_sha256=sha256(body).hexdigest(),
                ),
            )
        # Если lease уже забрал другой процесс, этот воркер не отправляет запрос.
        return payload if saved else None

    async def _mark_waiting(self, job: ClaimedJob) -> None:
        """После confirm переводит задание в ожидание ответа, не затирая быстрый результат."""
        async with self.sessions() as db, db.begin():
            await repo.update_claim(
                db,
                job.id,
                job.lease_token,
                changes=ClaimUpdate(
                    status="waiting",
                    lease_until=None,
                    lease_token=None,
                    deadline_at=datetime.now(UTC)
                    + timedelta(seconds=self.config.report_result_timeout),
                    error=None,
                ),
            )

    async def _record_failure(self, job: ClaimedJob, error: Exception) -> None:
        """Планирует повтор с задержкой либо завершает неисправимое задание."""
        permanent = isinstance(error, (ValueError, ValidationError)) or (
            isinstance(error, HTTPException) and error.status_code in (404, 422)
        )
        message = "Не удалось подготовить или доставить запрос в ML Core"
        if isinstance(error, (MixedGitHubAccounts, PreparedProtocolMismatch)):
            message = str(error)
        elif isinstance(error, (EmptyGitHubRepository, EmptyGitHubSelection)):
            message = error.detail
        elif isinstance(error, HTTPException):
            # Возвращаем известное описание зависимости без произвольного текста исключения.
            message = {
                404: "Публичный репозиторий GitHub не найден или больше недоступен",
                422: "В выбранном репозитории GitHub нет коммитов",
                503: "GitHub недоступен или исчерпан лимит запросов. Попробуйте позже",
            }.get(error.status_code, "Не удалось получить данные GitHub")
        exhausted = job.attempts >= self.config.report_max_attempts
        # Экспоненциальная задержка ограничена минутой, чтобы не перегружать зависимости.
        retry_delay = min(60, 2**job.attempts)
        async with self.sessions() as db, db.begin():
            await repo.update_claim(
                db,
                job.id,
                job.lease_token,
                changes=ClaimUpdate(
                    status="failed" if permanent or exhausted else "queued",
                    lease_until=None,
                    lease_token=None,
                    available_at=datetime.now(UTC) + timedelta(seconds=retry_delay),
                    error=message,
                ),
            )
        # Текст исключения может содержать URL с паролем: логируем только его тип.
        logger.warning("Ошибка доставки задания %s (%s)", job.id, type(error).__name__)

    async def dispatch_one(self, broker: ReportPublisher) -> bool:
        """Обрабатывает одно задание; False означает, что пора сделать паузу."""
        job = await self._claim_job()
        if job is None:
            return False
        try:
            if job.attempts > self.config.report_max_attempts:
                raise ValueError("Исчерпан лимит попыток доставки")
            payload = await self._prepare_payload(job)
            if payload is None:
                return True
            # Сеть не держит транзакцию БД; таймаут оставляет запас до конца lease.
            async with asyncio.timeout(25):
                await broker.publish(payload)
            await self._mark_waiting(job)
        except Exception as error:  # noqa: BLE001 — ошибка задания не останавливает процесс
            await self._record_failure(job, error)
        return True

    async def consume(self, message: AbstractIncomingMessage) -> None:
        """Проверяет ответ ML и отправляет ack строго после успешного commit."""
        try:
            if len(message.body) > self.config.report_message_bytes:
                raise InvalidCoreResult("Слишком большое сообщение")
            event = TypeAdapter(WireResult).validate_json(message.body)
            async with self.sessions() as db, db.begin():
                await self.processor.receive(db, event)
        except (ValidationError, InvalidCoreResult):
            # Повтор не исправит неверный контракт: сообщение попадёт в DLQ для разбора.
            await message.reject(requeue=False)
            return
        except Exception as error:  # noqa: BLE001 — временная ошибка не должна терять ответ
            logger.warning(
                "Не удалось сохранить результат ML (%s)", type(error).__name__
            )
            await asyncio.sleep(1)
            await message.nack(requeue=True)
            return
        # Выход из db.begin выше уже выполнил commit. При сбое раньше ack не отправляется.
        await message.ack()

    async def consume_invalid(self, message: AbstractIncomingMessage) -> None:
        reference = invalid_report_reference(
            message.body
            if len(message.body) <= self.config.report_message_bytes
            else b"",
            correlation_id=message.correlation_id,
            message_id=message.message_id,
        )
        try:
            async with self.sessions() as db, db.begin():
                applied = await self.processor.retry_invalid_result(db, reference)
        except Exception as error:  # noqa: BLE001 — сохраняем событие при временном сбое БД
            logger.warning(
                "Не удалось обработать сообщение DLQ ML (%s)", type(error).__name__
            )
            await asyncio.sleep(1)
            await message.nack(requeue=True)
            return
        if not applied:
            logger.info("Сообщение DLQ ML не относится к текущей попытке")
        await message.ack()

    async def consume_progress(self, message: AbstractIncomingMessage) -> None:
        try:
            if len(message.body) > self.config.report_message_bytes:
                raise InvalidCoreResult("Слишком большое событие прогресса")
            event = TypeAdapter(MLJobProgress).validate_json(message.body)
            for actual, expected in (
                (message.message_id, str(event.message_id)),
                (message.correlation_id, str(event.job_id)),
                (message.type, event.type),
            ):
                if actual is not None and actual != expected:
                    raise InvalidCoreResult("Заголовок прогресса не совпадает с телом")
            async with self.sessions() as db, db.begin():
                await self.processor.receive_progress(db, event)
        except (ValidationError, InvalidCoreResult):
            logger.warning("Отклонено некорректное событие прогресса ML")
            await message.reject(requeue=False)
            return
        except Exception as error:  # noqa: BLE001 — повторяем при временном сбое БД
            logger.warning(
                "Не удалось сохранить прогресс ML (%s)", type(error).__name__
            )
            await asyncio.sleep(1)
            await message.nack(requeue=True)
            return
        await message.ack()

    async def publish_loop(self, broker: ReportPublisher) -> NoReturn:
        """Опрашивает outbox; ошибки БД не останавливают последующие попытки."""
        while True:
            try:
                worked = await self.dispatch_one(broker)
            except Exception as error:  # noqa: BLE001 — сбой зависимости не останавливает цикл
                logger.warning("Ошибка цикла воркера (%s)", type(error).__name__)
                worked = False
            await asyncio.sleep(0.1 if worked else 1)

    async def run(self) -> None:
        """Объявляет топологию RabbitMQ и одновременно запускает отправку и приём."""
        async with (
            RabbitMQService(self.config) as transport,
            AsyncExitStack() as cleanup,
        ):
            queues = await transport.setup()
            tag = await queues.responses.consume(self.consume)
            cleanup.push_async_callback(queues.responses.cancel, tag)
            rejected_tag = await queues.rejected.consume(self.consume_invalid)
            cleanup.push_async_callback(queues.rejected.cancel, rejected_tag)
            if self.config.report_protocol_version == 2:
                progress = await transport.setup_progress()
                progress_tag = await progress.consume(self.consume_progress)
                cleanup.push_async_callback(progress.cancel, progress_tag)
            await self.publish_loop(ReportBroker(transport))


async def main() -> None:
    """Запускает процесс и освобождает пул PostgreSQL при остановке."""
    try:
        await ReportWorker().run()
    finally:
        await async_engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    # Транспорт может логировать адрес подключения с паролем: скрываем такие сообщения.
    logging.getLogger("aio_pika").setLevel(logging.CRITICAL)
    logging.getLogger("aiormq").setLevel(logging.CRITICAL)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as error:  # noqa: BLE001 — не раскрываем адрес брокера в traceback
        logger.error(
            "Воркер остановлен (%s): %s",
            type(error).__name__,
            _broker_failure_reason(error),
        )
        raise SystemExit(1) from None
