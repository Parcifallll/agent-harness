import asyncio
import json

import httpx
import pytest

from core.llm import Gateway, GatewayError, LLMResponse, ToolCall, Usage, _parse_response


def test_parse_text_response_and_usage():
    data = {
        "choices": [
            {
                "message": {"role": "assistant", "content": "привет"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }
    res = _parse_response(data)
    assert res == LLMResponse(
        content="привет",
        tool_calls=(),
        finish_reason="stop",
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )
    assert res.to_message() == {"role": "assistant", "content": "привет"}


def test_parse_tool_calls_response():
    data = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": '{"path": "README.md"}',
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    res = _parse_response(data)
    assert res.content == ""
    assert res.tool_calls == (
        ToolCall(id="call_1", name="read_file", arguments='{"path": "README.md"}'),
    )
    assert res.to_message() == {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path": "README.md"}'},
            }
        ],
    }


def test_parse_malformed_response_raises():
    with pytest.raises(GatewayError):
        _parse_response({"choices": []})


def test_gateway_chat_sends_payload_and_parses_response():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "готово"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            },
        )

    async def scenario():
        gw = Gateway(
            "http://litellm:4000/",
            api_key="sk-test",
            model="main",
            transport=httpx.MockTransport(handler),
        )
        try:
            tools = [{"type": "function", "function": {"name": "ping"}}]
            res = await gw.chat([{"role": "user", "content": "hi"}], tools=tools)
            assert res.content == "готово"
            assert res.usage == Usage(prompt_tokens=4, completion_tokens=2, total_tokens=6)
        finally:
            await gw.aclose()

    asyncio.run(scenario())
    assert captured["url"] == "http://litellm:4000/chat/completions"
    assert captured["auth"] == "Bearer sk-test"
    assert captured["body"]["model"] == "main"
    assert captured["body"]["tools"][0]["function"]["name"] == "ping"


def test_gateway_chat_handles_http_status_json_and_network_errors():
    def bad_status(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    def bad_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    def network_err(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    async def run_with(fn):
        gw = Gateway("http://litellm:4000", "k", "main", transport=httpx.MockTransport(fn))
        try:
            return await gw.chat([{"role": "user", "content": "hi"}])
        finally:
            await gw.aclose()

    with pytest.raises(GatewayError, match="502"):
        asyncio.run(run_with(bad_status))
    with pytest.raises(GatewayError, match="invalid json"):
        asyncio.run(run_with(bad_json))
    with pytest.raises(GatewayError, match="unreachable"):
        asyncio.run(run_with(network_err))
