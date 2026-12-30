from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from .textfile import as_written


@dataclass
class Skill:
    name: str
    description: str
    path: str   # of its SKILL.md


def _split(text: str) -> tuple[str, str]:
    """The header between the two --- lines at the top, and the rest."""
    head, end, body = text.removeprefix("---").partition("\n---") if text.startswith("---") else ("", "", "")
    return (head, body.strip()) if end else ("", text.strip())


def _fields(header: str) -> dict[str, str]:
    try:
        data = yaml.safe_load(header)
        if isinstance(data, dict):
            return {str(key): str(value) for key, value in data.items() if value is not None}
    except yaml.YAMLError:          # mostly a description with a colon in it and no quotes around it
        pass
    pairs = (line.partition(":") for line in header.splitlines())
    return {key.strip(): value.strip() for key, _, value in pairs}


def load_skills(ws_root: str) -> list[Skill]:
    """The skills in <ws_root>/skills/*/SKILL.md. One that cannot be read is left out."""
    found: list[Skill] = []
    for path in (Path(ws_root) / "skills").glob("*/SKILL.md"):
        try:
            if path.is_file() and path.resolve().is_relative_to(Path(ws_root).resolve()):      # no device without an end, and no link to a private file
                fields = _fields(_split(as_written(path.read_bytes()))[0])
                found.append(Skill(fields.get("name") or path.parent.name, fields.get("description", ""), str(path)))
        except (OSError, ValueError):
            continue
    return sorted(found, key=lambda s: s.name)


def skill_body(skill: Skill) -> str:
    return _split(as_written(Path(skill.path).read_bytes()))[1]
