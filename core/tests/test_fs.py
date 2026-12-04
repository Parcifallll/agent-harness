import asyncio

import pytest

from core.fs import Workspace
from core.standards import (
    discover_agents_files,
    discover_skills,
    format_agents_instructions,
    parse_frontmatter,
)
from core.tools import Tool, ToolError, ToolRegistry


def test_read_write_edit_file(tmp_path):
    ws = Workspace(tmp_path)

    msg = ws.write_file("notes/todo.txt", "line1\nline2\nline3\n")
    assert "wrote notes/todo.txt" in msg

    full = ws.read_file("notes/todo.txt")
    assert "1: line1" in full
    assert "3: line3" in full

    sliced = ws.read_file("notes/todo.txt", start_line=2, end_line=2)
    assert "lines 2-2 of 3" in sliced
    assert "2: line2" in sliced
    assert "line1" not in sliced

    ws.edit_file("notes/todo.txt", "line2", "updated")
    assert "updated" in (tmp_path / "notes/todo.txt").read_text(encoding="utf-8")


def test_edit_file_ambiguity_and_replace_all(tmp_path):
    ws = Workspace(tmp_path)
    ws.write_file("dup.txt", "foo bar foo")

    with pytest.raises(ToolError, match="matched 2 times"):
        ws.edit_file("dup.txt", "foo", "baz")

    res = ws.edit_file("dup.txt", "foo", "baz", replace_all=True)
    assert "2 replacements" in res
    assert (tmp_path / "dup.txt").read_text(encoding="utf-8") == "baz bar baz"


def test_workspace_blocks_path_escape(tmp_path):
    ws = Workspace(tmp_path / "sandbox")
    ws.root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("top secret", encoding="utf-8")

    with pytest.raises(ToolError, match="escapes workspace"):
        ws.read_file("../secret.txt")

    link = ws.root / "link.txt"
    link.symlink_to(outside)
    with pytest.raises(ToolError, match="escapes workspace"):
        ws.read_file("link.txt")


