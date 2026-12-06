import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Set

import aio_pika
from aio_pika import DeliveryMode, ExchangeType, Message
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from opentelemetry import trace
from opentelemetry._logs import set_logger_provider
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import BaseModel, Field

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("web-bridge")

RABBITMQ_HOST = os.getenv("RABBITMQ_HOST", "rabbitmq")
RABBITMQ_PORT = int(os.getenv("RABBITMQ_PORT", "5672"))
RABBITMQ_USER = os.getenv("RABBITMQ_USER", "agent")
RABBITMQ_PASSWORD = os.getenv("RABBITMQ_PASSWORD", "agent_pass_123")
RABBITMQ_VHOST = os.getenv("RABBITMQ_VHOST", "/")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
ALLOW_DEV_AUTH = os.getenv("ALLOW_DEV_AUTH", "true").lower() == "true"

TASKS_QUEUE = os.getenv("TASKS_QUEUE", "agent.tasks")
REPLIES_EXCHANGE = os.getenv("REPLIES_EXCHANGE", "replies")
REPLIES_WEB_QUEUE = os.getenv("REPLIES_WEB_QUEUE", "replies.web")

OTEL_SERVICE_NAME = os.getenv("OTEL_SERVICE_NAME", "web-bridge")
OTEL_ENDPOINT = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel-collector:4318").rstrip("/")
TRACEPARENT_RE = re.compile(r"^00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}$")
propagator = TraceContextTextMapPropagator()


def setup_otel() -> trace.Tracer:
    resource = Resource.create({"service.name": OTEL_SERVICE_NAME})

    tracer_provider = TracerProvider(resource=resource)
    span_exporter = OTLPSpanExporter(endpoint=f"{OTEL_ENDPOINT}/v1/traces")
    tracer_provider.add_span_processor(BatchSpanProcessor(span_exporter))
    trace.set_tracer_provider(tracer_provider)

    logger_provider = LoggerProvider(resource=resource)
    log_exporter = OTLPLogExporter(endpoint=f"{OTEL_ENDPOINT}/v1/logs")
    logger_provider.add_log_record_processor(BatchLogRecordProcessor(log_exporter))
    set_logger_provider(logger_provider)

    otel_handler = LoggingHandler(level=logging.INFO, logger_provider=logger_provider)
    logging.getLogger().addHandler(otel_handler)
    return trace.get_tracer(OTEL_SERVICE_NAME)


tracer = setup_otel()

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
    last_name: str | None = None
    username: str | None = None
    photo_url: str | None = None
    auth_date: int
    hash: str


class CreateTaskPayload(BaseModel):
    user_id: int = Field(..., gt=0)
    text: str = Field(..., min_length=1)
    task_id: str | None = None


class TelemetryPayload(BaseModel):
    service: str = "web-frontend"
    kind: str = "event"
    event: str | None = None
    error: str | None = None
    user_id: int | None = None
    task_id: str | None = None
    ts: str | None = None
    details: Dict[str, Any] = Field(default_factory=dict)


class ConnectionManager:
    def __init__(self) -> None:
        self._rooms: Dict[int, Set[WebSocket]] = {}
        self._lock = asyncio.Lock()

    async def connect(self, user_id: int, ws: WebSocket) -> None:
        await ws.accept()
        async with self._lock:
            self._rooms.setdefault(user_id, set()).add(ws)
        logger.info("WebSocket подключён user_id=%s клиентов=%s", user_id, len(self._rooms[user_id]))

    async def disconnect(self, user_id: int, ws: WebSocket) -> None:
        async with self._lock:
            clients = self._rooms.get(user_id)
            if clients:
                clients.discard(ws)
                if not clients:
                    self._rooms.pop(user_id, None)
        logger.info("WebSocket отключён user_id=%s", user_id)

    async def send_to_user(self, user_id: int, payload: Dict[str, Any]) -> None:
        async with self._lock:
            clients = list(self._rooms.get(user_id, set()))
        if not clients:
            return

        raw = json.dumps(payload, ensure_ascii=False)
        stale: list[WebSocket] = []
        for ws in clients:
            try:
                await ws.send_text(raw)
            except Exception:
                stale.append(ws)

        if stale:
            async with self._lock:
                clients = self._rooms.get(user_id)
                if clients:
                    for ws in stale:
                        clients.discard(ws)
                    if not clients:
                        self._rooms.pop(user_id, None)


