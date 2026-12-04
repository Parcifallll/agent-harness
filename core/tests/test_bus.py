import asyncio
import json

import aio_pika

from core.bus import ATTEMPTS_HEADER, REPLIES_EXCHANGE, TASKS_DLQ, TASKS_QUEUE, Bus
from core.errors import RetryLater
from core.models import Reply, Task

TASK_PAYLOAD = json.dumps(
    {
        "v": 1,
        "task_id": "7b0c1f2e-4a53-4d1e-9a7e-1c2d3e4f5a6b",
        "user_id": 123,
        "source": "telegram",
        "text": "привет",
        "created_at": "2026-12-02T12:00:00Z",
    }
).encode()

PARENT_TRACE = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


class FakeMessage:
    def __init__(self, body=TASK_PAYLOAD, headers=None, message_id="m1", content_type="application/json"):
        self.body = body
        self.headers = headers
        self.message_id = message_id
        self.content_type = content_type
        self.acked = False
        self.nacked = None

    async def ack(self):
        self.acked = True

    async def nack(self, requeue=True):
        self.nacked = requeue


class FakeExchange:
    def __init__(self, name):
        self.name = name
        self.published = []

    async def publish(self, message, routing_key=""):
        self.published.append((message, routing_key))


class FakeQueue:
    def __init__(self, name, durable, arguments=None):
        self.name = name
        self.durable = durable
        self.arguments = arguments
        self.bindings = []
        self.consumers = []

    async def bind(self, exchange, routing_key=""):
        self.bindings.append((exchange.name, routing_key))

    async def consume(self, callback):
        self.consumers.append(callback)


class FakeChannel:
    def __init__(self):
        self.queues = {}
        self.exchanges = {}
        self.default_exchange = FakeExchange("")

    async def declare_queue(self, name, durable=False, arguments=None):
        q = FakeQueue(name, durable, arguments)
        self.queues[name] = q
        return q

    async def declare_exchange(self, name, ex_type, durable=False):
        ex = FakeExchange(name)
        ex.type = ex_type
        ex.durable = durable
        self.exchanges[name] = ex
        return ex

    async def get_queue(self, name):
        return self.queues[name]

    async def get_exchange(self, name):
        return self.exchanges[name]


def _make_bus():
    bus = Bus("amqp://unused", max_attempts=3, retry_delay=0.0)
    channel = FakeChannel()
    bus._channel = channel
    asyncio.run(bus._declare_topology())
    return bus, channel


def test_declare_topology_matches_contract():
    _, ch = _make_bus()

    assert set(ch.queues) == {TASKS_QUEUE, TASKS_DLQ, "replies.telegram", "replies.web"}
    assert ch.queues[TASKS_QUEUE].durable is True
    assert ch.queues[TASKS_QUEUE].arguments == {
        "x-dead-letter-exchange": "",
        "x-dead-letter-routing-key": TASKS_DLQ,
    }
    assert ch.exchanges[REPLIES_EXCHANGE].type == aio_pika.ExchangeType.FANOUT
    assert ch.exchanges[REPLIES_EXCHANGE].durable is True
    assert ch.queues["replies.telegram"].bindings == [(REPLIES_EXCHANGE, "")]
    assert ch.queues["replies.web"].bindings == [(REPLIES_EXCHANGE, "")]


def test_on_task_publishes_reply_with_child_trace_and_acks():
    bus, ch = _make_bus()
    msg = FakeMessage(headers={"traceparent": PARENT_TRACE})

    async def handler(task: Task):
        return Reply.answer(task, "ответ")

    asyncio.run(bus._on_task(handler, msg))

    assert msg.acked is True
    assert msg.nacked is None
    published = ch.exchanges[REPLIES_EXCHANGE].published
    assert len(published) == 1
    out_msg, routing_key = published[0]
    assert routing_key == ""
    assert out_msg.content_type == "application/json"
    assert out_msg.headers["traceparent"].split("-")[1] == PARENT_TRACE.split("-")[1]
    body = json.loads(out_msg.body)
    assert body["type"] == "answer"
    assert body["text"] == "ответ"


def test_on_task_dedup_none_acks_without_publish():
    bus, ch = _make_bus()
    msg = FakeMessage()

    async def handler(task: Task):
        return None

    asyncio.run(bus._on_task(handler, msg))

    assert msg.acked is True
    assert ch.exchanges[REPLIES_EXCHANGE].published == []


def test_on_task_drops_malformed_json():
    bus, ch = _make_bus()
    called = []
    msg = FakeMessage(body=b"{broken")

    async def handler(task: Task):
        called.append(task)

    asyncio.run(bus._on_task(handler, msg))

    assert msg.acked is True
    assert called == []
    assert ch.exchanges[REPLIES_EXCHANGE].published == []


def test_on_task_retry_later_republishes_preserving_metadata():
    bus, ch = _make_bus()
    msg = FakeMessage(
        headers={"traceparent": PARENT_TRACE},
        message_id="task-uuid",
        content_type="application/json",
    )

    async def handler(task: Task):
        raise RetryLater("busy")

    asyncio.run(bus._on_task(handler, msg))

    assert msg.acked is True
    assert len(ch.default_exchange.published) == 1
    repub, routing_key = ch.default_exchange.published[0]
    assert routing_key == TASKS_QUEUE
    assert repub.body == TASK_PAYLOAD
    assert repub.message_id == "task-uuid"
    assert repub.content_type == "application/json"
    assert repub.headers["traceparent"] == PARENT_TRACE
    assert ATTEMPTS_HEADER not in repub.headers


def test_on_task_retries_then_dead_letters():
    bus, ch = _make_bus()

    async def boom(task: Task):
        raise RuntimeError("transient")

    first = FakeMessage()
    asyncio.run(bus._on_task(boom, first))
    assert first.acked is True
    assert first.nacked is None
    repub, _ = ch.default_exchange.published[-1]
    assert repub.headers[ATTEMPTS_HEADER] == 2

    third = FakeMessage(headers={ATTEMPTS_HEADER: 3})
    asyncio.run(bus._on_task(boom, third))
    assert third.acked is False
    assert third.nacked is False


def test_on_dead_letter_publishes_error_and_handles_corrupt_body():
    bus, ch = _make_bus()

    async def dead_handler(task: Task):
        return Reply.error(task, "упало")

    msg = FakeMessage(headers={"traceparent": PARENT_TRACE})
    asyncio.run(bus._on_dead_letter(dead_handler, msg))
    assert msg.acked is True
    out_msg, _ = ch.exchanges[REPLIES_EXCHANGE].published[0]
    assert json.loads(out_msg.body)["type"] == "error"

    bad = FakeMessage(body=b"not json")
    asyncio.run(bus._on_dead_letter(dead_handler, bad))
    assert bad.acked is True


def test_consume_tasks_binds_both_queues():
    bus, ch = _make_bus()

    async def noop(task):
        return None

    asyncio.run(bus.consume_tasks(noop, noop))
    assert len(ch.queues[TASKS_QUEUE].consumers) == 1
    assert len(ch.queues[TASKS_DLQ].consumers) == 1
