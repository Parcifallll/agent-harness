import json
import logging
from datetime import UTC, datetime

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from .trace import child_traceparent

_PROPAGATOR = TraceContextTextMapPropagator()


class JsonLogFormatter(logging.Formatter):
    def __init__(self, service_name: str = "agent-core"):
        super().__init__()
        self._service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        payload: dict = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).strftime(
                "%Y-%m-%dT%H:%M:%S.%fZ"
            ),
            "level": record.levelname,
            "logger": record.name,
            "service_name": self._service_name,
            "message": record.getMessage(),
        }
        span = trace.get_current_span()
        ctx = span.get_span_context() if span is not None else None
        if ctx is not None and ctx.is_valid:
            payload["trace_id"] = f"{ctx.trace_id:032x}"
            payload["span_id"] = f"{ctx.span_id:016x}"
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(
    level: str = "INFO",
    service_name: str = "agent-core",
    json_format: bool = True,
) -> None:
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    handler = logging.StreamHandler()
    if json_format:
        handler.setFormatter(JsonLogFormatter(service_name=service_name))
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.handlers.clear()
    root.addHandler(handler)


def setup_tracing(
    service_name: str = "agent-core",
    otlp_endpoint: str = "",
) -> TracerProvider:
    resource = Resource.create({"service.name": service_name})
    provider = TracerProvider(resource=resource)
    if otlp_endpoint.strip():
        endpoint = otlp_endpoint.rstrip("/")
        if not endpoint.endswith("/v1/traces"):
            endpoint = f"{endpoint}/v1/traces"
        exporter = OTLPSpanExporter(endpoint=endpoint)
        provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return provider


def get_tracer(name: str = "agent-core"):
    return trace.get_tracer(name)


def extract_trace_context(traceparent: str | bytes | None) -> Context:
    if isinstance(traceparent, bytes):
        traceparent = traceparent.decode("ascii", errors="ignore")
    if not traceparent or not isinstance(traceparent, str):
        return Context()
    return _PROPAGATOR.extract({"traceparent": traceparent.strip()})


def current_traceparent(fallback_parent: str | bytes | None = None) -> str:
    carrier: dict[str, str] = {}
    _PROPAGATOR.inject(carrier)
    injected = carrier.get("traceparent")
    if injected:
        return injected
    return child_traceparent(fallback_parent)
