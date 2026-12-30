"""What koda keeps from one session to the next: short entries about the person and about the project.

They lie in the home folder and not in the workspace, so a cloned repository cannot bring a memory of its own. Both files have a small hard limit. Whoever wants to add to a full one has to say what goes, because a model that tidies up by itself loses things.
"""
from __future__ import annotations

import fcntl
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path

from .artifacts import redact
from .config import koda_home, load_model_settings, mark, store_of
from .facts import fact, said
from .files import _ask_git
from .prompts import load_prompt
from .textfile import as_written, tame
from .words import phrase

SCOPES = ("user", "project")
_LINE = re.compile(r"(?:[-*] )?(?:(\d{4}-\d\d-\d\d) )?(.+)")      # a line somebody wrote by hand counts too


class MemoryFull(ValueError):
    """Its text tells the agent what to do. Somebody who types /remember cannot name an entry to replace."""


class WouldLose(ValueError):
    """An entry goes as a whole, and neither the words to replace nor the new ones speak of all that is in it."""


_LITTLE = 24        # bytes, which say about as much in one script as in another: a few words that only frame the rest


def _loses(entry: str, part: str, text: str) -> bool:
    """Whether more than a few words of an entry are in neither `part` nor `text`."""
    rest = entry.replace(part, "\n", 1)
    same = [False] * len(rest)
    for block in SequenceMatcher(None, rest, text, autojunk=False).get_matching_blocks():
        if block.size > 2:          # shorter ones are in any two texts
            same[block.a:block.a + block.size] = [True] * block.size
    return len("".join(c for c, kept in zip(rest, same) if c.isalnum() and not kept).encode()) > _LITTLE


def _find(entries: list[tuple[str, str]], part: str) -> tuple[str, list[int]]:
    """(the words as they stand in an entry, where they do). Models copy the day in front of an entry along from the list."""
    part = " ".join(part.split())
    bare = m.group(2) if (m := _LINE.fullmatch(part)) else part
    for words in filter(None, (part, bare)):
        if hits := [i for i, (_, text) in enumerate(entries) if words in text]:
            return words, hits
    return part, []


def parse_remember(arg: str) -> tuple[str, str]:
    """(scope, text) of what stands behind /remember, project where no scope is named."""
    head, _, rest = arg.strip().partition(" ")
    return (head, rest.strip()) if head in SCOPES and rest.strip() else ("project", arg.strip())


def quoted(proof: str, words: str) -> bool:
    """Whether the words hold the proof. Only letters and digits count: marks, spaces and line breaks are what models change when they copy."""
    proof, words = ("".join(filter(str.isalnum, text)) for text in (proof, words))
    return bool(proof) and proof in words


def project_of(root: Path) -> Path:
    """The folder that stands for the project: all worktrees of a repository are one. The common directory of a submodule or a bare clone is not called .git and stands for itself, because the folder above it holds others too."""
    with suppress(TimeoutError):
        if not (r := _ask_git(root, "rev-parse", "--git-common-dir")):
            return root
        common = (root / os.fsdecode(r.stdout).strip()).resolve()           # git can say absolute paths by itself only since 2.31
        if common != root and _ask_git(root, "check-ignore", "-q", "."):       # inside a home folder that is itself a repository, with everything ignored
            return root
        return common.parent if common.name == ".git" else common
    return root


_OLD_FILES = ("memory/semantic.md", "memory/procedural.md", "memory/episodic.md", "memory.md")


def left_in(root: Path) -> list[str]:
    """What a koda before 0.2 has remembered in the folder itself. This and take_over() go with 0.4."""
    lines = []
    for path in (root / ".koda" / name for name in _OLD_FILES):
        if os.path.isfile(path):
            with suppress(OSError):
                lines += [m.group(2).strip() for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if (m := _LINE.fullmatch(line.strip()))]
    return lines