manager = ConnectionManager()


def verify_telegram_hash(data: TelegramAuthPayload, bot_token: str) -> bool:
    if ALLOW_DEV_AUTH and data.hash == "dev-bypass":
        return True
    if not bot_token:
        return False

    now = int(time.time())
    if abs(now - int(data.auth_date)) > 86400:
        return False

    raw_dict = data.model_dump(exclude={"hash"}, exclude_none=True)
    check_arr = [f"{k}={raw_dict[k]}" for k in sorted(raw_dict.keys())]
    data_check_string = "\n".join(check_arr)

    secret_key = hashlib.sha256(bot_token.encode("utf-8")).digest()
    expected_hash = hmac.new(
        secret_key,
        msg=data_check_string.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected_hash, data.hash)


def build_traceparent(incoming_tp: str | None) -> str:
    if incoming_tp and TRACEPARENT_RE.match(incoming_tp.strip()):
        trace_id = incoming_tp.strip().split("-")[1]
    else:
        trace_id = uuid.uuid4().hex
    span_id = uuid.uuid4().hex[:16]
    return f"00-{trace_id}-{span_id}-01"


async def consume_replies(queue: aio_pika.abc.AbstractQueue) -> None:
    async with queue.iterator() as queue_iter:
        async for message in queue_iter:
            async with message.process(requeue=False):
                try:
                    body = json.loads(message.body.decode("utf-8"))
                except Exception:
                    logger.warning("Некорректный JSON в очереди %s", REPLIES_WEB_QUEUE)
                    continue

                user_id = body.get("user_id")
                if user_id is None:
                    continue

                try:
                    uid = int(user_id)
                except (TypeError, ValueError):
                    continue

                normalized = {
                    "reply_id": body.get("reply_id") or str(uuid.uuid4()),
                    "task_id": body.get("task_id"),
                    "user_id": uid,
                    "origin": body.get("origin") or "agent",
                    "type": body.get("type") or "answer",
                    "text": body.get("text") or "",
                    "created_at": body.get("created_at") or datetime.now(timezone.utc).isoformat(),
                }
                await manager.send_to_user(uid, normalized)


@app.on_event("startup")
async def on_startup() -> None:
    vhost_part = "%2F" if RABBITMQ_VHOST == "/" else RABBITMQ_VHOST.lstrip("/")
    amqp_url = f"amqp://{RABBITMQ_USER}:{RABBITMQ_PASSWORD}@{RABBITMQ_HOST}:{RABBITMQ_PORT}/{vhost_part}"

    connection = await aio_pika.connect_robust(amqp_url)
    channel = await connection.channel()
    await channel.set_qos(prefetch_count=32)

    await channel.declare_queue("agent.tasks.dlq", durable=True)
    tasks_queue = await channel.declare_queue(
        TASKS_QUEUE,
        durable=True,
        arguments={
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": "agent.tasks.dlq",
        },
    )
    replies_exchange = await channel.declare_exchange(
        REPLIES_EXCHANGE, ExchangeType.FANOUT, durable=True
    )
    replies_queue = await channel.declare_queue(
        REPLIES_WEB_QUEUE,
        durable=True,
        arguments={"x-message-ttl": 60000},
    )
    await replies_queue.bind(replies_exchange)

    app.state.rmq_connection = connection
    app.state.rmq_channel = channel
    app.state.tasks_queue = tasks_queue
    app.state.consumer_task = asyncio.create_task(consume_replies(replies_queue))
    logger.info("Подключено к RabbitMQ host=%s port=%s", RABBITMQ_HOST, RABBITMQ_PORT)


