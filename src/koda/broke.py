"""When koda itself breaks: a line for the person, and the traceback, which only a programmer can use, in a file."""
from __future__ import annotations

import platform
import tempfile
import traceback
from collections.abc import Iterator
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from . import __version__
from .credentials import redact
from .textfile import write_atomic
from .words import foreseen, phrase, unforeseen

_REPORT = "https://github.com/DONGRYEOLLEE1/koda/issues"


def _places() -> Iterator[Path]:
    """Where the file may stand. The home folder can be the very thing that is wrong."""
    with suppress(RuntimeError):
        yield Path.home() / ".koda" / "logs" / "error.log"
    with suppress(OSError):
        yield Path(tempfile.gettempdir()) / "koda-error.log"


def _kept(e: BaseException) -> Path | None:
    """The file with the traceback, the newest one alone."""
    text = f"koda {__version__} · Python {platform.python_version()} · {platform.platform()} · {datetime.now():%Y-%m-%d %H:%M:%S}\n\n{''.join(traceback.format_exception(e))}"
    for path in _places():
        with suppress(OSError):
            write_atomic(path, redact(text)[0].encode("utf-8", "replace"), mode=0o600)
            return path
    return None


def told(e: Exception) -> str:
    """What the person reads in the place of a traceback. Of an error that koda has words for, such as a disk that is full, they need no more than those."""
    path = _kept(e)
    more = [phrase("broke.kept_in", path=path), phrase("broke.report", address=_REPORT)] if path and not foreseen(e) else []
    return "\n".join([phrase("broke.off", why=redact(unforeseen(e))[0]), *(f"  {line}" for line in more)])
