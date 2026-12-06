import asyncio
import json
from datetime import UTC, datetime

import pytest

from core.agent import HISTORY_SUMMARY_PROMPT, MAX_STEPS_MESSAGE, RATE_LIMIT_MESSAGE, Agent
from core.embedding import Embedding
from core.errors import RetryLater
from core.fs import Workspace
from core.history import ChatMessage, ChatSummary
from core.llm import GatewayError, LLMResponse, RateLimitError, ToolCall
from core.models import Task
from core.store import Store
from core.tools import Tool, ToolRegistry


class FakeGateway:
    def __init__(self, responses=None, answer="ок", input_tokens=10):
        if responses is None:
            responses = [LLMResponse(content=answer)]
        self._responses = list(responses)
        self.calls = []
        self.count_calls = []
        self.input_tokens = input_tokens

    async def count_input_tokens(self, messages, tools=None):
        self.count_calls.append({"messages": list(messages), "tools": tools})
        return self.input_tokens

    async def chat(self, messages, tools=None):
        self.calls.append({"messages": list(messages), "tools": tools})
        if not self._responses:
            return LLMResponse(content="")
        return self._responses.pop(0)


class FailingGateway(FakeGateway):
    async def chat(self, messages, tools=None):
        raise GatewayError("boom")


class CountingGateway(FakeGateway):
    def __init__(self, counts, responses):
        super().__init__(responses=responses)
        self._counts = iter(counts)

    async def count_input_tokens(self, messages, tools=None):
        await super().count_input_tokens(messages, tools)
        count = next(self._counts)
        if isinstance(count, GatewayError):
            raise count
        return count


def make_task(task_id="7b0c1f2e-4a53-4d1e-9a7e-1c2d3e4f5a6b", text="привет"):
    return Task(
        task_id=task_id,
        user_id=123,
        source="telegram",
        text=text,
        created_at=datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC),
    )


def completed_turns(count):
    return [
        message
        for turn in range(1, count + 1)
        for message in (
            ChatMessage("user", f"Вопрос {turn}", 2 * turn - 1, str(turn)),
            ChatMessage("assistant", f"Ответ {turn}", 2 * turn, str(turn)),
        )
    ]


def test_agent_answers_through_gateway(history):
    gateway = FakeGateway(answer="привет!")
    agent = Agent(gateway, Store(), history)

    reply = asyncio.run(agent.handle(make_task()))

    assert reply.type == "answer"
    assert reply.origin == "telegram"
    assert reply.text == "привет!"
    assert gateway.calls[0]["messages"][0]["role"] == "system"
    assert gateway.calls[0]["messages"][1]["content"] == "привет"
    assert gateway.calls[0]["tools"] is None


def test_first_registered_tool_wins_and_agent_keeps_mcp_and_built_in_tools(history, tmp_path):
    tools = ToolRegistry()
    tools.register(Tool("mcp_read_file", "first", {}, lambda **_: "first"))
    tools.register(Tool("mcp_read_file", "second", {}, lambda **_: "second"))

    gateway = FakeGateway(
        responses=[
            LLMResponse(
                tool_calls=(
                    ToolCall("call_1", "read_file", '{"path":"note.txt"}'),
                    ToolCall("call_2", "mcp_read_file", "{}"),
                )
            ),
            LLMResponse(content="ок"),
        ]
    )
    (tmp_path / "note.txt").write_text("local content", encoding="utf-8")
    agent = Agent(gateway, Store(), history, workspace=Workspace(tmp_path), tools=tools)

    asyncio.run(agent.handle(make_task()))

    local_result, mcp_result = gateway.calls[1]["messages"][-2:]
    assert local_result["role"] == "tool"
    assert "local content" in local_result["content"]
    assert mcp_result["content"] == "first"
    assert "read_file" not in tools


def test_agent_warns_when_input_exceeds_token_budget(history, caplog):
    gateway = FakeGateway(input_tokens=101)
    agent = Agent(gateway, Store(), history, input_token_budget=100)

    reply = asyncio.run(agent.handle(make_task()))

    assert reply.text == "ок"
    assert "estimated input tokens 101, budget 100" in caplog.text


