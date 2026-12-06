import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable

import aio_pika
from opentelemetry.trace import SpanKind, Status, StatusCode

from .errors import RetryLater
from .models import Reply, Task
from .telemetry import current_traceparent, extract_context, tracer
from .trace import child_traceparent

log = logging.getLogger("bus")

TASKS_QUEUE = "agent.tasks"
TASKS_DLQ = "agent.tasks.dlq"
REPLIES_EXCHANGE = "replies"
REPLIES_QUEUES = {
    "replies.telegram": None,
    "replies.web": {"x-message-ttl": 60000},
}

ATTEMPTS_HEADER = "x-attempts"
STARTUP_TIMEOUT = 10.0
PUBLISH_TIMEOUT = 5.0
TASK_ATTEMPT_TIMEOUT = 300.0

TaskHandler = Callable[[Task], Awaitable[Reply | None]]
DeadHandler = Callable[[Task], Awaitable[Reply]]


class Bus:
    def __init__(self, url: str, max_attempts: int = 3, retry_delay: float = 1.0):
        self._url = url
        self._max_attempts = max_attempts
        self._retry_delay = retry_delay
        self._connection: aio_pika.abc.AbstractConnection | None = None
        self._channel: aio_pika.abc.AbstractChannel | None = None

    async def connect(self) -> None:
        async with asyncio.timeout(STARTUP_TIMEOUT):
            self._connection = await aio_pika.connect_robust(self._url, timeout=STARTUP_TIMEOUT)
            self._channel = await self._connection.channel()
            await self._channel.set_qos(prefetch_count=1)
            await self._declare_topology()

    async def close(self) -> None:
        if self._connection is not None and not self._connection.is_closed:
            await self._connection.close()

    async def _declare_topology(self) -> None:
        channel = self._channel
        await channel.declare_queue(TASKS_DLQ, durable=True)
        await channel.declare_queue(
            TASKS_QUEUE,
            durable=True,
            arguments={
                "x-dead-letter-exchange": "",
                "x-dead-letter-routing-key": TASKS_DLQ,
            },
        )
        exchange = await channel.declare_exchange(
            REPLIES_EXCHANGE, aio_pika.ExchangeType.FANOUT, durable=True
        )
        for name, arguments in REPLIES_QUEUES.items():
            queue = await channel.declare_queue(name, durable=True, arguments=arguments)
            await queue.bind(exchange, routing_key="")

    async def consume_tasks(self, handler: TaskHandler, dead_handler: DeadHandler) -> None:
        async with asyncio.timeout(STARTUP_TIMEOUT):
            tasks = await self._channel.get_queue(TASKS_QUEUE)
            await tasks.consume(functools.partial(self._on_task, handler))
            dead = await self._channel.get_queue(TASKS_DLQ)
            await dead.consume(functools.partial(self._on_dead_letter, dead_handler))

    async def _on_task(self, handler: TaskHandler, message: aio_pika.IncomingMessage) -> None:
        try:
            task = Task.from_json(message.body)
        except (ValueError, TypeError) as error:
            log.error("dropping malformed task: %s", error)
            await message.ack()
            return

        incoming = (message.headers or {}).get("traceparent")
        with tracer.start_as_current_span(
            "task.process",
            context=extract_context(incoming),
            kind=SpanKind.CONSUMER,
            attributes={
                "messaging.system": "rabbitmq",
                "messaging.destination.name": TASKS_QUEUE,
                "task_id": task.task_id,
                "telegram.user_id": task.user_id,
                "task.source": task.source,
                "task.attempt": int((message.headers or {}).get(ATTEMPTS_HEADER, 1)),
            },
        ) as span:
            traceparent = current_traceparent() or child_traceparent(incoming)
            try:
                async with asyncio.timeout(TASK_ATTEMPT_TIMEOUT):
                    reply = await handler(task)
                if reply is not None:
                    if task.source == "telegram":
                        await self.publish_reply(Reply.user_message(task), traceparent)
                    await self.publish_reply(reply, traceparent)
                    span.set_attribute("reply.type", reply.type)
            except RetryLater as error:
                span.set_attribute("task.postponed", True)
                log.warning("task %s postponed: %s", task.task_id, error)
                await asyncio.sleep(self._retry_delay)
                await self._republish(message)
                return
            except Exception as error:
                span.set_status(Status(StatusCode.ERROR, type(error).__name__))
                attempts = int((message.headers or {}).get(ATTEMPTS_HEADER, 1))
                if attempts < self._max_attempts:
                    log.exception(
                        "task %s failed, attempt %d/%d", task.task_id, attempts, self._max_attempts
                    )
                    await self._republish(message, attempts + 1)
                else:
                    log.exception("task %s failed %d times, dead-lettering", task.task_id, attempts)
                    await message.nack(requeue=False)
                return

            await message.ack()
            log.info("task %s done", task.task_id)

    async def _on_dead_letter(
        self, dead_handler: DeadHandler, message: aio_pika.IncomingMessage
    ) -> None:
        try:
            task = Task.from_json(message.body)
            incoming = (message.headers or {}).get("traceparent")
            with tracer.start_as_current_span(
                "task.dead_letter",
                context=extract_context(incoming),
                kind=SpanKind.CONSUMER,
                attributes={"task_id": task.task_id, "telegram.user_id": task.user_id},
            ):
                reply = await dead_handler(task)
                traceparent = current_traceparent() or child_traceparent(incoming)
                await self.publish_reply(reply, traceparent)
        except TimeoutError:
            log.warning("timed out handling dead-lettered task, requeueing it")
            await asyncio.sleep(self._retry_delay)
            await message.nack(requeue=True)
            return
        except Exception:
            log.exception("failed to handle dead-lettered task, dropping it")
        await message.ack()

    async def publish_reply(self, reply: Reply, traceparent: str) -> None:
        async with asyncio.timeout(PUBLISH_TIMEOUT):
            exchange = await self._channel.get_exchange(REPLIES_EXCHANGE)
            await exchange.publish(
                aio_pika.Message(
                    body=reply.to_json().encode(),
                    message_id=reply.reply_id,
                    delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                    content_type="application/json",
                    headers={"traceparent": traceparent},
                ),
                routing_key="",
            )

    async def _republish(
        self, message: aio_pika.IncomingMessage, attempts: int | None = None
    ) -> None:
        headers = dict(message.headers or {})
        if attempts is not None:
            headers[ATTEMPTS_HEADER] = attempts
        body = aio_pika.Message(
            body=message.body,
            message_id=message.message_id,
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            content_type=message.content_type or "application/json",
            headers=headers,
        )
        try:
            async with asyncio.timeout(PUBLISH_TIMEOUT):
                await self._channel.default_exchange.publish(body, routing_key=TASKS_QUEUE)
        except TimeoutError:
            log.warning("timed out republishing task %s, requeueing original", message.message_id)
            await asyncio.sleep(self._retry_delay)
            await message.nack(requeue=True)
            return
        await message.ack()
