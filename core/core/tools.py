import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from opentelemetry.trace import Status, StatusCode

from .telemetry import tracer

DEFAULT_MAX_OUTPUT_CHARS = 32_000
log = logging.getLogger("tools")


class ToolError(Exception):
    pass


ToolHandler = Callable[..., str | Awaitable[str]]


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    parameters: dict
    handler: ToolHandler

    def to_schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    def __init__(self, max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS):
        self._tools: dict[str, Tool] = {}
        self._max_output_chars = max_output_chars

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            log.warning("skipping duplicate tool %s", tool.name)
            return
        self._tools[tool.name] = tool

    def copy(self) -> "ToolRegistry":
        cloned = ToolRegistry(max_output_chars=self._max_output_chars)
        cloned._tools = dict(self._tools)
        return cloned

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def schemas(self) -> list[dict]:
        return [tool.to_schema() for tool in self._tools.values()]

    def __bool__(self) -> bool:
        return bool(self._tools)

    async def execute(self, name: str, raw_arguments: str) -> str:
        with tracer.start_as_current_span("tool.execute", attributes={"tool.name": name}) as span:
            result = await self._execute(name, raw_arguments)
            if result.startswith("error:"):
                span.set_status(Status(StatusCode.ERROR, "tool error"))
            return result

    async def _execute(self, name: str, raw_arguments: str) -> str:
        tool = self._tools.get(name)
        if tool is None:
            return f"error: unknown tool '{name}'"

        try:
            args = json.loads(raw_arguments) if raw_arguments else {}
        except json.JSONDecodeError as error:
            return f"error: invalid json arguments for '{name}': {error}"

        if not isinstance(args, dict):
            return f"error: arguments for '{name}' must be a json object"

        try:
            result = tool.handler(**args)
            if inspect.isawaitable(result):
                result = await result
        except ToolError as error:
            return f"error: {error}"
        except (TypeError, ValueError) as error:
            return f"error: bad arguments for '{name}': {error}"
        except OSError as error:
            return f"error: os error in '{name}': {error}"

        text = str(result)
        if len(text) > self._max_output_chars:
            omitted = len(text) - self._max_output_chars
            return f"{text[: self._max_output_chars]}\n... [truncated {omitted} chars]"
        return text
