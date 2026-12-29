"""The sub-agents of a session on the disk. Each has a file of its own: its role and its title, its conversation, and how each piece of its work has ended.
So a later request, or another koda, can give it more to do."""
from __future__ import annotations

from pathlib import Path

from .seen import Seen
from .transcript import Transcript


class SubAgent:
    def __init__(self, id: str, log: Transcript):
        """log: its conversation, which begins with who it is."""
        self.id, self.log = id, log
        self.role, self.title = log.entries[0].data["role"], log.entries[0].data["title"]
        piece = log.last("piece")
        self.seen = Seen(piece.data["seen"] if piece else None)
        self.knows = piece.data["knows"] if piece else {}       # every file it has seen something of, and what that was

    @property
    def ended(self) -> str:
        """How its newest piece of work has ended, "killed" when koda was gone before that."""
        piece = self.log.last("piece")
        return piece.data["ended"] if piece and self.log.unfinished < 0 else "killed"

    @property
    def report(self) -> str:
        start = next((e.n for e in reversed(self.log.entries) if e.kind == "user"), 0)
        return self.log.answer_since(start).strip()

    def did(self) -> dict[int, str]:
        """What each finished piece has changed, by the entry it began at."""
        return {e.data["began"]: ", ".join(e.data["files"]) for e in self.log.entries if e.kind == "piece"}

    def closes(self, ended: str, began: int, files: list[str]) -> None:
        self.log.add("piece", ended=ended, began=began, files=files, seen=self.seen.kept(), knows=self.seen.known())


class SubAgents:
    """Those of one session. The number in an id is the order in which they came."""

    def __init__(self, folder: Path):
        self.folder = folder

    def _numbers(self) -> list[int]:
        return sorted(int(p.stem[1:]) for p in self.folder.glob("a*.jsonl") if p.stem[1:].isdecimal())

    @property
    def ids(self) -> list[str]:
        return [f"a{n}" for n in self._numbers()]

    def new(self, role: str, title: str) -> SubAgent:
        id = f"a{max(self._numbers(), default=0) + 1}"
        log = Transcript(self.folder / f"{id}.jsonl")
        log.add("who", role=role, title=title)
        return SubAgent(id, log)

    def load(self, id: str) -> SubAgent:
        """As the disk has it: another window can have worked in this session since. OSError or ValueError when it cannot be read."""
        log = Transcript.load(self.folder / f"{id}.jsonl")
        if not log.entries or log.entries[0].kind != "who":
            raise ValueError(f"{id} does not say who it is")
        return SubAgent(id, log)
