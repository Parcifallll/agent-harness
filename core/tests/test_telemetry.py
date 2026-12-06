import json
import logging

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider

from core.telemetry import JsonFormatter, current_traceparent, extract_context


def test_json_formatter_adds_trace_context():
    provider = TracerProvider()
    tracer = provider.get_tracer("test")
    record = logging.LogRecord("agent", logging.INFO, __file__, 1, "task done", None, None)

    with tracer.start_as_current_span("span"):
        payload = json.loads(JsonFormatter("agent-core").format(record))
        context = trace.get_current_span().get_span_context()

    assert payload["message"] == "task done"
    assert payload["service"] == "agent-core"
    assert payload["trace_id"] == format(context.trace_id, "032x")
    assert payload["span_id"] == format(context.span_id, "016x")


def test_json_formatter_without_span_has_no_trace_fields():
    record = logging.LogRecord("agent", logging.INFO, __file__, 1, "x", None, None)

    payload = json.loads(JsonFormatter("agent-core").format(record))

    assert "trace_id" not in payload


def test_extract_context_continues_remote_trace():
    parent = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    provider = TracerProvider()
    tracer = provider.get_tracer("test")

    with tracer.start_as_current_span("child", context=extract_context(parent)):
        traceparent = current_traceparent()

    assert traceparent.split("-")[1] == "0af7651916cd43dd8448eb211c80319c"
    assert traceparent.split("-")[2] != "b7ad6b7169203331"


def test_extract_context_ignores_missing_header():
    assert current_traceparent() is None
    assert extract_context(None) is None
