# sandbox-runner

Изолированный контейнер для выполнения shell-команд и кода из `agent-core`.

## Изоляция

- Подключён только к внутренней Docker-сети `sandbox` (`internal: true`): нет
  доступа ни в интернет, ни в сеть `backend` (RabbitMQ, LiteLLM, БД, ключи).
- Работает от непривилегированного пользователя `sandbox` (UID 1000).
- `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, `read_only: true`,
  `tmpfs` на `/tmp` (`noexec,nosuid,nodev`), cgroups-лимиты (`pids_limit`,
  `mem_limit`, `cpus`).
- В дочерний процесс передаётся очищенное окружение (`PATH`, `HOME`, `LANG`,
  `TERM`), без `SANDBOX_TOKEN` и системных секретов.
- Каждая команда запускается в отдельной группе процессов (`start_new_session`)
  и принудительно завершается по таймауту через `SIGKILL` всей группе.
- Рабочий каталог ограничен `/workspace`, размер stdout/stderr ограничен 64 КБ.

## API

- `GET /health` — проверка готовности (`{"status": "ok"}`).
- `GET /info` — информация об ОС и оболочке контейнера.
- `POST /exec` — выполнить команду:
  `{"command": "ls -la", "cwd": ".", "timeout": 15}`
  → `{"exit_code": 0, "stdout": "...", "stderr": "...", "timed_out": false}`.
