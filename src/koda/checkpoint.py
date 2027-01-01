"""The workspace before and after a turn that changes it: the verifier's evidence and the source of /undo.

A snapshot is a tree in a git directory of koda's own, so the user's repository, index and stash are never touched, and an
unchanged file costs nothing the second time.

What a turn has changed is the difference of two snapshots. Its edit tools say which files they have been at. Whatever else
differs a command of the turn has changed, or the user, or another session. Nobody can tell which, so it is marked, and an
undo takes it back only when the user has agreed to that as well.

Credentials, very large files and what git ignores are not copied. They stay where they are, and an undo names them. It asks
the disk before it touches a path, and moves files out of the way instead of deleting them.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from functools import lru_cache
from itertools import islice
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4

from .credentials import names_secret, redact
from .config import store_of
from .diffs import MAX_TOTAL_CHARS, fair_share
from .editlock import writing
from .facts import fact, stored
from .files import (
    GIT_TIMEOUT_S,
    LARGE_BYTES,
    _ask_git,
    above,
    behind_link,
    blob_id,
    content_id,
    fold,
    is_ignored_dir,
    list_project,
    locked,
    readable,
    split_names,
    stat_of,
)
from .textfile import decode_lines, printable, write_atomic

_BATCH = 10_000                         # files read by one git process
_PAUSE_S = 600                          # before a folder that is too large is tried again
_MAX_IGNORED_BYTES = 1024 * 1024        # of a single file that git ignores, such as config.local.json
_MAX_IGNORED = 2000                     # of them. More are data and no settings
_MAX_LISTED = 60                        # changed files named to the verifier
_A_LOOK = 600                           # characters of the diff of a file. With less it is a name and a note
_ADDED_CHARS = 6_000                    # for new files at least, when there are too many files to look at all of them
_FOR_NOTE = 100
_MAX_EMPTY = 1_000                      # empty folders a snapshot remembers
_AROUND = 10                            # lines of the diff around a change
_MAX_DIFF_BYTES = 32 * 1024 * 1024      # read before it is cut for the verifier
_KEPT_DAYS = 7                          # snapshots, and with them the way back
_UNDONE_DAYS = 60                       # what an undo has put aside
_DAY_S = 86400
_LINK = "120000"                        # mode of a symbolic link in git's output
_UNKEPT = "160000"                      # git's mode for what lies in another repository, here for a file whose content koda does not keep
_MORE = "…"                             # in the list for the verifier: there is more than is named
_BESIDE = re.compile(r"(?m)^(@@ -\S+ \+\S+ @@).+")         # what git writes beside the place of a change
_PATH_ESCAPES = str.maketrans({
    **{chr(n): f"\\{n:03o}" for n in (*range(32), 127)},
    "\a": r"\a", "\b": r"\b", "\t": r"\t", "\n": r"\n", "\v": r"\v", "\f": r"\f", "\r": r"\r", '"': r'\"', "\\": r"\\",
})
_SETTINGS = [
    "-c", "core.autocrlf=false",
    "-c", "core.quotePath=false",
    "-c", "core.precomposeUnicode=false",       # on macOS git would turn a decomposed Korean name into another one
    "-c", "core.fsmonitor=false",
    "-c", f"core.hooksPath={os.devnull}",
    "-c", "gc.auto=0",
]
_too_large: dict[Path, float] = {}      # folders whose files cannot even be listed in time, and when to try again
_ask_all: set[Path] = set()             # folders with a file that cannot be read although its owner and mode say so, see Checkpoints._holds()


class Edit(NamedTuple):
    """A call of an edit tool, from the file's side: the files.content_id it found and the one it left, None when it was stopped halfway."""

    found: str
    left: str | None


class Change(NamedTuple):
    """A file that differs between two snapshots, with the ids of its content, "" where there was none."""

    path: str               # ends with "/" for a folder that git ignores
    old: str
    new: str
    old_mode: str = ""
    new_mode: str = ""
    was: str = ""           # its name before the turn, where it has got another one
    own: bool = False       # whether nothing but the edit tools of the turn has changed it

    @property
    def mark(self) -> str:
        return "A" if not self.old else "M" if self.new else "D"

    @property
    def kept(self) -> bool:
        """Whether koda has the content of both sides."""
        return _UNKEPT not in (self.old_mode, self.new_mode)

    @property
    def can_go_back(self) -> bool:
        """What would be put aside has to be known as well, unless the turn itself has made it."""
        return self.old_mode != _UNKEPT and (self.own or self.kept)

    def __str__(self) -> str:
        """The line for the verifier. prompts/verifier.md says what the marks mean."""
        name = f"R {self.was} → {self.path}" if self.was else f"{self.mark} {self.path}"
        return name + " ?" * (not self.own) + " *" * (not self.kept)


