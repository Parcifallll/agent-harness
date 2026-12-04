# agent-core

Ядро агента: берёт задачи из очереди `agent.tasks`, гоняет их через
LLM-шлюз в цикле с нативным tool calling и публикует ответы в exchange `replies`.
Написан на Python, без агентских библиотек.

## Что происходит с задачей

1. читаем сообщение из `agent.tasks`
2. если `task_id` уже отработан — пропускаем (дедуп)
3. берём лок на пользователя, занят — откладываем задачу обратно в очередь
4. подтягиваем инструкции из корневого `AGENTS.md` и каталог скиллов `SKILL.md`
5. крутим цикл вызовов модели через шлюз LiteLLM (мимо шлюза вызовов нет):
   если модель запрашивает инструменты (`read_file`, `write_file`, `edit_file`,
   `list_dir`, `read_skill`, `run_shell`, `system_info`), выполняем их и
   возвращаем результат обратно в контекст
6. публикуем итоговый ответ один раз в fanout exchange `replies` — бот и веб
   получают каждый свою копию (`replies.telegram`, `replies.web`)
7. снимаем лок, подтверждаем сообщение (ack)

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
| `LLM_BASE_URL` | `http://litellm:4000` | адрес LLM-шлюза |
| `LLM_API_KEY` | — | ключ шлюза (master key LiteLLM) |
| `LLM_MODEL` | `main` | имя модели из `litellm.config.yaml` |
| `AGENT_WORKSPACE` | `.` | корневой каталог для инструментов ФС |
| `AGENT_SKILLS_DIR` | — | дополнительные папки со скиллами (через `:`) |
| `AGENT_MAX_STEPS` | `12` | лимит итераций цикла tool calling |
| `SANDBOX_URL` | — | адрес `sandbox-runner` (в docker compose `http://sandbox-runner:8090`) |
| `SANDBOX_TOKEN` | — | токен авторизации для `sandbox-runner` |
| `SANDBOX_MODE` | — | `local` для локального запуска shell без контейнера (только для dev) |
| `AGENT_SYSTEM_PROMPT` | см. `core/agent.py` | системный промпт |
| `LOG_LEVEL` | `INFO` | уровень логов |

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
.venv/bin/python -m pytest
.venv/bin/python -m ruff check .
```

## Что дальше

- M4: context window, compaction, Redis для локов/дедупа/контекста, Postgres + pgvector для долгой памяти
- M5: MCP-серверы и скиллы (напоминания, GitHub, поиск, календари)

Сейчас дедуп и локи живут в памяти процесса (см. `core/store.py`), в M4
переедут в Redis без изменения остального кода: интерфейс `Store` тот же.