def test_agent_answers_when_token_counter_is_unavailable(history, caplog):
    class UnavailableCounter(FakeGateway):
        async def count_input_tokens(self, messages, tools=None):
            raise GatewayError("llm token counter returned 503")

    agent = Agent(UnavailableCounter(), Store(), history)

    reply = asyncio.run(agent.handle(make_task()))

    assert reply.text == "ок"
    assert "could not count input tokens" in caplog.text


def test_agent_loads_history_and_replays_saved_answer(history):
    gateway = FakeGateway(answer="Агент")
    task = make_task(text="Как тебя зовут?")
    history.messages[task.user_id] = [ChatMessage("assistant", "Меня зовут Агент.")]

    reply = asyncio.run(Agent(gateway, Store(), history=history).handle(task))
    redelivered = asyncio.run(Agent(gateway, Store(), history=history).handle(task))

    assert history.reads == [task.user_id]
    assert len(gateway.calls) == 1
    assert gateway.count_calls == gateway.calls
    assert gateway.calls[0]["messages"][0]["role"] == "system"
    assert gateway.calls[0]["messages"][1:] == [
        {"role": "assistant", "content": "Меня зовут Агент."},
        {"role": "user", "content": "Как тебя зовут?"},
    ]
    assert redelivered == reply
    assert reply.text == "Агент"
    assert history.messages[task.user_id] == [
        ChatMessage("assistant", "Меня зовут Агент."),
        ChatMessage("user", task.text),
        ChatMessage("assistant", reply.text),
    ]


def test_agent_includes_summary_before_recent_messages(history):
    task = make_task(text="Продолжай")
    history.summaries[task.user_id] = ChatSummary("Обсуждали миграции.", 10)
    history.messages[task.user_id] = [ChatMessage("assistant", "Используем golang-migrate.")]
    gateway = FakeGateway()

    system_prompt = "Пользовательская системная инструкция"
    agent = Agent(gateway, Store(), history, system_prompt=system_prompt)
    asyncio.run(agent.handle(task))

    assert gateway.count_calls == gateway.calls
    assert gateway.calls[0]["messages"] == [
        {"role": "system", "content": f"{system_prompt}\n\n{HISTORY_SUMMARY_PROMPT}"},
        {"role": "user", "content": "Резюме диалога:\nОбсуждали миграции."},
        {"role": "assistant", "content": "Используем golang-migrate."},
        {"role": "user", "content": "Продолжай"},
    ]


def test_agent_memory_tools_use_current_user_and_embedding_modes(history):
    expected_embedding = Embedding((0.5,) * 1024)

    class MemoryGateway(FakeGateway):
        async def embed(self, text, *, input_type):
            embedding_calls.append((text, input_type))
            return expected_embedding

    class Memory:
        async def save_memory(self, user_id, text, embedding):
            assert embedding == expected_embedding
            saved.append((user_id, text))

        async def search_memory(self, user_id, embedding, limit):
            assert embedding == expected_embedding
            return [text for owner, text in saved if owner == user_id][:limit]

    task = make_task()
    saved = [(task.user_id + 1, "Чужой факт")]
    embedding_calls = []
    gateway = MemoryGateway(responses=[
        LLMResponse(tool_calls=(
            ToolCall("save", "save_memory", '{"text": " Мой факт "}'),
            ToolCall("search", "search_memory", '{"query": " Моя заметка "}'),
            ToolCall("long_fact", "save_memory", json.dumps({"text": "я" * 1001})),
            ToolCall("long_query", "search_memory", json.dumps({"query": "я" * 301})),
            ToolCall("other", "search_memory", '{"query": "Чужое", "user_id": 124}'),
        )),
        LLMResponse(content="Ок"),
    ])

    reply = asyncio.run(Agent(gateway, Store(), history, memory=Memory()).handle(task))

    assert reply.text == "Ок"
    assert saved[-1] == (task.user_id, "Мой факт")
    assert embedding_calls == [("Мой факт", "search_document"), ("Моя заметка", "search_query")]
    schemas = gateway.calls[0]["tools"]
    assert [schema["function"]["name"] for schema in schemas] == ["save_memory", "search_memory"]
    assert schemas[0]["function"]["parameters"]["properties"]["text"]["maxLength"] == 1000
    assert schemas[1]["function"]["parameters"]["properties"]["query"]["maxLength"] == 300
    results = {message["tool_call_id"]: message["content"] for message in gateway.calls[1]["messages"]
               if message["role"] == "tool"}
    assert json.loads(results["search"]) == ["Мой факт"]
    assert results["long_fact"] == "error: text exceeds 1000 characters"
    assert results["long_query"] == "error: text exceeds 300 characters"
    assert results["other"].startswith("error:")


