import ctypes
import hmac
import json
import math
import os
import platform
import resource
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WORKSPACE_DIR = Path(os.environ.get("SANDBOX_WORKSPACE", "/workspace")).resolve()
HOST = os.environ.get("SANDBOX_HOST", "0.0.0.0")
PORT = int(os.environ.get("SANDBOX_PORT", "8090"))
AUTH_TOKEN = os.environ.get("SANDBOX_TOKEN", "")
ALLOW_UNAUTHENTICATED = os.environ.get("SANDBOX_ALLOW_UNAUTHENTICATED", "").strip().lower() in {
    "1",
    "true",
    "yes",
}

DEFAULT_TIMEOUT = 15.0
MAX_TIMEOUT = 60.0
MAX_REQUEST_BYTES = 65_536
MAX_OUTPUT_BYTES = 65_536
MAX_CONCURRENT_EXECS = max(1, int(os.environ.get("SANDBOX_MAX_CONCURRENT", "4")))
MAX_FILE_BYTES = max(1_048_576, int(os.environ.get("SANDBOX_MAX_FILE_BYTES", str(50 * 1024 * 1024))))
MAX_WORKSPACE_BYTES = max(
    1_048_576,
    int(os.environ.get("SANDBOX_MAX_WORKSPACE_BYTES", str(256 * 1024 * 1024))),
)
PR_SET_DUMPABLE = 4

SAFE_ENV_PATH = "/usr/local/bin:/usr/bin:/bin"
_EXEC_SEMAPHORE = threading.BoundedSemaphore(MAX_CONCURRENT_EXECS)


def _clamp_rlimit(limit_name: int, target: int) -> None:
    try:
        _, hard = resource.getrlimit(limit_name)
    except (OSError, ValueError):
        return
    bound = target if hard == resource.RLIM_INFINITY else min(hard, target)
    try:
        resource.setrlimit(limit_name, (bound, bound))
    except (OSError, ValueError):
        return


def _harden_process() -> None:
    if platform.system() == "Linux":
        try:
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)
        except OSError:
            pass
    _clamp_rlimit(resource.RLIMIT_CORE, 0)
    _clamp_rlimit(resource.RLIMIT_FSIZE, MAX_FILE_BYTES)


def _shell_argv(command: str) -> list[str]:
    bash = shutil.which("bash")
    if bash:
        return [bash, "-lc", command]
    return ["/bin/sh", "-c", command]


def _clean_env(workspace: Path) -> dict[str, str]:
    return {
        "PATH": SAFE_ENV_PATH,
        "HOME": str(workspace),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
    }


def _kill_process_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _workspace_size_bytes(root: Path) -> int:
    total = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _drain_bounded(stream, limit: int, out: list) -> None:
    chunks: list[bytes] = []
    kept = 0
    dropped = 0
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            if kept < limit:
                take = min(len(chunk), limit - kept)
                chunks.append(chunk[:take])
                kept += take
                dropped += len(chunk) - take
            else:
                dropped += len(chunk)
    finally:
        stream.close()
        text = b"".join(chunks).decode("utf-8", errors="replace")
        if dropped > 0:
            text = f"{text}\n... [truncated {dropped} bytes]"
        out.append(text)


