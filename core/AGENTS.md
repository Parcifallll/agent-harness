# core — AGENTS.md

Модуль `agent-core`: Python 3.11+, ядро персонального ИИ-ассистента без агентских фреймворков.

## Структура модуля
- `core/main.py` — точка входа, чтение env, сборка `Workspace`, `ShellExecutor`, `Gateway`, `Agent`, `Bus`.
- `core/bus.py` — клиент RabbitMQ (`aio-pika`): консьюм `agent.tasks` и `agent.tasks.dlq`, публикация в fanout `replies`, 3 попытки (заголовок `x-attempts`) → DLQ, проброс W3C `traceparent`.
- `core/models.py` — `Task` и `Reply` (строго по `bot/contract/task.schema.json` и `bot/contract/reply.schema.json`, `CONTRACT_VERSION = 1`).
- `core/llm.py` — `Gateway`, `LLMResponse`, `ToolCall`, `Usage`; все вызовы LLM идут только через LiteLLM Proxy (`/chat/completions`).
- `core/agent.py` — самописный цикл нативного tool calling (`max_steps` + финальный проход без тулов при исчерпании лимита).
- `core/tools.py` — `Tool`, `ToolError`, `ToolRegistry` (JSON-схемы, парсинг аргументов, обрезка длинного вывода, возврат ошибок модели строкой).
- `core/fs.py` — `Workspace` (изоляция путей внутри `AGENT_WORKSPACE`, блокировка `..` и симлинков наружу) и инструменты `read_file`, `write_file`, `edit_file`, `list_dir`, `read_skill`.
- `core/standards.py` — иерархический поиск `AGENTS.md` (от корня к подпапке) и парсинг `SKILL.md` (YAML frontmatter, поиск в `skills/`, `.agents/skills/`, `AGENT_SKILLS_DIR`).
- `core/sandbox.py` — протокол `ShellExecutor`, HTTP-клиент `SandboxClient` к `sandbox-runner`, кроссплатформенный `LocalShell` (Linux/macOS/PowerShell 7+) и инструменты `run_shell`, `system_info`.
- `core/store.py` — in-memory дедуп по `task_id` и лок по `user_id` (интерфейс под замену на Redis в M4).
- `core/trace.py` — генерация дочернего W3C `traceparent` с сохранением `trace_id`.

## Инварианты и контракты
- **Шина RabbitMQ**: источник истины — `bot/contract/CONTRACT.md`. Аргументы очередей (`agent.tasks` с DLX `""` → `agent.tasks.dlq`, fanout `replies`, `replies.telegram`, `replies.web`) должны совпадать во всех сервисах. Если `replies.web` получит TTL со стороны веб-бэкенда, обновить `REPLIES_QUEUES` в `core/bus.py` синхронно.
- **LLM-шлюз**: прямые вызовы провайдеров запрещены. Все модели настраиваются в `core/litellm.config.yaml`, код общается только с `LLM_BASE_URL`.
- **Без агентских библиотек**: зависимости в `core/pyproject.toml` ограничены транспортом (`aio-pika`, `httpx`, позже клиенты БД/Redis/OTel).
- **Безопасность**: не логировать текст пользовательских сообщений и секреты; файловые операции не должны выходить за `AGENT_WORKSPACE`; shell по умолчанию выключен без `SANDBOX_URL` или явного `SANDBOX_MODE=local`.

## Переменные окружения
- `RABBITMQ_URL`, `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` (по умолчанию `main`)
- `AGENT_WORKSPACE` (в Docker `/workspace`), `AGENT_SKILLS_DIR`, `AGENT_MAX_STEPS` (`12`), `AGENT_SYSTEM_PROMPT`, `LOG_LEVEL`
- `SANDBOX_URL` (в Docker `http://sandbox-runner:8090`), `SANDBOX_TOKEN`, `SANDBOX_MODE` (`local` только для dev)

## Точки расширения (M4–M5)
- **M4 (память и compaction)**: заменить `Store` на Redis (`lock:user:{id}`, `task:done:{id}`, `ctx:user:{id}`), добавить Postgres + `pgvector` для долгой памяти и compaction в `agent.py`.
- **M5 (MCP, скиллы, наблюдаемость)**: регистрировать новые тулы через `ToolRegistry` в `agent.py`/`main.py`; подключить OTel SDK поверх `traceparent`.

## Проверка
```bash
cd core
.venv/bin/python -m pytest -v
.venv/bin/python -m ruff check . ../sandbox
```
