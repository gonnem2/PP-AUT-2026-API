"""Контракт сообщений GitHub-отчётов поверх общего транспорта RabbitMQ."""

import json
import re
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from pydantic import TypeAdapter

from src.common.broker import BrokerMessage, RabbitMQService
from src.projects.ml_protocol import WireRequest


@dataclass(frozen=True, kw_only=True)
class InvalidReportReference:
    job_id: UUID | None = None
    request_id: UUID | None = None
    result_id: UUID | None = None
    payload_sha256: str | None = None


def _uuid(value: object) -> UUID | None:
    try:
        return UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


def invalid_report_reference(
    body: bytes, *, correlation_id: str | None, message_id: str | None
) -> InvalidReportReference:
    try:
        decoded = json.loads(body)
    except (ValueError, RecursionError):
        decoded = None
    data = decoded if isinstance(decoded, dict) else {}
    if data.get("type") == "ml.input.invalid":
        digest = data.get("payload_sha256")
        if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest):
            return InvalidReportReference(payload_sha256=digest)
        return InvalidReportReference()
    body_job = _uuid(data.get("job_id"))
    header_job = _uuid(correlation_id)
    if body_job and header_job and body_job != header_job:
        return InvalidReportReference()
    return InvalidReportReference(
        job_id=body_job or header_job,
        request_id=_uuid(data.get("request_message_id")),
        result_id=_uuid(message_id),
    )


def encode_payload(payload: WireRequest, limit: int | None = None) -> bytes:
    body = TypeAdapter(WireRequest).dump_json(payload)
    if limit is not None and len(body) > limit:
        raise ValueError("Отчёт превышает допустимый размер сообщения")
    return body


def request_payload_hash(payload: WireRequest) -> str:
    return sha256(encode_payload(payload)).hexdigest()


class ReportBroker:
    """Преобразует CoreRequest в транспортное сообщение, не управляя соединением."""

    def __init__(self, transport: RabbitMQService) -> None:
        self.transport = transport

    async def publish(self, payload: WireRequest) -> None:
        # При повторе сохраняем ID: ML Core должен дедуплицировать такой запрос.
        message = BrokerMessage(
            body=encode_payload(payload, self.transport.config.report_message_bytes),
            routing_key=self.transport.config.ml_request_key,
            message_id=str(payload.message_id),
            correlation_id=str(payload.job_id),
            event_type=payload.type,
        )
        await self.transport.publish(message)
