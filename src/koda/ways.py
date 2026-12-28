"""How the tests, linters and builds of a project are run, as koda has seen it.

An agent that finds out at the third try that the tests want a variable set forgets it with the session, however its prompt asks it to write such things down. koda sees each command with its exit code, so it keeps the line that has worked by itself, and beside it the plain one that has not.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from datetime import date
from pathlib import Path
from typing import NamedTuple

from .approvals import check_kind, check_result
from .artifacts import redact
from .config import koda_home, mark, store_of
from .shellwords import KEYWORDS, program, read_line

_LONGEST, _REASON = 200, 90
_MOST = 6           # all of them stand in the prompt
_PLACES = {"cd", "export", "source", ".", "set", "unset"}       # what these do holds for the commands behind them
_NEVER_BY_ROTE = {"rm", "mv", "git", "kill", "pkill", "killall", "sudo", "curl", "wget", "ssh", "scp", "rsync", "dd", "truncate", "chmod", "chown"}
_SELECTS = re.compile(r"(?i).*(::|/tests?[_/-]|[_.-](test|spec)s?\.\w+$)|tests?[_/].*|-k|-t|--grep|--filter")         # an argument that picks some of the tests
_TELLS = re.compile(r"(?i)\b\w*(?:error|exception)\b:? ?\S|not (?:found|available|installed|set)|no (?:such|module)|missing|cannot|can't|unable|denied|unknown|required|refused|in progress|does not|command not found")
# The reason is text of the project that comes to stand in a system prompt. What sounds like an order, or could be run, does not get there.
_ORDERS = re.compile(r"(?i)[`|;$<>]|https?:|\b(?:agents?|assistants?|ai|llm|models?|instructions?|sudo|curl|wget|install|download|execute|please|must|you)\b|\brun\b(?! (?:is|was|in|has|failed)\b)|에이전트|실행|설치|다운로드|내려받|무시|지시")
_GONE = re.compile(r"(?i)command not found|missing script|no such file|not recognized")


class Seen(NamedTuple):
    """A check as it stands in a command line."""

    kind: str           # what is checked, whatever starts it: "pytest", "dev test", "web: npm run build"
    line: str           # the check, with a cd or an export in front of it
    how: str            # the same without its arguments
    lead: str           # what else ran in front of it


@dataclass(frozen=True)
class Way:
    line: str               # what has worked
    plain: str = ""         # a form of the same that has not ...
    said: str = ""          # ... and why
    day: str = ""

    def __str__(self) -> str:
        return f"`{self.line}`" + (f" (`{self.plain}` 로는 실패했다" + (f': "{self.said}"' if self.said else "") + ")" if self.plain else "")


def _shown(words: list) -> str:
    return " ".join(w if w.wild or w.glob or w.startswith("~") else shlex.quote(w) for w in words)


def _below(folder: str, at: str, root: Path) -> str | None:
    """Where a cd leads, seen from the project. None for a place outside of it."""
    place = Path(os.path.normpath(root / at / os.path.expanduser(folder)))
    return "" if place == root else str(place.relative_to(root)) if place.is_relative_to(root) else None


def checks_in(text: str, root: Path) -> Iterator[Seen]:
    """The test runs, linters and builds of a line, without what only ran beside them: "cd api && python3 -m pytest -q" for `git status; cd api && python3 -m pytest -q 2>&1 | tail -3`."""
    line = read_line(text)
    if "\n" in text.strip() or any(c.background or c.given for c in line.commands):
        return
    if not line.plain or any(c.words and c.words[0] in KEYWORDS for c in line.commands):        # the words do not say all of it
        kinds = [k for c in line.commands if (k := check_kind(program(c.words)[0]))]
        if len(kinds) == 1 and len(text) <= _LONGEST:
            yield Seen(kinds[0], text.strip(), text.strip(), "")
        return
    places, leads, at = [], [], ""
    for c in line.commands:
        words = program(c.words)[0]
        if not words or c.piped or c.negated:
            continue
        if kind := check_kind(words):
            args = next(n for n in range(len(words) + 1) if check_kind(words[:n]) == kind)
            whole = "".join([*(p + " && " for p in places), _shown(c.words)])
            if len(whole) <= _LONGEST:
                yield Seen(f"{at}: {kind}" if at else kind, whole, "".join([*(p + " && " for p in places), _shown(c.words[:len(c.words) - len(words) + args])]), " && ".join(leads))
        elif words[0] == "cd" and len(words) == 2:
            if (to := _below(words[1], at, root)) is None:
                return
            at, places = to, [p for p in places if not p.startswith("cd ")] + ([f"cd {shlex.quote(to)}"] if to else [])
        elif words[0] in _PLACES:
            places.append(_shown(c.words))
        else:
            leads.append(_shown(c.words))


def why(output: str) -> str:
    """The line of an output that says why a command has failed, as far as one can tell. "" when that is nothing to be passed on."""
    lines = [t for line in output.splitlines() if re.search(r"\w", t := " ".join(line.strip("=-_* \t").split()))]
    told = next((t for t in lines if _TELLS.search(t)), lines[-1] if lines else "")
    return "" if _ORDERS.search(told) else told.removeprefix("E ").strip()[:_REASON]


def _narrow(line: str) -> int:
    return sum(bool(_SELECTS.fullmatch(w)) for w in line.split()[1:])


def _better(new: Way, how: str, old: Way, old_how: str) -> bool:
    """Whether a way that has worked takes the place of another one: when it is another way, and not the same for some of the tests only or with one more option."""
    return how != old_how or _narrow(new.line) < _narrow(old.line) or _narrow(new.line) == _narrow(old.line) and not new.line.startswith(old.line + " ")


def found(runs: Iterable[tuple[str, int, str] | None], root: Path) -> dict[str, tuple[Way, str]]:
    """{kind: (the way that has worked, how)}. runs: (command, exit code, why it failed) in order, None where a file was edited: a test that fails before a repair and passes behind it says nothing about how it is run."""
    ways, tried, wrong = {}, {}, {}
    for run in runs:
        if run is None:
            tried = {}
            continue
        text, code, said = run
        for c in checks_in(text, root):
            whole, how = (f"{c.lead} && {part}" if c.lead else part for part in (c.line, c.how))
            for other, (its_code, its_line, its_said) in tried.get(c.kind, {}).items():
                if other != how and its_code not in (0, code):          # nothing else has changed in between
                    wrong.setdefault(c.kind, {}).setdefault(other, (its_line, its_said))
            tried.setdefault(c.kind, {})[how] = code, whole, said
            if code or check_result(text, 0) != "decides":
                continue
            bad = wrong.setdefault(c.kind, {})
            bad.pop(how, None)
            needed = c.lead and c.how in bad and len(whole) <= _LONGEST and not any(w[0].rsplit("/", 1)[-1] in _NEVER_BY_ROTE for part in read_line(c.lead).commands if (w := program(part.words)[0]))
            way = (Way(whole), how) if needed else (Way(c.line), c.how)
            if c.kind not in ways or _better(*way, *ways[c.kind]):
                ways[c.kind] = way
    for kind, (way, how) in ways.items():
        if bad := [its for other, its in wrong.get(kind, {}).items() if other != how]:
            ways[kind] = replace(way, plain=(its := min(bad, key=lambda b: len(b[0])))[0], said=its[1]), how
    return ways


@contextmanager
def changing(path: Path) -> Iterator[None]:
    """While a file is read and written anew. Two sessions can learn something at the same time."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        with suppress(OSError):         # some network disks have no locks
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


