"""Reads a .env file. In a module of its own, because the language of koda's words is a setting too, and the settings need those words."""
from __future__ import annotations

from io import StringIO
from pathlib import Path


def _text(path: str | Path) -> StringIO:
    """Of a .env file, nothing when it cannot be read. The app it belongs to may have written it in any encoding."""
    from .textfile import NotTextError, decode
    try:
        return StringIO(decode(Path(path).read_bytes())[0] if Path(path).is_file() else "")         # a link to a device has no end
    except (OSError, NotTextError):
        return StringIO()


def read_env(path: str | Path, interpolate: bool = True) -> dict[str, str]:
    """{NAME: value} of a .env file."""
    from dotenv import dotenv_values
    return {name: value for name, value in dotenv_values(stream=_text(path), interpolate=interpolate).items() if value is not None}


def unread(path: str | Path) -> list[tuple[int, str]]:
    """(its number, the name in front) of each line of a .env file that says nothing, because a quote is not closed for example."""
    from dotenv.parser import parse_stream
    lost = [(b.original.line, b.original.string.strip().removeprefix("export ")) for b in parse_stream(_text(path)) if b.error]
    return [(line, text.partition("=")[0].strip()) for line, text in lost]
