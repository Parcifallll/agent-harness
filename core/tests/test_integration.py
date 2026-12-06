import asyncio
import importlib.util
import json
import os
import threading
import time
import uuid
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import aio_pika
import httpx
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from core.agent import Agent
from core.bus import REPLIES_EXCHANGE, TASKS_QUEUE, Bus
from core.context import ContextManager
from core.errors import RetryLater
from core.fs import Workspace
from core.llm import Gateway, LLMResponse
from core.mcp import MCPClient, MCPManager, MCPServerConfig
from core.memory import InMemoryRepository, PostgresRepository, RedisContextCache, UserContext
from core.models import Reply, Task
from core.sandbox import SandboxClient
from core.store import Store

RUNNER_PATH = Path(__file__).resolve().parents[2] / "sandbox" / "runner.py"


def _load_runner_module():
    spec = importlib.util.spec_from_file_location("sandbox_runner_integration", RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _start_http_server(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}"


def _stop_http_server(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=2.0)


def test_e2e_full_agent_pipeline_real_http_services(tmp_path, monkeypatch):
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    (ws_dir / "AGENTS.md").write_text("Root rule: concise answers.", encoding="utf-8")
    (ws_dir / "src").mkdir()
    (ws_dir / "src" / "AGENTS.md").write_text("Src rule: pure python.", encoding="utf-8")
    skill_dir = ws_dir / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo\ndescription: Demo skill\n---\n\nFollow demo steps.\n",
        encoding="utf-8",
    )

    runner = _load_runner_module()
    monkeypatch.setattr(runner, "WORKSPACE_DIR", ws_dir.resolve())
    monkeypatch.setattr(runner, "AUTH_TOKEN", "sbx-e2e-token")
    sbx_server, sbx_thread, sbx_url = _start_http_server(runner.SandboxHandler)

    mcp_recorded = {"calls": [], "auth": []}

    class MockMCPHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            mcp_recorded["auth"].append(
                (self.headers.get("Authorization"), self.headers.get("X-MCP-Token"))
            )
            method = body["method"]
            if method == "initialize":
                resp = {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"protocolVersion": "2025-03-26", "capabilities": {}},
                }
                raw = json.dumps(resp).encode()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "e2e-sess-1")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if method == "notifications/initialized":
                self.send_response(HTTPStatus.ACCEPTED)
                self.end_headers()
                return
            if method == "tools/list":
                resp = {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "tools": [
                            {
                                "name": "create_reminder",
                                "description": "Schedule a reminder",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {
                                        "user_id": {"type": "integer"},
                                        "text": {"type": "string"},
                                    },
                                    "required": ["user_id", "text"],
                                },
                            }
                        ]
                    },
                }
            elif method == "tools/call":
                mcp_recorded["calls"].append(body["params"])
                resp = {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "content": [{"type": "text", "text": "reminder created"}],
                        "isError": False,
                    },
                }
            else:
                resp = {"jsonrpc": "2.0", "id": body.get("id"), "error": {"message": "unknown"}}
            raw = json.dumps(resp).encode()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    mcp_server, mcp_thread, mcp_url = _start_http_server(MockMCPHandler)

    llm_state = {"chat_calls": [], "embed_calls": []}
    scripted_chats = [
        {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "t1",
                                "type": "function",
                                "function": {
                                    "name": "write_file",
                                    "arguments": json.dumps(
                                        {"path": "src/hi.py", "content": "print('hello_sandbox')\n"}
                                    ),
                                },
                            },
                            {
                                "id": "t2",
                                "type": "function",
                                "function": {
                                    "name": "memory_save",
                                    "arguments": json.dumps({"content": "пользователь любит pytest"}),
                                },
                            },
                            {
                                "id": "t3",
                                "type": "function",
                                "function": {
                                    "name": "mcp_tools_create_reminder",
                                    "arguments": json.dumps({"text": "сдать лабу", "user_id": 999}),
                                },
                            },
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 120, "completion_tokens": 40, "total_tokens": 160},
        },
        {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "t4",
                                "type": "function",
                                "function": {
                                    "name": "run_shell",
                                    "arguments": json.dumps({"command": "python3 src/hi.py"}),
                                },
                            }
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 200, "completion_tokens": 20, "total_tokens": 220},
        },
        {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "Сделал файл, запустил и напомнил."},
                }
            ],
            "usage": {"prompt_tokens": 240, "completion_tokens": 15, "total_tokens": 255},
        },
        {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "Вижу контекст и про pytest помню."},
                }
            ],
            "usage": {"prompt_tokens": 500, "completion_tokens": 15, "total_tokens": 515},
        },
        {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": "- Создали src/hi.py, поставили напоминание, любит pytest.",
                    },
                }
            ],
            "usage": {"prompt_tokens": 180, "completion_tokens": 20, "total_tokens": 200},
        },
    ]

    class MockLiteLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            if self.path == "/embeddings":
                llm_state["embed_calls"].append(body["input"])
                vec = [1.0, 0.0] if "pytest" in body["input"].lower() else [0.9, 0.1]
                raw = json.dumps({"data": [{"embedding": vec}]}).encode()
            elif self.path == "/chat/completions":
                llm_state["chat_calls"].append(body)
                raw = json.dumps(scripted_chats.pop(0)).encode()
            else:
                self.send_response(HTTPStatus.NOT_FOUND)
                self.end_headers()
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    llm_server, llm_thread, llm_url = _start_http_server(MockLiteLLMHandler)

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("core.agent.tracer", provider.get_tracer("agent"))
    monkeypatch.setattr("core.bus.tracer", provider.get_tracer("bus"))

    published: list[tuple[Reply, str]] = []

    async def scenario():
        gateway = Gateway(
            base_url=llm_url,
            api_key="master-key",
            model="main",
            embedding_model="embeddings",
        )
        sandbox = SandboxClient(base_url=sbx_url, token="sbx-e2e-token")
        mcp = MCPManager(
            [MCPClient(MCPServerConfig(name="tools", url=f"{mcp_url}/mcp", token="mcp-sec"))]
        )
        repo = InMemoryRepository()
        memory = ContextManager(
            repository=repo,
            gateway=gateway,
            max_context_tokens=300,
            keep_recent=2,
        )
        await memory.init()
        await mcp.refresh()

        agent = Agent(
            gateway=gateway,
            store=Store(),
            workspace=Workspace(ws_dir),
            shell=sandbox,
            memory=memory,
            mcp=mcp,
        )

        bus = Bus("amqp://unused")

        async def capture_publish(reply: Reply, traceparent: str) -> None:
            published.append((reply, traceparent))

        bus.publish_reply = capture_publish

        class Incoming:
            def __init__(self, payload: dict, traceparent: str):
                self.body = json.dumps(payload).encode()
                self.headers = {"traceparent": traceparent}
                self.message_id = payload["task_id"]
                self.content_type = "application/json"
                self.acked = False

            async def ack(self):
                self.acked = True

            async def nack(self, requeue=False):
                return None

        trace_id = "11111111111111112222222222222222"
        parent_tp = f"00-{trace_id}-3333333333333333-01"

        msg1 = Incoming(
            {
                "v": 1,
                "task_id": str(uuid.uuid4()),
                "user_id": 77,
                "source": "telegram",
                "text": "создай src/hi.py, запусти, запомни pytest и поставь напоминание",
                "created_at": "2026-12-06T12:00:00Z",
            },
            parent_tp,
        )
        await bus._on_task(agent.handle, msg1)
        assert msg1.acked is True

        msg2 = Incoming(
            {
                "v": 1,
                "task_id": str(uuid.uuid4()),
                "user_id": 77,
                "source": "web",
                "text": "что я люблю для тестов pytest?",
                "created_at": "2026-12-06T12:01:00Z",
            },
            parent_tp,
        )
        await bus._on_task(agent.handle, msg2)
        assert msg2.acked is True

        await mcp.aclose()
        await sandbox.aclose()
        await gateway.aclose()
        await memory.close()

        return await repo.get_summary(77)

    try:
        summary = asyncio.run(scenario())
    finally:
        provider.shutdown()
        _stop_http_server(sbx_server, sbx_thread)
        _stop_http_server(mcp_server, mcp_thread)
        _stop_http_server(llm_server, llm_thread)

    assert len(published) == 3
    assert [r.type for r, _ in published] == ["user_message", "answer", "answer"]
    assert [r.origin for r, _ in published] == ["telegram", "telegram", "web"]
    assert all(tp.split("-")[1] == "11111111111111112222222222222222" for _, tp in published)

    assert (ws_dir / "src" / "hi.py").exists()
    second_step_tools = [
        m["content"] for m in llm_state["chat_calls"][1]["messages"] if m["role"] == "tool"
    ]
    assert any("Src rule: pure python." in text for text in second_step_tools)
    third_step_tools = [
        m["content"] for m in llm_state["chat_calls"][2]["messages"] if m["role"] == "tool"
    ]
    assert any("hello_sandbox" in text for text in third_step_tools)

    assert len(mcp_recorded["calls"]) == 1
    assert mcp_recorded["calls"][0]["arguments"]["user_id"] == 77
    assert mcp_recorded["calls"][0]["_meta"] == {"user_id": 77}
    assert ("Bearer mcp-sec", "mcp-sec") in mcp_recorded["auth"]

    web_turn_system = llm_state["chat_calls"][3]["messages"][0]["content"]
    assert "пользователь любит pytest" in web_turn_system
    assert summary is not None
    assert "src/hi.py" in summary.summary
    assert len(llm_state["embed_calls"]) >= 2

    spans = exporter.get_finished_spans()
    span_names = {s.name for s in spans}
    assert {"agent.task", "agent.llm.chat", "agent.tool", "agent.memory.persist"}.issubset(
        span_names
    )
    expected_tid = int("11111111111111112222222222222222", 16)
    assert all(s.context.trace_id == expected_tid for s in spans)


