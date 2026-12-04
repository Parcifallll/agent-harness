from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

AGENTS_FILENAME = "AGENTS.md"
SKILL_FILENAME = "SKILL.md"
DEFAULT_SKILL_DIRS = ("skills", ".agents/skills")


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    path: Path
    body: str


def discover_agents_files(root: Path, target: Path | None = None) -> list[Path]:
    root = root.resolve()
    if target is None:
        target_dir = root
    else:
        resolved = target.resolve()
        if not resolved.is_relative_to(root):
            return []
        target_dir = resolved if resolved.is_dir() else resolved.parent

    rel = target_dir.relative_to(root)
    dirs = [root]
    current = root
    for part in rel.parts:
        current = current / part
        dirs.append(current)

    found: list[Path] = []
    for directory in dirs:
        candidate = directory / AGENTS_FILENAME
        if candidate.is_file():
            found.append(candidate)
    return found


def format_agents_instructions(root: Path, files: Sequence[Path]) -> str:
    root = root.resolve()
    sections: list[str] = []
    for path in files:
        try:
            content = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        if not content:
            continue
        label = path.resolve().relative_to(root).as_posix()
        sections.append(f"### {label}\n{content}")
    return "\n\n".join(sections)


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text

    end_index = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_index = idx
            break
    if end_index is None:
        return {}, text

    meta: dict[str, str] = {}
    idx = 1
    while idx < end_index:
        line = lines[idx]
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in line:
            idx += 1
            continue

        key, raw_value = line.split(":", 1)
        key = key.strip()
        value = raw_value.strip()

        if value in ("|", ">", "|-", ">-"):
            block_lines: list[str] = []
            idx += 1
            while idx < end_index and (lines[idx].startswith((" ", "\t")) or not lines[idx].strip()):
                block_lines.append(lines[idx].strip())
                idx += 1
            joiner = "\n" if value.startswith("|") else " "
            meta[key] = joiner.join(part for part in block_lines if part).strip()
            continue

        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        meta[key] = value
        idx += 1

    body = "\n".join(lines[end_index + 1 :]).strip()
    return meta, body


def discover_skills(root: Path, extra_dirs: Sequence[Path] = ()) -> list[Skill]:
    root = root.resolve()
    search_dirs: list[Path] = [root / rel for rel in DEFAULT_SKILL_DIRS]
    search_dirs.extend(Path(d).resolve() for d in extra_dirs)

    skills: list[Skill] = []
    seen_names: set[str] = set()

    for base in search_dirs:
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_dir():
                continue
            skill_file = entry / SKILL_FILENAME
            if not skill_file.is_file():
                continue
            try:
                raw = skill_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            meta, body = parse_frontmatter(raw)
            name = meta.get("name", "").strip()
            description = meta.get("description", "").strip()
            if not name or not description or name in seen_names:
                continue
            seen_names.add(name)
            skills.append(Skill(name=name, description=description, path=skill_file, body=body))

    return skills


def format_skills_catalog(skills: Sequence[Skill], root: Path | None = None) -> str:
    if not skills:
        return ""
    resolved_root = root.resolve() if root is not None else None
    lines: list[str] = []
    for skill in skills:
        location = skill.path.as_posix()
        if resolved_root is not None and skill.path.is_relative_to(resolved_root):
            location = skill.path.relative_to(resolved_root).as_posix()
        lines.append(f"- {skill.name} ({location}): {skill.description}")
    return "\n".join(lines)
