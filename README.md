# Персональный ИИ-ассистент

Персональный ИИ-ассистент с общей памятью и двумя интерфейсами: Telegram-бот и веб-чат. Сообщения пользователя попадают в очередь задач, ядро агента обрабатывает их через LLM-шлюз с набором инструментов и возвращает ответ в тот же канал.

Что умеет:
- общаться из Telegram и из веба, история и память общие;
- помнить важное между диалогами (долговременная память с векторным поиском);
- искать в интернете, читать внешний календарь и публичные репозитории GitHub, ставить напоминания;
- работать с файлами и выполнять команды в изолированной песочнице;
- показывать логи, трассировку и расход токенов в Grafana.

## Архитектура

### C1. Контекст
![C1 Контекст](docs/C1_Context.png)

### C2. Контейнеры
![C2 Контейнеры](docs/C2_Containers.png)

### C3. Компоненты agent-core
![C3 agent-core](docs/C3_agent-core.png)

## Быстрый старт

Требуется Docker с Compose.

1. Создайте файл окружения: `cp .env.example .env`
2. Заполните `.env` по таблице ниже.
3. Запустите: `docker compose up -d --build`

| Переменная | Обязательна | Где взять |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | да | @BotFather, команда `/newbot` |
| `VITE_BOT_USERNAME` | да | имя бота без `@` |
| `OPENROUTER_API_KEY` | да | https://openrouter.ai/keys (модели чата и эмбеддингов по умолчанию) |
| `OPENAI_API_KEY` | нет | https://platform.openai.com/api-keys (только модель `main`) |
| `TAVILY_API_KEY` | нет | https://app.tavily.com (без него нет веб-поиска) |
| `CORE_CHAT_MODEL`, `CORE_EMBEDDING_MODEL` | да | оставить значения из `.env.example` |
| `RABBITMQ_USER` | да | оставить `agent` |
| `RABBITMQ_PASSWORD` | да | придумать, например `openssl rand -hex 16` |
| `LITELLM_MASTER_KEY` | да | любой, в формате `sk-...`, например `echo "sk-$(openssl rand -hex 16)"` |
| `SANDBOX_TOKEN` | да | `openssl rand -hex 16` |
| `POSTGRES_PASSWORD`, `CORE_POSTGRES_PASSWORD`, `LITELLM_POSTGRES_PASSWORD`, `MCP_POSTGRES_PASSWORD`, `GRAFANA_POSTGRES_PASSWORD` | да | придумать, `openssl rand -hex 16` |
| `MCP_ICS_URL` | нет | ссылка на календарь в формате ics |
| `MCP_ICS_TIMEZONE`, `MCP_SCHEDULER_TIMEZONE` | нет | часовой пояс, по умолчанию `UTC` |
| `MCP_SERVER_URL` | нет | оставить как в `.env.example` |

Пароли лучше генерировать через `openssl rand -hex 16`: спецсимволы ломают адреса подключения к базам. Роли и базы Postgres создаются только на пустом томе, после смены паролей выполните `docker compose down -v` и запустите заново.

## Сервисы и адреса

| Сервис | Адрес | Доступ |
|---|---|---|
| Веб-интерфейс | http://localhost:5173 | с хоста |
| Grafana (дашборды) | http://localhost:3000 | с хоста |
| Jaeger (трейсы) | http://localhost:16686 | с хоста |
| RabbitMQ UI | http://localhost:15672 | с хоста, логин и пароль из `.env` |
| PostgreSQL | localhost:5432 | с хоста, базы `agent_core`, `litellm`, `mcp_server` |
| Telegram-бот | в Telegram | порта нет |
| web-bridge | http://web-bridge:8000 | внутри сети Docker |
| LiteLLM | http://litellm:4000 | внутри сети Docker |
| MCP-сервер | http://mcp-server:8080 | внутри сети Docker |
| Песочница | http://sandbox-runner:8090 | внутри сети Docker |
| OTel Collector | http://otel-collector:4318 | внутри сети Docker |
| Loki | http://loki:3100 | внутри сети Docker |

Порты на хосте открыты только на `127.0.0.1`.

## Как это работает

### Сообщение из Telegram

```mermaid
sequenceDiagram
    actor U as Пользователь
    participant TG as Telegram
    participant B as Telegram-бот
    participant Q as RabbitMQ
    participant C as agent-core
    participant L as LiteLLM
    participant W as web-bridge
    participant F as web-frontend

    U->>TG: Сообщение
    TG->>B: Обновление
    B->>Q: Задача в agent.tasks (source=telegram)
    Q->>C: Задача
    loop до 12 шагов
        C->>L: Запрос модели с инструментами
        L-->>C: Ответ или вызов инструмента
    end
    C->>Q: user_message и answer в replies (fanout)
    Q->>B: replies.telegram
    B->>TG: Ответ
    TG->>U: Ответ
    Q->>W: replies.web
    W->>F: WebSocket: вопрос и ответ
```

