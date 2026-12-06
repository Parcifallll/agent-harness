import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Dict, Set

import aio_pika
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from opentelemetry.trace import SpanKind, Status, StatusCode
from pydantic import BaseModel, Field

from telemetry import current_traceparent, extract_context, setup_telemetry, shutdown_telemetry, tracer

RABBITMQ_HOST = os.getenv("RABBITMQ_HOST", "rabbitmq")
RABBITMQ_PORT = int(os.getenv("RABBITMQ_PORT", "5672"))
RABBITMQ_USER = os.environ["RABBITMQ_USER"]
RABBITMQ_PASSWORD = os.environ["RABBITMQ_PASSWORD"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]

TASKS_QUEUE = "agent.tasks"
DLQ_QUEUE = "agent.tasks.dlq"
REPLIES_EXCHANGE = "replies"
REPLIES_WEB_QUEUE = "replies.web"

log = logging.getLogger("web-bridge")

app = FastAPI(title="web-bridge")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # На проде сузить до адреса фронта
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class TelegramAuthPayload(BaseModel):
    id: int
    first_name: str = ""
    last_name: str = ""
    username: str = ""
    photo_url: str = ""
    auth_date: int
    hash: str


class SendTaskRequest(BaseModel):
    user_id: int
    text: str = Field(min_length=1)


class ConnectionManager:
    def __init__(self) -> None:
        self.active: Dict[int, Set[WebSocket]] = {}

    async def connect(self, user_id: int, ws: WebSocket) -> None:
        await ws.accept()
        self.active.setdefault(user_id, set()).add(ws)

    def disconnect(self, user_id: int, ws: WebSocket) -> None:
        sockets = self.active.get(user_id)
        if sockets:
            sockets.discard(ws)
            if not sockets:
                self.active.pop(user_id, None)

    async def send_to_user(self, user_id: int, payload: dict) -> None:
        sockets = list(self.active.get(user_id, []))
        for ws in sockets:
            try:
                await ws.send_json(payload)
            except Exception:
                self.disconnect(user_id, ws)


manager = ConnectionManager()
rabbit_conn: aio_pika.RobustConnection | None = None
rabbit_channel: aio_pika.abc.AbstractChannel | None = None


def verify_telegram_auth(data: TelegramAuthPayload) -> bool:
    # Проверка подписи по спецификации Telegram Login Widget
    if abs(int(time.time()) - data.auth_date) > 86400:
        return False
    raw = data.model_dump(exclude={"hash"}, exclude_none=True)
    check_str = "\n".join(f"{k}={raw[k]}" for k in sorted(raw.keys()))
    secret_key = hashlib.sha256(TELEGRAM_BOT_TOKEN.encode("utf-8")).digest()
    expected_hash = hmac.new(secret_key, check_str.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected_hash, data.hash)


def new_traceparent() -> str:
    trace_id = uuid.uuid4().hex
    span_id = uuid.uuid4().hex[:16]
    return f"00-{trace_id}-{span_id}-01"


async def consume_replies() -> None:
    assert rabbit_channel is not None
    exchange = await rabbit_channel.declare_exchange(
        REPLIES_EXCHANGE, aio_pika.ExchangeType.FANOUT, durable=True
    )
    queue = await rabbit_channel.declare_queue(
        REPLIES_WEB_QUEUE,
        durable=True,
        arguments={"x-message-ttl": 60000},  # Ограничение TTL для веб-очереди
    )
    await queue.bind(exchange)

    async with queue.iterator() as messages:
        async for message in messages:
            async with message.process():
                with tracer.start_as_current_span(
                    "reply.forward",
                    context=extract_context((message.headers or {}).get("traceparent")),
                    kind=SpanKind.CONSUMER,
                    attributes={
                        "messaging.system": "rabbitmq",
                        "messaging.destination.name": REPLIES_WEB_QUEUE,
                    },
                ) as span:
                    try:
                        body = json.loads(message.body.decode("utf-8"))
                        user_id = int(body["user_id"])
                        span.set_attribute("telegram.user_id", user_id)
                        span.set_attribute("reply.type", str(body.get("type")))
                        span.set_attribute("reply.origin", str(body.get("origin")))
                        span.set_attribute("websocket.connections", len(manager.active.get(user_id, ())))
                        await manager.send_to_user(user_id, body)
                        log.info("Reply forwarded")
                    except Exception as error:
                        span.set_status(Status(StatusCode.ERROR, type(error).__name__))
                        log.warning("Cannot forward reply (%s)", type(error).__name__)
                        continue


@app.on_event("startup")
async def on_startup() -> None:
    global rabbit_conn, rabbit_channel
    setup_telemetry("web-bridge", os.getenv("LOG_LEVEL", "INFO").upper())
    rabbit_conn = await aio_pika.connect_robust(
        host=RABBITMQ_HOST,
        port=RABBITMQ_PORT,
        login=RABBITMQ_USER,
        password=RABBITMQ_PASSWORD,
    )
    rabbit_channel = await rabbit_conn.channel(publisher_confirms=True)

    await rabbit_channel.declare_queue(DLQ_QUEUE, durable=True)
    await rabbit_channel.declare_queue(
        TASKS_QUEUE,
        durable=True,
        arguments={
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": DLQ_QUEUE,
        },
    )
    asyncio.create_task(consume_replies())


@app.on_event("shutdown")
async def on_shutdown() -> None:
    if rabbit_conn:
        await rabbit_conn.close()
    shutdown_telemetry()


@app.post("/api/auth/telegram")
async def auth_telegram(payload: TelegramAuthPayload) -> dict:
    if not verify_telegram_auth(payload):
        log.warning("Telegram auth rejected")
        raise HTTPException(status_code=401, detail="Invalid Telegram auth signature")
    log.info("Telegram auth accepted")
    return {
        "user_id": payload.id,
        "username": payload.username,
        "first_name": payload.first_name,
    }


@app.post("/api/tasks")
async def send_task(req: SendTaskRequest) -> dict:
    assert rabbit_channel is not None
    task_id = str(uuid.uuid4())
    payload = {
        "v": 1,
        "task_id": task_id,
        "user_id": req.user_id,
        "source": "web",
        "text": req.text,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    with tracer.start_as_current_span(
        "web.task.publish",
        kind=SpanKind.PRODUCER,
        attributes={
            "messaging.system": "rabbitmq",
            "messaging.destination.name": TASKS_QUEUE,
            "task_id": task_id,
            "telegram.user_id": req.user_id,
            "task.source": "web",
        },
    ):
        msg = aio_pika.Message(
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            message_id=task_id,
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            content_type="application/json",
            headers={"traceparent": current_traceparent() or new_traceparent()},
        )
        await rabbit_channel.default_exchange.publish(msg, routing_key=TASKS_QUEUE)
        log.info("Task published")
    return {"status": "queued", "task_id": task_id}


@app.websocket("/ws/{user_id}")
async def websocket_endpoint(websocket: WebSocket, user_id: int) -> None:
    await manager.connect(user_id, websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(user_id, websocket)