def test_list_dir_hierarchy_and_ignores(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref", encoding="utf-8")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / ".secret").write_text("hidden", encoding="utf-8")
    (tmp_path / "README.md").write_text("hi", encoding="utf-8")
    (tmp_path / "src" / "deep" / "inner").mkdir(parents=True)
    (tmp_path / "src" / "app.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "deep" / "inner" / "too_deep.py").write_text("", encoding="utf-8")

    ws = Workspace(tmp_path)
    tree = ws.list_dir(".", max_depth=2)
    assert "src/" in tree
    assert "app.py" in tree
    assert "deep/" in tree
    assert "too_deep.py" not in tree
    assert ".git" not in tree
    assert "__pycache__" not in tree
    assert ".secret" not in tree

    with_hidden = ws.list_dir(".", max_depth=1, show_hidden=True)
    assert ".secret" in with_hidden
    assert ".git" not in with_hidden


def test_agents_md_hierarchy(tmp_path):
    (tmp_path / "AGENTS.md").write_text("root rule", encoding="utf-8")
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    (tmp_path / "a" / "AGENTS.md").write_text("a rule", encoding="utf-8")
    (nested / "AGENTS.md").write_text("b rule", encoding="utf-8")
    target = nested / "file.py"
    target.write_text("pass", encoding="utf-8")

    files = discover_agents_files(tmp_path, target)
    assert [f.relative_to(tmp_path).as_posix() for f in files] == [
        "AGENTS.md",
        "a/AGENTS.md",
        "a/b/AGENTS.md",
    ]
    formatted = format_agents_instructions(tmp_path, files)
    assert formatted.index("root rule") < formatted.index("a rule") < formatted.index("b rule")


def test_skill_md_frontmatter_and_discovery(tmp_path):
    s1 = tmp_path / "skills" / "search"
    s1.mkdir(parents=True)
    (s1 / "SKILL.md").write_text(
        "---\nname: web-search\ndescription: >\n  Ищет информацию\n  в интернете\n---\n\nШаг 1.\n",
        encoding="utf-8",
    )

    s2 = tmp_path / ".agents" / "skills" / "calendar"
    s2.mkdir(parents=True)
    (s2 / "SKILL.md").write_text(
        '---\nname: "calendar"\ndescription: \'Работа с календарём\'\n---\n\nИнструкция.\n',
        encoding="utf-8",
    )

    broken = tmp_path / "skills" / "broken"
    broken.mkdir(parents=True)
    (broken / "SKILL.md").write_text("нет frontmatter", encoding="utf-8")

    extra = tmp_path / "extra_skills"
    s3 = extra / "github"
    s3.mkdir(parents=True)
    (s3 / "SKILL.md").write_text(
        "---\nname: github\ndescription: Задачи и PR\n---\n\nТело.\n",
        encoding="utf-8",
    )

    skills = discover_skills(tmp_path, extra_dirs=[extra])
    assert [s.name for s in skills] == ["web-search", "calendar", "github"]
    assert skills[0].description == "Ищет информацию в интернете"

    ws = Workspace(tmp_path, extra_skill_dirs=[extra])
    body = ws.read_skill("web-search")
    assert "# Skill: web-search" in body
    assert "Шаг 1." in body

    with pytest.raises(ToolError, match="unknown skill"):
        ws.read_skill("nope")


def test_parse_frontmatter_without_closing_fence():
    meta, body = parse_frontmatter("---\nname: x\nno end")
    assert meta == {}
    assert "no end" in body


def test_tool_registry_async_and_truncation():
    registry = ToolRegistry(max_output_chars=10)

    async def echo(text: str) -> str:
        return text

    registry.register(
        Tool(
            name="echo",
            description="echo",
            parameters={"type": "object", "properties": {"text": {"type": "string"}}},
            handler=echo,
        )
    )

    short = asyncio.run(registry.execute("echo", '{"text": "hi"}'))
    assert short == "hi"

    long_out = asyncio.run(registry.execute("echo", '{"text": "0123456789abcdef"}'))
    assert long_out.startswith("0123456789")
    assert "truncated 6 chars" in long_out

    bad_args = asyncio.run(registry.execute("echo", '["not", "dict"]'))
    assert bad_args.startswith("error: arguments for 'echo' must be a json object")

    bad_kw = asyncio.run(registry.execute("echo", '{"unknown": 1}'))
    assert bad_kw.startswith("error: bad arguments")
    assert bool(registry) is True


def test_fs_edge_cases(tmp_path):
    ws = Workspace(tmp_path)
    (tmp_path / "empty.txt").write_text("", encoding="utf-8")
    (tmp_path / "bin.dat").write_bytes(b"\xff\xfe\x00\x01")
    (tmp_path / "dir").mkdir()

    assert ws.read_file("empty.txt") == "(empty file)"

    with pytest.raises(ToolError, match="not a file"):
        ws.read_file("dir")
    with pytest.raises(ToolError, match="utf-8"):
        ws.read_file("bin.dat")
    with pytest.raises(ToolError, match="cannot overwrite directory"):
        ws.write_file("dir", "nope")
    with pytest.raises(ToolError, match="old_text must not be empty"):
        ws.edit_file("empty.txt", "", "x")
    with pytest.raises(ToolError, match="not found"):
        ws.edit_file("empty.txt", "missing", "x")
    with pytest.raises(ToolError, match="not a directory"):
        ws.list_dir("empty.txt")

    ws.write_file("many.txt", "\n".join(f"L{i}" for i in range(1, 6)))
    with pytest.raises(ToolError, match="exceeds file length"):
        ws.read_file("many.txt", start_line=10)

    for i in range(5):
        ws.write_file(f"dir/f{i}.txt", "x")
    truncated = ws.list_dir("dir", max_entries=2)
    assert "truncated at 2 entries" in truncated


def test_tool_registry_catches_value_error_and_os_error():
    registry = ToolRegistry()

    def bad_val(n: str) -> str:
        return str(int(n))

    def boom_os() -> str:
        raise OSError("disk full")

    registry.register(Tool("bad_val", "d", {}, bad_val))
    registry.register(Tool("boom_os", "d", {}, boom_os))

    assert asyncio.run(registry.execute("bad_val", '{"n": "abc"}')).startswith(
        "error: bad arguments"
    )
    assert asyncio.run(registry.execute("boom_os", "{}")).startswith("error: os error")
