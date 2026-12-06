import asyncio
import logging
import os
import signal
from pathlib import Path

from .agent import DEFAULT_MAX_STEPS, DEFAULT_SYSTEM_PROMPT, Agent
from .bus import Bus
from .context import (
    DEFAULT_COMPACT_KEEP_RECENT,
    DEFAULT_MAX_CONTEXT_TOKENS,
    ContextManager,
)
from .fs import DEFAULT_MAX_WORKSPACE_BYTES, Workspace
from .llm import Gateway
from .mcp import MCPManager, parse_mcp_servers
from .memory import (
    InMemoryRepository,
    NoopContextCache,
    PostgresRepository,
    RedisContextCache,
)
from .models import Reply, Task
from .sandbox import LocalShell, SandboxClient, ShellExecutor
from .store import Store
from .telemetry import setup_logging, setup_tracing

log = logging.getLogger("main")

DEAD_MESSAGE = "не смог обработать задачу, попробуй повторить позже"


def env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def _extra_skill_dirs() -> list[Path]:
    raw = os.environ.get("AGENT_SKILLS_DIR", "")
    return [Path(part) for part in raw.split(os.pathsep) if part.strip()]


def _build_shell(workspace_dir: Path) -> ShellExecutor | None:
    sandbox_url = env("SANDBOX_URL", "")
    if sandbox_url:
        return SandboxClient(base_url=sandbox_url, token=env("SANDBOX_TOKEN", ""))
    if env("SANDBOX_MODE", "").lower() == "local":
        return LocalShell(workspace_dir)
    return None


def _build_memory(gateway: Gateway) -> ContextManager:
    dsn = env("DATABASE_URL", "")
    repo = PostgresRepository(dsn) if dsn else InMemoryRepository()
    redis_url = env("REDIS_URL", "")
    cache = RedisContextCache(redis_url) if redis_url else NoopContextCache()
    return ContextManager(
        repository=repo,
        cache=cache,
        gateway=gateway,
        max_context_tokens=int(env("AGENT_MAX_CONTEXT_TOKENS", str(DEFAULT_MAX_CONTEXT_TOKENS))),
        keep_recent=int(env("AGENT_COMPACT_KEEP_RECENT", str(DEFAULT_COMPACT_KEEP_RECENT))),
    )


def _build_mcp() -> MCPManager | None:
    raw = env("AGENT_MCP_SERVERS", "")
    configs = parse_mcp_servers(raw)
    if not configs:
        return None
    return MCPManager.from_configs(configs)


async def run() -> None:
    service_name = env("OTEL_SERVICE_NAME", "agent-core")
    setup_logging(
        level=env("LOG_LEVEL", "INFO"),
        service_name=service_name,
        json_format=env("LOG_FORMAT", "json").lower() != "plain",
    )
    tracer_provider = setup_tracing(
        service_name=service_name,
        otlp_endpoint=env("OTEL_EXPORTER_OTLP_ENDPOINT", ""),
    )

    workspace_dir = Path(env("AGENT_WORKSPACE", ".")).resolve()
    workspace_dir.mkdir(parents=True, exist_ok=True)
    max_workspace_bytes = int(
        env("AGENT_MAX_WORKSPACE_BYTES", str(DEFAULT_MAX_WORKSPACE_BYTES))
    )
    workspace = Workspace(
        workspace_dir,
        extra_skill_dirs=_extra_skill_dirs(),
        max_workspace_bytes=max_workspace_bytes,
    )
    shell = _build_shell(workspace_dir)

    gateway = Gateway(
        base_url=env("LLM_BASE_URL", "http://litellm:4000"),
        api_key=env("LLM_API_KEY", ""),
        model=env("LLM_MODEL", "main"),
        embedding_model=env("LLM_EMBEDDING_MODEL", ""),
    )
    memory = _build_memory(gateway)
    await memory.init()

    mcp = _build_mcp()
    if mcp is not None:
        await mcp.refresh()

    agent = Agent(
        gateway,
        Store(),
        system_prompt=env("AGENT_SYSTEM_PROMPT", DEFAULT_SYSTEM_PROMPT),
        workspace=workspace,
        shell=shell,
        memory=memory,
        mcp=mcp,
        max_steps=int(env("AGENT_MAX_STEPS", str(DEFAULT_MAX_STEPS))),
    )
    bus = Bus(
        env("RABBITMQ_URL", "amqp://agent:agent@rabbitmq:5672/%2F"),
        prefetch_count=int(env("RABBITMQ_PREFETCH", "8")),
    )
    await bus.connect()

    async def on_task(task: Task) -> Reply | None:
        return await agent.handle(task)

    async def on_dead(task: Task) -> Reply:
        return Reply.error(task, DEAD_MESSAGE)

    await bus.consume_tasks(on_task, on_dead)
    log.info(
        "agent-core is up (workspace=%s, shell=%s, db=%s, redis=%s, mcp=%s)",
        workspace_dir,
        type(shell).__name__,
        "postgres" if env("DATABASE_URL", "") else "memory",
        "enabled" if env("REDIS_URL", "") else "disabled",
        "enabled" if mcp is not None else "disabled",
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()

    await bus.close()
    await memory.close()
    if mcp is not None:
        await mcp.aclose()
    await gateway.aclose()
    if shell is not None:
        await shell.aclose()
    tracer_provider.shutdown()
    log.info("agent-core stopped")


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
