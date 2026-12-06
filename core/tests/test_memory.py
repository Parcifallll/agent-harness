import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from core.agent import Agent
from core.context import ContextManager
from core.llm import Gateway, GatewayError, LLMResponse, ToolCall, Usage
from core.memory import (
    InMemoryRepository,
    RedisContextCache,
    UserContext,
    _format_pgvector,
    estimate_tokens,
)
from core.models import Task
from core.store import Store


class FakeRedis:
    def __init__(self, fail: bool = False):
        self.data: dict[str, tuple[str, int | None]] = {}
        self.fail = fail
        self.closed = False

    async def get(self, key: str):
        if self.fail:
            raise ConnectionError("redis down")
        item = self.data.get(key)
        return item[0] if item is not None else None

    async def set(self, key: str, value: str, ex: int | None = None):
        if self.fail:
            raise ConnectionError("redis down")
        self.data[key] = (value, ex)

    async def delete(self, key: str):
        if self.fail:
            raise ConnectionError("redis down")
        self.data.pop(key, None)

    async def aclose(self):
        self.closed = True


class ScriptedGateway:
    def __init__(self, responses, vectors=None, fail_chat=False):
        self._responses = list(responses)
        self._vectors = vectors or {}
        self._fail_chat = fail_chat
        self.chat_calls = []

    async def chat(self, messages, tools=None):
        self.chat_calls.append({"messages": list(messages), "tools": tools})
        if self._fail_chat:
            raise GatewayError("llm down")
        return self._responses.pop(0)

    async def embed(self, text: str):
        for key, vec in self._vectors.items():
            if key in text.lower():
                return vec
        return None


def _task(task_id: str, text: str, user_id: int = 7, source: str = "telegram") -> Task:
    return Task(
        task_id=task_id,
        user_id=user_id,
        source=source,
        text=text,
        created_at=datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC),
    )


def test_in_memory_repo_dedup_history_summary_and_vector_search():
    async def scenario():
        repo = InMemoryRepository(max_done=2)
        await repo.init()

        assert not await repo.is_task_done("t1")
        await repo.mark_task_done("t1", 1)
        await repo.mark_task_done("t2", 1)
        await repo.mark_task_done("t3", 1)
        assert not await repo.is_task_done("t1")
        assert await repo.is_task_done("t3")

        m1 = await repo.append_message(1, "user", "привет", source="telegram", task_id="t1")
        m2 = await repo.append_message(1, "assistant", "здарова", source="telegram", task_id="t1")
        await repo.append_message(2, "user", "чужое", source="web", task_id="t2")

        u1 = await repo.get_recent_messages(1)
        assert [m.id for m in u1] == [m1.id, m2.id]
        after = await repo.get_recent_messages(1, after_id=m1.id)
        assert [m.id for m in after] == [m2.id]

        summary = await repo.save_summary(1, "обсудили приветствие", covered_until_id=m1.id)
        assert (await repo.get_summary(1)) == summary

        await repo.save_memory(1, "пользователь любит python", embedding=[1.0, 0.0])
        await repo.save_memory(1, "пользователь пьёт кофе", embedding=[0.0, 1.0])
        await repo.save_memory(2, "чужой секрет про python", embedding=[1.0, 0.0])

        vec_hits = await repo.search_memory(1, "язык", query_embedding=[0.95, 0.05], limit=1)
        assert len(vec_hits) == 1
        assert "python" in vec_hits[0].content

        kw_hits = await repo.search_memory(1, "кофе", query_embedding=None, limit=2)
        assert len(kw_hits) == 1
        assert "кофе" in kw_hits[0].content

        await repo.close()

    asyncio.run(scenario())


def test_redis_context_cache_roundtrip_and_resilience():
    async def scenario():
        fake = FakeRedis()
        cache = RedisContextCache("redis://unused", ttl_seconds=600, client=fake)
        repo = InMemoryRepository()
        msg = await repo.append_message(42, "user", "hello")
        summary = await repo.save_summary(42, "short summary", covered_until_id=msg.id)
        ctx = UserContext(summary=summary, messages=(msg,))

        await cache.set(42, ctx)
        assert "ctx:user:42" in fake.data
        assert fake.data["ctx:user:42"][1] == 600

        loaded = await cache.get(42)
        assert loaded == ctx

        await cache.invalidate(42)
        assert await cache.get(42) is None

        broken = RedisContextCache("redis://unused", client=FakeRedis(fail=True))
        await broken.set(42, ctx)
        assert await broken.get(42) is None
        await broken.invalidate(42)
        await cache.close()
        assert fake.closed is True

    asyncio.run(scenario())


