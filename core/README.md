# agent-core

Ядро агента: берёт задачи из очереди `agent.tasks`, гоняет их через
LLM-шлюз в цикле с нативным tool calling и публикует ответы в exchange `replies`.
Написан на Python, без агентских библиотек.

## Что происходит с задачей

1. читаем сообщение из `agent.tasks`
2. если `task_id` уже отработан — пропускаем (дедуп)
3. берём лок на пользователя, занят — откладываем задачу обратно в очередь
4. загружаем краткосрочный контекст (`ctx:user:{id}` из Redis → при промахе из Postgres: саммари + последние сообщения), подтягиваем релевантные факты из долговременной векторной памяти (`pgvector`), инструкции из `AGENTS.md`, каталог скиллов `SKILL.md` и MCP-инструменты
5. крутим цикл вызовов модели через шлюз LiteLLM (мимо шлюза вызовов нет):
   если модель запрашивает инструменты (`read_file`, `write_file`, `edit_file`,
   `list_dir`, `read_skill`, `run_shell`, `system_info`, `memory_save`,
   `memory_search` и подключённые MCP-тулы), выполняем их и возвращаем результат обратно в контекст
6. сохраняем реплики в Postgres, при превышении `AGENT_MAX_CONTEXT_TOKENS` запускаем компакцию в таблицу `context_summaries`, обновляем кэш `ctx:user:{id}` в Redis
7. для задач с `source=telegram` публикуем `type=user_message`, затем публикуем итоговый ответ `type=answer` в fanout exchange `replies` — бот и веб получают каждый свою копию (`replies.telegram`, `replies.web`)
8. фиксируем `task_id` в `processed_tasks`, снимаем лок, подтверждаем сообщение (ack)

Если задача падает, ядро пробует её ещё два раза, после третьей неудачи
сообщение уходит в `agent.tasks.dlq` (dead-letter), а пользователю летит
`type=error`. Сквозной `traceparent` (W3C) прокидывается из задачи в ответ.

## Файловая система, `AGENTS.md` и `SKILL.md`

- Все файловые операции ограничены каталогом `AGENT_WORKSPACE` (выход за его
  пределы через `..` или симлинки блокируется).
- `list_dir` отдаёт иерархическое дерево каталога с ограничением глубины и
  фильтрацией служебных папок (`.git`, `.venv`, `__pycache__`, `node_modules`).
- `AGENTS.md`: корневой файл попадает в системный промпт на старте задачи;
  вложенные `AGENTS.md` подгружаются автоматически по цепочке от корня при
  обращении к файлам в соответствующей подпапке.
- `SKILL.md`: ищутся в `skills/*/SKILL.md`, `.agents/skills/*/SKILL.md` и
  дополнительных директориях из `AGENT_SKILLS_DIR`. В системный промпт идёт
  только компактный каталог (`name` + `description`), полный текст скилла
  подгружается по требованию через инструмент `read_skill`.

## Переменные окружения

| Переменная | По умолчанию | Что задаёт |
|---|---|---|
| `RABBITMQ_URL` | `amqp://agent:agent@rabbitmq:5672/%2F` | адрес RabbitMQ |
| `RABBITMQ_PREFETCH` | `8` | число параллельно обрабатываемых задач (для разных пользователей) |
| `DATABASE_URL` | — | DSN Postgres (`pgvector`); без него используется in-memory |
| `REDIS_URL` | — | адрес Redis для кэша `ctx:user:{id}` |
| `LLM_BASE_URL` | `http://litellm:4000` | адрес LLM-шлюза |
| `LLM_API_KEY` | — | ключ шлюза (master key LiteLLM) |
| `LLM_MODEL` | `main` | имя chat-модели из `litellm.config.yaml` |
| `LLM_EMBEDDING_MODEL` | — | имя модели эмбеддингов в `litellm.config.yaml` (в compose `embeddings`) |
| `AGENT_WORKSPACE` | `.` | корневой каталог для инструментов ФС |
| `AGENT_MAX_WORKSPACE_BYTES` | `268435456` | квота объёма каталога workspace (байт) |
| `AGENT_MAX_CONTEXT_TOKENS` | `16000` | порог компакции контекста в токенах |
| `AGENT_COMPACT_KEEP_RECENT` | `6` | сколько последних сообщений оставлять несжатыми |
| `AGENT_SKILLS_DIR` | — | дополнительные папки со скиллами (через `:`) |
| `AGENT_MAX_STEPS` | `12` | лимит итераций цикла tool calling |
| `AGENT_MCP_SERVERS` | `[]` | JSON-список MCP Streamable HTTP серверов (`name`, `url`, `token`) |
| `SANDBOX_URL` | — | адрес `sandbox-runner` (в docker compose `http://sandbox-runner:8090`) |
| `SANDBOX_TOKEN` | — | токен авторизации для `sandbox-runner` |
| `SANDBOX_MODE` | — | `local` для локального запуска shell без контейнера (только для dev) |
| `OTEL_SERVICE_NAME` | `agent-core` | имя сервиса в Jaeger/Loki |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | — | OTLP/HTTP endpoint `otel-collector` |
| `AGENT_SYSTEM_PROMPT` | см. `core/agent.py` | системный промпт |
| `LOG_LEVEL` | `INFO` | уровень логов |
| `LOG_FORMAT` | `json` | формат логов (`json` с `trace_id`/`span_id` или `plain`) |

## Запуск

Всё вместе с ботом и шлюзом:

```bash
cp .env.example .env  # заполнить ключи
docker compose up --build
```

Модель и провайдер настраиваются в `litellm.config.yaml`, код ядра при
смене модели не меняется.

## Тесты

```bash
cd core
uv venv .venv && uv pip install -e ".[dev]"
.venv/bin/python -m pytest -v
.venv/bin/python -m ruff check . ../sandbox
```

Сквозные HTTP E2E-тесты (`tests/test_integration.py`: реальные локальные HTTP-серверы LiteLLM, `sandbox/runner.py`, MCP Streamable HTTP и OTel) запускаются автоматически. Live-тесты против реальных Postgres (`pgvector`), Redis и RabbitMQ помечены `@pytest.mark.integration` и включаются через `TEST_DATABASE_URL`, `TEST_REDIS_URL`, `TEST_RABBITMQ_URL`.

## Память, MCP и наблюдаемость

- **Память (Postgres + pgvector + Redis)**: история чата (`messages`), таблица дедупа (`processed_tasks`), таблица саммари компакции (`context_summaries`) и долговременная векторная память (`memory_entries`) живут в Postgres. Redis кэширует только краткосрочный контекст `ctx:user:{id}`.
- **MCP-клиент**: подключает внешние Streamable HTTP серверы (Java MCP-модуль, GitHub, поиск) через `AGENT_MCP_SERVERS`; ядро вырезает `user_id` из схемы параметров модели и принудительно подставляет `task.user_id` в `arguments` и `_meta`.
- **Наблюдаемость**: сквозные OpenTelemetry спаны (`agent.task`, `agent.llm.chat`, `agent.tool`, `agent.memory.persist`) экспортируются в `otel-collector` → Jaeger, а структурированные JSON-логи содержат `trace_id` и `span_id` без пользовательских текстов и секретов.
