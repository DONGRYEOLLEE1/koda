"""What the agent knows of the files, so that write_file does not take away what it has never seen."""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from itertools import takewhile
from pathlib import Path

from .approvals import only_looks, prints_files, simple_commands, with_folders
from .files import content_id
from .textfile import decode

_WORD = re.compile(r"[^\s'\"`;|&<>()=,]+")
_CD = re.compile(r"\bcd\s+(['\"]?)([^\s'\";&|]+)\1")
_NUMBER = re.compile(r"^ *\d+\t", re.M)        # in front of a line, by nl and cat -n
_MAX_WORDS = 500
_MAX_KEPT = 1000        # files that a session remembers
_END_BYTES = 65536      # of a file, where its last lines are


def _files(words: Iterable[str], places: Iterable[Path]) -> set[Path]:
    """The files these words name in one of the folders."""
    found = set()
    for word in list(dict.fromkeys(words))[:_MAX_WORDS]:
        for place in places:
            try:
                if (place / word).is_file():
                    found.add((place / word).resolve())
            except (OSError, ValueError, RuntimeError):
                pass
    return found


def _printed(command: str, root: Path) -> set[Path]:
    """The files whose content a line has shown, each looked for in the folder its command ran in. What only another program got to read was not shown."""
    found = set()
    try:
        commands = simple_commands(command) or []
        for i, (c, here) in enumerate(with_folders(commands, root)):
            if all(map(prints_files, [c, *takewhile(lambda reader: reader.piped, commands[i + 1:])])):
                found |= _files(c.words[1:], here)
    except (OSError, ValueError, OverflowError, RecursionError):        # no line anybody can follow
        pass
    return found


def _lines(text: str) -> list[str]:
    return [line.rstrip() for line in _NUMBER.sub("", text).splitlines() if line.strip()]


def _reaches_end(file: Path, output: str) -> bool:
    """Whether the last lines of a file stand in an output. What head and sed -n leave out comes behind the lines they show."""
    try:
        with open(file, "rb") as f:
            f.seek(max(0, file.stat().st_size - _END_BYTES))
            end, shown = _lines(decode(f.read())[0])[-3:], _lines(output)
    except (OSError, ValueError):       # it is gone or no text
        return False
    return any(shown[i:i + len(end)] == end for i in range(len(shown) - len(end) + 1))


class Seen:
    """The content of each file when a tool of the agent last showed it or wrote it. By content and by the file itself: a name can be a link, and the clock of a drive can be ahead."""

    def __init__(self, kept: dict[str, str] | None = None) -> None:
        self._ids: dict[Path, str] = {Path(file): content for file, content in (kept or {}).items()}
        self.whole: Callable[[str, str], bool] = lambda tool, output: True       # whether an output of a tool reaches the agent uncut. Its loop knows

    def kept(self) -> dict[str, str]:
        """For the session, so that a koda that goes on with it need not read again what it has written itself."""
        return {str(file): content for file, content in list(self._ids.items())[-_MAX_KEPT:]}

    def note(self, file: Path, content: str = "") -> None:
        """content: its content_id from before it was read, where somebody may have changed it in between."""
        self._ids.pop(file, None)       # the one noted last stands last
        self._ids[file] = content or content_id(file)

    def current(self, file: Path) -> bool | None:
        """Whether the file still is what the agent knows, None when it has not seen it."""
        known = self._ids.get(file)
        return None if known is None else known == content_id(file)

    def watch(self, command: str, root: Path) -> Callable[[str], None]:
        """For a command that is about to run. What this returns is called with its output when it has ended: then the files that it has printed or made are known, and one that it has changed stays known, because the agent did that itself. A line that only looks has changed none, so what changed meanwhile was somebody else."""
        words, places = _WORD.findall(command), [root, *(root / folder for _, folder in _CD.findall(command))]
        before = {f: content_id(f) for f in _files(words, places)}
        known, looks = {f for f, content in before.items() if self._ids.get(f) == content}, only_looks(command, root)

        def ended(output: str) -> None:
            printed = {f for f in _printed(command, root) if _reaches_end(f, output)}
            if printed and not self.whole("run_command", output):
                printed = set()
            for f in _files(words, places) | printed:
                if f in printed or f in known or f not in before:
                    self.note(f, before.get(f, "") if looks else "")
        return ended
