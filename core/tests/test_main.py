import asyncio
import os
from pathlib import Path

from core.main import _build_shell, _extra_skill_dirs, env
from core.sandbox import LocalShell, SandboxClient


def test_env_uses_default_on_missing_or_empty(monkeypatch):
    monkeypatch.delenv("TEST_AGENT_VAR", raising=False)
    assert env("TEST_AGENT_VAR", "fallback") == "fallback"

    monkeypatch.setenv("TEST_AGENT_VAR", "")
    assert env("TEST_AGENT_VAR", "fallback") == "fallback"

    monkeypatch.setenv("TEST_AGENT_VAR", "value")
    assert env("TEST_AGENT_VAR", "fallback") == "value"


def test_extra_skill_dirs_parses_pathsep(monkeypatch):
    monkeypatch.delenv("AGENT_SKILLS_DIR", raising=False)
    assert _extra_skill_dirs() == []

    monkeypatch.setenv("AGENT_SKILLS_DIR", f"/a/skills{os.pathsep} {os.pathsep}/b/skills")
    assert _extra_skill_dirs() == [Path("/a/skills"), Path("/b/skills")]


def test_build_shell_selects_mode(monkeypatch, tmp_path):
    monkeypatch.delenv("SANDBOX_URL", raising=False)
    monkeypatch.delenv("SANDBOX_MODE", raising=False)
    monkeypatch.delenv("SANDBOX_TOKEN", raising=False)
    assert _build_shell(tmp_path) is None

    monkeypatch.setenv("SANDBOX_MODE", "local")
    local = _build_shell(tmp_path)
    assert isinstance(local, LocalShell)

    monkeypatch.setenv("SANDBOX_URL", "http://sandbox-runner:8090")
    monkeypatch.setenv("SANDBOX_TOKEN", "tok")
    remote = _build_shell(tmp_path)
    assert isinstance(remote, SandboxClient)
    asyncio.run(remote.aclose())
