"""What the agent knows of the files, so that write_file does not take away what it has never seen."""
from __future__ import annotations

from pathlib import Path

from .files import content_id

_MOST = 1000        # files a session remembers


class Seen:
    """The content of each file when a file tool of the agent last showed all of it or wrote it.
    By content and by the file itself: a name can be a link, and the clock of a drive can be ahead."""

    def __init__(self, kept: dict[str, str] | None = None) -> None:
        self._ids: dict[Path, str] = {Path(file): content for file, content in (kept or {}).items()}
        self._pages: dict[Path, tuple[str, set[int], int]] = {}         # of files shown in parts: (content, lines the agent has seen of it, how many there are)

    def kept(self) -> dict[str, str]:
        """For the session, so that a koda that goes on with it need not read again what it has written itself."""
        return {str(file): content for file, content in list(self._ids.items())[-_MOST:]}

    def known(self) -> dict[str, str]:
        """The same with the files it has seen a part of: what may have changed since."""
        return {**{str(file): content for file, (content, *_) in list(self._pages.items())[-_MOST:]}, **self.kept()}

    def note(self, file: Path, content: str = "") -> None:
        """content: its content_id from before it was read, where somebody may have changed it in between."""
        self._pages.pop(file, None)
        self._ids.pop(file, None)       # the one noted last stands last
        self._ids[file] = content or content_id(file)

    def note_lines(self, file: Path, content: str, lines: range, total: int) -> None:
        """Some lines of a file were shown. Whoever has read the last page only would put it in place of the whole file."""
        known, before, _ = self._pages.get(file, ("", set(), 0))
        shown = {*lines, *(before if known == content else ())}
        self._pages[file] = content, shown, total
        if len(shown) >= total:
            self.note(file, content)

    def forget(self, file: Path) -> None:
        """What a tool has shown of it had no room in the window, so the agent does not know it."""
        self._ids.pop(file, None)
        self._pages.pop(file, None)

    def not_shown(self, file: Path) -> str:
        """The first lines the agent has not seen of a file it knows a part of, such as "401-800", "" where it knows none."""
        content, shown, total = self._pages.get(file, ("", set(), 0))
        if not total or content != content_id(file):
            return ""
        first = next(n for n in range(1, total + 1) if n not in shown)
        return f"{first}-{next((n - 1 for n in range(first, total + 1) if n in shown), total)}"

    def current(self, file: Path) -> bool | None:
        """Whether the file still is what the agent knows, None when it has not seen it."""
        known = self._ids.get(file)
        return None if known is None else known == content_id(file)
