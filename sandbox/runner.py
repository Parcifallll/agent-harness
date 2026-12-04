import hmac
import json
import math
import os
import platform
import shutil
import signal
import subprocess
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WORKSPACE_DIR = Path(os.environ.get("SANDBOX_WORKSPACE", "/workspace")).resolve()
HOST = os.environ.get("SANDBOX_HOST", "0.0.0.0")
PORT = int(os.environ.get("SANDBOX_PORT", "8090"))
AUTH_TOKEN = os.environ.get("SANDBOX_TOKEN", "")

DEFAULT_TIMEOUT = 15.0
MAX_TIMEOUT = 60.0
MAX_REQUEST_BYTES = 65_536
MAX_OUTPUT_BYTES = 65_536

SAFE_ENV_PATH = "/usr/local/bin:/usr/bin:/bin"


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

    timed_out = False
    try:
        exit_code = proc.wait(timeout=clamped_timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        exit_code = -1

    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)

    return {
        "exit_code": exit_code,
        "stdout": stdout_box[0] if stdout_box else "",
        "stderr": stderr_box[0] if stderr_box else "",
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
            return True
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
        if not self._authorized():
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

        try:
            result = execute_command(
                command=payload.get("command", ""),
                cwd=payload.get("cwd", "."),
                timeout=payload.get("timeout", DEFAULT_TIMEOUT),
            )
        except (ValueError, TypeError) as error:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return
        except OSError as error:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(error)})
            return

        self._send_json(HTTPStatus.OK, result)


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), SandboxHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