@app.on_event("shutdown")
async def on_shutdown() -> None:
    consumer_task = getattr(app.state, "consumer_task", None)
    if consumer_task:
        consumer_task.cancel()
        try:
            await consumer_task
        except asyncio.CancelledError:
            pass

    connection = getattr(app.state, "rmq_connection", None)
    if connection and not connection.is_closed:
        await connection.close()

    provider = trace.get_tracer_provider()
    if hasattr(provider, "shutdown"):
        provider.shutdown()


@app.get("/health")
async def health() -> Dict[str, str]:
    return {"status": "ok"}


@app.post("/api/auth/telegram")
async def auth_telegram(payload: TelegramAuthPayload) -> Dict[str, Any]:
    if not verify_telegram_hash(payload, TELEGRAM_BOT_TOKEN):
        logger.warning("Telegram auth rejected")
        raise HTTPException(status_code=401, detail="Invalid Telegram signature")
    logger.info("Telegram auth accepted")
    return {
        "user_id": payload.id,
        "id": payload.id,
        "first_name": payload.first_name,
        "username": payload.username,
        "auth_date": payload.auth_date,
    }


@app.post("/api/tasks")
async def create_task(payload: CreateTaskPayload, request: Request) -> Dict[str, Any]:
    task_id = payload.task_id or str(uuid.uuid4())
    created_at = datetime.now(timezone.utc).isoformat()
    task_doc = {
        "v": 1,
        "task_id": task_id,
        "user_id": payload.user_id,
        "source": "web",
        "text": payload.text.strip(),
        "created_at": created_at,
    }

    parent_ctx = propagator.extract(carrier=dict(request.headers))
    with tracer.start_as_current_span("web.publish_task", context=parent_ctx) as span:
        carrier: Dict[str, str] = {}
        propagator.inject(carrier)
        traceparent = build_traceparent(
            carrier.get("traceparent") or request.headers.get("traceparent")
        )

        span.set_attribute("task.id", task_id)
        span.set_attribute("user.id", payload.user_id)
        span.set_attribute("task.source", "web")

        msg = Message(
            body=json.dumps(task_doc, ensure_ascii=False).encode("utf-8"),
            message_id=task_id,
            content_type="application/json",
            delivery_mode=DeliveryMode.PERSISTENT,
            headers={"traceparent": traceparent},
        )

        channel: aio_pika.abc.AbstractChannel = app.state.rmq_channel
        await channel.default_exchange.publish(msg, routing_key=TASKS_QUEUE)
        logger.info(
            "Опубликована веб-задача task_id=%s user_id=%s traceparent=%s",
            task_id,
            payload.user_id,
            traceparent,
        )

    return {"status": "queued", "task_id": task_id, "created_at": created_at}


@app.post("/api/telemetry")
async def ingest_telemetry(payload: TelemetryPayload) -> Dict[str, str]:
    with tracer.start_as_current_span("web.frontend_telemetry") as span:
        span.set_attribute("telemetry.service", payload.service)
        span.set_attribute("telemetry.kind", payload.kind)
        if payload.user_id is not None:
            span.set_attribute("user.id", payload.user_id)
        if payload.task_id:
            span.set_attribute("task.id", payload.task_id)

        logger.info(
            "frontend_telemetry service=%s kind=%s event=%s error=%s user_id=%s task_id=%s details=%s",
            payload.service,
            payload.kind,
            payload.event,
            payload.error,
            payload.user_id,
            payload.task_id,
            json.dumps(payload.details, ensure_ascii=False),
        )
    return {"status": "recorded"}


@app.websocket("/ws/{user_id}")
async def ws_endpoint(websocket: WebSocket, user_id: int) -> None:
    await manager.connect(user_id, websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        await manager.disconnect(user_id, websocket)
    except Exception:
        await manager.disconnect(user_id, websocket)