@pytest.mark.parametrize("valid_summary", [True, False])
def test_agent_compacts_over_budget_history(history, valid_summary):
    task = make_task(text="Продолжай")
    previous_summary = ChatSummary("Предыдущее резюме", 2)
    history.summaries[task.user_id] = previous_summary
    history.messages[task.user_id] = completed_turns(6)
    summary_text = "Новое резюме" if valid_summary else ""
    gateway = CountingGateway(
        counts=[101, 105, 80, 90],
        responses=[LLMResponse(content=summary_text), LLMResponse(content="Ок")],
    )

    reply = asyncio.run(Agent(gateway, Store(), history, input_token_budget=100).handle(task))

    compact_request, chat_request = gateway.calls
    assert compact_request["tools"] is None
    assert json.loads(compact_request["messages"][1]["content"]) == {
        "previous_summary": previous_summary.text,
        "messages": [
            {"role": "user", "text": "Вопрос 2"},
            {"role": "assistant", "text": "Ответ 2"},
        ],
    }
    assert reply.text == "Ок"
    assert chat_request["messages"][-1] == {"role": "user", "content": "Продолжай"}
    if valid_summary:
        assert history.summaries[task.user_id] == ChatSummary(summary_text, 4)
        assert gateway.count_calls[-1] == chat_request
        assert chat_request["messages"][1]["content"] == "Резюме диалога:\nНовое резюме"
        assert chat_request["messages"][2]["content"] == "Вопрос 3"
    else:
        assert history.summaries[task.user_id] == previous_summary
        assert gateway.count_calls[0] == chat_request


@pytest.mark.parametrize("candidate_tokens", [101, 120, GatewayError("counter unavailable")])
@pytest.mark.parametrize("previous_summary", [None, ChatSummary("Предыдущее резюме", 2)])
def test_agent_keeps_current_context_when_summary_cannot_reduce_input(
    history, tmp_path, candidate_tokens, previous_summary
):
    task = make_task(text="Продолжай")
    if previous_summary is not None:
        history.summaries[task.user_id] = previous_summary
    history.messages[task.user_id] = completed_turns(6)
    gateway = CountingGateway(
        counts=[101, 80, candidate_tokens],
        responses=[LLMResponse(content="Пробное резюме"), LLMResponse(content="Ок")],
    )
    agent = Agent(gateway, Store(), history, workspace=Workspace(tmp_path), input_token_budget=100)

    reply = asyncio.run(agent.handle(task))

    assert reply.text == "Ок"
    assert history.summaries.get(task.user_id) == previous_summary
    original_request, _, candidate_request = gateway.count_calls
    assert gateway.calls[-1] == original_request
    assert candidate_request["messages"][1]["content"] == "Резюме диалога:\nПробное резюме"
    assert candidate_request["messages"][-1] == original_request["messages"][-1]
    assert candidate_request["tools"] == original_request["tools"]
    assert candidate_request["tools"]


def test_agent_stops_compacting_after_three_batches(history):
    task = make_task(text="Продолжай")
    history.messages[task.user_id] = completed_turns(32)
    gateway = CountingGateway(
        counts=[140, 80, 130, 80, 120, 80, 110],
        responses=[
            LLMResponse(content="Первое резюме"),
            LLMResponse(content="Второе резюме"),
            LLMResponse(content="Третье резюме"),
            LLMResponse(content="Ответ на текущий вопрос"),
        ],
    )

    reply = asyncio.run(Agent(gateway, Store(), history, input_token_budget=100).handle(task))

    assert reply.text == "Ответ на текущий вопрос"
    assert len(gateway.calls) == 4
    assert gateway.count_calls[-1] == gateway.calls[-1]
    assert history.summaries[task.user_id] == ChatSummary("Третье резюме", 48)
    assert gateway.calls[-1]["messages"][1]["content"] == "Резюме диалога:\nТретье резюме"
    assert gateway.calls[-1]["messages"][2]["content"] == "Вопрос 25"
    assert gateway.calls[-1]["messages"][-1]["content"] == task.text


