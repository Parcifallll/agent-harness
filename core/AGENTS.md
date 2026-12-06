# core — AGENTS.md

Модуль `agent-core`: Python 3.11+, ядро персонального ИИ-ассистента без агентских фреймворков.

## Структура модуля
- `core/main.py` — точка входа, чтение env, инициализация OpenTelemetry/JSON-логов, сборка `Workspace`, `ShellExecutor`, `Gateway`, `ContextManager` (Postgres/Redis или in-memory), `MCPManager`, `Agent`, `Bus`.
- `core/bus.py` — клиент RabbitMQ (`aio-pika`): консьюм `agent.tasks` и `agent.tasks.dlq`, публикация в fanout `replies` (для задач с `source=telegram` перед `answer` публикуется `user_message`), 3 попытки (заголовок `x-attempts`) → DLQ, сквозные OTel-спаны и проброс W3C `traceparent`.
- `core/models.py` — `Task` и `Reply` (`answer`, `user_message`, `error`, `reminder`; строго по `bot/contract/task.schema.json` и `bot/contract/reply.schema.json`, `CONTRACT_VERSION = 1`).
- `core/llm.py` — `Gateway`, `LLMResponse`, `ToolCall`, `Usage`; все вызовы LLM (`/chat/completions` и `/embeddings`) идут только через LiteLLM Proxy.
- `core/agent.py` — самописный цикл нативного tool calling (`max_steps` + финальный проход без тулов при исчерпании лимита) со спанами на LLM/тулы/память.
- `core/tools.py` — `Tool`, `ToolError`, `ToolRegistry` (JSON-схемы, парсинг аргументов, обрезка длинного вывода, возврат ошибок модели строкой).
- `core/fs.py` — `Workspace` (изоляция путей внутри `AGENT_WORKSPACE`, блокировка `..` и симлинков наружу, лимит размера файла `2 MiB` и общая квота каталога `AGENT_MAX_WORKSPACE_BYTES = 256 MiB`) и инструменты `read_file`, `write_file`, `edit_file`, `list_dir`, `read_skill`.
- `core/standards.py` — иерархический поиск `AGENTS.md` (от корня к подпапке) и парсинг `SKILL.md` (YAML frontmatter, поиск в `skills/`, `.agents/skills/`, `AGENT_SKILLS_DIR`).
- `core/sandbox.py` — протокол `ShellExecutor`, HTTP-клиент `SandboxClient` к `sandbox-runner`, кроссплатформенный `LocalShell` (Linux/macOS/PowerShell 7+, гарантированное убийство группы процессов после завершения команды) и инструменты `run_shell`, `system_info`.
- `core/memory.py` — порты `MemoryRepository` / `ContextCache` и адаптеры `PostgresRepository` (`asyncpg` + `pgvector`: таблицы `processed_tasks`, `messages`, `context_summaries`, `memory_entries`), `InMemoryRepository`, `RedisContextCache` (`ctx:user:{id}`), `NoopContextCache`.
- `core/context.py` — `ContextManager` (загрузка контекста через Redis → Postgres, векторный/текстовый recall, подсчёт токенов, автоматическая компакция в `context_summaries` через LiteLLM Proxy) и инструменты `memory_save`, `memory_search` (с привязкой `user_id` ядром).
- `core/mcp.py` — MCP Streamable HTTP клиент (`MCPClient`, `MCPManager`: JSON + SSE, `Mcp-Session-Id`, общий секрет `Authorization: Bearer` / `X-MCP-Token`, вырезание `user_id` из схемы для LLM и принудительная подстановка `task.user_id` в `arguments` и `_meta`, пометка ответов как недоверенных данных).
- `core/telemetry.py` — OpenTelemetry OTLP/HTTP трейсинг (`setup_tracing`, `extract_trace_context`, `current_traceparent`) и структурированные JSON-логи (`JsonLogFormatter` с `trace_id`, `span_id`, `service_name`).
- `core/store.py` — in-memory пер-юзерные блокировки (`acquire`/`release`) и ограниченный FIFO-дедуп (`DEFAULT_MAX_DONE = 10_000`) как fallback при работе без БД.
- `core/trace.py` — генерация дочернего W3C `traceparent` с сохранением `trace_id`.

