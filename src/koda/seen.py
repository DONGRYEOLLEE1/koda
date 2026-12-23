"""What the agent knows of the files, so that write_file does not take away what it has never seen."""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from pathlib import Path

from .approvals import simple_commands
from .files import content_id

_PRINTS = {"bat", "cat", "head", "less", "more", "nl", "sed", "tail"}      # the content of the files they are given
_WORD = re.compile(r"[^\s'\"`;|&<>()=,]+")
_CD = re.compile(r"\bcd\s+(['\"]?)([^\s'\";&|]+)\1")
_MAX_WORDS = 500


class Seen:
    """The content of each file when a tool of the agent last showed it or wrote it. By content and by the file itself: a name can be a link, and the clock of a drive can be ahead."""

    def __init__(self) -> None:
        self._ids: dict[Path, str] = {}

    def note(self, file: Path, content: str = "") -> None:
        """content: its content_id from before it was read, where somebody may have changed it in between."""
        self._ids[file] = content or content_id(file)

    def current(self, file: Path) -> bool | None:
        """Whether the file still is what the agent knows, None when it has not seen it."""
        known = self._ids.get(file)
        return None if known is None else known == content_id(file)

    def watch(self, command: str, root: Path) -> Callable[[], None]:
        """For a command that is about to run. What this returns is called when it has ended: then the files that it has printed or made are known, and one that it has changed stays known, because the agent did that itself."""
        places = [root, *(root / folder for _, folder in _CD.findall(command))]

        def files(words: Iterable[str]) -> set[Path]:
            found = set()
            for word in list(dict.fromkeys(words))[:_MAX_WORDS]:
                for place in places:
                    try:
                        if (place / word).is_file():
                            found.add((place / word).resolve())
                    except (OSError, ValueError, RuntimeError):
                        pass
            return found

        there = files(_WORD.findall(command))
        known = {f for f in there if self.current(f)}

        def ended() -> None:
            printed = files(w for c in simple_commands(command) or [] if c.words[0] in _PRINTS for w in c.words[1:])
            for f in files(_WORD.findall(command)):
                if f in printed or f in known or f not in there:
                    self.note(f)
        return ended
