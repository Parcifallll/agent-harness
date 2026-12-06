import asyncio

from mcp.server.fastmcp import FastMCP
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import telemetry
from mcp_server import build_server

PARENT_TRACE_ID = "0af7651916cd43dd8448eb211c80319c"
PARENT = f"00-{PARENT_TRACE_ID}-b7ad6b7169203331-01"


class EchoProvider:
    def register_tools(self, server: FastMCP) -> None:
        @server.tool()
        def echo(text: str) -> str:
            return text


def test_tool_call_span_continues_trace_from_meta(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(telemetry, "tracer", provider.get_tracer("test"))
    server = build_server([EchoProvider()])

    from mcp.types import CallToolRequest, CallToolRequestParams

    request = CallToolRequest(
        method="tools/call",
        params=CallToolRequestParams(
            name="echo", arguments={"text": "hi"}, _meta={"traceparent": PARENT}
        ),
    )
    handler = server._mcp_server.request_handlers[CallToolRequest]
    asyncio.run(handler(request))

    (span,) = exporter.get_finished_spans()
    assert span.name == "mcp.tool"
    assert span.attributes["mcp.tool"] == "echo"
    assert format(span.context.trace_id, "032x") == PARENT_TRACE_ID
    assert trace.get_current_span().get_span_context().is_valid is False
