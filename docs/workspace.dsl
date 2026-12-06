workspace "Персональный ИИ-ассистент" "Ядро личного ИИ-ассистента и harness: интерфейсы, очередь задач, LLM-шлюз, память, песочница, наблюдаемость" {

    !identifiers hierarchical

    model {
        !impliedRelationships true

        user = person "Пользователь" "Общается с ассистентом через Telegram или веб-интерфейс"

        telegram = softwareSystem "Telegram" "Мессенджер и Bot API" "Внешняя система"
        llmProvider = softwareSystem "LLM-провайдер" "Облачные модели чата и эмбеддингов (например, OpenRouter, OpenAI)" "Внешняя система"
        tavily = softwareSystem "Tavily" "Облачный MCP-сервер веб-поиска" "Внешняя система"
        github = softwareSystem "GitHub" "REST API: issues и pull requests публичных репозиториев" "Внешняя система"
        ical = softwareSystem "Внешний календарь" "iCal-лента событий" "Внешняя система"

        assistant = softwareSystem "Персональный ИИ-ассистент" "Принимает задачи пользователя, выполняет их агентом с инструментами и возвращает ответы" {

            bot = container "Telegram-бот" "Принимает сообщения из личных чатов, публикует задачи, доставляет ответы и напоминания" "Java, Spring Boot"
            webFrontend = container "web-frontend" "Веб-интерфейс чата с общей историей" "React, Vite"
            webBridge = container "web-bridge" "HTTP и WebSocket шлюз между вебом и очередью, приём телеметрии фронтенда" "Python, FastAPI"

            rabbit = container "RabbitMQ" "Очередь задач agent.tasks с DLQ, fanout replies и очереди replies.telegram, replies.web" "RabbitMQ" "Очередь"

            core = container "agent-core" "Ядро агента: обработка задач, цикл вызова инструментов, контекст и память" "Python 3.12, asyncio" {

                main = component "Сборка и запуск" "Читает конфигурацию, собирает компоненты, подключает MCP-серверы, управляет жизненным циклом" "main.py"
                bus = component "Шина задач" "Потребляет agent.tasks и DLQ, публикует ответы в replies, повторы до 3 попыток, продолжение traceparent" "aio-pika, bus.py"
                agent = component "Цикл агента" "Идемпотентность по task_id, сборка контекста, цикл вызова модели и инструментов до 12 шагов" "agent.py"
                userLocks = component "Блокировки пользователей" "Одна задача пользователя за раз, иначе откладывание через RetryLater" "store.py"
                instructions = component "Инструкции и навыки" "Иерархия AGENTS.md и каталог навыков SKILL.md для системного промпта" "standards.py"
                history = component "История диалога" "Сообщения и саммари по пользователям, сохранение хода с защитой от дублей" "postgres_store.py, history.py"
                compaction = component "Компакция контекста" "Подсчёт токенов и сжатие старых ходов в саммари при превышении бюджета" "compaction.py"
                memory = component "Долговременная память" "Инструменты save_memory и search_memory, векторный поиск" "memory.py, embedding.py"
                tools = component "Реестр инструментов" "Схемы инструментов для модели и выполнение вызовов с обработкой ошибок" "tools.py"
                fsTools = component "Файловые инструменты" "Чтение и запись файлов в рабочей папке с ограничением путей" "fs.py"
                shellTools = component "Клиент песочницы" "Выполнение команд оболочки через HTTP с токеном и передачей traceparent" "sandbox.py, httpx"
                mcpClient = component "MCP-клиент" "Подключает MCP-серверы, регистрирует их инструменты, передаёт user_id и traceparent" "mcp.py, Streamable HTTP"
                gateway = component "Клиент LLM-шлюза" "Запросы чата, подсчёта токенов и эмбеддингов в LiteLLM, передача user для учёта расхода" "llm.py, httpx"
                telemetry = component "Телеметрия" "JSON-логи, спаны OpenTelemetry, экспорт OTLP, логирование исходящих HTTP-вызовов" "telemetry.py, http_logging.py, trace.py"
            }

            mcpServer = container "mcp-server" "Локальный MCP-сервер: внешний календарь, GitHub, напоминания по расписанию" "Python, MCP"
            sandbox = container "sandbox-runner" "Изолированное выполнение команд: сеть без выхода наружу, лимиты ресурсов, seccomp" "Python, Docker"
            litellm = container "LiteLLM" "LLM-шлюз: маршрутизация моделей, учёт токенов и стоимости, бюджеты" "LiteLLM Proxy"
            postgres = container "PostgreSQL" "Базы agent_core, litellm и mcp_server, расширение pgvector" "PostgreSQL 16" "База данных"

            collector = container "OTel Collector" "Приём телеметрии по OTLP и маршрутизация трейсов и логов" "OpenTelemetry Collector"
            jaeger = container "Jaeger" "Хранение и просмотр трейсов" "Jaeger"
            loki = container "Loki" "Хранение логов" "Grafana Loki"
            grafana = container "Grafana" "Дашборды: мониторинг бота, логи и ошибки сервисов, расход LLM и бюджеты" "Grafana"
        }

        user -> telegram "Пишет сообщения"
        user -> assistant.webFrontend "Использует в браузере"

        assistant.bot -> telegram "Получает обновления и отправляет ответы" "HTTPS"
        assistant.webFrontend -> assistant.webBridge "Задачи, вход, телеметрия, ответы" "HTTP, WebSocket"
        assistant.webBridge -> assistant.rabbit "Публикует задачи, читает replies.web" "AMQP"
        assistant.bot -> assistant.rabbit "Публикует задачи, читает replies.telegram" "AMQP"
        assistant.core -> assistant.rabbit "Читает agent.tasks, публикует replies" "AMQP"
        assistant.mcpServer -> assistant.rabbit "Публикует напоминания в replies" "AMQP"

        assistant.core -> assistant.litellm "Чат, подсчёт токенов, эмбеддинги" "HTTP"
        assistant.core -> assistant.postgres "История, саммари, память" "SQL"
        assistant.core -> assistant.mcpServer "Вызов инструментов" "MCP, HTTP"
        assistant.core -> assistant.sandbox "Выполнение команд" "HTTP"
        assistant.core -> tavily "Веб-поиск" "MCP, HTTPS"

        assistant.mcpServer -> assistant.postgres "Хранит напоминания" "SQL"
        assistant.mcpServer -> github "Читает issues и pull requests" "HTTPS"
        assistant.mcpServer -> ical "Читает события" "HTTPS"

        assistant.litellm -> assistant.postgres "Учёт расхода и бюджетов" "SQL"
        assistant.litellm -> llmProvider "Запросы моделей" "HTTPS"

        assistant.bot -> assistant.collector "Трейсы и логи" "OTLP"
        assistant.webBridge -> assistant.collector "Трейсы и логи" "OTLP"
        assistant.core -> assistant.collector "Трейсы и логи" "OTLP"
        assistant.mcpServer -> assistant.collector "Трейсы и логи" "OTLP"
        assistant.collector -> assistant.jaeger "Трейсы" "OTLP"
        assistant.collector -> assistant.loki "Логи" "OTLP"
        assistant.grafana -> assistant.loki "Запросы логов" "LogQL"
        assistant.grafana -> assistant.jaeger "Запросы трейсов" "HTTP"
        assistant.grafana -> assistant.postgres "Читает расход LiteLLM (роль только на чтение)" "SQL"

        assistant.rabbit -> assistant.core.bus "Доставляет задачи" "AMQP"
        assistant.core.bus -> assistant.rabbit "Публикует ответы" "AMQP"
        assistant.core.main -> assistant.core.bus "Запускает потребление задач"
        assistant.core.main -> assistant.core.mcpClient "Регистрирует MCP-серверы"
        assistant.core.bus -> assistant.core.agent "Передаёт задачу"
        assistant.core.agent -> assistant.core.userLocks "Занимает и освобождает пользователя"
        assistant.core.agent -> assistant.core.instructions "Получает инструкции и навыки"
        assistant.core.agent -> assistant.core.history "Читает контекст, сохраняет ход"
        assistant.core.agent -> assistant.core.compaction "Сжимает контекст при превышении бюджета"
        assistant.core.agent -> assistant.core.gateway "Запрашивает ответ модели"
        assistant.core.agent -> assistant.core.tools "Выполняет вызовы инструментов"
        assistant.core.compaction -> assistant.core.gateway "Считает токены, просит саммари"
        assistant.core.compaction -> assistant.core.history "Читает и сохраняет саммари"
        assistant.core.tools -> assistant.core.fsTools "Файловые инструменты"
        assistant.core.tools -> assistant.core.shellTools "Инструменты оболочки"
        assistant.core.tools -> assistant.core.memory "Инструменты памяти"
        assistant.core.tools -> assistant.core.mcpClient "MCP-инструменты"
        assistant.core.memory -> assistant.core.gateway "Получает эмбеддинги"
        assistant.core.history -> assistant.postgres "Читает и пишет" "SQL"
        assistant.core.memory -> assistant.postgres "Векторный поиск" "SQL, pgvector"
        assistant.core.gateway -> assistant.litellm "Запросы" "HTTP"
        assistant.core.shellTools -> assistant.sandbox "Команды" "HTTP"
        assistant.core.mcpClient -> assistant.mcpServer "Вызовы" "MCP, HTTP"
        assistant.core.mcpClient -> tavily "Поиск" "MCP, HTTPS"
        assistant.core.bus -> assistant.core.telemetry "Спан обработки задачи"
        assistant.core.agent -> assistant.core.telemetry "Спан агента"
        assistant.core.telemetry -> assistant.collector "Трейсы и логи" "OTLP"
    }

    views {
        systemContext assistant "C1_Context" "C1. Система и её окружение" {
            include *
            autoLayout lr
        }

        container assistant "C2_Containers" "C2. Сервисы, очередь, базы данных и наблюдаемость" {
            include *
            autoLayout lr
        }

        component assistant.core "C3_agent-core" "C3. Компоненты ядра агента" {
            include *
            autoLayout lr
        }

        styles {
            element "Person" {
                shape Person
                background #08427b
                color #ffffff
            }
            element "Software System" {
                background #1168bd
                color #ffffff
            }
            element "Внешняя система" {
                background #8c8c8c
                color #ffffff
            }
            element "Container" {
                background #438dd5
                color #ffffff
            }
            element "Component" {
                background #85bbf0
                color #000000
            }
            element "База данных" {
                shape Cylinder
            }
            element "Очередь" {
                shape Pipe
            }
        }
    }
}