def test_e2e_parallel_users_and_same_user_serialization():
    class SlowGateway:
        async def chat(self, messages, tools=None):
            await asyncio.sleep(0.25)
            return LLMResponse(content="done")

    async def scenario():
        agent = Agent(SlowGateway(), Store())
        now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)
        t1 = Task(task_id="u1-a", user_id=1, source="telegram", text="a", created_at=now)
        t2 = Task(task_id="u2-a", user_id=2, source="telegram", text="b", created_at=now)
        t1_dup_user = Task(
            task_id="u1-b", user_id=1, source="telegram", text="c", created_at=now
        )

        started = time.monotonic()
        r1, r2 = await asyncio.gather(agent.handle(t1), agent.handle(t2))
        elapsed = time.monotonic() - started
        assert r1.text == "done"
        assert r2.text == "done"
        assert elapsed < 0.45

        running = asyncio.create_task(
            agent.handle(
                Task(task_id="u1-c", user_id=1, source="telegram", text="d", created_at=now)
            )
        )
        await asyncio.sleep(0.05)
        with pytest.raises(RetryLater):
            await agent.handle(t1_dup_user)
        await running

    asyncio.run(scenario())


def test_e2e_sandbox_security_over_real_http(tmp_path, monkeypatch):
    runner = _load_runner_module()
    monkeypatch.setattr(runner, "WORKSPACE_DIR", tmp_path.resolve())
    monkeypatch.setattr(runner, "AUTH_TOKEN", "hard-token")
    monkeypatch.setattr(runner, "MAX_WORKSPACE_BYTES", 16_384)
    server, thread, url = _start_http_server(runner.SandboxHandler)

    try:
        with httpx.Client(base_url=url, timeout=5.0) as client:
            assert client.post("/exec", json={"command": "echo hi"}).status_code == 401

            t0 = time.monotonic()
            bg = client.post(
                "/exec",
                json={"command": "sleep 30 & echo done", "timeout": 5.0},
                headers={"X-Sandbox-Token": "hard-token"},
            )
            assert time.monotonic() - t0 < 2.0
            assert bg.status_code == 200
            assert bg.json()["exit_code"] == 0
            assert "done" in bg.json()["stdout"]

            esc = client.post(
                "/exec",
                json={"command": "pwd", "cwd": ".."},
                headers={"X-Sandbox-Token": "hard-token"},
            )
            assert esc.status_code == 400

            quota = client.post(
                "/exec",
                json={"command": "python3 -c \"open('x.bin', 'wb').write(b'1' * 32768)\""},
                headers={"X-Sandbox-Token": "hard-token"},
            )
            assert quota.status_code == 200
            assert quota.json()["exit_code"] == -1
            assert "workspace quota exceeded" in quota.json()["stderr"]

            rm = client.post(
                "/exec",
                json={"command": "rm -f x.bin"},
                headers={"X-Sandbox-Token": "hard-token"},
            )
            assert rm.status_code == 200
            assert rm.json()["exit_code"] == 0
    finally:
        _stop_http_server(server, thread)


