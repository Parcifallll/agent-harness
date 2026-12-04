import asyncio
import logging
import os
import signal
from pathlib import Path

from .agent import DEFAULT_MAX_STEPS, DEFAULT_SYSTEM_PROMPT, Agent
from .bus import Bus
from .fs import Workspace
from .llm import Gateway
from .models import Reply, Task
from .sandbox import LocalShell, SandboxClient, ShellExecutor
from .store import Store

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


async def run() -> None:
    logging.basicConfig(
        level=env("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    workspace_dir = Path(env("AGENT_WORKSPACE", ".")).resolve()
    workspace_dir.mkdir(parents=True, exist_ok=True)
    workspace = Workspace(workspace_dir, extra_skill_dirs=_extra_skill_dirs())
    shell = _build_shell(workspace_dir)

    gateway = Gateway(
        base_url=env("LLM_BASE_URL", "http://litellm:4000"),
        api_key=env("LLM_API_KEY", ""),
        model=env("LLM_MODEL", "main"),
    )
    agent = Agent(
        gateway,
        Store(),
        system_prompt=env("AGENT_SYSTEM_PROMPT", DEFAULT_SYSTEM_PROMPT),
        workspace=workspace,
        shell=shell,
        max_steps=int(env("AGENT_MAX_STEPS", str(DEFAULT_MAX_STEPS))),
    )
    bus = Bus(env("RABBITMQ_URL", "amqp://agent:agent@rabbitmq:5672/%2F"))
    await bus.connect()

    async def on_task(task: Task) -> Reply | None:
        return await agent.handle(task)

    async def on_dead(task: Task) -> Reply:
        return Reply.error(task, DEAD_MESSAGE)

    await bus.consume_tasks(on_task, on_dead)
    log.info("agent-core is up (workspace=%s, shell=%s)", workspace_dir, type(shell).__name__)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()

    await bus.close()
    await gateway.aclose()
    if shell is not None:
        await shell.aclose()
    log.info("agent-core stopped")


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
