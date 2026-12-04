from collections.abc import Sequence
from pathlib import Path

from .standards import (
    discover_agents_files,
    discover_skills,
    format_agents_instructions,
    format_skills_catalog,
)
from .tools import Tool, ToolError, ToolRegistry

IGNORED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
)

DEFAULT_MAX_READ_LINES = 400
DEFAULT_TREE_DEPTH = 3
DEFAULT_TREE_ENTRIES = 200


class Workspace:
    def __init__(self, root: Path | str, extra_skill_dirs: Sequence[Path | str] = ()):
        self.root = Path(root).resolve()
        self.extra_skill_dirs = tuple(Path(d).resolve() for d in extra_skill_dirs)

    def resolve(self, rel_path: str) -> Path:
        if not rel_path or not rel_path.strip():
            raise ToolError("path must not be empty")
        candidate = (self.root / rel_path).resolve()
        if not candidate.is_relative_to(self.root):
            raise ToolError(f"path escapes workspace: {rel_path}")
        return candidate

    def root_context(self) -> tuple[str, set[Path]]:
        root_agents = discover_agents_files(self.root)
        seen = set(root_agents)
        parts: list[str] = []

        agents_text = format_agents_instructions(self.root, root_agents)
        if agents_text:
            parts.append(f"## Инструкции репозитория (AGENTS.md)\n{agents_text}")

        skills = discover_skills(self.root, self.extra_skill_dirs)
        catalog = format_skills_catalog(skills, self.root)
        if catalog:
            parts.append(
                "## Доступные скиллы (SKILL.md)\n"
                "Если задача подходит под скилл, вызови инструмент read_skill с его именем.\n"
                f"{catalog}"
            )

        return "\n\n".join(parts), seen

    def new_agents_note(self, target: Path, seen: set[Path] | None) -> str:
        if seen is None:
            return ""
        files = discover_agents_files(self.root, target)
        unseen = [f for f in files if f not in seen and f != target.resolve()]
        if not unseen:
            return ""
        seen.update(unseen)
        text = format_agents_instructions(self.root, unseen)
        if not text:
            return ""
        return f"\n\n[Дополнительные инструкции AGENTS.md]\n{text}"

    def read_file(
        self,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        resolved = self.resolve(path)
        if not resolved.exists():
            raise ToolError(f"file not found: {path}")
        if not resolved.is_file():
            raise ToolError(f"not a file: {path}")

        try:
            content = resolved.read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise ToolError(f"file is not valid utf-8 text: {path}") from error

        lines = content.splitlines()
        total = len(lines)
        if total == 0:
            return "(empty file)"

        start = 1 if start_line is None else max(1, int(start_line))
        if start > total:
            raise ToolError(f"start_line {start} exceeds file length ({total} lines)")

        if end_line is None:
            end = min(total, start + DEFAULT_MAX_READ_LINES - 1)
        else:
            end = min(total, max(start, int(end_line)))
            if end - start + 1 > DEFAULT_MAX_READ_LINES:
                end = start + DEFAULT_MAX_READ_LINES - 1

        numbered = [f"{num}: {lines[num - 1]}" for num in range(start, end + 1)]
        header = f"{path} (lines {start}-{end} of {total})"
        output = "\n".join([header, *numbered])
        if end < total:
            output += f"\n... ({total - end} more lines; pass start_line/end_line to read further)"
        return output

    def write_file(self, path: str, content: str) -> str:
        resolved = self.resolve(path)
        if resolved.exists() and resolved.is_dir():
            raise ToolError(f"cannot overwrite directory: {path}")
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(content, encoding="utf-8")
        line_count = len(content.splitlines())
        return f"wrote {path} ({line_count} lines, {len(content.encode('utf-8'))} bytes)"

    def edit_file(
        self,
        path: str,
        old_text: str,
        new_text: str,
        replace_all: bool = False,
    ) -> str:
        if not old_text:
            raise ToolError("old_text must not be empty")
        resolved = self.resolve(path)
        if not resolved.is_file():
            raise ToolError(f"file not found: {path}")

        try:
            content = resolved.read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise ToolError(f"file is not valid utf-8 text: {path}") from error

        count = content.count(old_text)
        if count == 0:
            raise ToolError(f"old_text not found in {path}")
        if count > 1 and not replace_all:
            raise ToolError(
                f"old_text matched {count} times in {path}; "
                "provide more context or set replace_all=true"
            )

        updated = content.replace(old_text, new_text) if replace_all else content.replace(
            old_text, new_text, 1
        )
        resolved.write_text(updated, encoding="utf-8")
        replaced = count if replace_all else 1
        return f"edited {path} ({replaced} replacement{'s' if replaced != 1 else ''})"

    def list_dir(
        self,
        path: str = ".",
        max_depth: int = DEFAULT_TREE_DEPTH,
        show_hidden: bool = False,
        max_entries: int = DEFAULT_TREE_ENTRIES,
    ) -> str:
        resolved = self.resolve(path)
        if not resolved.exists():
            raise ToolError(f"directory not found: {path}")
        if not resolved.is_dir():
            raise ToolError(f"not a directory: {path}")

        depth_limit = max(1, min(10, int(max_depth)))
        entry_limit = max(1, min(1000, int(max_entries)))

        root_label = "." if resolved == self.root else resolved.relative_to(self.root).as_posix()
        lines = [root_label]
        state = {"count": 0, "truncated": False}

        def walk(current: Path, prefix: str, depth: int) -> None:
            if depth > depth_limit or state["truncated"]:
                return
            try:
                entries = list(current.iterdir())
            except OSError:
                return

            visible = []
            for entry in entries:
                name = entry.name
                if entry.is_dir() and name in IGNORED_DIRS:
                    continue
                if not show_hidden and name.startswith("."):
                    continue
                visible.append(entry)

            visible.sort(key=lambda p: (not p.is_dir(), p.name.lower()))

            for idx, entry in enumerate(visible):
                if state["count"] >= entry_limit:
                    state["truncated"] = True
                    return
                state["count"] += 1
                is_last = idx == len(visible) - 1
                branch = "└── " if is_last else "├── "
                suffix = "/" if entry.is_dir() else ""
                lines.append(f"{prefix}{branch}{entry.name}{suffix}")
                if entry.is_dir() and depth < depth_limit:
                    extension = "    " if is_last else "│   "
                    walk(entry, prefix + extension, depth + 1)

        walk(resolved, "", 1)
        if state["truncated"]:
            lines.append(f"... (truncated at {entry_limit} entries)")
        return "\n".join(lines)

    def read_skill(self, name: str) -> str:
        skills = discover_skills(self.root, self.extra_skill_dirs)
        for skill in skills:
            if skill.name == name:
                base_dir = skill.path.parent
                if base_dir.is_relative_to(self.root):
                    loc = base_dir.relative_to(self.root).as_posix()
                else:
                    loc = base_dir.as_posix()
                return f"# Skill: {skill.name}\nBase dir: {loc}\n\n{skill.body}"
        available = ", ".join(s.name for s in skills) or "none"
        raise ToolError(f"unknown skill '{name}' (available: {available})")


def register_fs_tools(
    registry: ToolRegistry,
    workspace: Workspace,
    seen_agents: set[Path] | None = None,
) -> None:
    def _read_file(path: str, start_line: int | None = None, end_line: int | None = None) -> str:
        out = workspace.read_file(path, start_line=start_line, end_line=end_line)
        return out + workspace.new_agents_note(workspace.resolve(path), seen_agents)

    def _write_file(path: str, content: str) -> str:
        out = workspace.write_file(path, content)
        return out + workspace.new_agents_note(workspace.resolve(path), seen_agents)

    def _edit_file(
        path: str,
        old_text: str,
        new_text: str,
        replace_all: bool = False,
    ) -> str:
        out = workspace.edit_file(path, old_text, new_text, replace_all=replace_all)
        return out + workspace.new_agents_note(workspace.resolve(path), seen_agents)

    def _list_dir(
        path: str = ".",
        max_depth: int = DEFAULT_TREE_DEPTH,
        show_hidden: bool = False,
    ) -> str:
        out = workspace.list_dir(path=path, max_depth=max_depth, show_hidden=show_hidden)
        return out + workspace.new_agents_note(workspace.resolve(path), seen_agents)

    registry.register(
        Tool(
            name="read_file",
            description=(
                "Read a UTF-8 text file inside the workspace with line numbers. "
                "Use start_line and end_line for large files."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path relative to workspace root"},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            handler=_read_file,
        )
    )

    registry.register(
        Tool(
            name="write_file",
            description="Create or overwrite a UTF-8 text file inside the workspace.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path relative to workspace root"},
                    "content": {"type": "string", "description": "Full file contents"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
            handler=_write_file,
        )
    )

    registry.register(
        Tool(
            name="edit_file",
            description=(
                "Replace exact text in an existing file inside the workspace. "
                "Fails if old_text is missing or ambiguous unless replace_all is true."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path relative to workspace root"},
                    "old_text": {"type": "string", "description": "Exact substring to replace"},
                    "new_text": {"type": "string", "description": "Replacement text"},
                    "replace_all": {"type": "boolean", "default": False},
                },
                "required": ["path", "old_text", "new_text"],
                "additionalProperties": False,
            },
            handler=_edit_file,
        )
    )

    registry.register(
        Tool(
            name="list_dir",
            description=(
                "Read the hierarchical directory tree inside the workspace up to max_depth."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "default": "."},
                    "max_depth": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3},
                    "show_hidden": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
            handler=_list_dir,
        )
    )

    registry.register(
        Tool(
            name="read_skill",
            description="Load full instructions of a discovered SKILL.md skill by name.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Skill name from the skills catalog"},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
            handler=workspace.read_skill,
        )
    )
