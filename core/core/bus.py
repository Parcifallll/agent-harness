import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable

import aio_pika

from .errors import RetryLater
from .models import Reply, Task
from .telemetry import current_traceparent, extract_trace_context, get_tracer

log = logging.getLogger("bus")
tracer = get_tracer("bus")

TASKS_QUEUE = "agent.tasks"
TASKS_DLQ = "agent.tasks.dlq"
REPLIES_EXCHANGE = "replies"
REPLIES_QUEUES = ("replies.telegram", "replies.web")

ATTEMPTS_HEADER = "x-attempts"

TaskHandler = Callable[[Task], Awaitable[Reply | None]]
DeadHandler = Callable[[Task], Awaitable[Reply]]


DEFAULT_PREFETCH = 8


class Bus:
    def __init__(
        self,
        url: str,
        max_attempts: int = 3,
        retry_delay: float = 1.0,
        prefetch_count: int = DEFAULT_PREFETCH,
    ):
        self._url = url
        self._max_attempts = max_attempts
        self._retry_delay = retry_delay
        self._prefetch_count = max(1, prefetch_count)
        self._connection: aio_pika.abc.AbstractConnection | None = None
        self._channel: aio_pika.abc.AbstractChannel | None = None

    async def connect(self) -> None:
        self._connection = await aio_pika.connect_robust(self._url)
        self._channel = await self._connection.channel()
        await self._channel.set_qos(prefetch_count=self._prefetch_count)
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
        for name in REPLIES_QUEUES:
            queue = await channel.declare_queue(name, durable=True)
            await queue.bind(exchange, routing_key="")

    async def consume_tasks(self, handler: TaskHandler, dead_handler: DeadHandler) -> None:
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

        raw_parent = (message.headers or {}).get("traceparent")
        parent_ctx = extract_trace_context(raw_parent)
        with tracer.start_as_current_span("agent.task", context=parent_ctx) as span:
            span.set_attribute("task.id", task.task_id)
            span.set_attribute("task.source", task.source)
            span.set_attribute("user.id", task.user_id)
            traceparent = current_traceparent(raw_parent)
            try:
                reply = await handler(task)
                if reply is not None:
                    if task.source == "telegram":
                        await self.publish_reply(Reply.user_message(task), traceparent)
                    await self.publish_reply(reply, traceparent)
            except RetryLater as error:
                log.warning("task %s postponed: %s", task.task_id, error)
                await asyncio.sleep(self._retry_delay)
                await self._republish(message)
                return
            except Exception:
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
        raw_parent = (message.headers or {}).get("traceparent")
        parent_ctx = extract_trace_context(raw_parent)
        with tracer.start_as_current_span("agent.task.dlq", context=parent_ctx):
            try:
                task = Task.from_json(message.body)
                reply = await dead_handler(task)
                traceparent = current_traceparent(raw_parent)
                await self.publish_reply(reply, traceparent)
            except Exception:
                log.exception("failed to handle dead-lettered task, dropping it")
            finally:
                await message.ack()

    async def publish_reply(self, reply: Reply, traceparent: str) -> None:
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
        await self._channel.default_exchange.publish(body, routing_key=TASKS_QUEUE)
        await message.ack()
