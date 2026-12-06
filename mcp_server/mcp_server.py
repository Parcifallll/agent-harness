import asyncio
import contextlib
import logging
import os
from collections.abc import Iterable
from time import monotonic
from zoneinfo import ZoneInfo

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from providers import ToolProvider
from telemetry import instrument_tools, setup_telemetry, shutdown_telemetry
from providers.github import GitHubProvider
from providers.ical import ICalProvider
from providers.scheduler import (
    PostgresReminderStore,
    RabbitReminderPublisher,
    SchedulerProvider,
    SchedulerWorker,
)

log = logging.getLogger("outbound_http")
server_log = logging.getLogger("mcp_server")


async def _log_request(request: httpx.Request) -> None:
    request.extensions["outbound_started"] = monotonic()
    log.info("-> %s %s", request.method, request.url.host)


async def _log_response(response: httpx.Response) -> None:
    request = response.request
    log.info(
        "<- %s %s status=%d elapsed_ms=%.0f",
        request.method,
        request.url.host,
        response.status_code,
        (monotonic() - request.extensions["outbound_started"]) * 1000,
    )


def build_server(providers: Iterable[ToolProvider]) -> FastMCP:
    server = FastMCP(
        "agent-integrations",
        host="0.0.0.0",
        port=8080,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=["mcp-server:8080", "127.0.0.1:8080", "localhost:8080"],
        ),
    )
    for provider in providers:
        provider.register_tools(server)
    instrument_tools(server)
    return server


async def run() -> None:
    ics_url = os.getenv("ICS_URL", "").strip()
    ics_timezone = os.getenv("ICS_TIMEZONE", "").strip() or "UTC"
    scheduler_db_url = os.getenv("MCP_DATABASE_URL", "").strip()
    rabbitmq_url = os.getenv("RABBITMQ_URL", "").strip()
    scheduler_timezone = os.getenv("SCHEDULER_TIMEZONE", "").strip() or ics_timezone
    poll_interval = float(os.getenv("SCHEDULER_POLL_INTERVAL", "2").strip() or "2")

    store: PostgresReminderStore | None = None
    publisher: RabbitReminderPublisher | None = None
    worker: SchedulerWorker | None = None

    if scheduler_db_url and rabbitmq_url:
        store = PostgresReminderStore(scheduler_db_url)
        publisher = RabbitReminderPublisher(rabbitmq_url)
        worker = SchedulerWorker(store, publisher, poll_interval=poll_interval)
    elif scheduler_db_url or rabbitmq_url:
        server_log.warning(
            "scheduler disabled: both MCP_DATABASE_URL and RABBITMQ_URL must be configured"
        )

    scheduler_task: asyncio.Task[None] | None = None
    try:
        if store is not None and publisher is not None:
            await store.open()
            await publisher.connect()

        async with httpx.AsyncClient(
            timeout=10,
            event_hooks={"request": [_log_request], "response": [_log_response]},
        ) as client:
            server = build_server(
                [
                    ICalProvider(client, ics_url, ZoneInfo(ics_timezone)),
                    GitHubProvider(client),
                    SchedulerProvider(store, ZoneInfo(scheduler_timezone)),
                ]
            )
            if worker is not None:
                scheduler_task = asyncio.create_task(worker.run_forever())
            await server.run_streamable_http_async()
    finally:
        if scheduler_task is not None:
            scheduler_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await scheduler_task
        if publisher is not None:
            await publisher.close()
        if store is not None:
            await store.close()
        shutdown_telemetry()


if __name__ == "__main__":
    setup_telemetry("mcp-server", os.getenv("LOG_LEVEL", "INFO").upper())
    for logger_name in ("httpx", "httpcore"):
        logging.getLogger(logger_name).setLevel(logging.WARNING)
    asyncio.run(run())
