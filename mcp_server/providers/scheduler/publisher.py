import asyncio
import json
import secrets
import uuid
from datetime import UTC, datetime
from typing import Protocol

import aio_pika
from opentelemetry.trace import SpanKind

from telemetry import current_traceparent, tracer

from .store import Reminder

CONTRACT_VERSION = 1
REPLIES_EXCHANGE = "replies"
STARTUP_TIMEOUT = 10.0
PUBLISH_TIMEOUT = 5.0


class ReminderPublisher(Protocol):
    async def publish_reminder(self, reminder: Reminder, *, fired_at: datetime) -> str: ...


def new_traceparent() -> str:
    return f"00-{secrets.token_hex(16)}-{secrets.token_hex(8)}-01"


def format_utc(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_reminder_payload(reminder: Reminder, *, fired_at: datetime) -> tuple[str, str]:
    reply_id = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"agent-harness:reminder:{reminder.reminder_id}:{reminder.fire_count}",
        )
    )
    payload = json.dumps(
        {
            "v": CONTRACT_VERSION,
            "reply_id": reply_id,
            "task_id": None,
            "user_id": reminder.user_id,
            "origin": "scheduler",
            "type": "reminder",
            "text": reminder.text,
            "created_at": format_utc(fired_at),
        },
        ensure_ascii=False,
    )
    return reply_id, payload


class RabbitReminderPublisher:
    def __init__(self, url: str):
        self._url = url
        self._connection: aio_pika.abc.AbstractConnection | None = None
        self._channel: aio_pika.abc.AbstractChannel | None = None
        self._exchange: aio_pika.abc.AbstractExchange | None = None

    async def connect(self) -> None:
        async with asyncio.timeout(STARTUP_TIMEOUT):
            self._connection = await aio_pika.connect_robust(self._url, timeout=STARTUP_TIMEOUT)
            self._channel = await self._connection.channel(publisher_confirms=True)
            # Объявляем только fanout-обменник replies, чтобы не конфликтовать с аргументами очередей.
            self._exchange = await self._channel.declare_exchange(
                REPLIES_EXCHANGE, aio_pika.ExchangeType.FANOUT, durable=True
            )

    async def close(self) -> None:
        if self._connection is not None and not self._connection.is_closed:
            await self._connection.close()

    async def publish_reminder(self, reminder: Reminder, *, fired_at: datetime) -> str:
        if self._exchange is None:
            raise RuntimeError("RabbitMQ publisher is not connected")
        reply_id, payload = build_reminder_payload(reminder, fired_at=fired_at)
        with tracer.start_as_current_span(
            "reminder.publish",
            kind=SpanKind.PRODUCER,
            attributes={
                "messaging.system": "rabbitmq",
                "messaging.destination.name": REPLIES_EXCHANGE,
                "reminder_id": reminder.reminder_id,
                "telegram.user_id": reminder.user_id,
                "reply_id": reply_id,
            },
        ):
            message = aio_pika.Message(
                body=payload.encode("utf-8"),
                message_id=reply_id,
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                content_type="application/json",
                headers={"traceparent": current_traceparent() or new_traceparent()},
            )
            async with asyncio.timeout(PUBLISH_TIMEOUT):
                try:
                    await self._exchange.publish(message, routing_key="")
                except aio_pika.exceptions.AMQPError as exc:
                    raise RuntimeError(f"scheduler broker error ({type(exc).__name__})") from None
        return reply_id
