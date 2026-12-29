"""Reads a .env file. In a module of its own, because the language of koda's words is a setting too, and the settings need those words."""
from __future__ import annotations

from io import StringIO
from pathlib import Path


def read_env(path: str | Path, interpolate: bool = True) -> dict[str, str]:
    """{NAME: value} of a .env file, nothing when it cannot be read. The app it belongs to may have written it in any encoding."""
    from dotenv import dotenv_values

    from .textfile import NotTextError, decode
    try:
        if not Path(path).is_file():        # a link to a device has no end
            return {}
        text, _ = decode(Path(path).read_bytes())
    except (OSError, NotTextError):
        return {}
    return {name: value for name, value in dotenv_values(stream=StringIO(text), interpolate=interpolate).items() if value is not None}
