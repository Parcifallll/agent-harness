# sandbox — AGENTS.md

Модуль `sandbox-runner`: изолированный Docker-контейнер для выполнения shell-команд и кода по запросу `agent-core`. Без сторонних зависимостей (чистый Python stdlib).

## Файлы
- `sandbox/runner.py` — многопоточный HTTP-сервер (`GET /health`, `GET /info`, `POST /exec`) и `execute_command()`.
- `sandbox/Dockerfile` — `python:3.12-slim`, `bash`, `git`, непривилегированный пользователь `sandbox` (UID 1000), `/workspace` с владельцем `1000:1000`.

## HTTP-контракт
- Авторизация: если задан `SANDBOX_TOKEN`, для `/exec` и `/info` обязателен заголовок `X-Sandbox-Token` (сравнение через `hmac.compare_digest`). `/health` открыт для Docker healthcheck.
- `POST /exec`:
  - запрос: `{"command": "<str>", "cwd": ".", "timeout": 15}` (тело ≤ 64 КБ, `timeout` зажимается в `[0.5, 60.0]`);
  - ответ `200`: `{"exit_code": int, "stdout": str, "stderr": str, "timed_out": bool}` (stdout и stderr ограничены 64 КБ каждый при потоковом чтении).
- `GET /info`: `{"os", "release", "arch", "shell", "mode": "sandbox", "workspace"}`.

## Инварианты безопасности (не нарушать)
- **Не подключать `sandbox-runner` к сети `backend`** и не публиковать его порты наружу. Он живёт только в сети `sandbox` с `internal: true` (нет доступа к RabbitMQ, LiteLLM, БД и интернету).
- В `docker-compose.yaml` сохранять: `user: "1000:1000"`, `read_only: true`, `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, `tmpfs` с `noexec,nosuid,nodev`, `pids_limit`, `mem_limit`, `memswap_limit`, `cpus`.
- Не пробрасывать `SANDBOX_TOKEN` и прочие секреты в `env` дочернего процесса (`_clean_env()`).
- Не снимать проверку `cwd` через `is_relative_to(WORKSPACE_DIR)` и убийство всей группы процессов (`start_new_session=True` + `os.killpg(..., SIGKILL)`) по таймауту.
- Совместный том `agent_workspace:/workspace` монтируется и в `agent-core`, и в `sandbox-runner` под UID `1000:1000`.

## Проверка
Тесты раннера и клиента лежат в `core/tests/test_sandbox.py`:
```bash
cd core
.venv/bin/python -m pytest tests/test_sandbox.py -v
.venv/bin/python -m ruff check ../sandbox
```
