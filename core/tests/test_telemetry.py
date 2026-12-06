import json
import logging

from core.llm import Gateway
from core.main import _build_mcp, _build_memory
from core.memory import InMemoryRepository, NoopContextCache, PostgresRepository, RedisContextCache
from core.telemetry import (
    JsonLogFormatter,
    current_traceparent,
    extract_trace_context,
    get_tracer,
    setup_logging,
    setup_tracing,
)


def test_json_log_formatter_and_trace_propagation():
    provider = setup_tracing(service_name="agent-core-test", otlp_endpoint="")
    try:
        parent_trace_id = "0af7651916cd43dd8448eb211c80319c"
        parent_span_id = "b7ad6b7169203331"
        parent = f"00-{parent_trace_id}-{parent_span_id}-01"

        ctx = extract_trace_context(parent.encode("ascii"))
        tracer = get_tracer("test")
        formatter = JsonLogFormatter(service_name="agent-core-test")

        with tracer.start_as_current_span("test.span", context=ctx):
            propagated = current_traceparent(parent)
            parts = propagated.split("-")
            assert parts[0] == "00"
            assert parts[1] == parent_trace_id
            assert parts[2] != parent_span_id

            record = logging.LogRecord(
                name="agent",
                level=logging.INFO,
                pathname=__file__,
                lineno=1,
                msg="task %s done",
                args=("abc",),
                exc_info=None,
            )
            formatted = json.loads(formatter.format(record))
            assert formatted["service_name"] == "agent-core-test"
            assert formatted["level"] == "INFO"
            assert formatted["message"] == "task abc done"
            assert formatted["trace_id"] == parent_trace_id
            assert formatted["span_id"] == parts[2]
    finally:
        provider.shutdown()


def test_setup_logging_and_main_builders(monkeypatch):
    setup_logging(level="DEBUG", service_name="agent-core", json_format=True)
    setup_logging(level="INFO", service_name="agent-core", json_format=False)

    gw = Gateway("http://litellm:4000", "k", "main")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("AGENT_MCP_SERVERS", raising=False)

    mem_default = _build_memory(gw)
    assert isinstance(mem_default._repo, InMemoryRepository)
    assert isinstance(mem_default._cache, NoopContextCache)
    assert _build_mcp() is None

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@postgres:5432/agent")
    monkeypatch.setenv("REDIS_URL", "redis://:p@redis:6379/0")
    monkeypatch.setenv("AGENT_MCP_SERVERS", '[{"name":"tools","url":"http://mcp:8080/mcp"}]')

    mem_prod = _build_memory(gw)
    assert isinstance(mem_prod._repo, PostgresRepository)
    assert isinstance(mem_prod._cache, RedisContextCache)
    mcp = _build_mcp()
    assert mcp is not None