@contextmanager
def _changing(path: Path) -> Iterator[None]:
    """While a file is read and written anew. Two sessions can learn something at the same time."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        with suppress(OSError):         # some network disks have no locks
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _lines(entries) -> str:
    return "\n".join(f"- {day} {text}" if day else f"- {text}" for day, text in entries)


class Memory:
    def __init__(self, ws_root: str | Path):
        self._root = Path(ws_root).resolve()
        home, self.project = koda_home(), project_of(self._root)
        self._files = {"user": home / "memory" / "user.md"} if home else {}
        if home and (store := store_of(self.project)).is_relative_to(home):       # one in the workspace can have come with the repository
            self._files["project"] = store / "memory.md"

    def _file(self, scope: str) -> Path | None:
        if scope not in SCOPES:
            raise ValueError(f"no such scope: {scope}")
        return self._files.get(scope)

    def entries(self, scope: str) -> list[tuple[str, str]]:
        """[(day it was written, text)], oldest first."""
        path = self._file(scope)
        try:
            lines = as_written(path.read_bytes()).splitlines() if path else []
        except OSError:
            lines = []
        return [(m.group(1) or "", m.group(2).strip()) for line in lines if (m := _LINE.fullmatch(line.strip()))]

    def items(self, scope: str) -> list[str]:
        return [text for _, text in self.entries(scope)]

    def take_over(self) -> tuple[int, int]:
        """The entries an older koda has left in the workspace, once the user has said that they are theirs: (how many are here now, how many did not fit)."""
        lines, left = left_in(self._root), 0
        for line in lines:
            try:
                self.remember(line)
            except ValueError:
                left += 1
        return len(lines) - left, left

    def read(self) -> str:
        """The text for a prompt, "" when nothing is remembered."""
        kept = {scope: _lines(self.entries(scope)) for scope in SCOPES}
        return load_prompt("memory").format(**{place: text or "(none)" for place, text in kept.items()}) if any(kept.values()) else ""

    def told(self) -> str:
        """The same for the person."""
        kept = {scope: _lines(self.entries(scope)) for scope in SCOPES}
        return "\n\n".join(f"### {phrase(f'memory.of_{scope}')}\n{text or phrase('memory.none')}" for scope, text in kept.items()) if any(kept.values()) else ""

    def holding(self, part: str, scope: str) -> str:
        """The one entry with these words in it, which `replaces` would take away as a whole. "" when there is none, or more than one."""
        _, hits = _find(entries := self.entries(scope), part)
        return entries[hits[0]][1] if len(hits) == 1 else ""

    def remember(self, text: str, scope: str = "project", replaces: str = "") -> bool:
        """Adds an entry, or puts it in the place of the one that contains `replaces`. An empty text removes that one. False when it is there already. ValueError with the reason when it cannot be kept."""
        path = self._file(scope)
        text = " ".join(tame(text).split())
        if path is None:
            raise ValueError(fact("memory_no_home"))
        if redact(text)[1]:
            raise ValueError(fact("memory_secret"))
        with _changing(path):
            entries = self.entries(scope)
            part, hits = _find(entries, replaces)
            if part:
                if len(hits) != 1:
                    raise ValueError(f"Entries with '{replaces}' in them: {len(hits)}. Write it so that it points to only one. The entries now:\n" + _lines(entries))
                day, old = entries.pop(hits[0])
                text = text.removeprefix(f"{day} ")         # copied along from the list
                if _loses(old, part, text):
                    raise WouldLose("An entry is replaced as a whole. What is in this entry and not in text goes away with it, so write what is to stay into text as well and call again. "
                                    f"If all of it is to go, write the whole entry into replaces. The entry now:\n- {old}")
            elif not text:
                raise ValueError(fact("memory_empty"))
            known = text.casefold() in [t.casefold() for _, t in entries]
            if known and not part:
                return False
            if text and not known:
                entries.append((date.today().isoformat(), text))
                if len(_lines(entries)) > (room := load_model_settings().koda_memory_max_chars):
                    raise MemoryFull(f"The memory is full ({room} characters). Point with replaces to one entry that is outdated or matters less, and replace it. The entries now:\n" + _lines(entries[:-1]))
            if path.is_file():
                path.with_suffix(".bak").write_bytes(path.read_bytes())
            tmp = path.with_suffix(".tmp")
            tmp.write_text(_lines(entries) + "\n" * bool(entries), encoding="utf-8")
            tmp.replace(path)
        if scope == "project":
            mark(self.project)
        return True

    def refused(self, e: Exception) -> str:
        """Why an entry was not kept, for the user."""
        if isinstance(e, MemoryFull):
            files = phrase("memory.or").join(str(p) for p in self._files.values() if p.is_file())
            return phrase("memory.full", files=files)
        return phrase("memory.not_kept", why=e)
