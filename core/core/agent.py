import logging

from .context import ContextManager, register_memory_tools
from .errors import RetryLater
from .fs import Workspace, register_fs_tools
from .llm import Gateway
from .mcp import MCPManager
from .models import Reply, Task
from .sandbox import ShellExecutor, register_shell_tools
from .store import Store
from .telemetry import get_tracer
from .tools import ToolRegistry

log = logging.getLogger("agent")
tracer = get_tracer("agent")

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
        memory: ContextManager | None = None,
        mcp: MCPManager | None = None,
        max_steps: int = DEFAULT_MAX_STEPS,
    ):
        self._gateway = gateway
        self._store = store
        self._system_prompt = system_prompt
        self._workspace = workspace
        self._shell = shell
        self._tools = tools
        self._memory = memory
        self._mcp = mcp
        self._max_steps = max(1, max_steps)

    def _prepare_session(self, user_id: int) -> tuple[str, ToolRegistry]:
        registry = self._tools.copy() if self._tools is not None else ToolRegistry()
        prompt_parts = [self._system_prompt]

        if self._workspace is not None:
            workspace_context, seen_agents = self._workspace.root_context()
            if workspace_context:
                prompt_parts.append(workspace_context)
            register_fs_tools(registry, self._workspace, seen_agents)

        if self._shell is not None:
            register_shell_tools(registry, self._shell)

        if self._memory is not None:
            register_memory_tools(registry, self._memory, user_id)

        if self._mcp is not None:
            self._mcp.register_tools(registry, user_id)

        return "\n\n".join(prompt_parts), registry

    async def _is_done(self, task_id: str) -> bool:
        if self._memory is not None:
            return await self._memory.is_task_done(task_id)
        return self._store.is_done(task_id)

    async def _mark_done(self, task: Task) -> None:
        if self._memory is not None:
            await self._memory.mark_task_done(task.task_id, task.user_id)
        self._store.mark_done(task.task_id)

    async def handle(self, task: Task) -> Reply | None:
        if await self._is_done(task.task_id):
            return None
        if not self._store.acquire(task.user_id):
            raise RetryLater(f"task {task.task_id}: user {task.user_id} is busy")
        try:
            system_prompt, registry = self._prepare_session(task.user_id)
            if self._memory is not None:
                user_ctx = await self._memory.load_context(task.user_id)
                memories = await self._memory.recall_memories(task.user_id, task.text)
                messages = self._memory.build_messages(
                    system_prompt, user_ctx, task.text, memories
                )
            else:
                messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": task.text},
                ]
            schemas = registry.schemas() or None

            answer = ""
            max_prompt_tokens = 0
            for step in range(self._max_steps):
                with tracer.start_as_current_span("agent.llm.chat") as span:
                    span.set_attribute("llm.step", step + 1)
                    response = await self._gateway.chat(messages, tools=schemas)
                    if response.usage is not None:
                        span.set_attribute("llm.prompt_tokens", response.usage.prompt_tokens)
                        span.set_attribute(
                            "llm.completion_tokens", response.usage.completion_tokens
                        )
                        max_prompt_tokens = max(max_prompt_tokens, response.usage.prompt_tokens)
                    span.set_attribute("llm.tool_calls", len(response.tool_calls))

                if not response.tool_calls:
                    answer = response.content
                    break
                messages.append(response.to_message())
                for call in response.tool_calls:
                    log.info("task %s step %d tool %s", task.task_id, step + 1, call.name)
                    with tracer.start_as_current_span("agent.tool") as tool_span:
                        tool_span.set_attribute("tool.name", call.name)
                        result = await registry.execute(call.name, call.arguments)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "content": result,
                        }
                    )
            else:
                with tracer.start_as_current_span("agent.llm.final"):
                    final = await self._gateway.chat(messages, tools=None)
                if final.usage is not None:
                    max_prompt_tokens = max(max_prompt_tokens, final.usage.prompt_tokens)
                answer = final.content or MAX_STEPS_MESSAGE

            final_text = answer or "модель вернула пустой ответ"
            if self._memory is not None:
                with tracer.start_as_current_span("agent.memory.persist"):
                    await self._memory.record_turn_and_compact(
                        task,
                        final_text,
                        observed_prompt_tokens=max_prompt_tokens,
                    )

            reply = Reply.answer(task, final_text)
            await self._mark_done(task)
            return reply
        finally:
            self._store.release(task.user_id)
