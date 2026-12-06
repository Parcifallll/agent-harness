import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Literal

import httpx
from opentelemetry import trace
from opentelemetry.trace import SpanKind

from .context import current_user_id
from .embedding import Embedding
from .history import ChatMessage
from .http_logging import outbound_http_hooks
from .telemetry import traced

log = logging.getLogger("llm")

MAX_CHAT_FUNCTION_NAME_LENGTH = 64
CHAT_FUNCTION_NAME = re.compile(rf"[A-Za-z0-9_-]{{1,{MAX_CHAT_FUNCTION_NAME_LENGTH}}}")
NON_CHAT_FUNCTION_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]+")

EmbeddingInputType = Literal["search_document", "search_query"]


def chat_message_payload(message: ChatMessage) -> dict[str, str]:
    return {"role": message.role, "content": message.text}


class GatewayError(RuntimeError):
    pass


class RateLimitError(GatewayError):
    pass


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: str

    def to_openai_dict(self) -> dict:
        return {
            "id": self.id,
            "type": "function",
            "function": {
                "name": self.name,
                "arguments": self.arguments,
            },
        }


@dataclass(frozen=True, slots=True)
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass(frozen=True, slots=True)
class LLMResponse:
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: str | None = None
    usage: Usage | None = None

    def to_message(self) -> dict:
        if self.tool_calls:
            return {
                "role": "assistant",
                "content": self.content or None,
                "tool_calls": [call.to_openai_dict() for call in self.tool_calls],
            }
        return {"role": "assistant", "content": self.content}


def _parse_response(data: dict) -> LLMResponse:
    try:
        choice = data["choices"][0]
        message = choice["message"]
        raw_calls = message.get("tool_calls") or []
        tool_calls = tuple(
            ToolCall(
                id=item["id"],
                name=item["function"]["name"],
                arguments=item["function"].get("arguments") or "{}",
            )
            for item in raw_calls
        )
    except (KeyError, IndexError, TypeError):
        raise GatewayError("unexpected llm gateway response") from None

    usage = None
    raw_usage = data.get("usage")
    if isinstance(raw_usage, dict):
        usage = Usage(
            prompt_tokens=int(raw_usage.get("prompt_tokens") or 0),
            completion_tokens=int(raw_usage.get("completion_tokens") or 0),
            total_tokens=int(raw_usage.get("total_tokens") or 0),
        )

    return LLMResponse(
        content=message.get("content") or "",
        tool_calls=tool_calls,
        finish_reason=choice.get("finish_reason"),
        usage=usage,
    )


def _parse_token_count_response(data: dict) -> int:
    count = data.get("total_tokens") if isinstance(data, dict) else None
    if type(count) is not int or count < 0:
        raise GatewayError("llm token counter returned invalid total_tokens")
    return count


def _parse_embedding_response(data: dict) -> Embedding:
    try:
        values = data["data"][0]["embedding"]
        if isinstance(values, list):
            return Embedding(tuple(values))
    except (KeyError, IndexError, TypeError, ValueError, OverflowError):
        pass
    raise GatewayError("llm gateway returned an invalid embedding")


