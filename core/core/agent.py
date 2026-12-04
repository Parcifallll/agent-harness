import logging

from .errors import RetryLater
from .fs import Workspace, register_fs_tools
from .llm import Gateway
from .models import Reply, Task
from .sandbox import ShellExecutor, register_shell_tools
from .store import Store
from .tools import ToolRegistry

log = logging.getLogger("agent")

DEFAULT_SYSTEM_PROMPT = "Ты персональный ИИ-ассистент. Отвечай кратко и по делу."
DEFAULT_MAX_STEPS = 12
MAX_STEPS_MESSAGE = "достигнут лимит шагов обработки задачи"


class Agent:
    def __init__(
        self,
        gateway: Gateway,
        store: Store,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        workspace: Workspace | None = None,
        shell: ShellExecutor | None = None,
        tools: ToolRegistry | None = None,
        max_steps: int = DEFAULT_MAX_STEPS,
    ):
        self._gateway = gateway
        self._store = store
        self._system_prompt = system_prompt
        self._workspace = workspace
        self._shell = shell
        self._tools = tools
        self._max_steps = max(1, max_steps)

    def _prepare_session(self) -> tuple[str, ToolRegistry]:
        registry = self._tools.copy() if self._tools is not None else ToolRegistry()
        prompt_parts = [self._system_prompt]

        if self._workspace is not None:
            workspace_context, seen_agents = self._workspace.root_context()
            if workspace_context:
                prompt_parts.append(workspace_context)
            register_fs_tools(registry, self._workspace, seen_agents)

        if self._shell is not None:
            register_shell_tools(registry, self._shell)

        return "\n\n".join(prompt_parts), registry

    async def handle(self, task: Task) -> Reply | None:
        if self._store.is_done(task.task_id):
            return None
        if not self._store.acquire(task.user_id):
            raise RetryLater(f"task {task.task_id}: user {task.user_id} is busy")
        try:
            system_prompt, registry = self._prepare_session()
            messages: list[dict] = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": task.text},
            ]
            schemas = registry.schemas() or None

            answer = ""
            for step in range(self._max_steps):
                response = await self._gateway.chat(messages, tools=schemas)
                if not response.tool_calls:
                    answer = response.content
                    break
                messages.append(response.to_message())
                for call in response.tool_calls:
                    log.info("task %s step %d tool %s", task.task_id, step + 1, call.name)
                    result = await registry.execute(call.name, call.arguments)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "content": result,
                        }
                    )
            else:
                final = await self._gateway.chat(messages, tools=None)
                answer = final.content or MAX_STEPS_MESSAGE

            reply = Reply.answer(task, answer or "модель вернула пустой ответ")
            self._store.mark_done(task.task_id)
            return reply
        finally:
            self._store.release(task.user_id)
