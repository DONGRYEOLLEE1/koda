"""What the agent knows of the files, so that write_file does not take away what it has never seen."""
from __future__ import annotations

from pathlib import Path

from .files import content_id

_MOST = 1000        # files a session remembers


class Seen:
    """The content of each file when a file tool of the agent last showed it to its end or wrote it.
    By content and by the file itself: a name can be a link, and the clock of a drive can be ahead."""

    def __init__(self, kept: dict[str, str] | None = None) -> None:
        self._ids: dict[Path, str] = {Path(file): content for file, content in (kept or {}).items()}

    def kept(self) -> dict[str, str]:
        """For the session, so that a koda that goes on with it need not read again what it has written itself."""
        return {str(file): content for file, content in list(self._ids.items())[-_MOST:]}

    def note(self, file: Path, content: str = "") -> None:
        """content: its content_id from before it was read, where somebody may have changed it in between."""
        self._ids.pop(file, None)       # the one noted last stands last
        self._ids[file] = content or content_id(file)

    def current(self, file: Path) -> bool | None:
        """Whether the file still is what the agent knows, None when it has not seen it."""
        known = self._ids.get(file)
        return None if known is None else known == content_id(file)