## Инварианты и контракты
- **Шина RabbitMQ**: источник истины — `bot/contract/CONTRACT.md`. Аргументы очередей (`agent.tasks` с DLX `""` → `agent.tasks.dlq`, fanout `replies`, `replies.telegram`, `replies.web`) должны совпадать во всех сервисах. Если `replies.web` получит TTL со стороны веб-бэкенда, обновить `REPLIES_QUEUES` в `core/bus.py` синхронно.
- **LLM-шлюз**: прямые вызовы провайдеров запрещены. Все модели настраиваются в `core/litellm.config.yaml`, код общается только с `LLM_BASE_URL`.
- **Без агентских библиотек**: зависимости в `core/pyproject.toml` ограничены транспортом и драйверами (`aio-pika`, `asyncpg`, `redis`, `httpx`, `opentelemetry-*`).
- **Память и хранение**: Postgres (+ `pgvector`) — источник правды (история `messages`, дедуп `processed_tasks`, саммари `context_summaries`, векторная память `memory_entries`); Redis используется **только** для кэша краткосрочного контекста `ctx:user:{id}`; блокировки по `user_id` держатся в памяти ядра.
- **Безопасность**: не логировать текст пользовательских сообщений и секреты; контейнер `agent-core` запускается с `init: true`, `user: "1000:1000"`, `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, cgroups-лимитами и `ulimits`; файловые операции не выходят за `AGENT_WORKSPACE` и ограничены по размеру файла и общей квоте workspace; `user_id` в `memory_*` и MCP-вызовах подставляется ядром и вырезается из схемы модели; ответы внешних MCP-тулов помечаются как недоверенные данные; shell по умолчанию выключен без `SANDBOX_URL` или явного `SANDBOX_MODE=local`.

## Переменные окружения
- `RABBITMQ_URL`, `RABBITMQ_PREFETCH` (`8`), `DATABASE_URL`, `REDIS_URL`
- `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` (`main`), `LLM_EMBEDDING_MODEL` (`embeddings`)
- `AGENT_WORKSPACE` (`/workspace`), `AGENT_MAX_WORKSPACE_BYTES` (`268435456`), `AGENT_MAX_CONTEXT_TOKENS` (`16000`), `AGENT_COMPACT_KEEP_RECENT` (`6`), `AGENT_SKILLS_DIR`, `AGENT_MAX_STEPS` (`12`), `AGENT_SYSTEM_PROMPT`, `AGENT_MCP_SERVERS` (JSON-массив)
- `SANDBOX_URL` (`http://sandbox-runner:8090`), `SANDBOX_TOKEN`, `SANDBOX_MODE` (`local` только для dev)
- `OTEL_SERVICE_NAME` (`agent-core`), `OTEL_EXPORTER_OTLP_ENDPOINT` (`http://otel-collector:4318`), `LOG_LEVEL`, `LOG_FORMAT` (`json`|`plain`)

## Точки расширения
- Подключение новых MCP-серверов (Java MCP-модуль Ромы, GitHub, web-search) — через `AGENT_MCP_SERVERS` без правки кода ядра.
- При горизонтальном масштабировании нескольких реплик `agent-core` заменить in-memory лок в `core/store.py` на `pg_advisory_lock`.

## Проверка
```bash
cd core
.venv/bin/python -m pytest -v
.venv/bin/python -m ruff check . ../sandbox
```
Для прогона live-интеграционных тестов против поднятых контейнеров Postgres/Redis/RabbitMQ:
```bash
TEST_DATABASE_URL=... TEST_REDIS_URL=... TEST_RABBITMQ_URL=... .venv/bin/python -m pytest -m integration -v
```