def execute_command(
    command: str,
    cwd: str = ".",
    timeout: float = DEFAULT_TIMEOUT,
    workspace: Path | None = None,
    max_output_bytes: int = MAX_OUTPUT_BYTES,
    max_workspace_bytes: int = MAX_WORKSPACE_BYTES,
) -> dict:
    if not isinstance(command, str) or not command.strip():
        raise ValueError("command must be a non-empty string")

    if cwd is not None and not isinstance(cwd, str):
        raise ValueError("cwd must be a string")

    root = (workspace or WORKSPACE_DIR).resolve()
    target_cwd = root if not cwd or not cwd.strip() else (root / cwd).resolve()
    if not target_cwd.is_relative_to(root):
        raise ValueError(f"cwd escapes workspace: {cwd}")
    if not target_cwd.is_dir():
        raise ValueError(f"cwd is not a directory: {cwd}")

    parsed_timeout = float(timeout)
    if not math.isfinite(parsed_timeout):
        raise ValueError("timeout must be a finite number")
    clamped_timeout = max(0.5, min(MAX_TIMEOUT, parsed_timeout))

    initial_bytes = _workspace_size_bytes(root)
    proc = subprocess.Popen(
        _shell_argv(command),
        cwd=str(target_cwd),
        env=_clean_env(root),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    stdout_box: list[str] = []
    stderr_box: list[str] = []
    t_out = threading.Thread(
        target=_drain_bounded, args=(proc.stdout, max_output_bytes, stdout_box), daemon=True
    )
    t_err = threading.Thread(
        target=_drain_bounded, args=(proc.stderr, max_output_bytes, stderr_box), daemon=True
    )
    t_out.start()
    t_err.start()

    stop_monitor = threading.Event()
    quota_exceeded = [False]

    def _watch_quota() -> None:
        while not stop_monitor.wait(0.05):
            used = _workspace_size_bytes(root)
            if used > max_workspace_bytes and used > initial_bytes:
                quota_exceeded[0] = True
                _kill_process_group(proc.pid)
                return

    t_quota = threading.Thread(target=_watch_quota, daemon=True)
    t_quota.start()

    timed_out = False
    try:
        exit_code = proc.wait(timeout=clamped_timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        exit_code = -1
    finally:
        stop_monitor.set()
        _kill_process_group(proc.pid)
        if proc.poll() is None:
            proc.wait()

    t_quota.join(timeout=1.0)
    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)

    if not quota_exceeded[0]:
        final_bytes = _workspace_size_bytes(root)
        if final_bytes > max_workspace_bytes and final_bytes > initial_bytes:
            quota_exceeded[0] = True

    stderr = stderr_box[0] if stderr_box else ""
    if quota_exceeded[0]:
        exit_code = -1
        note = f"workspace quota exceeded (limit {max_workspace_bytes} bytes)"
        stderr = f"{stderr}\n{note}" if stderr else note

    return {
        "exit_code": exit_code,
        "stdout": stdout_box[0] if stdout_box else "",
        "stderr": stderr,
        "timed_out": timed_out,
    }


def runtime_info() -> dict:
    return {
        "os": platform.system().lower(),
        "release": platform.release(),
        "arch": platform.machine(),
        "shell": "bash" if shutil.which("bash") else "sh",
        "mode": "sandbox",
        "workspace": str(WORKSPACE_DIR),
    }


def log_event(level: str, message: str, trace_id: str | None = None, **fields) -> None:
    record = {
        "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "level": level,
        "service": "sandbox-runner",
        "message": message,
        **fields,
    }
    if trace_id:
        record["trace_id"] = trace_id
    print(json.dumps(record, ensure_ascii=False), file=sys.stdout, flush=True)


def trace_id_from(traceparent: str | None) -> str | None:
    parts = (traceparent or "").split("-")
    if len(parts) == 4 and len(parts[1]) == 32:
        return parts[1]
    return None


class SandboxHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        return

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        if not AUTH_TOKEN:
            return ALLOW_UNAUTHENTICATED
        provided = self.headers.get("X-Sandbox-Token", "")
        return hmac.compare_digest(provided, AUTH_TOKEN)

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send_json(HTTPStatus.OK, {"status": "ok"})
            return
        if self.path == "/info":
            if not self._authorized():
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return
            self._send_json(HTTPStatus.OK, runtime_info())
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path != "/exec":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        trace_id = trace_id_from(self.headers.get("traceparent"))
        if not self._authorized():
            log_event("WARNING", "Exec rejected: unauthorized", trace_id)
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid content-length"})
            return
        if length <= 0 or length > MAX_REQUEST_BYTES:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid request size"})
            return

        try:
            payload = json.loads(self.rfile.read(length))
        except json.JSONDecodeError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid json"})
            return

        if not isinstance(payload, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "payload must be an object"})
            return

        if not _EXEC_SEMAPHORE.acquire(blocking=False):
            log_event("WARNING", "Exec rejected: sandbox busy", trace_id)
            self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "sandbox busy"})
            return

        started = time.monotonic()
        try:
            result = execute_command(
                command=payload.get("command", ""),
                cwd=payload.get("cwd", "."),
                timeout=payload.get("timeout", DEFAULT_TIMEOUT),
            )
        except (ValueError, TypeError) as error:
            log_event("WARNING", "Exec rejected: bad request", trace_id)
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return
        except OSError as error:
            log_event("ERROR", "Exec failed", trace_id, error=type(error).__name__)
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(error)})
            return
        finally:
            _EXEC_SEMAPHORE.release()

        log_event(
            "INFO",
            "Command executed",
            trace_id,
            exit_code=result.get("exit_code"),
            timed_out=bool(result.get("timed_out", False)),
            duration_ms=round((time.monotonic() - started) * 1000),
        )
        self._send_json(HTTPStatus.OK, result)


def main() -> None:
    if not AUTH_TOKEN and not ALLOW_UNAUTHENTICATED:
        raise RuntimeError("SANDBOX_TOKEN must be set")
    _harden_process()
    server = ThreadingHTTPServer((HOST, PORT), SandboxHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
