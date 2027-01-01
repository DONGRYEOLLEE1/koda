"""What the agent knows of the files, so that write_file does not take away what it has never seen."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from threading import Lock
from typing import NamedTuple

from .files import blob_id
from .notes import CALL

_MOST = 1000        # files a session remembers
_WHOLE = "whole:"   # older sessions counted a truncated line as read
_pending: ContextVar[dict[str, Callable[[], None]] | None] = ContextVar("pending_reads", default=None)


@contextmanager
def pending_reads():
    """A tool batch cannot use its own results. Only the next model reply can acknowledge receipt."""
    reads = {}
    token = _pending.set(reads)
    try:
        yield reads
    finally:
        _pending.reset(token)


class Portion(NamedTuple):
    """A half-open range of characters in a numbered line."""

    line: int
    start: int
    end: int
    length: int


@dataclass
class _Pages:
    content: str
    encoding: str
    total: int
    whole: set[int] = field(default_factory=set)
    parts: dict[int, list[tuple[int, int]]] = field(default_factory=dict)

    def add(self, portion: Portion) -> None:
        line, start, end, length = portion
        if line in self.whole:
            return
        if start or end < length:
            # Pages may overlap and arrive out of order. Counting characters alone would let a gap pass.
            ranges = self.parts.setdefault(line, [])
            others = []
            for a, b in ranges:
                if b < start or end < a:
                    others.append((a, b))
                else:
                    start, end = min(start, a), max(end, b)
            if start or end < length:
                self.parts[line] = [*others, (start, end)]
                return
        self.parts.pop(line, None)
        self.whole.add(line)


class Seen:
    """The content of each file when a file tool of the agent last showed all of it or wrote it.
    By content and by the file itself: a name can be a link, and the clock of a drive can be ahead."""

    def __init__(self, kept: dict[str, str] | None = None) -> None:
        self._ids = {Path(file): content.removeprefix(_WHOLE) for file, content in (kept or {}).items() if isinstance(content, str) and content.startswith(_WHOLE)}
        self._pages: dict[Path, _Pages] = {}
        self._became: dict[tuple[Path, str], str] = {}
        self._reading = Lock()        # neighbouring calls of read_file run on separate threads

    def kept(self) -> dict[str, str]:
        """For the session, so that a koda that goes on with it need not read again what it has written itself."""
        return {str(file): _WHOLE + content for file, content in list(self._ids.items())[-_MOST:]}

    def note(self, file: Path, content: str) -> None:
        """The id of the bytes read or written, even when the file has since changed again."""
        self._pages.pop(file, None)
        self._ids.pop(file, None)       # the one noted last stands last
        self._ids[file] = content

    def note_lines(self, file: Path, content: str, encoding: str, portions: list[Portion], total: int) -> None:
        if self.current(file, content):
            return       # the same reply may write a newer version before this read reaches the model
        self._became.pop((file, content), None)         # the file is this again, by /undo or a command, so only an edit from here on leads further
        if (reads := _pending.get()) is not None:
            reads[CALL.get()] = partial(self._received, file, content, encoding, portions, total)
            return
        self._received(file, content, encoding, portions, total)

    def _received(self, file: Path, content: str, encoding: str, portions: list[Portion], total: int) -> None:
        with self._reading:
            pages = self._pages.get(file)
            if not pages or pages.content != content or pages.encoding != encoding or pages.total != total:
                self._pages[file] = pages = _Pages(content, encoding, total)
            for portion in portions:
                pages.add(portion)
            if len(pages.whole) == total:
                while later := self._became.get((file, content)):
                    content = later
                self.note(file, content)

    def became(self, file: Path, before: str, after: str) -> None:
        """An edit of the agent's own, made while the read of the same reply had not reached it yet. Nothing may lead on from what the file is now, or the
        way would go in a circle."""
        if before != after:
            self._became.pop((file, after), None)
            self._became[file, before] = after

    def knows_line(self, file: Path, content: str, line: int) -> bool:
        if self.current(file, content):
            return True
        pages = self._pages.get(file)
        return bool(pages and pages.content == content and line in pages.whole)

    def forget(self, file: Path) -> None:
        """What a tool has shown of it had no room in the window, so the agent does not know it."""
        self._ids.pop(file, None)
        self._pages.pop(file, None)

    def not_shown(self, file: Path, content: str) -> str:
        """The first lines the agent has not seen of a file it knows a part of, such as "401-800", "" where it knows none."""
        pages = self._pages.get(file)
        if not pages or pages.content != content:
            return ""
        first = next(n for n in range(1, pages.total + 1) if n not in pages.whole)
        return f"{first}-{next((n - 1 for n in range(first, pages.total + 1) if n in pages.whole), pages.total)}"

    def current(self, file: Path, content: str | None = None) -> bool | None:
        """Whether the file still is what the agent knows, None when it has not seen it."""
        if (known := self._ids.get(file)) is None:
            return None
        if content is None:
            try:
                content = blob_id(file.read_bytes())
            except OSError:
                return False
        return known == content