Бот игнорирует `user_message`, вопрос уже есть в чате. Веб показывает вопрос и ответ, поэтому переписка из Telegram видна и в вебе.

### Сообщение из веба

```mermaid
sequenceDiagram
    actor U as Пользователь
    participant F as web-frontend
    participant W as web-bridge
    participant Q as RabbitMQ
    participant C as agent-core
    participant L as LiteLLM
    participant B as Telegram-бот

    U->>F: Сообщение
    F->>W: POST /api/tasks
    W->>Q: Задача в agent.tasks (source=web)
    Q->>C: Задача
    loop до 12 шагов
        C->>L: Запрос модели с инструментами
        L-->>C: Ответ или вызов инструмента
    end
    C->>Q: answer (origin=web) в replies (fanout)
    Q->>W: replies.web
    W->>F: WebSocket: ответ
    F->>U: Ответ
    Q-->>B: replies.telegram, ответ с origin=web отбрасывается
```

Ядро не создаёт `user_message` для веба, вопрос веб показывает сам. В Telegram такая переписка не попадает.

Напоминания приходят в оба канала. При ошибке задача повторяется три раза, затем попадает в DLQ и пользователь получает сообщение об ошибке в том канале, откуда писал.

## Инструменты агента

| Группа | Инструменты |
|---|---|
| Файлы рабочей папки | `read_file`, `write_file`, `edit_file`, `list_dir`, `read_skill` |
| Оболочка в песочнице | `run_shell`, `system_info` |
| Долговременная память | `save_memory`, `search_memory` |
| Веб-поиск (Tavily) | `tavily_search` |
| Внешний календарь | `list_external_events` |
| GitHub, публичные репозитории | `get_issue`, `list_issues`, `get_pull_request`, `list_pull_requests` |
| Напоминания | `get_current_time`, `create_reminder`, `list_reminders`, `cancel_reminder` |

Инструменты MCP-сервера и Tavily подключаются в ядре с префиксом `mcp_`.

## Документация

- Диаграммы: [C1](docs/C1_Context.png), [C2](docs/C2_Containers.png), [C3](docs/C3_agent-core.png), исходник [workspace.dsl](docs/workspace.dsl)
- Техническое задание: [docs/task.md](docs/task.md)
- Контракт сообщений: [bot/contract/CONTRACT.md](bot/contract/CONTRACT.md)
- Ядро: [core/AGENTS.md](core/AGENTS.md)
- MCP-сервер: [mcp_server/AGENTS.md](mcp_server/AGENTS.md)
- Песочница: [sandbox/AGENTS.md](sandbox/AGENTS.md)
- Telegram-бот: [bot/README.md](bot/README.md)
- Контекст проекта для ИИ-агента: [AGENT.md](AGENT.md)

## Разработка и безопасность

### Тесты:
Каждая ключевая функциональность покрыта модульным и интеграционным тестами.
- ядро и MCP-сервер: `python -m pytest` в каталогах `core` и `mcp_server`;
- бот: `mvn test` (нужен запущенный Docker);
- веб-интерфейс: `npm test` в каталоге `web-frontend`.

Вход в веб-интерфейс работает по `user_id` без проверки подписи Telegram (режим разработки), наружу в таком виде не публиковать. Файл `.env` с секретами в репозиторий не коммитить.

### Безопасность

sandbox-runner запускается изолированно в контейнере:

* Все команды агента выполняются только в песочнице, ядро и бот сами ничего не запускают.
* Своя сеть sandbox с internal: true: нет выхода в интернет и нет доступа к backend. Порты наружу не публикуются.
* Namespaces стандартные для Docker: PID, network, mount, UTS, IPC (и cgroup). User namespace не включён, вместо него процесс работает от непривилегированного пользователя 1000:1000. Создать новые namespaces изнутри нельзя: seccomp запрещает unshare, setns, clone с флагами namespaces, а также ptrace, mount, bpf, io_uring.
* Права: cap_drop: ALL, no-new-privileges, корневая ФС только для чтения, /tmp в tmpfs с noexec, рабочий том /workspace единственный записываемый.
* Лимиты: pids_limit: 64, память 512 МБ, 1 CPU, размер файла 50 МБ, 256 дескрипторов, без core-дампов, не более 4 команд одновременно, таймаут до 60 секунд.

Бот и остальные сервисы

* Токен бота не попадает в логи и трейсы, текст сообщений не логируется.
* AMQP-порт наружу не публикуется, остальные порты слушают только 127.0.0.1.
* Секреты только в .env (в .gitignore), значений по умолчанию нет.
* Файловые инструменты работают только внутри рабочей папки, пути за её пределами отклоняются.
* mcp-server запущен с read_only, cap_drop: ALL, no-new-privileges и лимитами ресурсов.
* Отдельные роли Postgres на каждую БД, Grafana читает расход через роль только на чтение.