class Gateway:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        chat_model: str,
        timeout: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        embedding_model: str | None = None,
        token_count_timeout: float = 5.0,
        embedding_timeout: float = 30.0,
    ):
        self._chat_model = chat_model
        self._embedding_model = embedding_model
        self._chat_timeout = timeout
        self._token_count_timeout = token_count_timeout
        self._embedding_timeout = embedding_timeout
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout, connect=min(3.0, timeout), pool=min(3.0, timeout)),
            headers={"Authorization": f"Bearer {api_key}"},
            transport=transport,
            event_hooks=outbound_http_hooks("litellm"),
        )

    def _chat_payload(
        self, messages: list[dict], tools: list[dict] | None, *, with_user: bool = True
    ) -> dict:
        payload: dict = {"model": self._chat_model, "messages": messages}
        if tools:
            payload["tools"] = tools
        user_id = current_user_id.get() if with_user else None
        if user_id is not None:
            payload["user"] = str(user_id)
        return payload

    def _embed_payload(self, text: str, input_type: EmbeddingInputType) -> dict[str, str]:
        if not self._embedding_model:
            raise GatewayError("embedding model is not configured")
        payload = {"model": self._embedding_model, "input": text, "input_type": input_type}
        user_id = current_user_id.get()
        if user_id is not None:
            payload["user"] = str(user_id)
        return payload

    @traced("llm.chat", SpanKind.CLIENT)
    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResponse:
        span = trace.get_current_span()
        span.set_attribute("gen_ai.request.model", self._chat_model)
        span.set_attribute("llm.messages", len(messages))
        span.set_attribute("llm.tools", len(tools or ()))
        log.info(
            "chat model=%s messages=%d tool_results=%d tools=%d",
            self._chat_model, len(messages), sum(message.get("role") == "tool" for message in messages),
            len(tools or ()),
        )
        try:
            async with asyncio.timeout(self._chat_timeout):
                response = await self._client.post(
                    "/chat/completions", json=self._chat_payload(messages, tools),
                )
        except TimeoutError:
            raise GatewayError("llm chat request timed out") from None
        except httpx.HTTPError as error:
            raise GatewayError(f"llm gateway is unreachable ({type(error).__name__})") from None
        if response.status_code in (402, 429):
            raise RateLimitError(f"llm gateway returned {response.status_code}")
        if response.status_code != 200:
            raise GatewayError(f"llm gateway returned {response.status_code}")
        try:
            data = response.json()
        except ValueError:
            raise GatewayError("llm gateway returned invalid json") from None
        result = _parse_response(data)
        span.set_attribute("llm.tool_calls", len(result.tool_calls))
        if result.finish_reason:
            span.set_attribute("gen_ai.response.finish_reasons", [result.finish_reason])
        if result.usage is not None:
            span.set_attribute("gen_ai.usage.input_tokens", result.usage.prompt_tokens)
            span.set_attribute("gen_ai.usage.output_tokens", result.usage.completion_tokens)
            span.set_attribute("llm.usage.total_tokens", result.usage.total_tokens)
        log.info(
            "chat response tool_calls=%d answer_chars=%d total_tokens=%s",
            len(result.tool_calls), len(result.content),
            result.usage.total_tokens if result.usage is not None else None,
        )
        return result

    @traced("llm.count_tokens", SpanKind.CLIENT)
    async def count_input_tokens(self, messages: list[dict], tools: list[dict] | None = None) -> int:
        try:
            async with asyncio.timeout(self._token_count_timeout):
                response = await self._client.post(
                    "/utils/token_counter", json=self._chat_payload(messages, tools, with_user=False)
                )
        except TimeoutError:
            raise GatewayError("llm token counter request timed out") from None
        except httpx.HTTPError:
            raise GatewayError("llm token counter is unreachable") from None
        if response.status_code != 200:
            raise GatewayError(f"llm token counter returned {response.status_code}")
        try:
            data = response.json()
        except ValueError:
            raise GatewayError("llm token counter returned invalid json") from None
        return _parse_token_count_response(data)

    @traced("llm.embed", SpanKind.CLIENT)
    async def embed(self, text: str, *, input_type: EmbeddingInputType) -> Embedding:
        try:
            async with asyncio.timeout(self._embedding_timeout):
                response = await self._client.post(
                    "/v1/embeddings", json=self._embed_payload(text, input_type)
                )
        except TimeoutError:
            raise GatewayError("llm embeddings request timed out") from None
        except httpx.HTTPError:
            raise GatewayError("llm embeddings endpoint is unreachable") from None
        if response.status_code in (402, 429):
            raise RateLimitError(f"llm embeddings endpoint returned {response.status_code}")
        if response.status_code != 200:
            raise GatewayError(f"llm embeddings endpoint returned {response.status_code}")
        try:
            data = response.json()
        except ValueError:
            raise GatewayError("llm embeddings endpoint returned invalid json") from None
        return _parse_embedding_response(data)

    async def aclose(self) -> None:
        await self._client.aclose()