def test_agent_compacts_interleaved_turns_together(history):
    task = make_task(text="Продолжай")
    history.messages[task.user_id] = [
        ChatMessage("user", "Вопрос 1", 1, "1"),
        ChatMessage("user", "Вопрос 2", 2, "2"),
        ChatMessage("assistant", "Ответ 1", 3, "1"),
        ChatMessage("assistant", "Ответ 2", 4, "2"),
        *completed_turns(5)[4:],
    ]
    gateway = CountingGateway(
        counts=[101, 105, 80, 90],
        responses=[LLMResponse(content="Резюме двух задач"), LLMResponse(content="Ок")],
    )

    asyncio.run(Agent(gateway, Store(), history, input_token_budget=100).handle(task))

    compact_request, chat_request = gateway.calls
    transcript = json.loads(compact_request["messages"][1]["content"])
    assert transcript["messages"] == [
        {"role": "user", "text": "Вопрос 1"},
        {"role": "user", "text": "Вопрос 2"},
        {"role": "assistant", "text": "Ответ 1"},
        {"role": "assistant", "text": "Ответ 2"},
    ]
    assert history.summaries[task.user_id] == ChatSummary("Резюме двух задач", 4)
    assert chat_request["messages"][1]["content"] == "Резюме диалога:\nРезюме двух задач"
    assert chat_request["messages"][2]["content"] == "Вопрос 3"


def test_agent_busy_user_raises_retry_later(history):
    store = Store()
    store.acquire(123)
    agent = Agent(FakeGateway(), store, history)

    with pytest.raises(RetryLater):
        asyncio.run(agent.handle(make_task()))


def test_agent_gateway_failure_keeps_task_retriable(history):
    store = Store()
    agent = Agent(FailingGateway(), store, history)
    task = make_task()

    with pytest.raises(GatewayError):
        asyncio.run(agent.handle(task))

    healed = Agent(FakeGateway(answer="поправился"), store, history)
    reply = asyncio.run(healed.handle(task))
    assert reply.text == "поправился"


def test_agent_tool_loop_reads_edits_and_loads_nested_agents(tmp_path, history):
    (tmp_path / "AGENTS.md").write_text("Общее правило: пиши кратко.", encoding="utf-8")
    sub = tmp_path / "pkg"
    sub.mkdir()
    (sub / "AGENTS.md").write_text("Правило pkg: без лишних зависимостей.", encoding="utf-8")
    (sub / "hello.txt").write_text("hello world\n", encoding="utf-8")

    skill_dir = tmp_path / "skills" / "greeter"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: greeter\ndescription: Помогает с приветствиями\n---\n\nВсегда здоровайся.\n",
        encoding="utf-8",
    )

    gateway = FakeGateway(
        responses=[
            LLMResponse(
                tool_calls=(
                    ToolCall(id="c1", name="read_skill", arguments='{"name": "greeter"}'),
                    ToolCall(id="c2", name="read_file", arguments='{"path": "pkg/hello.txt"}'),
                )
            ),
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="c3",
                        name="edit_file",
                        arguments=json.dumps(
                            {"path": "pkg/hello.txt", "old_text": "world", "new_text": "python"}
                        ),
                    ),
                )
            ),
            LLMResponse(content="Готово, обновил pkg/hello.txt"),
        ]
    )

    agent = Agent(gateway, Store(), history, workspace=Workspace(tmp_path))
    reply = asyncio.run(agent.handle(make_task(text="обнови приветствие")))

    assert reply.text == "Готово, обновил pkg/hello.txt"
    assert (sub / "hello.txt").read_text(encoding="utf-8") == "hello python\n"
    assert len(gateway.calls) == 3

    system_prompt = gateway.calls[0]["messages"][0]["content"]
    assert "Общее правило: пиши кратко." in system_prompt
    assert "greeter" in system_prompt
    assert "Всегда здоровайся." not in system_prompt

    tool_names = {schema["function"]["name"] for schema in gateway.calls[0]["tools"]}
    assert tool_names == {"read_file", "write_file", "edit_file", "list_dir", "read_skill"}

    second_call_messages = gateway.calls[1]["messages"]
    tool_results = [m for m in second_call_messages if m["role"] == "tool"]
    assert len(tool_results) == 2
    assert "Всегда здоровайся." in tool_results[0]["content"]
    assert "1: hello world" in tool_results[1]["content"]
    assert "Правило pkg: без лишних зависимостей." in tool_results[1]["content"]

    third_call_messages = gateway.calls[2]["messages"]
    edit_result = [m for m in third_call_messages if m["role"] == "tool"][-1]["content"]
    assert "edited pkg/hello.txt" in edit_result
    assert "Правило pkg" not in edit_result