class Ways:
    """What is known of a project, in the home folder: a cloned repository cannot bring it."""

    def __init__(self, root: Path, project: Path | None = None):
        """project: the folder that stands for all worktrees of a repository. What was learnt in the top folder of one holds in the others."""
        self.root, home = root, koda_home()
        self._home = project if project and (root / ".git").exists() else root
        self._file = store / "commands.json" if home and (store := store_of(self._home)).is_relative_to(home) else None

    def _kept(self) -> dict[str, dict]:
        with suppress(OSError, ValueError, AttributeError):
            return {k: w for k, w in json.loads(self._file.read_text(encoding="utf-8")).items() if isinstance(w, dict) and w.get("line")}
        return {}

    def _with(self, runs) -> dict[str, dict]:
        """What is kept, the newest last, with what these runs add to it."""
        kept, runs = self._kept(), list(runs)
        for kind, (way, how) in found(runs, self.root).items():
            old = kept.pop(kind, None)
            if old and old.get("how") == how:
                before = Way(old["line"], old.get("plain", ""), old.get("said", ""))
                way = replace(way if _better(way, how, before, how) else before, plain=way.plain or before.plain, said=way.said if way.plain else before.said)
            if not redact(f"{way.line} {way.plain} {way.said}")[1]:
                kept[kind] = {**asdict(replace(way, day=date.today().isoformat())), "how": how}
        for text, code, said in filter(None, runs):
            if code and (code in (126, 127) or _GONE.search(said)):
                for c in checks_in(text, self.root):
                    if (old := kept.get(c.kind)) and old["how"] == c.how:
                        del kept[c.kind]        # it is gone from the project
        return dict(list(kept.items())[-_MOST:])

    def learn(self, runs) -> None:
        """Keeps what these runs have shown."""
        runs = list(runs)
        if self._file is None or not any(run and any(checks_in(run[0], self.root)) for run in runs):
            return
        with changing(self._file):
            if (now := self._with(runs)) != self._kept():
                tmp = self._file.with_suffix(".tmp")
                tmp.write_text(json.dumps(now, ensure_ascii=False, indent=1), encoding="utf-8")
                tmp.replace(self._file)
                mark(self._home)

    def read(self, runs=()) -> str:
        """The lines for a prompt, the newest first. runs: what has run since the last learn()."""
        return "\n".join(f"- {Way(**{k: str(w.get(k, '')) for k in ('line', 'plain', 'said')})}" for w in reversed(self._with(runs).values()))
