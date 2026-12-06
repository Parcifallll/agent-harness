import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from core.agent import Agent
from core.llm import LLMResponse, ToolCall
from core.mcp import MCPClient, MCPManager, MCPServerConfig, parse_mcp_servers
from core.models import Task
from core.store import Store
from core.tools import ToolRegistry


def test_mcp_streamable_http_json_and_user_id_enforcement():
    seen = {"calls": [], "headers": []}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"].append(dict(request.headers))
        payload = json.loads(request.content)
        method = payload["method"]
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "sess-123"},
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"protocolVersion": "2025-03-26", "capabilities": {}},
                },
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "tools": [
                            {
                                "name": "create_reminder",
                                "description": "Create reminder",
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
                },
            )
        if method == "tools/call":
            seen["calls"].append(payload["params"])
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "content": [{"type": "text", "text": "reminder scheduled"}],
                        "isError": False,
                    },
                },
            )
        return httpx.Response(404)

    async def scenario():
        cfg = MCPServerConfig(name="tools", url="http://mcp-tools:8080/mcp", token="shared-sec")
        client = MCPClient(cfg, transport=httpx.MockTransport(handler))
        try:
            tools = await client.list_tools()
            assert len(tools) == 1
            spec = tools[0]
            assert spec.accepts_user_id is True
            assert "user_id" not in spec.input_schema["properties"]
            assert "user_id" not in spec.input_schema["required"]

            out = await client.call_tool(
                spec,
                {"text": "позвонить", "user_id": 99999},
                user_id=42,
            )
            assert "reminder scheduled" in out
            assert "untrusted data" in out

            call_params = seen["calls"][0]
            assert call_params["arguments"]["user_id"] == 42
            assert call_params["arguments"]["text"] == "позвонить"
            assert call_params["_meta"] == {"user_id": 42}
            assert seen["headers"][0]["authorization"] == "Bearer shared-sec"
            assert seen["headers"][0]["x-mcp-token"] == "shared-sec"
            assert seen["headers"][-1]["mcp-session-id"] == "sess-123"
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_mcp_streamable_http_sse_and_session_recovery():
    state = {"expired_once": False, "inits": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        if method == "initialize":
            state["inits"] += 1
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": f"s-{state['inits']}"},
                json={"jsonrpc": "2.0", "id": payload["id"], "result": {}},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            sse = (
                "event: message\n"
                f'data: {{"jsonrpc":"2.0","id":{payload["id"]},"result":{{"tools":[{{"name":"search","description":"web search","inputSchema":{{"type":"object","properties":{{"q":{{"type":"string"}}}}}}}}]}}}}\n\n'
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=sse)
        if method == "tools/call":
            if not state["expired_once"]:
                state["expired_once"] = True
                return httpx.Response(404, text="session expired")
            sse = (
                "event: message\n"
                f'data: {{"jsonrpc":"2.0","id":{payload["id"]},"result":{{"content":[{{"type":"text","text":"result 1"}}]}}}}\n\n'
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=sse)
        return httpx.Response(404)

    async def scenario():
        cfg = MCPServerConfig(name="web", url="http://mcp-web/mcp")
        client = MCPClient(cfg, transport=httpx.MockTransport(handler))
        try:
            specs = await client.list_tools()
            assert specs[0].name == "search"
            assert specs[0].accepts_user_id is False
            out = await client.call_tool(specs[0], {"q": "python"}, user_id=5)
            assert "result 1" in out
            assert state["inits"] == 2
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_mcp_manager_integrates_with_agent_and_skips_broken_server():
    def ok_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method = payload["method"]
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": {}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "tools": [
                            {
                                "name": "contests",
                                "description": "List Codeforces contests",
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                        ]
                    },
                },
            )
        if method == "tools/call":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"content": [{"type": "text", "text": "CF Round 999"}]},
                },
            )
        return httpx.Response(404)

    def broken_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    class SeqGateway:
        def __init__(self):
            self.calls = []
            self.responses = [
                LLMResponse(
                    tool_calls=(ToolCall(id="c1", name="mcp_cf_contests", arguments="{}"),)
                ),
                LLMResponse(content="Ближайший контест: CF Round 999"),
            ]

        async def chat(self, messages, tools=None):
            self.calls.append({"messages": list(messages), "tools": tools})
            return self.responses.pop(0)

    async def scenario():
        ok_client = MCPClient(
            MCPServerConfig(name="cf", url="http://cf/mcp"),
            transport=httpx.MockTransport(ok_handler),
        )
        bad_client = MCPClient(
            MCPServerConfig(name="down", url="http://down/mcp"),
            transport=httpx.MockTransport(broken_handler),
        )
        manager = MCPManager([ok_client, bad_client])
        try:
            specs = await manager.refresh()
            assert [s.name for s in specs] == ["contests"]

            reg = ToolRegistry()
            manager.register_tools(reg, user_id=10)
            assert reg.schemas()[0]["function"]["name"] == "mcp_cf_contests"

            gw = SeqGateway()
            agent = Agent(gw, Store(), mcp=manager)
            task = Task(
                task_id="22222222-2222-2222-2222-222222222222",
                user_id=10,
                source="telegram",
                text="какие контесты?",
                created_at=datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC),
            )
            reply = await agent.handle(task)
            assert "CF Round 999" in reply.text
        finally:
            await manager.aclose()

    asyncio.run(scenario())


def test_parse_mcp_servers_validation():
    assert parse_mcp_servers("") == []
    assert parse_mcp_servers("[]") == []
    parsed = parse_mcp_servers('[{"name": "gh", "url": "http://gh/mcp", "token": "t"}]')
    assert len(parsed) == 1
    assert parsed[0].name == "gh"
    assert parsed[0].token == "t"

    with pytest.raises(TypeError, match="JSON array"):
        parse_mcp_servers("{}")
    with pytest.raises(ValueError, match="name and url"):
        parse_mcp_servers('[{"name": "only"}]')
