import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Protocol

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from opentelemetry.trace import SpanKind
from mcp.types import ListToolsResult, PaginatedRequestParams, TextContent

from .context import current_user_id as _current_user_id
from .context import user_context as mcp_user_context
from .http_logging import outbound_http_hooks
from .llm import (
    CHAT_FUNCTION_NAME,
    MAX_CHAT_FUNCTION_NAME_LENGTH,
    NON_CHAT_FUNCTION_NAME_CHARS,
)
from .telemetry import current_traceparent, tracer
from .tools import Tool, ToolError, ToolHandler, ToolRegistry

log = logging.getLogger("mcp")
MAX_ALIAS_SUFFIX_ATTEMPTS = 64
MCP_REQUEST_TIMEOUT = 15.0

@dataclass(frozen=True, slots=True)
class McpTool:
    name: str
    description: str
    parameters: dict


class McpClient(Protocol):
    async def list_tools(self) -> list[McpTool]: ...

    async def call_tool(self, name: str, arguments: dict) -> str: ...


async def _tool_pages(session: ClientSession) -> AsyncIterator[ListToolsResult]:
    page = await session.list_tools()
    while True:
        yield page
        if page.nextCursor is None:
            return
        page = await session.list_tools(params=PaginatedRequestParams(cursor=page.nextCursor))


class McpHttpClient:
    def __init__(
        self,
        url: str,
        *,
        bearer_token: str = "",
        forward_user_id: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._url = url
        self._forward_user_id = forward_user_id
        headers = {"Authorization": f"Bearer {bearer_token}"} if bearer_token else None
        self._http = httpx.AsyncClient(
            headers=headers, transport=transport, timeout=MCP_REQUEST_TIMEOUT,
            event_hooks=outbound_http_hooks("mcp"),
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[ClientSession]:
        try:
            async with (
                asyncio.timeout(MCP_REQUEST_TIMEOUT),
                streamable_http_client(self._url, http_client=self._http) as (read, write, _),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                yield session
        except TimeoutError as error:
            log.warning("MCP session timed out")
            raise ToolError("MCP request timed out") from error
        except Exception as error:
            log.warning("MCP session failed (%s)", type(error).__name__)
            raise ToolError("MCP request failed") from error

    async def list_tools(self) -> list[McpTool]:
        tools = []
        async with self._session() as session:
            async for page in _tool_pages(session):
                tools.extend(
                    McpTool(tool.name, tool.description or "", tool.inputSchema)
                    for tool in page.tools
                )
        return tools

    async def call_tool(self, name: str, arguments: dict) -> str:
        with tracer.start_as_current_span(
            "mcp.call", kind=SpanKind.CLIENT, attributes={"mcp.tool": name}
        ):
            return await self._call_tool(name, arguments)

    async def _call_tool(self, name: str, arguments: dict) -> str:
        meta: dict | None = None
        if self._forward_user_id:
            meta = {}
            user_id = _current_user_id.get()
            if user_id is not None:
                meta["user_id"] = user_id
            traceparent = current_traceparent()
            if traceparent is not None:
                meta["traceparent"] = traceparent
            meta = meta or None

        async with self._session() as session:
            # The SDK caches output schemas per session. Load the schema before executing the tool.
            async for page in _tool_pages(session):
                if any(tool.name == name for tool in page.tools):
                    result = await session.call_tool(name, arguments, meta=meta)
                    break
            else:
                result = None

        if result is None:
            raise ToolError("MCP tool is no longer available")
        log.info("MCP tools/call result is_error=%s", bool(result.isError))
        if result.isError:
            raise ToolError("MCP tool reported an error")
        if result.structuredContent is not None:
            return json.dumps(result.structuredContent, ensure_ascii=False)
        texts = [part.text for part in result.content if isinstance(part, TextContent)]
        if result.content and not texts:
            raise ToolError("MCP tool returned unsupported content")
        return "\n".join(texts)


def _handler(client: McpClient, name: str) -> ToolHandler:
    async def invoke(**arguments) -> str:
        return await client.call_tool(name, arguments)

    return invoke


def _tool_alias(name: str, registry: ToolRegistry) -> str | None:
    if not name or NON_CHAT_FUNCTION_NAME_CHARS.fullmatch(name):
        log.warning("skipping MCP tool %r: cannot form a chat function name", name)
        return None
    normalized = NON_CHAT_FUNCTION_NAME_CHARS.sub("_", name)
    base = f"mcp_{normalized}"
    alias = base[:MAX_CHAT_FUNCTION_NAME_LENGTH]
    if alias not in registry:
        return alias

    for index in range(2, 2 + MAX_ALIAS_SUFFIX_ATTEMPTS):
        suffix = f"_{index}"
        alias = base[: MAX_CHAT_FUNCTION_NAME_LENGTH - len(suffix)] + suffix
        if alias not in registry:
            return alias

    log.warning("skipping MCP tool %r: all %d alias suffixes are taken", name, MAX_ALIAS_SUFFIX_ATTEMPTS)
    return None


async def register_mcp_tools(
    registry: ToolRegistry, client: McpClient, *, allowed_names: frozenset[str] | None = None
) -> None:
    discovered = await client.list_tools()
    # Give names that need no normalization the first choice of aliases.
    ordered = sorted(discovered, key=lambda t: CHAT_FUNCTION_NAME.fullmatch(t.name) is None)
    seen: set[str] = set()
    for tool in ordered:
        if allowed_names is not None and tool.name not in allowed_names:
            continue
        if tool.name in seen:
            log.warning("skipping duplicate MCP tool %r", tool.name)
            continue
        seen.add(tool.name)
        name = _tool_alias(tool.name, registry)
        if name is None:
            continue
        registry.register(
            Tool(name, tool.description, tool.parameters, _handler(client, tool.name))
        )
