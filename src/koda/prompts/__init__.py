from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from string import Formatter

_DIR = Path(__file__).parent
LANGUAGE = "en"         # of the prompts, and of what the tools give back
_BEFORE = "korean"      # it was until koda 0.5


@lru_cache(maxsize=None)
def load_prompt(name: str) -> str:
    """The text of prompts/<name>.md."""
    path = _DIR / f"{name}.md"
    if not path.exists():
        raise FileNotFoundError(f"There is no prompt file {path}")
    return path.read_text(encoding="utf-8").strip()


@lru_cache(maxsize=None)
def _sections(file: str) -> dict[str, str]:
    """{name: text} of a file with many short texts, each below a line `## name`."""
    _, *parts = re.split(r"^## (\w+)\n", load_prompt(file), flags=re.M)
    return {name: text.strip() for name, text in zip(parts[::2], parts[1::2])}


def section(file: str, name: str, /, **fields) -> str:
    """One of the short texts of a file with its {fields} filled in."""
    return _sections(file)[name].format(**fields)


@lru_cache(maxsize=None)
def _shape(file: str, name: str) -> re.Pattern:
    line = (_sections(file)[name] if name else load_prompt(file)).partition("\n")[0]
    return re.compile("".join(re.escape(text) + ".*?" * (field is not None) for text, field, *_ in Formatter().parse(line)))


def is_section(text: str, file: str, name: str = "") -> bool:
    """Whether a text begins like this one, whatever stood in its fields. Of a result only its text is kept, and the screen has to know what it was."""
    return bool(_shape(file, name).match(text) or (name or file) in _sections(_BEFORE) and _shape(_BEFORE, name or file).match(text))


def note_text(name: str, /, **fields) -> str:
    """What koda itself says to the model in a conversation: a section of notes.md with its fields filled in."""
    return "(koda: " + section("notes", name, **fields) + ")"