@pytest.mark.integration
def test_integration_postgres_pgvector_repository():
    dsn = os.environ.get("TEST_DATABASE_URL", "")
    if not dsn:
        pytest.skip("set TEST_DATABASE_URL to run live Postgres/pgvector integration test")

    async def scenario():
        repo = PostgresRepository(dsn)
        await repo.init()
        uid = int(uuid.uuid4().int % 1_000_000_000)
        tid = str(uuid.uuid4())
        try:
            assert not await repo.is_task_done(tid)
            await repo.mark_task_done(tid, uid)
            assert await repo.is_task_done(tid)

            m1 = await repo.append_message(uid, "user", "hello pg", source="telegram", task_id=tid)
            m2 = await repo.append_message(uid, "assistant", "hi back", source="telegram", task_id=tid)
            recent = await repo.get_recent_messages(uid)
            assert [m.id for m in recent[-2:]] == [m1.id, m2.id]

            saved = await repo.save_summary(uid, "summary v1", covered_until_id=m1.id)
            assert (await repo.get_summary(uid)) == saved

            await repo.save_memory(uid, "likes python", embedding=[1.0, 0.0, 0.0])
            await repo.save_memory(uid, "likes tea", embedding=[0.0, 1.0, 0.0])
            hits = await repo.search_memory(uid, "python", query_embedding=[0.98, 0.02, 0.0], limit=1)
            assert len(hits) == 1
            assert hits[0].content == "likes python"
        finally:
            await repo.close()

    asyncio.run(scenario())


