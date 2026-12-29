"""What koda itself says to the person in front of it: one file per language, with a key and a text for each. The code holds the keys. What the model reads stands in prompts/."""
from __future__ import annotations

import tomllib
from functools import cache
from pathlib import Path

_DIR = Path(__file__).parent
_FIRST = "ko"


def _entries(table: dict, above: str = "") -> dict[str, str]:
    """{"question.approve": text} of the nested tables of a file."""
    out: dict[str, str] = {}
    for name, value in table.items():
        out |= _entries(value, f"{above}{name}.") if isinstance(value, dict) else {f"{above}{name}": value}
    return out


@cache
def texts(language: str) -> dict[str, str]:
    return _entries(tomllib.loads((_DIR / f"{language}.toml").read_text(encoding="utf-8")))


def known(key: str) -> bool:
    return key in texts(_FIRST)


def said(what: object) -> str:
    """The words for the person of what the model reads in words of its own (facts.Fact), also of an error that carries it. Anything else as it is."""
    return getattr(what.args[0] if isinstance(what, Exception) and what.args else what, "said", None) or str(what)


def phrase(key: str, /, **fields) -> str:
    """The text of a key with its {fields} filled in."""
    return texts(_FIRST)[key].format(**{name: said(value) if isinstance(value, (str, Exception)) else value for name, value in fields.items()})
