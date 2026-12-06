import asyncio
import logging
import os
import signal
from pathlib import Path

from .agent import DEFAULT_INPUT_TOKEN_BUDGET, DEFAULT_MAX_STEPS, DEFAULT_SYSTEM_PROMPT, Agent
from .bus import Bus
from .fs import DEFAULT_MAX_WORKSPACE_BYTES, Workspace
from .llm import Gateway
from .mcp import McpHttpClient, register_mcp_tools
from .models import Reply, Task
from .postgres_store import PostgresConversationStore
from .sandbox import LocalShell, SandboxClient, ShellExecutor
from .store import Store
from .telemetry import setup_telemetry, shutdown_telemetry
from .tools import ToolError, ToolRegistry

log = logging.getLogger("main")

DEAD_MESSAGE = "не смог обработать задачу, попробуй повторить позже"

TAVILY_MCP_URL = "https://mcp.tavily.com/mcp/"
TAVILY_SEARCH_TOOLS = frozenset({"tavily_search", "tavily-search"})


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name) or default
    if value is None:
        raise RuntimeError(f"{name} is required")
    return value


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


def _build_conversation_store() -> PostgresConversationStore:
    return PostgresConversationStore(env("CORE_DATABASE_URL"))


def _build_mcp_clients() -> dict[str, McpHttpClient]:
    clients: dict[str, McpHttpClient] = {}
    mcp_url = env("MCP_SERVER_URL", "").strip()
    if mcp_url:
        clients["local"] = McpHttpClient(mcp_url, forward_user_id=True)
    tavily_key = env("TAVILY_API_KEY", "").strip()
    if tavily_key:
        clients["tavily"] = McpHttpClient(TAVILY_MCP_URL, bearer_token=tavily_key)
    return clients


async def _register_mcp_clients(tools: ToolRegistry, clients: dict[str, McpHttpClient]) -> None:
    for name, client in clients.items():
        allowed_names = TAVILY_SEARCH_TOOLS if name == "tavily" else None
        try:
            await register_mcp_tools(tools, client, allowed_names=allowed_names)
        except ToolError as error:
            log.warning("MCP tool discovery failed for %s: %s", name, error)


async def run() -> None:
    setup_telemetry("agent-core", env("LOG_LEVEL", "INFO").upper())

    for logger_name in ("httpx", "httpcore"):
        logging.getLogger(logger_name).setLevel(logging.WARNING)
    logging.getLogger("mcp.client.streamable_http").disabled = True

    storage = _build_conversation_store()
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
        chat_model=env("CHAT_MODEL"),
        embedding_model=env("EMBEDDING_MODEL"),
    )
    mcp_clients = _build_mcp_clients()
    tools = ToolRegistry()
    agent = Agent(
        gateway,
        Store(),
        history=storage,
        memory=storage,
        system_prompt=env("AGENT_SYSTEM_PROMPT", DEFAULT_SYSTEM_PROMPT),
        workspace=workspace,
        shell=shell,
        tools=tools,
        max_steps=int(env("AGENT_MAX_STEPS", str(DEFAULT_MAX_STEPS))),
        input_token_budget=int(env("AGENT_INPUT_TOKEN_BUDGET", str(DEFAULT_INPUT_TOKEN_BUDGET))),
    )
    bus = Bus(env("RABBITMQ_URL", "amqp://agent:agent@rabbitmq:5672/%2F"))

    async def on_task(task: Task) -> Reply:
        return await agent.handle(task)

    async def on_dead(task: Task) -> Reply:
        return Reply.error(task, DEAD_MESSAGE)

    try:
        await storage.open()
        await _register_mcp_clients(tools, mcp_clients)
        await bus.connect()
        await bus.consume_tasks(on_task, on_dead)
        log.info("agent-core is up (workspace=%s, shell=%s)", workspace_dir, type(shell).__name__)

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        await stop.wait()
    finally:
        try:
            await bus.close()
        finally:
            try:
                await storage.close()
                await gateway.aclose()
                if shell is not None:
                    await shell.aclose()
            finally:
                await asyncio.gather(*(client.aclose() for client in mcp_clients.values()))
                shutdown_telemetry()

    log.info("agent-core stopped")


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
