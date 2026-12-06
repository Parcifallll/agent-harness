import functools
import json
import logging
import os
import sys
from datetime import UTC, datetime

from opentelemetry import trace
from opentelemetry._logs import set_logger_provider
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolRequest
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

tracer = trace.get_tracer("mcp-server")

_propagator = TraceContextTextMapPropagator()
_providers: list = []
_SILENCED_LOGGERS = ("opentelemetry", "urllib3")


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str):
        super().__init__()
        self._service = service

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "service": self._service,
            "logger": record.name,
            "message": record.getMessage(),
        }
        span_context = trace.get_current_span().get_span_context()
        if span_context.is_valid:
            payload["trace_id"] = format(span_context.trace_id, "032x")
            payload["span_id"] = format(span_context.span_id, "016x")
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


class _ExporterLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not record.name.startswith(_SILENCED_LOGGERS)


def setup_telemetry(service: str, level: str = "INFO") -> None:
    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(JsonFormatter(service))
    root.addHandler(stream)

    for name in _SILENCED_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return

    resource = Resource.create({"service.name": os.environ.get("OTEL_SERVICE_NAME", service)})

    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(tracer_provider)

    logger_provider = LoggerProvider(resource=resource)
    logger_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    set_logger_provider(logger_provider)

    otlp_handler = LoggingHandler(level=logging.NOTSET, logger_provider=logger_provider)
    otlp_handler.addFilter(_ExporterLogFilter())
    root.addHandler(otlp_handler)

    _providers.extend([tracer_provider, logger_provider])


def shutdown_telemetry() -> None:
    for provider in _providers:
        provider.shutdown()
    _providers.clear()


def current_traceparent() -> str | None:
    span_context = trace.get_current_span().get_span_context()
    if not span_context.is_valid:
        return None
    return (
        f"00-{span_context.trace_id:032x}-{span_context.span_id:016x}"
        f"-{int(span_context.trace_flags):02x}"
    )


def extract_context(traceparent: str | bytes | None) -> Context | None:
    if isinstance(traceparent, bytes):
        traceparent = traceparent.decode("ascii", errors="ignore")
    if not isinstance(traceparent, str):
        return None
    return _propagator.extract({"traceparent": traceparent})


def instrument_tools(server: FastMCP) -> None:
    low_level = server._mcp_server
    handler = low_level.request_handlers[CallToolRequest]

    async def traced_handler(request: CallToolRequest):
        meta = request.params.meta
        traceparent = getattr(meta, "traceparent", None) if meta is not None else None
        with tracer.start_as_current_span(
            "mcp.tool",
            context=extract_context(traceparent),
            kind=SpanKind.SERVER,
            attributes={"mcp.tool": request.params.name},
        ) as span:
            result = await handler(request)
            if getattr(result.root, "isError", False):
                span.set_status(Status(StatusCode.ERROR, "tool error"))
            return result

    low_level.request_handlers[CallToolRequest] = traced_handler