class Work(NamedTuple):
    """What is different after a turn."""

    changes: list[Change]
    quiet: list[Change]         # files git ignores that only commands have written: logs and caches, no work to speak of
    stays: dict[str, str]       # places no undo touches: where the thing there was before, "" when it is new or nobody knows


def _diff_path(side: str, path: str) -> str:
    """Even with core.quotePath=false, git C-quotes each side of a diff header that contains a quote, backslash or ASCII control character."""
    escaped = path.translate(_PATH_ESCAPES)
    return f'"{side}/{escaped}"' if escaped != path else f"{side}/{path}"


def _review_diff(parts: list[str], own: set[str], primary: set[str], missing: int) -> str:
    """What the verifier sees of many files. A build adds hundreds and a command can change or delete as many, so with one share for each nothing would be left
    of the agent's own edit. That comes first. Of very many others the changed ones go before the new ones. own, primary: first lines of parts."""
    if not missing and sum(map(len, parts)) <= MAX_TOTAL_CHARS:
        return "".join(parts)
    mine, main, added = [], [], []
    for part in parts:
        head = part.partition("\n")[0]
        (mine if head in own else main if head in primary else added).append(part)
    first, unseen = _looked_at(mine, MAX_TOTAL_CHARS * 2 // 3 if main or added else MAX_TOTAL_CHARS - _FOR_NOTE)
    room, new, unseen_new = MAX_TOTAL_CHARS - _FOR_NOTE - len(first), "", 0
    if len(main) + len(added) <= room // _A_LOOK:       # what a patch or a script has made can be the very thing that was asked for
        others, unseen_others = fair_share([*main, *added], room), 0
    else:
        new, unseen_new = _looked_at(added, max(_ADDED_CHARS, room - sum(map(len, main))))
        others, unseen_others = _looked_at(main, room - len(new))
    missing += unseen + unseen_new + unseen_others
    return first + others + (f"\n... (diffs of files left out: {missing})\n" if missing else "") + new


def _looked_at(parts: list[str], room: int) -> tuple[str, int]:
    """(as many of them, from both ends, as there is room to look at, how many are left out)"""
    n = room // _A_LOOK // 2
    seen = parts if len(parts) <= 2 * n or sum(map(len, parts)) <= room else [*parts[:n], *parts[-n:]]
    return fair_share(seen, room), len(parts) - len(seen)


class Plan(NamedTuple):
    """What an undo can do as things are now."""

    own: list[Change]           # changed by the edit tools of the turn and nobody else
    others: list[Change]        # changed by a command of the turn, by the user or by another session. Nobody knows which
    stays: dict[str, str]       # as in Work, with what has changed since
    ran: list[str] = []         # the commands of the turn, and what it has asked of servers
    changed_since: frozenset[str] = frozenset()

    @property
    def without_others(self) -> dict[str, str]:
        """What stays when the others stay, too."""
        renamed = {c.was for c in self.others}
        return self.stays | {c.path: c.was for c in self.others if c.path not in renamed}


def _stand_in(st: os.stat_result) -> str:
    """In place of the id of a content that is not kept: the same when the file is moved, another one when it is written."""
    return blob_id(f"{st.st_size} {st.st_mtime_ns}".encode())


def _covers(left_out: Iterable[str], path: str) -> bool:
    """Whether path, or a folder above it, was left out of a snapshot."""
    return path in left_out or any(folder in left_out for folder in above(path))


def _is_rebuilt(folder: str) -> bool:
    """Whether nobody misses a folder: packages and caches are made again, the history of a repository is not."""
    return is_ignored_dir(Path(folder).name) and Path(folder).name != ".git"


class _Tools:
    """What the edit tools of a turn have done. A call can spell a name in another way than the disk does."""

    def __init__(self, edits: dict[str, list[Edit]]):
        self._edits = edits
        self._by_name = {fold(path): calls for path, calls in edits.items()}
        self._deleted = {fold(path) + "/" for path, calls in edits.items() if calls[-1].left == ""}

    def at(self, path: str) -> list[Edit]:
        return self._edits.get(path) or self._by_name.get(fold(path), [])

    def took_away(self, path: str) -> bool:
        """Whether they have deleted a file, or a folder above it."""
        return any(fold(place) in self._deleted for place in (path + "/", *above(path)))

    def alone_at(self, c: Change, content: str) -> bool:
        """Whether each time a tool came to a file, and at the end, it was as the one before had left it. content: what it holds now."""
        calls, known = self.at(c.path), None if c.old_mode == _UNKEPT else c.old        # None: nobody knows
        for call in calls:
            # A cancelled writer could still be waiting on its lock. Another window may have made the entire change.
            if call.left is None or known not in (None, call.found):
                return False
            known = call.left
        return bool(calls) and known == content if c.new else self.took_away(c.path)


def way_back(root: Path, before: str | None, edits: dict[str, list[Edit]], ran: list[str] | None = None, after: str = "") -> dict | None:
    """What /undo needs of a turn that began at a snapshot, None when it has changed nothing. {"why": ...} when there is no way back.

    ran: what else than its edit tools can have changed files for it, commands and tools of servers. None: nobody knows.
    after: a snapshot from the end of the turn, when there is one already.
    """
    if not before:
        return {"why": stored(fact("no_way_back_start"))}
    try:
        checkpoints = Checkpoints(root)
        record = checkpoints.record(before, after or checkpoints.take(like=before), edits, ran)
    except Exception as e:          # nor must a fault of koda's own cost the user the turn
        return {"why": stored(fact("no_way_back_end", why=e if str(e) else type(e).__name__))}
    return {"record": record} if record else None


class Checkpoints:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.dir = store_of(self.root) / "checkpoints"
        self._borrowed = self._project_objects()
        self._about = lru_cache(maxsize=8)(self._read_about)

    # --- git plumbing ---

    def _project_objects(self) -> dict:
        """The objects of the project's own repository, for reading, so that the first snapshot does not store every file again."""
        with suppress(TimeoutError):
            if r := _ask_git(self.root, "rev-parse", "--git-path", "objects"):
                return {"GIT_ALTERNATE_OBJECT_DIRECTORIES": str((self.root / os.fsdecode(r.stdout).rstrip("\n")).resolve())}
        return {}

    def _git(self, *args: str, stdin=None, stdout=subprocess.PIPE, borrow: bool = True) -> bytes:
        """stdin: bytes or an open file. stdout: an open file for output that need not fit into memory."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
            "GIT_DIR": str(self.dir),
            "GIT_COMMON_DIR": str(self.dir),
            "GIT_WORK_TREE": str(self.root),
            "GIT_INDEX_FILE": str(self.dir / "index"),
            "GIT_LITERAL_PATHSPECS": "1",
            "GIT_DEFAULT_HASH": "sha1",
            "GIT_NO_LAZY_FETCH": "1",           # a store can have come with the project, so nothing its config names may start a program
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "LC_ALL": "C",
            **(self._borrowed if borrow else {}),
        }
        given = {"input": stdin} if isinstance(stdin, bytes) else {"stdin": stdin or subprocess.DEVNULL}
        try:
            r = subprocess.run(["git", *_SETTINGS, *args], cwd=str(self.root), env=env, stdout=stdout, stderr=subprocess.PIPE, timeout=GIT_TIMEOUT_S, **given)
        except subprocess.TimeoutExpired:
            raise TimeoutError(fact("git_slow", command=args[0], seconds=GIT_TIMEOUT_S)) from None
        if r.returncode:
            raise OSError(r.stderr.decode("utf-8", "replace").strip()[:300])
        return r.stdout or b""

    @staticmethod
    def _lines(names: Iterable[str], end: bytes = b"\n") -> bytes:
        return b"".join(n.encode("utf-8", "surrogateescape") + end for n in names)

    @contextmanager
    def _alone(self) -> Iterator[None]:
        """For the one koda that writes into the store. An index.lock that is there then belongs to a git that was killed."""
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / "koda.lock", "w") as f:
            if not locked(f, GIT_TIMEOUT_S):
                raise TimeoutError(fact("store_busy", folder=self.dir))
            (self.dir / "index.lock").unlink(missing_ok=True)
            yield

    def _prune(self) -> None:
        """Once a day the objects of old snapshots go."""
        said = self.dir / "pruned"
        if said.exists() and time.time() - said.stat().st_mtime < _DAY_S:
            return
        said.touch()
        with suppress(OSError):         # a snapshot can need a tree that the project has dropped since. That ends when it is old enough
            self._git("prune", f"--expire={_KEPT_DAYS}.days.ago")

    def _store(self, data: dict) -> str:
        return self._git("hash-object", "-w", "--stdin", stdin=json.dumps(data).encode(), borrow=False).decode().strip()

    # --- snapshots ---

    def take(self, like: str | None = None) -> str:
        """The id of a snapshot of the folder as it is now, "" when there can be none: no git, or too many files.

        like: the snapshot it will be compared with. A failure is an OSError then: "" would say that there was none from the beginning.
        """
        if like == "" or like is None and _too_large.get(self.root, 0) > time.monotonic():
            return ""
        with suppress(OSError), self._alone():
            for borrow, ask in ((True, self.root in _ask_all), (True, True), (False, True)):
                try:
                    taken = self._take(borrow, ask)
                    if ask and borrow:
                        _ask_all.add(self.root)
                    return taken
                except TimeoutError:        # nor would another try be any faster
                    break
                except (OSError, ValueError, RecursionError):
                    (self.dir / "index").unlink(missing_ok=True)        # it is damaged, or names objects of a repository that is gone
        if like is None:
            return ""
        raise OSError(fact("no_way_back_after"))

    def _take(self, borrow: bool, ask: bool) -> str:
        """borrow: takes what the project's own repository has already read. ask: see _holds()."""
        if not (self.dir / "HEAD").is_file():
            self._git("init", "-q")
        self._prune()
        # No line-ending conversion, LFS or other filter, whether the project's .gitattributes or this file asks for one.
        write_atomic(self.dir / "info" / "attributes", b"* -text -filter -ident !diff !working-tree-encoding\n")
        begun = time.time_ns()
        try:
            listing = list_project(self.root, GIT_TIMEOUT_S)
        except TimeoutError:
            _too_large[self.root] = time.monotonic() + _PAUSE_S
            raise
        apart = {n: st for n in listing.left_out if not n.startswith(".koda/") and (st := stat_of(self.root, n))}
        small = {n: st for n, st in apart.items() if not n.endswith("/") and st.st_size <= _MAX_IGNORED_BYTES and self._holds(n, st, ask)}
        small = small if len(small) <= _MAX_IGNORED else {}
        files = {n: st for n, st in listing.files.items() if self._holds(n, st, ask)} | small
        self._write_index(files, {n: st for n, st in listing.files.items() if n not in files and stat.S_ISREG(st.st_mode)}, borrow)
        about = {
            "begun": begun,
            "empty": [*islice(self._empty(apart), _MAX_EMPTY)],
            "ignored": sorted(small),
            "left_out": {n: st.st_ino for n, st in apart.items() if n not in small},        # the disk gives a thing a number, which it keeps when it is moved
            "closed": {n: stat.S_IMODE(st.st_mode) for n, st in files.items() if stat.S_ISREG(st.st_mode) and st.st_mode & 0o044 != 0o044},
        }
        tree = self._git("write-tree", borrow=borrow).decode().strip()
        entries = f"100644 blob {self._store(about)}\tabout\n040000 tree {tree}\tfiles\n"
        return self._git("mktree", stdin=entries.encode(), borrow=borrow).decode().strip()

    def _empty(self, apart: Iterable[str]) -> Iterator[str]:
        """The folders without a file, which a tree of git does not hold. A program can need them."""
        for top in split_names(self._git("ls-files", "--others", "--directory", "-z")):
            for place, inside, _ in os.walk(self.root / top) if top.endswith("/") and not _covers(apart, top) else ():
                name = os.path.relpath(place, self.root) + "/"
                inside[:] = [folder for folder in inside if f"{name}{folder}/" not in apart]
                yield name

    def _write_index(self, files: dict[str, os.stat_result], unkept: dict[str, os.stat_result], borrow: bool) -> None:
        """Reads the files that have changed since the last time, and gives those that are not kept a stand-in."""
        gone = set(split_names(self._git("ls-files", "-z"))) - files.keys() - unkept.keys()
        entries = [f"0 {'0' * 40}\t{n}" for n in gone] + [f"{_UNKEPT} {_stand_in(st)}\t{n}" for n, st in unkept.items()]
        if entries:
            self._git("update-index", "--add", "--replace", "-z", "--index-info", stdin=self._lines(entries, b"\0"))
        # In parts, so that what was read stays in the index when the time is over: a very large folder is done after a few turns.
        names, until = sorted(files), time.monotonic() + GIT_TIMEOUT_S
        for i in range(0, len(names), _BATCH):
            if time.monotonic() > until:
                raise TimeoutError(fact("files_slow", n=len(names), seconds=GIT_TIMEOUT_S))
            part = self._lines(names[i:i + _BATCH], b"\0")
            self._git("update-index", "--add", "--remove", "--replace", "-z", "--stdin", stdin=part, borrow=borrow)

    def _holds(self, name: str, st: os.stat_result, ask: bool) -> bool:
        """Whether a snapshot keeps the content of a file. Credentials are never copied, but a link to them only says where they are.
        ask: the system for each file whether it can be read, which takes more than half of the time for a snapshot. Its owner and mode say so nearly
        always, and where they do not, the snapshot fails and is taken once more."""
        if stat.S_ISLNK(st.st_mode):
            return True
        if not stat.S_ISREG(st.st_mode) or st.st_size > LARGE_BYTES or names_secret(name):
            return False
        return not ask and st.st_uid == os.geteuid() and bool(st.st_mode & stat.S_IRUSR) or os.access(os.path.join(self.root, name), os.R_OK)

    def _read_about(self, snap: str) -> dict:
        """What a snapshot says beside its files, see _take()."""
        about = json.loads(self._git("cat-file", "blob", f"{snap}:about"))
        if isinstance(about["left_out"], list):         # by koda 0.2.0
            numbers = {path: about["numbers"].get(path, [0])[0] for path in about["left_out"]}
            about |= {"left_out": numbers, "begun": (self.dir / "objects" / snap[:2] / snap[2:]).stat().st_mtime_ns, "closed": about["modes"]}
        return about

    def held(self, snap: str, path: str) -> bytes | None:
        """What a file held at the time of a snapshot, None when the snapshot does not say."""
        try:
            return self._git("cat-file", "blob", f"{snap}:files/{path}") if snap else None
        except (OSError, ValueError):
            return None

    # --- what has changed ---

    def _diff(self, before: str, after: str) -> list[Change]:
        """Every file that differs. A renamed one counts twice: its old name is gone, and the new one says where it comes from."""
        found = self._git("diff-tree", "-r", "-z", "-M", "--ignore-submodules=none", f"{before}:files", f"{after}:files")
        fields, changes = iter(split_names(found)), []
        for head in fields:
            old_mode, new_mode, old, new, mark = head[1:].split(" ")
            path = next(fields)
            if mark.startswith("R"):
                changes += [Change(path, old, "", old_mode), Change(next(fields), "", new, "", new_mode, was=path)]
            else:
                changes.append(Change(path, old.strip("0") and old, new.strip("0") and new, old_mode, new_mode))
        return changes

    def _left_out(self, before: dict[str, int], after: dict[str, int], edits: dict[str, list[Edit]]) -> list[Change]:
        """The same for what the snapshots have left out, as far as that is known. The number on the disk stands for the content."""
        come = after.keys() - before.keys()
        gone = {path for path in before.keys() - after.keys() if not _is_rebuilt(path)}
        changes = [Change(path, "", str(after[path]), _UNKEPT, _UNKEPT) for path in come]
        changes += [Change(path, str(before[path]), "", _UNKEPT, _UNKEPT) for path in gone]
        both = before | after
        for path, calls in edits.items():
            content = content_id(self.root / path)
            if path not in come | gone and _covers(both, path) and content not in ("folder", calls[0].found):
                changes.append(Change(path, calls[0].found, content, _UNKEPT, _UNKEPT))
        return changes

    def _old_place(self, path: str, places: dict[int, str]) -> tuple[str, str]:
        """(a place, where it was before) when the first snapshot had left out this file, or a folder it lies in, under another name."""
        for place in (path, *reversed(above(path))):
            old = places.get(st.st_ino, "") if (st := stat_of(self.root, place)) else ""
            if old and (Path(old).name == Path(place).name or not _is_rebuilt(old)):        # some disks give the number of what is gone to the next thing
                return place, old
        return "", ""

    def _work(self, before: str, after: str, edits: dict[str, list[Edit]], ran: list[str] | None) -> Work:
        """edits: the calls of the edit tools of the turn, by file and in order. ran: see way_back()."""
        was, now, tools = self._about(before), self._about(after), _Tools(edits)
        raw = self._diff(before, after) + self._left_out(was["left_out"], now["left_out"], edits)
        if ran == []:       # then a file that no edit tool was at is the work of somebody else
            raw = [c for c in raw if tools.at(c.path) or tools.took_away(c.path)]
        ignored = {*was["ignored"], *now["ignored"], *now["left_out"]}
        places = {number: path for path, number in was["left_out"].items() if number}
        spelled = {fold(c.path): c.path for c in raw if not c.old}          # a disk that ignores case finds a new name under the old one, too
        held = {c.old for c in raw if c.old_mode != _UNKEPT}                # contents that come back at their old places
        changes, quiet, stays, moved = [], [], {}, {}
        for c in raw:
            calls, st = tools.at(c.path), stat_of(self.root, c.path)
            if not c.old and _covers(was["left_out"], c.path) and not (calls and calls[0].found == ""):
                continue        # it has only come into sight
            is_there = st and (c.path.endswith("/") or not stat.S_ISDIR(st.st_mode)) and spelled.get(fold(c.path), c.path) == c.path
            if not c.new and is_there:
                continue        # or gone out of it
            c = c._replace(own=tools.alone_at(c, content_id(self.root / c.path) if c.new_mode == _UNKEPT else c.new))
            if c.new and not c.own and c.new not in held:           # this may be the only copy of something from before the turn
                place, old = self._old_place(c.path, places)
                if old:
                    moved[place] = old
                    if not c.old:
                        continue
                if old or not c.old and st and st.st_mtime_ns < was["begun"]:       # a file it has replaced has to come back all the same
                    stays[c.path] = ""
            (quiet if c.path in ignored and c.new and not c.was and not calls else changes).append(c)
        changes += [Change(place, "", old, _UNKEPT, _UNKEPT, was=old) for place, old in moved.items()]
        renamed = {c.was for c in changes}
        stays |= {c.path: c.was for c in changes + quiet if not c.can_go_back and c.path not in renamed}
        return Work(sorted(changes), sorted(quiet), stays)

    # --- for the verifier ---

    def evidence(self, before: str, after: str, edits: dict[str, list[Edit]], ran: list[str] | None = None) -> tuple[list[str], str]:
        """(changed files, diff) for the verifier. ran: see way_back()."""
        if not before:          # an empty list would say that nothing was done
            known = [Change(path, calls[0].found, calls[-1].left or "", _UNKEPT, own=True)
                     for path, calls in edits.items() if all(call.left is not None for call in calls)]
            return [_MORE, *(readable(str(c)) for c in known)], ""
        changes = self._work(before, after, edits, ran).changes
        renamed = {c.was for c in changes}
        shown = [c for c in changes if c.new or c.path not in renamed]
        touched = {fold(name) for name in edits}
        own = {c.path for c in shown if c.own or fold(c.path) in touched}
        priority = own | {c.path for c in shown if c.old or c.was}
        if len(shown) > _MAX_LISTED:
            shown.sort(key=lambda c: (c.path not in own, c.path not in priority))
        lines = [str(c) for c in shown[:_MAX_LISTED]]
        if len(shown) > len(lines):
            lines.append(f"{_MORE} +{len(shown) - len(lines)}")
        heads = {f"diff --git {_diff_path('a', c.was or c.path)} {_diff_path('b', c.path)}": c.path for c in shown if c.kept}
        primary = {head for head, path in heads.items() if path in priority}
        parts, more = self._parts(before, after, heads)
        if more and (paths := [p for c in shown if c.kept and c.path in own for p in (c.was, c.path) if p][:2 * _MAX_LISTED]):
            first = self._parts(before, after, heads, "--", *paths)[0]          # data can fill the read buffer before the first edit appears
            parts = first | {head: part for head, part in parts.items() if head not in first}
        missing = len(heads) - len(parts) if more else 0
        diff = _review_diff([*parts.values()], {head for head, path in heads.items() if path in own}, primary, missing)
        return list(map(readable, lines)), redact(printable(diff))[0]

    def _parts(self, before: str, after: str, heads: dict[str, str], *paths: str) -> tuple[dict[str, str], bool]:
        """({first line: diff of a file} as far as it is read, whether there is more)"""
        with tempfile.TemporaryFile() as out:       # a turn can unpack a data set
            self._git("diff-tree", "-r", "-p", "-M", "--no-color", "--no-ext-diff", "--ignore-submodules=none", f"-U{_AROUND}",
                      f"{before}:files", f"{after}:files", *paths, stdout=out)
            more = out.tell() > _MAX_DIFF_BYTES
            out.seek(0)
            text = _BESIDE.sub(r"\1", decode_lines(out.read(_MAX_DIFF_BYTES)))       # it names the function above, and not the one that was changed
        parts: dict[str, str] = {}
        for part in re.split(r"(?m)^(?=diff --git )", text):
            if (head := part.partition("\n")[0]) in heads:
                parts[head] = parts.get(head, "") + part + "\n" * (not part.endswith("\n"))        # a file that has become a link comes in two
        return parts, more

    # --- the way back ---

    def record(self, before: str, after: str, edits: dict[str, list[Edit]], ran: list[str] | None = None) -> str | None:
        """Keeps what taking back a turn needs, and says where. None when the turn has changed nothing. ran: see way_back()."""
        work = self._work(before, after, edits, ran)
        if not work.changes:
            return None
        if self._borrowed:
            self._copy(before, after)
        back = [c for c in work.changes + work.quiet if c.can_go_back and c.path not in work.stays]
        own, others = [c.path for c in back if c.own], [c.path for c in back if not c.own]
        return self._store({"before": before, "after": after, "own": own, "others": others, "stays": work.stays, "ran": ran or []})

    def _copy(self, before: str, after: str) -> None:
        """Takes what two snapshots do not share into the store. It may lie only in the project's repository, which can drop it."""
        ids = set()
        for head in self._git("diff-tree", "-r", "-t", before, after).decode("utf-8", "replace").split("\n")[:-1]:
            old_mode, new_mode, old, new = head[1:].split()[:4]
            ids |= {id for mode, id in ((old_mode, old), (new_mode, new)) if mode != _UNKEPT and id.strip("0")}
        with tempfile.TemporaryFile() as pack:
            self._git("pack-objects", "-q", "--stdout", "--window=0", stdin=self._lines(ids), stdout=pack)
            pack.seek(0)
            self._git("unpack-objects", "-q", stdin=pack, borrow=False)

    def _kept(self, record: str) -> dict:
        """What record() has written."""
        os.stat(self.root)          # one that was renamed is not the fault of the record
        try:
            kept = json.loads(self._git("cat-file", "blob", record))
        except TimeoutError:
            raise
        except (OSError, ValueError):
            raise OSError(fact("no_way_back_gone")) from None
        if "files" in kept:         # by koda 0.2.0, which kept the changes themselves and took them all for the turn's own
            files = [Change(*c, was=kept.get("renamed", {}).get(c[0], "")) for c in kept["files"] if c[1] != c[2] and "folder" not in c]
            moved = {now: old for now, old, *_ in [*kept.get("moves", []), *kept.get("over", {}).items()]}
            kept |= {"files": files, "own": [c.path for c in files], "others": [], "stays": dict.fromkeys(kept["left"], "") | moved}
        return kept

    def files(self, record: str) -> tuple[list[str], list[str]]:
        """What koda can take back of a turn: (what its edit tools have changed, the others)."""
        kept = self._kept(record)
        return kept["own"], kept["others"]

    def _recorded(self, kept: dict) -> list[Change]:
        """The same with what each change was."""
        own, others = set(kept["own"]), set(kept["others"])
        changes = kept["files"] if "files" in kept else self._diff(kept["before"], kept["after"])
        return [c._replace(own=c.path in own) for c in changes if c.path in own | others]

    def _is(self, path: str, content: str, mode: str = "") -> bool:
        """Whether this is what a place holds now, "" for nothing. Behind a link that has taken the place of a folder is something else."""
        if behind_link(self.root, path):
            return False
        if mode != _UNKEPT:
            return content_id(self.root / path) == content
        return bool(st := stat_of(self.root, path)) and _stand_in(st) == content

    def _possible(self, changes: list[Change]) -> list[Change]:
        """Those that can go back together: each place is as the turn has left it, or gets free because what the turn has put there goes."""
        there = {c.path for c in changes if self._is(c.path, c.new, c.new_mode)}
        leaving = {fold(c.path) for c in changes if not c.old and c.path in there}
        folders = {folder.rstrip("/") for path in leaving for folder in above(path)}
        gets_free = lambda path: fold(path) in leaving | folders or any(fold(folder.rstrip("/")) in leaving for folder in above(path))
        going = there | {c.path for c in changes if not c.new and gets_free(c.path)}
        return [c for c in changes if c.path in going and (not c.was or c.was in going)]        # a new name stays when the old one cannot come back

    def plan(self, record: str) -> Plan:
        kept = self._kept(record)
        changes = self._recorded(kept)
        own = self._possible([c for c in changes if c.own])
        others = sorted({*self._possible(changes)} - {*own})
        since = {c.path: "" for c in {*changes} - {*own, *others} if not self._is(c.path, c.old, c.old_mode)}
        return Plan(own, others, kept["stays"] | since, kept.get("ran", []), frozenset(since))

    def left_out(self, record: str) -> set[str]:
        """What was there before a turn without being recorded: packages, and what git ignores. A folder ends with "/"."""
        with suppress(OSError, ValueError, KeyError):
            return {*self._about(self._kept(record)["before"])["left_out"]}
        return set()

    def undo(self, record: str, others: bool = False) -> tuple[list[Change], dict[str, str], str]:
        """Puts the files of a turn back: (what went back, what stays, the folder where the replaced files are now).

        others: also what not only its edit tools have changed.
        """
        kept, plan = self._kept(record), self.plan(record)
        todo = sorted(plan.own + plan.others * others, key=lambda c: c.old != "")       # what was added goes first: the old file may need its place
        closed = kept["modes"] if "files" in kept else self._about(kept["before"])["closed"]
        restored, stays, why = [], dict(plan.stays if others else plan.without_others), None
        aside = self.dir.parent / "undone" / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:4]}"
        root = self.root.resolve()
        with tempfile.TemporaryFile() as contents:
            if ids := [c.old for c in todo if c.old]:
                self._git("cat-file", "--batch", stdin=self._lines(ids), stdout=contents)
                contents.seek(0)
            for c in todo:
                data = None
                if c.old and len(head := contents.readline().split()) == 3:     # <id> blob <size>, or <id> missing
                    data = contents.read(int(head[2]))
                    contents.read(1)
                try:
                    # Hold just this path from the final comparison through replacement, as the editor does.
                    with writing(root, root / c.path):
                        self._put_back(c, data, aside, closed.get(c.path) or (0o777 if c.old_mode == "100755" else 0o666))
                    restored.append(c)
                except (OSError, ValueError) as e:       # the others can still go back
                    stays[c.path] = ""
                    why = why or getattr(e, "errno", None) and e
        if why and not restored:        # a folder that cannot be written, or a full disk
            raise why
        for folder in self._about(kept["before"]).get("empty", ()) if restored and "files" not in kept else ():
            if not behind_link(self.root, folder):
                with suppress(OSError):         # something else is there now
                    (self.root / folder).mkdir(parents=True, exist_ok=True)
        self._clear_undone()
        return sorted(restored), stays, str(aside) if aside.exists() else ""

    def _clear_undone(self) -> None:
        """What was put aside long ago goes."""
        old = time.strftime("%Y%m%d", time.localtime(time.time() - _UNDONE_DAYS * _DAY_S))
        for folder in (self.dir.parent.resolve() / "undone").glob("[0-9]" * 8 + "-" + "[0-9]" * 6 + "-????"):
            if folder.name < old and folder.resolve() == folder:        # a store in the workspace can have come with the repository, and a link leads anywhere
                shutil.rmtree(folder, ignore_errors=True)

    def _put_back(self, c: Change, data: bytes | None, aside: Path, mode: int) -> None:
        """mode: of a file that has to be made anew. One that is still there keeps its own, unless the turn has changed that."""
        target, place = self.root / c.path, aside / c.path
        if not self._is(c.path, c.new, c.new_mode) or c.old and data is None:
            raise OSError(c.path)
        if c.new:       # moved and not deleted: it may be the user's only copy
            place.parent.mkdir(parents=True, exist_ok=True)
            in_one_step = c.old and c.old_mode != _LINK and not target.is_symlink()         # then a koda that is killed here leaves no hole
            (shutil.copy2 if in_one_step else shutil.move)(target, place)
        try:
            if c.old_mode == _LINK:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(os.fsdecode(data))
            elif c.old:
                write_atomic(target, data, mode)
                if c.new and c.old_mode != c.new_mode:          # git knows only whether it can be executed. The rest is as it is now
                    target.chmod(mode & (target.stat().st_mode | 0o111))
        except BaseException:
            if c.new and not os.path.lexists(target):
                shutil.move(place, target)
            raise
        if not c.old:
            for folder in reversed(above(c.path)):      # as git does, which knows no folders without files
                try:
                    (self.root / folder).rmdir()
                except OSError:
                    break
