import asyncio
import json
from datetime import UTC, datetime

import pytest

from core.agent import MAX_STEPS_MESSAGE, Agent
from core.errors import RetryLater
from core.fs import Workspace
from core.llm import GatewayError, LLMResponse, ToolCall
from core.models import Task
from core.store import Store


class FakeGateway:
    def __init__(self, responses=None, answer="ок"):
        if responses is None:
            responses = [LLMResponse(content=answer)]
        self._responses = list(responses)
        self.calls = []

    async def chat(self, messages, tools=None):
        self.calls.append({"messages": list(messages), "tools": tools})
        if not self._responses:
            return LLMResponse(content="")
        return self._responses.pop(0)


class FailingGateway:
    async def chat(self, messages, tools=None):
        raise GatewayError("boom")


def make_task(task_id="7b0c1f2e-4a53-4d1e-9a7e-1c2d3e4f5a6b", text="привет"):
    return Task(
        task_id=task_id,
        user_id=123,
        source="telegram",
        text=text,
        created_at=datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC),
    )


def test_agent_answers_through_gateway():
    gateway = FakeGateway(answer="привет!")
    agent = Agent(gateway, Store())

    reply = asyncio.run(agent.handle(make_task()))

    assert reply.type == "answer"
    assert reply.origin == "telegram"
    assert reply.text == "привет!"
    assert gateway.calls[0]["messages"][0]["role"] == "system"
    assert gateway.calls[0]["messages"][1]["content"] == "привет"
    assert gateway.calls[0]["tools"] is None


def test_agent_dedups_same_task():
    agent = Agent(FakeGateway(), Store())
    task = make_task()

    first = asyncio.run(agent.handle(task))
    second = asyncio.run(agent.handle(task))

    assert first is not None
    assert second is None


def test_agent_busy_user_raises_retry_later():
    store = Store()
    store.acquire(123)
    agent = Agent(FakeGateway(), store)

    with pytest.raises(RetryLater):
        asyncio.run(agent.handle(make_task()))


def test_agent_gateway_failure_keeps_task_retriable():
    store = Store()
    agent = Agent(FailingGateway(), store)
    task = make_task()

    with pytest.raises(GatewayError):
        asyncio.run(agent.handle(task))

    assert not store.is_done(task.task_id)

    healed = Agent(FakeGateway(answer="поправился"), store)
    reply = asyncio.run(healed.handle(task))
    assert reply.text == "поправился"


def test_agent_tool_loop_reads_edits_and_loads_nested_agents(tmp_path):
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

    agent = Agent(gateway, Store(), workspace=Workspace(tmp_path))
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


def test_agent_recovers_from_tool_errors(tmp_path):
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
    agent = Agent(gateway, Store(), workspace=Workspace(tmp_path))
    reply = asyncio.run(agent.handle(make_task(text="прочитай")))

    assert reply.text == "файла нет"
    tool_msgs = [m["content"] for m in gateway.calls[1]["messages"] if m["role"] == "tool"]
    assert tool_msgs[0].startswith("error: file not found")
    assert tool_msgs[1].startswith("error: unknown tool")
    assert tool_msgs[2].startswith("error: invalid json")


def test_agent_max_steps_triggers_final_call_without_tools(tmp_path):
    looping = ToolCall(id="c1", name="list_dir", arguments="{}")
    gateway = FakeGateway(
        responses=[
            LLMResponse(tool_calls=(looping,)),
            LLMResponse(tool_calls=(looping,)),
            LLMResponse(content="итог после лимита"),
        ]
    )
    agent = Agent(gateway, Store(), workspace=Workspace(tmp_path), max_steps=2)
    reply = asyncio.run(agent.handle(make_task(text="покажи файлы")))

    assert reply.text == "итог после лимита"
    assert len(gateway.calls) == 3
    assert gateway.calls[2]["tools"] is None


def test_agent_max_steps_empty_final_falls_back(tmp_path):
    looping = ToolCall(id="c1", name="list_dir", arguments="{}")
    gateway = FakeGateway(
        responses=[
            LLMResponse(tool_calls=(looping,)),
            LLMResponse(content=""),
        ]
    )
    agent = Agent(gateway, Store(), workspace=Workspace(tmp_path), max_steps=1)
    reply = asyncio.run(agent.handle(make_task(text="покажи")))

    assert reply.text == MAX_STEPS_MESSAGE
