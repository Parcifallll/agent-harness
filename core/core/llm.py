from dataclasses import dataclass

import httpx


class GatewayError(RuntimeError):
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
    except (KeyError, IndexError, TypeError) as error:
        raise GatewayError(f"unexpected llm gateway response: {data}") from error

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


class Gateway:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        embedding_model: str = "",
        timeout: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._model = model
        self._embedding_model = embedding_model
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            headers={"Authorization": f"Bearer {api_key}"},
            transport=transport,
        )

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResponse:
        payload: dict = {"model": self._model, "messages": messages}
        if tools:
            payload["tools"] = tools
        try:
            response = await self._client.post("/chat/completions", json=payload)
        except httpx.HTTPError as error:
            raise GatewayError(f"llm gateway is unreachable: {error}") from error
        if response.status_code != 200:
            raise GatewayError(f"llm gateway returned {response.status_code}: {response.text[:200]}")
        try:
            data = response.json()
        except ValueError as error:
            raise GatewayError(f"llm gateway returned invalid json: {response.text[:200]}") from error
        return _parse_response(data)

    async def embed(self, text: str) -> list[float] | None:
        if not self._embedding_model or not text.strip():
            return None
        payload = {"model": self._embedding_model, "input": text}
        try:
            response = await self._client.post("/embeddings", json=payload)
        except httpx.HTTPError as error:
            raise GatewayError(f"llm gateway embeddings unreachable: {error}") from error
        if response.status_code != 200:
            raise GatewayError(
                f"llm gateway embeddings returned {response.status_code}: {response.text[:200]}"
            )
        try:
            data = response.json()
            raw_vector = data["data"][0]["embedding"]
            if not isinstance(raw_vector, list) or not raw_vector:
                raise ValueError("empty embedding vector")
            return [float(value) for value in raw_vector]
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise GatewayError(f"unexpected llm gateway embeddings response: {response.text[:200]}") from error

    async def aclose(self) -> None:
        await self._client.aclose()