def test_context_manager_compaction_and_cache_update():
    async def scenario():
        repo = InMemoryRepository()
        fake_redis = FakeRedis()
        cache = RedisContextCache("redis://unused", client=fake_redis)
        gw = ScriptedGateway([LLMResponse(content="- пользователь строит agent-harness")])
        cm = ContextManager(
            repository=repo,
            cache=cache,
            gateway=gw,
            max_context_tokens=260,
            keep_recent=2,
        )

        long_text = "подробное обсуждение архитектуры ядра агента " * 25
        await cm.record_turn_and_compact(_task("t1", long_text), "принял архитектуру " * 15)
        ctx = await cm.record_turn_and_compact(_task("t2", "второй шаг"), "ок, делаем")

        assert ctx.summary is not None
        assert "agent-harness" in ctx.summary.summary
        assert len(ctx.messages) == 2
        assert ctx.messages[-1].content == "ок, делаем"
        assert len(gw.chat_calls) == 1

        cached = await cm.load_context(7)
        assert cached == ctx
        built = cm.build_messages("system", cached, "третий вопрос")
        assert "agent-harness" in built[0]["content"]
        assert built[-1] == {"role": "user", "content": "третий вопрос"}

    asyncio.run(scenario())


def test_context_manager_compaction_fallback_on_gateway_error():
    async def scenario():
        repo = InMemoryRepository()
        gw = ScriptedGateway([], fail_chat=True)
        cm = ContextManager(
            repository=repo,
            gateway=gw,
            max_context_tokens=256,
            keep_recent=2,
        )
        await cm.record_turn_and_compact(_task("t1", "a" * 600), "b" * 600)
        ctx = await cm.record_turn_and_compact(_task("t2", "hi"), "ok")
        assert ctx.summary is not None
        assert "- user:" in ctx.summary.summary

    asyncio.run(scenario())


def test_agent_multi_turn_shared_memory_and_memory_tools():
    async def scenario():
        repo = InMemoryRepository()
        gw = ScriptedGateway(
            responses=[
                LLMResponse(
                    tool_calls=(
                        ToolCall(
                            id="m1",
                            name="memory_save",
                            arguments=json.dumps({"content": "дедлайн проекта в пятницу"}),
                        ),
                    ),
                    usage=Usage(prompt_tokens=100, completion_tokens=20, total_tokens=120),
                ),
                LLMResponse(content="Запомнил про пятницу."),
                LLMResponse(
                    tool_calls=(
                        ToolCall(
                            id="m2",
                            name="memory_search",
                            arguments=json.dumps({"query": "дедлайн"}),
                        ),
                    ),
                ),
                LLMResponse(content="Дедлайн в пятницу."),
            ],
            vectors={"дедлайн": [1.0, 0.0], "пятниц": [0.9, 0.1]},
        )
        cm = ContextManager(repository=repo, gateway=gw)
        agent = Agent(gw, Store(), memory=cm)

        r1 = await agent.handle(_task("t1", "Запомни: дедлайн проекта в пятницу", source="telegram"))
        assert r1.text == "Запомнил про пятницу."

        dup = await agent.handle(_task("t1", "Запомни: дедлайн проекта в пятницу", source="telegram"))
        assert dup is None

        r2 = await agent.handle(_task("t2", "Когда у нас дедлайн?", source="web"))
        assert r2.origin == "web"
        assert r2.text == "Дедлайн в пятницу."

        second_turn_system = gw.chat_calls[2]["messages"][0]["content"]
        assert "дедлайн проекта в пятницу" in second_turn_system
        history_contents = [m["content"] for m in gw.chat_calls[2]["messages"][1:]]
        assert "Запомнил про пятницу." in history_contents
        assert "Когда у нас дедлайн?" in history_contents

    asyncio.run(scenario())


def test_gateway_embed_success_and_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/embeddings":
            return httpx.Response(404)
        body = json.loads(request.content)
        if body["input"] == "fail":
            return httpx.Response(500, text="oops")
        if body["input"] == "badjson":
            return httpx.Response(200, text="not-json")
        return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2, 0.3]}]})

    async def scenario():
        disabled = Gateway("http://gw", "k", "main", transport=httpx.MockTransport(handler))
        assert await disabled.embed("hello") is None
        await disabled.aclose()

        gw = Gateway(
            "http://gw",
            "k",
            "main",
            embedding_model="embeddings",
            transport=httpx.MockTransport(handler),
        )
        try:
            assert await gw.embed("hello") == [0.1, 0.2, 0.3]
            with pytest.raises(GatewayError, match="500"):
                await gw.embed("fail")
            with pytest.raises(GatewayError, match="unexpected"):
                await gw.embed("badjson")
        finally:
            await gw.aclose()

    asyncio.run(scenario())


def test_pgvector_formatter_and_token_estimator():
    assert _format_pgvector([1, 0.5]) == "[1.000000,0.500000]"
    with pytest.raises(ValueError, match="non-finite"):
        _format_pgvector([float("nan")])
    assert estimate_tokens("") == 0
    assert estimate_tokens("привет") >= 2
