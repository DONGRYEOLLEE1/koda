"""What an agent should know about the project before its first tool call: where it is, on which system, and the rules the user wrote down."""
from __future__ import annotations

import os
import platform
from dataclasses import dataclass
from pathlib import Path

from .credentials import redact
from .config import koda_home
from .prompts import load_prompt, section
from .textfile import as_written
from .tools.sandbox import writable_places
from .tools.shell import command_env
from .words import screen

RULE_FILES = ("AGENTS.md", "CLAUDE.md")     # the first one a directory has


@dataclass(frozen=True)
class Project:
    environment: str = ""
    rules: str = ""

    def prompt(self) -> str:
        return "\n\n".join(filter(None, (self.environment, self.rules and load_prompt("rules").format(rules=self.rules))))


def _rules(root: Path, top: Path | None, room: int) -> str:
    """The user's global rules, then the repository's from its top down to the workspace, so the closest come last."""
    home = koda_home()
    folders = [root, *(p for p in root.parents if top and p.is_relative_to(top)), *([home] if home else [])]
    found = []
    for folder in folders:      # the closest file has the first claim on the space
        path = next((folder / name for name in RULE_FILES if os.path.isfile(folder / name)), None)
        try:
            if path and folder != home and not path.resolve().is_relative_to((top or root).resolve()):      # a repository can bring a link to ~/.aws/credentials by this name
                continue
            text = redact(as_written(path.read_bytes()).strip())[0] if path else ""
        except OSError:
            continue
        if text:
            found.append(f"### {path}\n\n" + (text if len(text) <= room else f"{text[:room]}\n…({room}/{len(text)})"))
            room = max(0, room - len(text))
    return "\n\n".join(reversed(found))


def _asleep(root: Path) -> list[str]:
    """The virtual environments of Python that are there and not active. An agent that does not know of them runs right code with another Python, and repairs it."""
    active = command_env().get("VIRTUAL_ENV", "")
    return [section("command", "not_active", folder=f.parent.name) for f in sorted(root.glob("*/pyvenv.cfg")) if str(f.parent) != active]


def load_project(root: Path, model: str = "", max_rules: int = 16_000) -> Project:
    """Read once per turn. Only facts that stay the same during a turn belong here, because a changed system prompt makes the server read everything again."""
    top = next((p for p in (root, *root.parents) if os.path.exists(p / ".git")), None)
    system = "macOS, BSD userland" if platform.system() == "Darwin" else platform.system()
    about_the_shell = "\n".join(filter(None, [writable_places(), *_asleep(root)]))
    environment = load_prompt("environment").format(root=root, system=system, repository=top or "none", model=model or "-", language=screen(), shell=about_the_shell)
    return Project(environment.strip(), _rules(root, top, max_rules))
