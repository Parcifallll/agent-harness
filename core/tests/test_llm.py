import asyncio
import json

import httpx
import pytest

from core.embedding import Embedding
from core.llm import (
    Gateway,
    GatewayError,
    LLMResponse,
    RateLimitError,
    ToolCall,
    Usage,
    _parse_response,
)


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


def test_gateway_chat_sends_payload_and_parses_response(caplog):
    caplog.set_level("INFO", logger="outbound_http")
    caplog.set_level("INFO", logger="llm")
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
            "http://litellm:4000/private-gateway-prefix/",
            api_key="sk-test",
            chat_model="main",
            transport=httpx.MockTransport(handler),
        )
        try:
            tools = [{"type": "function", "function": {"name": "ping"}}]
            res = await gw.chat([{"role": "user", "content": "private-user-message"}], tools=tools)
            assert res.content == "готово"
            assert res.usage == Usage(prompt_tokens=4, completion_tokens=2, total_tokens=6)
        finally:
            await gw.aclose()

    asyncio.run(scenario())
    assert captured["url"] == "http://litellm:4000/private-gateway-prefix/chat/completions"
    assert captured["auth"] == "Bearer sk-test"
    assert captured["body"]["model"] == "main"
    assert captured["body"]["tools"][0]["function"]["name"] == "ping"
    assert "operation=/chat/completions status=200" in caplog.text
    assert "tool_calls=0 answer_chars=6 total_tokens=6" in caplog.text
    assert "private-user-message" not in caplog.text
    assert "private-gateway-prefix" not in caplog.text
    assert "sk-test" not in caplog.text
    assert "готово" not in caplog.text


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

    with pytest.raises(GatewayError, match="^llm gateway returned 502$"):
        asyncio.run(run_with(bad_status))
    with pytest.raises(GatewayError, match="^llm gateway returned invalid json$"):
        asyncio.run(run_with(bad_json))
    with pytest.raises(GatewayError, match=r"^llm gateway is unreachable \(ConnectError\)$"):
        asyncio.run(run_with(network_err))


def test_gateway_counts_tokens_with_the_chat_payload():
    messages = [{"role": "system", "content": "Answer briefly."}, {"role": "user", "content": "hi"}]
    tools = [{"type": "function", "function": {"name": "ping"}}]
    requests = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer sk-test"
        requests[request.url.path] = json.loads(request.content)
        if request.url.path == "/utils/token_counter":
            return httpx.Response(200, json={"total_tokens": 25})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    async def scenario():
        gateway = Gateway(
            "http://litellm:4000", "sk-test", "main", transport=httpx.MockTransport(handler)
        )
        try:
            assert await gateway.count_input_tokens(messages, tools=tools) == 25
            await gateway.chat(messages, tools=tools)
        finally:
            await gateway.aclose()

    asyncio.run(scenario())
    assert requests == {
        "/utils/token_counter": {"model": "main", "messages": messages, "tools": tools},
        "/chat/completions": {"model": "main", "messages": messages, "tools": tools},
    }


@pytest.mark.parametrize("data", [{}, {"total_tokens": True}, {"total_tokens": -1}])
def test_gateway_rejects_invalid_token_counts(data):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=data)

    async def scenario():
        gateway = Gateway(
            "http://litellm:4000", "sk-test", "main", transport=httpx.MockTransport(handler)
        )
        try:
            with pytest.raises(GatewayError, match="invalid total_tokens"):
                await gateway.count_input_tokens([{"role": "user", "content": "hi"}])
        finally:
            await gateway.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("input_type", ["search_document", "search_query"])
def test_gateway_embeds_with_memory_model_and_input_type(input_type):
    embedding = [0.5] * 1024

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/embeddings"
        assert request.headers["Authorization"] == "Bearer sk-test"
        assert json.loads(request.content) == {
            "model": "custom-embedding",
            "input": "факт",
            "input_type": input_type,
        }
        return httpx.Response(200, json={"data": [{"embedding": embedding}]})

    async def scenario():
        gateway = Gateway(
            "http://litellm:4000",
            "sk-test",
            "main",
            transport=httpx.MockTransport(handler),
            embedding_model="custom-embedding",
        )
        try:
            assert await gateway.embed("факт", input_type=input_type) == Embedding(tuple(embedding))
        finally:
            await gateway.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("embedding", [[1.0], [True] * 1024, [0.0] * 1024])
def test_gateway_rejects_invalid_embeddings(embedding):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"embedding": embedding}]})

    async def scenario():
        gateway = Gateway(
            "http://litellm:4000",
            "sk-test",
            "main",
            transport=httpx.MockTransport(handler),
            embedding_model="custom-embedding",
        )
        try:
            with pytest.raises(GatewayError, match="invalid embedding"):
                await gateway.embed("факт", input_type="search_document")
        finally:
            await gateway.aclose()

    asyncio.run(scenario())


def test_gateway_requires_embedding_model_before_sending_request():
    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail("Gateway sent a request without an embedding model")

    async def scenario():
        gateway = Gateway(
            "http://litellm:4000", "sk-test", "main", transport=httpx.MockTransport(handler)
        )
        try:
            with pytest.raises(GatewayError, match="embedding model is not configured"):
                await gateway.embed("факт", input_type="search_document")
        finally:
            await gateway.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("operation", "timeout", "args", "kwargs"),
    [
        ("chat", "timeout", ([],), {}),
        ("count_input_tokens", "token_count_timeout", ([],), {}),
        ("embed", "embedding_timeout", ("факт",), {"input_type": "search_document"}),
    ],
)
def test_gateway_cancels_stalled_request(operation, timeout, args, kwargs):
    async def stalled(request):
        assert request.extensions["timeout"]["connect"] <= 3.0
        await asyncio.Event().wait()

    async def run():
        gateway = Gateway(
            "http://litellm:4000", "k", "main", embedding_model="embed",
            transport=httpx.MockTransport(stalled), **{timeout: 0.01},
        )
        try:
            with pytest.raises(GatewayError, match="request timed out"):
                await asyncio.wait_for(getattr(gateway, operation)(*args, **kwargs), timeout=1.0)
        finally:
            await gateway.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("status_code", [429, 402])
def test_gateway_raises_rate_limit_error_on_429_and_402(status_code):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, text="rate limited")

    async def run():
        gateway = Gateway(
            "http://litellm:4000",
            "k",
            "main",
            embedding_model="embed",
            transport=httpx.MockTransport(handler),
        )
        try:
            with pytest.raises(RateLimitError, match=f"^llm gateway returned {status_code}$"):
                await gateway.chat([{"role": "user", "content": "hi"}])
            with pytest.raises(
                RateLimitError, match=f"^llm embeddings endpoint returned {status_code}$"
            ):
                await gateway.embed("fact", input_type="search_document")
        finally:
            await gateway.aclose()

    asyncio.run(run())
