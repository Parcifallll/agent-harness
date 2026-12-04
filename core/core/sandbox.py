import asyncio
import json
import os
import platform
import shutil
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx

from .tools import Tool, ToolError, ToolRegistry

DEFAULT_SHELL_TIMEOUT = 15.0
MAX_SHELL_TIMEOUT = 60.0
DEFAULT_MAX_OUTPUT_BYTES = 65_536

_POSIX_SAFE_PATH = "/usr/local/bin:/usr/bin:/bin"


@dataclass(frozen=True, slots=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False

    def format(self) -> str:
        header = f"exit_code: {self.exit_code}"
        if self.timed_out:
            header += " (timed out)"
        parts = [header]
        if self.stdout:
            parts.append(f"stdout:\n{self.stdout}")
        if self.stderr:
            parts.append(f"stderr:\n{self.stderr}")
        if not self.stdout and not self.stderr:
            parts.append("(no output)")
        return "\n".join(parts)


class ShellExecutor(Protocol):
    async def run(
        self, command: str, cwd: str = ".", timeout: float = DEFAULT_SHELL_TIMEOUT
    ) -> ExecResult: ...

    async def info(self) -> dict: ...

    async def aclose(self) -> None: ...


def detect_shell(system: str | None = None, which=shutil.which) -> tuple[str, list[str]]:
    os_name = (system or platform.system()).lower()
    if os_name == "windows":
        pwsh = which("pwsh")
        if pwsh:
            return "pwsh", [pwsh, "-NoProfile", "-NonInteractive", "-Command"]
        ps = which("powershell")
        if ps:
            return "powershell", [ps, "-NoProfile", "-NonInteractive", "-Command"]
        return "cmd", ["cmd.exe", "/C"]

    if os_name == "darwin":
        for name, flag in (("zsh", "-lc"), ("bash", "-lc")):
            binary = which(name)
            if binary:
                return name, [binary, flag]
        return "sh", ["/bin/sh", "-c"]

    bash = which("bash")
    if bash:
        return "bash", [bash, "-lc"]
    return "sh", ["/bin/sh", "-c"]


async def _read_stream_bounded(stream: asyncio.StreamReader | None, limit: int) -> str:
    if stream is None:
        return ""
    chunks: list[bytes] = []
    kept = 0
    dropped = 0
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        if kept < limit:
            take = min(len(chunk), limit - kept)
            chunks.append(chunk[:take])
            kept += take
            dropped += len(chunk) - take
        else:
            dropped += len(chunk)
    text = b"".join(chunks).decode("utf-8", errors="replace")
    if dropped > 0:
        text = f"{text}\n... [truncated {dropped} bytes]"
    return text


def _clean_local_env(workspace: Path) -> dict[str, str]:
    if platform.system().lower() == "windows":
        env = {
            key: os.environ[key]
            for key in ("PATH", "PATHEXT", "SYSTEMROOT", "COMSPEC", "TEMP", "TMP")
            if key in os.environ
        }
        env["USERPROFILE"] = str(workspace)
        return env
    return {
        "PATH": os.environ.get("PATH", _POSIX_SAFE_PATH),
        "HOME": str(workspace),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
    }


class LocalShell:
    def __init__(
        self,
        workspace_root: Path | str,
        max_timeout: float = MAX_SHELL_TIMEOUT,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    ):
        self._root = Path(workspace_root).resolve()
        self._max_timeout = max_timeout
        self._max_output_bytes = max_output_bytes
        self._shell_name, self._shell_argv = detect_shell()

    def _resolve_cwd(self, rel_cwd: str) -> Path:
        target = self._root if not rel_cwd or not rel_cwd.strip() else (self._root / rel_cwd).resolve()
        if not target.is_relative_to(self._root):
            raise ToolError(f"cwd escapes workspace: {rel_cwd}")
        if not target.is_dir():
            raise ToolError(f"cwd is not a directory: {rel_cwd}")
        return target

    async def run(
        self, command: str, cwd: str = ".", timeout: float = DEFAULT_SHELL_TIMEOUT
    ) -> ExecResult:
        if not command or not command.strip():
            raise ToolError("command must not be empty")
        target_cwd = self._resolve_cwd(cwd)
        clamped_timeout = max(0.5, min(self._max_timeout, float(timeout)))

        popen_kwargs: dict = {
            "cwd": str(target_cwd),
            "env": _clean_local_env(self._root),
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True

        proc = await asyncio.create_subprocess_exec(*self._shell_argv, command, **popen_kwargs)
        stdout_task = asyncio.create_task(
            _read_stream_bounded(proc.stdout, self._max_output_bytes)
        )
        stderr_task = asyncio.create_task(
            _read_stream_bounded(proc.stderr, self._max_output_bytes)
        )

        timed_out = False
        try:
            exit_code = await asyncio.wait_for(proc.wait(), timeout=clamped_timeout)
        except TimeoutError:
            timed_out = True
            if os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                proc.kill()
            await proc.wait()
            exit_code = -1

        stdout, stderr = await asyncio.gather(stdout_task, stderr_task)
        return ExecResult(exit_code=exit_code, stdout=stdout, stderr=stderr, timed_out=timed_out)

    async def info(self) -> dict:
        return {
            "os": platform.system().lower(),
            "release": platform.release(),
            "arch": platform.machine(),
            "shell": self._shell_name,
            "mode": "local",
            "workspace": str(self._root),
        }

    async def aclose(self) -> None:
        return None


class SandboxClient:
    def __init__(
        self,
        base_url: str,
        token: str = "",
        max_timeout: float = MAX_SHELL_TIMEOUT,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        headers = {"X-Sandbox-Token": token} if token else {}
        self._max_timeout = max_timeout
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=headers,
            transport=transport,
        )

    async def run(
        self, command: str, cwd: str = ".", timeout: float = DEFAULT_SHELL_TIMEOUT
    ) -> ExecResult:
        if not command or not command.strip():
            raise ToolError("command must not be empty")
        clamped_timeout = max(0.5, min(self._max_timeout, float(timeout)))
        try:
            response = await self._client.post(
                "/exec",
                json={"command": command, "cwd": cwd, "timeout": clamped_timeout},
                timeout=clamped_timeout + 5.0,
            )
        except httpx.HTTPError as error:
            raise ToolError(f"sandbox is unreachable: {error}") from error

        if response.status_code != 200:
            detail = _extract_error(response)
            raise ToolError(f"sandbox returned {response.status_code}: {detail}")

        data = response.json()
        return ExecResult(
            exit_code=int(data["exit_code"]),
            stdout=str(data.get("stdout", "")),
            stderr=str(data.get("stderr", "")),
            timed_out=bool(data.get("timed_out", False)),
        )

    async def info(self) -> dict:
        try:
            response = await self._client.get("/info", timeout=5.0)
        except httpx.HTTPError as error:
            raise ToolError(f"sandbox is unreachable: {error}") from error
        if response.status_code != 200:
            detail = _extract_error(response)
            raise ToolError(f"sandbox returned {response.status_code}: {detail}")
        return response.json()

    async def aclose(self) -> None:
        await self._client.aclose()


def _extract_error(response: httpx.Response) -> str:
    try:
        data = response.json()
        if isinstance(data, dict) and "error" in data:
            return str(data["error"])
    except ValueError:
        pass
    return response.text[:200]


def register_shell_tools(registry: ToolRegistry, executor: ShellExecutor) -> None:
    async def _run_shell(
        command: str,
        cwd: str = ".",
        timeout: float = DEFAULT_SHELL_TIMEOUT,
    ) -> str:
        result = await executor.run(command=command, cwd=cwd, timeout=timeout)
        return result.format()

    async def _system_info() -> str:
        data = await executor.info()
        return json.dumps(data, ensure_ascii=False, indent=2)

    registry.register(
        Tool(
            name="run_shell",
            description=(
                "Execute a shell command inside the isolated workspace environment "
                "(Linux bash, macOS zsh/bash, or Windows PowerShell 7+)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute"},
                    "cwd": {
                        "type": "string",
                        "description": "Working directory relative to workspace root",
                        "default": ".",
                    },
                    "timeout": {
                        "type": "number",
                        "minimum": 0.5,
                        "maximum": MAX_SHELL_TIMEOUT,
                        "default": DEFAULT_SHELL_TIMEOUT,
                    },
                },
                "required": ["command"],
                "additionalProperties": False,
            },
            handler=_run_shell,
        )
    )

    registry.register(
        Tool(
            name="system_info",
            description="Return OS, architecture, shell, and execution mode of the runtime environment.",
            parameters={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            handler=_system_info,
        )
    )