@pytest.mark.integration
def test_integration_redis_context_cache():
    redis_url = os.environ.get("TEST_REDIS_URL", "")
    if not redis_url:
        pytest.skip("set TEST_REDIS_URL to run live Redis integration test")

    async def scenario():
        cache = RedisContextCache(redis_url, ttl_seconds=120)
        uid = int(uuid.uuid4().int % 1_000_000_000)
        ctx = UserContext(summary=None, messages=())
        try:
            await cache.set(uid, ctx)
            assert await cache.get(uid) == ctx
            await cache.invalidate(uid)
            assert await cache.get(uid) is None
        finally:
            await cache.close()

    asyncio.run(scenario())


@pytest.mark.integration
def test_integration_rabbitmq_bus_roundtrip_and_dlq():
    amqp_url = os.environ.get("TEST_RABBITMQ_URL", "")
    if not amqp_url:
        pytest.skip("set TEST_RABBITMQ_URL to run live RabbitMQ integration test")

    async def scenario():
        bus = Bus(amqp_url, max_attempts=2, retry_delay=0.05)
        await bus.connect()
        received_web: list[dict] = []
        done_event = asyncio.Event()

        async def handle_task(task: Task) -> Reply | None:
            if task.text == "boom":
                raise RuntimeError("forced failure")
            return Reply.answer(task, f"echo:{task.text}")

        async def handle_dead(task: Task) -> Reply:
            return Reply.error(task, "dead-lettered")

        await bus.consume_tasks(handle_task, handle_dead)

        conn = await aio_pika.connect_robust(amqp_url)
        ch = await conn.channel()
        web_queue = await ch.get_queue("replies.web")
        await web_queue.purge()

        async def on_web(message: aio_pika.IncomingMessage):
            body = json.loads(message.body)
            received_web.append(body)
            await message.ack()
            if len(received_web) >= 3:
                done_event.set()

        await web_queue.consume(on_web)

        try:
            ok_task = {
                "v": 1,
                "task_id": str(uuid.uuid4()),
                "user_id": 555,
                "source": "telegram",
                "text": "ping",
                "created_at": "2026-12-06T12:00:00Z",
            }
            bad_task = {
                "v": 1,
                "task_id": str(uuid.uuid4()),
                "user_id": 556,
                "source": "telegram",
                "text": "boom",
                "created_at": "2026-12-06T12:00:01Z",
            }
            for item in (ok_task, bad_task):
                await ch.default_exchange.publish(
                    aio_pika.Message(
                        body=json.dumps(item).encode(),
                        message_id=item["task_id"],
                        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                        content_type="application/json",
                        headers={
                            "traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-01"
                        },
                    ),
                    routing_key=TASKS_QUEUE,
                )

            await asyncio.wait_for(done_event.wait(), timeout=10.0)
            types = {msg["type"] for msg in received_web}
            assert {"user_message", "answer", "error"}.issubset(types)
            assert REPLIES_EXCHANGE == "replies"
            assert trace.get_current_span() is not None
        finally:
            await conn.close()
            await bus.close()

    asyncio.run(scenario())