def test_agent_recovers_from_tool_errors(tmp_path, history):
    gateway = FakeGateway(
        responses=[
            LLMResponse(
                tool_calls=(
                    ToolCall(id="c1", name="read_file", arguments='{"path": "missing.txt"}'),
                    ToolCall(id="c2", name="unknown_tool", arguments="{}"),
                    ToolCall(id="c3", name="read_file", arguments="{bad json"),
                )
            ),
            LLMResponse(content="файла нет"),
        ]
    )
    agent = Agent(gateway, Store(), history, workspace=Workspace(tmp_path))
    reply = asyncio.run(agent.handle(make_task(text="прочитай")))

    assert reply.text == "файла нет"
    tool_msgs = [m["content"] for m in gateway.calls[1]["messages"] if m["role"] == "tool"]
    assert tool_msgs[0].startswith("error: file not found")
    assert tool_msgs[1].startswith("error: unknown tool")
    assert tool_msgs[2].startswith("error: invalid json")


def test_agent_max_steps_triggers_final_call_without_tools(tmp_path, history):
    looping = ToolCall(id="c1", name="list_dir", arguments="{}")
    gateway = FakeGateway(
        responses=[
            LLMResponse(tool_calls=(looping,)),
            LLMResponse(tool_calls=(looping,)),
            LLMResponse(content="итог после лимита"),
        ]
    )
    agent = Agent(gateway, Store(), history, workspace=Workspace(tmp_path), max_steps=2)
    reply = asyncio.run(agent.handle(make_task(text="покажи файлы")))

    assert reply.text == "итог после лимита"
    assert len(gateway.calls) == 3
    assert gateway.calls[2]["tools"] is None


def test_agent_max_steps_empty_final_falls_back(tmp_path, history):
    looping = ToolCall(id="c1", name="list_dir", arguments="{}")
    gateway = FakeGateway(
        responses=[
            LLMResponse(tool_calls=(looping,)),
            LLMResponse(content=""),
        ]
    )
    agent = Agent(gateway, Store(), history, workspace=Workspace(tmp_path), max_steps=1)
    reply = asyncio.run(agent.handle(make_task(text="покажи")))

    assert reply.text == MAX_STEPS_MESSAGE


def test_agent_sets_mcp_user_context_for_tool_calls(history):
    from core.mcp import _current_user_id

    observed = []

    def capture_user() -> str:
        observed.append(_current_user_id.get())
        return "ok"

    tools = ToolRegistry()
    tools.register(Tool("mcp_create_reminder", "desc", {}, capture_user))
    gateway = FakeGateway(
        responses=[
            LLMResponse(tool_calls=(ToolCall("c1", "mcp_create_reminder", "{}"),)),
            LLMResponse(content="готово"),
        ]
    )
    agent = Agent(gateway, Store(), history, tools=tools)
    reply = asyncio.run(agent.handle(make_task(text="напомни")))

    assert reply.text == "готово"
    assert observed == [123]
    assert _current_user_id.get() is None


def test_agent_returns_rate_limit_error_reply_without_saving_turn(history):
    class RateLimitedGateway(FakeGateway):
        async def chat(self, messages, tools=None):
            raise RateLimitError("llm gateway returned 429")

    store = Store()
    agent = Agent(RateLimitedGateway(), store, history)
    reply = asyncio.run(agent.handle(make_task(text="привет")))

    assert reply.type == "error"
    assert reply.origin == "telegram"
    assert reply.text == RATE_LIMIT_MESSAGE
    assert asyncio.run(history.list_messages(123)) == []
    assert store.acquire(123) is True
