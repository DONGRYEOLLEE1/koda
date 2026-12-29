"""The sub-agents of a session on the disk. Each has a file of its own with its conversation, written as it goes on, so that a report which has not reached the
agent is not lost when the user stops the turn or koda is gone."""
from __future__ import annotations

from pathlib import Path

from .transcript import Transcript


class SubAgents:
    """Those of one session. The number in an id is the order in which they came."""

    def __init__(self, folder: Path):
        self.folder = folder

    def new(self, role: str, title: str) -> tuple[str, Transcript]:
        """(its id, its conversation, which begins with who it is)."""
        numbers = [int(p.stem[1:]) for p in self.folder.glob("a*.jsonl") if p.stem[1:].isdecimal()]
        id = f"a{max(numbers, default=0) + 1}"
        log = Transcript(self.folder / f"{id}.jsonl")
        log.add("who", role=role, title=title)
        return id, log

    def report(self, id: str) -> str:
        """"" for one that left none, or whose file cannot be read any more."""
        try:
            log = Transcript.load(self.folder / f"{id}.jsonl")
        except (OSError, ValueError):
            return ""
        return log.answer_since(next((e.n for e in log.entries if e.kind == "user"), 0)).strip()
