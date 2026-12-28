"""The workspace before and after a turn that changes it: the verifier's evidence and the source of /undo.

A snapshot is a tree in a private git directory under .koda, so the user's repository, index and stash are never touched, and an unchanged file costs nothing the second time. Which files count is decided by files.list_project, not by git add, because git add does not look into a repository inside another folder. Next to the files every snapshot keeps what it left out: a path that is missing from a snapshot is not the same as a file that is missing on disk, and taking one for the other would make an undo delete the user's work. It keeps what git has no place for too: folders without files, and modes.

What /undo needs of a turn is a record of its own, with the old contents next to it in koda's store. An undo asks the disk before it touches a path, and it moves files out of the way instead of deleting them.

Without git the in-memory snapshot of diffscan still gives the verifier its diff.
"""
from __future__ import annotations

import json
import fcntl
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4

from .artifacts import redact_diff
from .denygate import names_secret
from .config import store_of
from .diffscan import diff_report, fair_share, snapshot
from .files import LARGE_BYTES, above, behind_link, content_id, fold, inner, is_ignored_dir, is_test, list_project, readable, stat_of, trail
from .moves import Found, Move, find, possible, take_back
from .textfile import NotTextError, decode, decode_lines, printable, write_atomic

TOO_SLOW = ()                           # in place of a snapshot: this folder cannot be looked through in time
_TIMEOUT_S = 30
_BATCH = 10_000                         # files read by one git process
_PAUSE_S = 600                          # before a folder that is too large is tried again
_MAX_IGNORED_BYTES, _MAX_IGNORED = 1024 * 1024, 2000    # files git ignores one by one: only small ones, and not when there are masses of them
_MOST_INSIDE, _MOST_NUMBERS, _LOOK_S = 5000, 15_000, 0.5        # files of an ignored folder whose numbers a snapshot keeps, those of all of them together, and how long it looks for them
_ONLY_TOOLS = {".next", ".nuxt", ".output", ".svelte-kit", ".astro", ".turbo", ".parcel-cache", ".cache", ".angular", ".expo", ".dart_tool", ".gradle", ".terraform", "target", "obj", "coverage", "htmlcov", ".nyc_output"}       # write here
_FEW = 5                                # changed files of an ignored folder that are named one by one
_MAX_STORE_KB = 1024 * 1024
_MAX_LISTED = 60                        # changed files named to the verifier
_WIDE, _WIDE_CHARS = 20, 16_000         # lines around a change the verifier sees, as long as the diff stays this short. It takes what stands between two changes for missing when it cannot see it
_KEPT_UNDONE, _KEEP_UNDONE_S = 10, 60 * 86400        # folders with the files that undos took away: the newest ones always, any other for two months
_USER = os.getuid()
_CLOCK_SLACK_S = 0.05                   # between our clock and the time stamps of a local disk
_TICK_S = 0.01 if sys.platform.startswith("linux") else 0.0        # Linux stamps a file with the last tick of its clock, so far back at most
_NOISE = (".pyc", ".DS_Store")
_APP_DATA = re.compile(r"\.(?:log|pid|db|sqlite3?)(?:-(?:wal|shm|journal))?\Z", re.I)        # what an app writes where it runs
_PLAIN_MODES = (0o644, 0o755)
_NO_FILE, _LINK = "000000", "120000"    # modes in git's output
_NOT_KEPT = " (비밀값 파일이거나 아주 크거나 git 이 무시하는 폴더에 있어 내용은 기록하지 않음)"
_ALL_OF_IT = " (옮겨진 폴더의 파일이라 그 전의 내용은 기록에 없다. diff 에는 지금 내용 전체가 있다)"
# Bytes in, bytes out, and names as they are on disk: on macOS git would turn a decomposed Korean name into another one.
_SETTINGS = [arg for setting in ("core.autocrlf=false", "core.quotePath=false", "core.precomposeUnicode=false", "core.fsmonitor=false", f"core.hooksPath={os.devnull}", "gc.auto=0") for arg in ("-c", setting)]
_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)     # several sessions can edit one workspace
_too_large: dict[Path, float] = {}      # folders whose files cannot even be listed in time, and when to try again


class Change(NamedTuple):
    """A file that differs between two snapshots. old and new are ids of its content, "" where there was no file. They are the same when only its mode changed. A path that ends with "/" is a folder without files."""

    path: str
    old: str
    new: str
    old_mode: str = ""
    new_mode: str = ""

    @property
    def mark(self) -> str:
        return "A" if not self.old else "M" if self.new else "D"

    @property
    def unshown(self) -> bool:
        """Whether the later snapshot does not have the new content: the file has become too large, or git ignores its folder by now."""
        return bool(self.new) and self.new_mode == _NO_FILE

    @property
    def blob(self) -> str:
        """The id of the old content, "" when there is none to write."""
        return "" if self.old == "folder" else self.old


class Work(NamedTuple):
    """What changed during a turn, sorted by whose work it is."""

    own: list[Change]                   # the turn's alone: this is what an undo takes back
    quiet: list[Change]                 # so are these, but git ignores them: a test run that clears its logs is no work to speak of
    shared: list[Change]                # the turn's and somebody else's
    others: list[Change]
    lost: list[tuple[str, str]]         # (mark, path) of work of the turn whose content no snapshot has
    beside: set[str]                    # those of them that git ignores and only a command has touched: like quiet
    renamed: dict[str, str]             # new name -> old name
    moved: dict[str, tuple[str, str]]   # new name -> (old, new) folder, for files that were renamed with their folder
    along: list[Move]                   # what no snapshot has and the turn has moved: caches, credentials, uploads, large files
    found: Found                        # and what else is known of that
    came: list[Change]                  # files among it that are in sight only now and that the turn has changed as well
    modes: dict[str, str]               # path -> "644 → 600" where only the mode changed
    made: set[str]                      # folders an undo takes away when it leaves them empty: not one the turn has only worked in
    had: set[str]                       # folders that were there before


def _gone(old: str, new: str) -> int:
    """How many lines of a text stand nowhere in the later one. How far they are indented does not matter."""
    was, now = (Counter(" ".join(line.split()) for line in text.splitlines()) for text in (old, new))
    return sum(n for line, n in (was - now).items() if line)


def _comes_back(path: str) -> bool:
    """Whether a program makes this anew when it is gone: a cache, installed packages. The history in a .git is none of them."""
    name = path.rstrip("/").rpartition("/")[2]
    return name.endswith(_NOISE) or is_ignored_dir(name) and name != ".git"


def _may_hold_work(path: str) -> bool:
    """Whether somebody's own files may lie in a folder that a snapshot leaves out: uploads, data, settings, or a build. People call folders of their own dist and build, too."""
    name = path.rstrip("/").rpartition("/")[2]
    return path.endswith("/") and not path.startswith(".koda/") and name not in _ONLY_TOOLS and (not is_ignored_dir(name) or name in ("dist", "build", ".vscode", ".idea"))


def _is_build(path: str) -> bool:
    return path.endswith(("dist/", "build/"))


def _of_old(path: str, old: str) -> str:
    """How something is named that stays where the turn has put it."""
    return f"{path} (원래 {old})" if old else path


def _mode_before(c, kept: dict) -> int:
    """The mode a file had before a turn. git knows only two."""
    return kept["modes"].get(c.path) or (0o755 if c.old_mode == "100755" else 0o644)


def _on_local_disk(root: Path) -> bool:
    return root.stat().st_dev == os.stat(tempfile.gettempdir()).st_dev


def _covers(left_out: set[str], path: str) -> bool:
    """Whether path, or a folder above it, was left out of a snapshot."""
    return path in left_out or any(folder in left_out for folder in above(path))


class Checkpoints:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.dir = store_of(self.root) / "checkpoints"
        self._lock = _locks[str(self.root)]
        self._borrowed = self._project_objects()
        self.along: dict[str, tuple[str, str]] = {}      # after undo(): what it has moved with a folder, as in Work.along
        self._about = lru_cache(maxsize=8)(self._read_about)

    # --- git plumbing ---

    def _project_objects(self) -> dict:
        """Read access to the objects the project's own repository already has, so the first snapshot does not store every file again."""
        try:
            r = subprocess.run(["git", "-C", str(self.root), "rev-parse", "--path-format=absolute", "--git-path", "objects"],
                               capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return {}
        return {"GIT_ALTERNATE_OBJECT_DIRECTORIES": r.stdout.strip()} if r.returncode == 0 else {}

    @property
    def _index(self) -> Path:
        return self.dir / f"index-{os.getpid()}"        # two koda processes in one folder do not wait for each other's lock

    @property
    def _lock_file(self) -> Path:
        return self._index.with_name(self._index.name + ".lock")

    def _git(self, *args: str, stdin=None, stdout=subprocess.PIPE, borrow: bool = True) -> bytes:
        """stdin: bytes or an open file. stdout: an open file for output that need not fit into memory. A store can have come with the project, so nothing its config names may start a program."""
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
               "GIT_DIR": str(self.dir), "GIT_COMMON_DIR": str(self.dir), "GIT_WORK_TREE": str(self.root), "GIT_INDEX_FILE": str(self._index), "GIT_LITERAL_PATHSPECS": "1", "GIT_DEFAULT_HASH": "sha1", "GIT_NO_LAZY_FETCH": "1",
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C", **(self._borrowed if borrow else {})}
        try:
            r = subprocess.run(["git", *_SETTINGS, *args], cwd=str(self.root), env=env, stdout=stdout, stderr=subprocess.PIPE, timeout=_TIMEOUT_S,
                               **({"input": stdin} if isinstance(stdin, bytes) else {"stdin": stdin or subprocess.DEVNULL}))
        except subprocess.TimeoutExpired:
            self._lock_file.unlink(missing_ok=True)     # git was killed and could not do it
            raise TimeoutError(f"git {args[0]} 이(가) {_TIMEOUT_S}초 안에 끝나지 않았다") from None
        if r.returncode:
            raise OSError(r.stderr.decode("utf-8", "replace").strip()[:300])
        return r.stdout or b""

    def _ready(self, may_empty: bool) -> None:
        """may_empty: no snapshot of the running turn is in the store yet, so a store that grew too large can start over."""
        if (self.dir / "HEAD").is_file():
            if not may_empty:
                if not self._index.exists():
                    self._adopt_index()
                return
            counts = dict(line.split(": ") for line in self._git("count-objects", "-v").decode().splitlines() if ": " in line)
            if int(counts.get("size", 0)) < _MAX_STORE_KB or self._others_at_work():
                self._adopt_index()
                return
            shutil.rmtree(self.dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._git("init", "-q")

    def _others_at_work(self) -> bool:
        """Whether another session has a turn under way in this folder. What it needs for its verifier and for /undo lies in the same store."""
        taken = 0
        for lock in (self.dir.parent / "sessions").glob("*.lock"):
            with open(lock) as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except OSError:
                    taken += 1
        return taken > 1        # one of them is held for the turn that asks

    def _adopt_index(self) -> None:
        """Start from the index an earlier koda left, which knows the unchanged files, and drop those of processes that are gone."""
        others = sorted((p for p in self.dir.glob("index-*") if p != self._index and p.suffix != ".lock"), key=lambda p: p.stat().st_mtime)
        for p in others:
            try:
                os.kill(int(p.name.partition("-")[2]), 0)
            except (ProcessLookupError, ValueError):
                if not self._index.exists() and p == others[-1]:
                    p.replace(self._index)
                p.unlink(missing_ok=True)
                p.with_name(p.name + ".lock").unlink(missing_ok=True)
            except OSError:
                continue

    def _forget_index(self) -> None:
        self._index.unlink(missing_ok=True)
        self._lock_file.unlink(missing_ok=True)

    @staticmethod
    def _lines(names, end: bytes = b"\n") -> bytes:
        return b"".join(n.encode("utf-8", "surrogateescape") + end for n in sorted(names))

    # --- snapshots ---

    def take(self, like=None, may_empty: bool = True):
        """An id for the current state, an in-memory snapshot when git cannot do it, or TOO_SLOW. like: the snapshot this one will be compared with. may_empty: whether a store that grew too large can start over, and with it every way back."""
        if isinstance(like, dict):
            return snapshot(self.root)
        if like == TOO_SLOW or like is None and _too_large.get(self.root, 0) > time.monotonic():
            return TOO_SLOW
        with self._lock:
            for again in (False, True):
                try:
                    if again:       # A lock left by a killed git, an index that names objects of a repository that is gone: start clean and keep the objects here.
                        self._forget_index()
                    return self._take(like is None and may_empty, not again)
                except TimeoutError:        # nor would a second try or the in-memory snapshot be any faster
                    if like is None:
                        return TOO_SLOW
                    break
                except (OSError, ValueError, RecursionError):
                    continue
        if like is not None:
            raise OSError("작업 뒤의 상태를 기록하지 못했다")
        return snapshot(self.root)

    def _take(self, may_empty: bool, borrow: bool) -> str:
        self._ready(may_empty)
        # No line-ending conversion, LFS or other filter, whether the project's .gitattributes or this file asks for one.
        write_atomic(self.dir / "info" / "attributes", b"* -text -filter -ident !diff !working-tree-encoding\n")
        try:
            listing = list_project(self.root, _TIMEOUT_S)
        except TimeoutError:
            _too_large[self.root] = time.monotonic() + _PAUSE_S
            raise
        small, beside, numbers = {}, {}, {}
        for name in listing.left_out:
            if name.startswith(".koda/"):
                continue
            try:
                st = os.lstat(self.root / name)
            except OSError:
                continue
            numbers[name] = [st.st_ino, st.st_mtime_ns]
            if name.endswith("/"):
                continue
            if st.st_size <= _MAX_IGNORED_BYTES and self._can_hold(name, st, not borrow):
                small[name] = st
            elif stat.S_ISREG(st.st_mode) and not name.endswith(".log"):
                beside[name] = st
        small = small if len(small) <= _MAX_IGNORED else {}
        files = {n: st for n, st in listing.files.items() if self._can_hold(n, st, not borrow)}
        unheld = {n: [st.st_size, st.st_mtime_ns, stat.S_IMODE(st.st_mode)] for n, st in (listing.files | beside).items() if n not in files and stat.S_ISREG(st.st_mode) and not n.endswith(_NOISE)}
        left_out = sorted((listing.left_out | set(listing.files)) - set(files) - set(small))
        numbers |= {n: [st.st_ino, st.st_mtime_ns] for n, st in listing.files.items() if n not in files}
        files |= small
        inside, until = {}, time.monotonic() + _LOOK_S
        for name in filter(_may_hold_work, left_out):
            if time.monotonic() < until and sum(map(len, inside.values())) < _MOST_NUMBERS and (found := inner(self.root / name, _MOST_INSIDE)) is not None:
                inside[name] = found
        about = {"numbers": {n: numbers[n] for n in left_out if n in numbers}, "inside": inside, "left_out": left_out, "ignored": sorted(small), "empty": sorted(listing.empty), "unheld": unheld, "beside": sorted(beside),
                 "modes": {n: stat.S_IMODE(st.st_mode) for n, st in files.items() if stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) not in _PLAIN_MODES}}
        known = {n.decode("utf-8", "surrogateescape") for n in self._git("ls-files", "-z").split(b"\0") if n}
        if gone := known - set(files):
            self._git("update-index", "--force-remove", "-z", "--stdin", stdin=self._lines(gone, b"\0"))
        # In parts, so that what was read stays in the index when the time is over: a very large folder is done after a few turns.
        names, until = sorted(files), time.monotonic() + _TIMEOUT_S
        for i in range(0, len(names), _BATCH):
            if time.monotonic() > until:
                raise TimeoutError(f"파일 {len(names)}개를 {_TIMEOUT_S}초 안에 읽지 못했다")
            self._git("update-index", "--add", "--remove", "--replace", "-z", "--stdin", stdin=self._lines(names[i:i + _BATCH], b"\0"), borrow=borrow)
        tree = self._git("write-tree", borrow=borrow).decode().strip()
        return self._git("mktree", stdin=f"100644 blob {self._store(about)}\tabout\n040000 tree {tree}\tfiles\n".encode(), borrow=borrow).decode().strip()

    def _can_hold(self, name: str, st: os.stat_result, ask: bool) -> bool:
        """Credentials are never copied: neither into .koda nor, through the diff, to a model. A link to them says no more than where they are. ask: the system about each file, which for 60,000 takes a second. The mode of the user's own says nearly always the same, and when git could not read one after all, the second try asks."""
        if stat.S_ISLNK(st.st_mode):
            return True
        return stat.S_ISREG(st.st_mode) and st.st_size <= LARGE_BYTES and not name.endswith(_NOISE) and not names_secret(name) and (not ask and st.st_uid == _USER and bool(st.st_mode & stat.S_IRUSR) or os.access(self.root / name, os.R_OK))

    def _store(self, data: dict) -> str:
        return self._git("hash-object", "-w", "--stdin", stdin=json.dumps(data).encode(), borrow=False).decode().strip()

    def _read_about(self, snap: str) -> dict:
        about = json.loads(self._git("cat-file", "blob", f"{snap}:about"))
        return {"inside": {}, **about, **{kind: set(about[kind]) for kind in ("left_out", "ignored", "empty", "beside")}}

    def held(self, snap, path: str) -> bytes | None:
        """What a file held at the time of a snapshot, None when the snapshot does not say."""
        try:
            return self._git("cat-file", "blob", f"{snap}:files/{path}") if isinstance(snap, str) and snap != TOO_SLOW else None
        except (OSError, ValueError):
            return None

    def had(self, snap, word: str) -> bool:
        """Whether something in the project was called by a word at the time of a snapshot: a file or folder, or what stands in quotes or in an address. A variable of that name is nothing a person types. True when nobody can say."""
        word = re.escape(word)
        in_name, in_text = f"(^|[^a-z]){word}([^a-z]|$)", f"[\"'`/]{word}([^a-z]|$)|(^|[^a-z]){word}[\"'`/]"
        if isinstance(snap, dict):
            return any(re.search(in_name, path, re.I) or re.search(in_text, f["text"] or "", re.I | re.M) for path, f in snap.items())
        if snap == TOO_SLOW:
            return True
        try:
            if re.search(in_name, self._git("ls-tree", "-r", "--name-only", f"{snap}:files").decode("utf-8", "replace"), re.I | re.M):
                return True
            self._git("grep", "-q", "-I", "-i", "-E", "-e", in_text, f"{snap}:files")
        except TimeoutError:
            return True
        except OSError:         # nothing found
            return False
        return True

    # --- what changed, and whose work it is ---

    def _diff(self, before: str, after: str) -> tuple[list[Change], dict[str, str]]:
        """(every file that differs, {new name: old name} of those git recognises as renamed)."""
        fields = iter(self._git("diff-tree", "-r", "-z", "-M", "-l200", f"{before}:files", f"{after}:files").decode("utf-8", "surrogateescape").split("\0"))
        changes, renamed = [], {}
        for head in fields:
            if not head:
                break
            old_mode, new_mode, old, new, mark = head[1:].split(" ")
            path = next(fields)
            if mark.startswith("R"):
                renamed[to := next(fields)] = path
                changes += [Change(path, old, "", old_mode, _NO_FILE), Change(to, "", new, _NO_FILE, new_mode)]
            else:
                changes.append(Change(path, old.strip("0") and old, new.strip("0") and new, old_mode, new_mode))
        return changes, renamed

    def _beyond_git(self, raw: list[Change], was: dict, now: dict, had: set[str]) -> tuple[list[Change], dict[str, str]]:
        """(folders without files that came or went and files of which only the mode changed, {file: "644 → 600"}). had: folders of the earlier snapshot."""
        found = [Change(path, "", "folder") for path in now["empty"] - had if not _covers(was["left_out"], path)]
        found += [Change(path, "folder", "") for path in was["empty"] if self._at(path) != "folder"]
        modes = {}
        for path in {path for path, _ in was["modes"].items() ^ now["modes"].items()} - {c.path for c in raw}:
            old, new = was["modes"].get(path), now["modes"].get(path)
            plain = 0o755 if (new if old is None else old) & 0o100 else 0o644      # git keeps this one bit, and it is the same in both
            modes[path] = f"{plain if old is None else old:o} → {plain if new is None else new:o}"
            found.append(Change(path, same := self._at(path), same, f"100{plain:o}", f"100{plain:o}"))
        return found, modes

    def _at(self, path: str) -> str:
        """content_id of what is at a place now. "link" when a folder above it has become a link: what lies behind it is another file, perhaps outside the workspace."""
        return "link" if behind_link(self.root, path) else content_id(self.root / path)

    def _clock(self, log):
        """(ours, when the turn began). ours: a test for a path and its times (files.trail): was the turn at work when it got its content or its place? The clock of a network drive or of a container's volume is not ours, and some file systems count in whole seconds."""
        start, probe = time.time(), self.root / f".koda-clock-{uuid4().hex[:8]}"
        try:
            if _on_local_disk(self.root):
                raise OSError
            probe.write_bytes(b"")
            stamp = probe.stat().st_ctime
            probe.unlink()
        except OSError:
            stamp = start
        ahead, grain = 0.0 if -_TICK_S <= stamp - start <= time.time() - start else stamp - start, 2.0 if stamp == int(stamp) else 0.0
        slack, begun = grain + _CLOCK_SLACK_S + time.time() - start, log.began + ahead - grain
        commands = [(a + ahead - slack, b + ahead + slack) for a, b in log.busy()]
        exact = [(a + ahead - grain - _TICK_S, b + ahead + grain) for a, b in log.busy()]
        edits = sorted(((s.start + ahead - slack, s.end + ahead + slack, Path(path), s.times) for path, sights in log.sights.items() for s in sights), key=lambda edit: edit[0], reverse=True)

        def within(stamps, spans) -> bool:
            return any(a <= t <= b for t in stamps for a, b, *_ in spans)

        def before_edits(folder: Path, stamps) -> float:
            """When a folder has last changed otherwise than by an edit tool, 0.0 when one has made it. A tool that writes a file leaves its time on the folder, over that of whoever has moved it there. The folder can have moved on since, with another one above it."""
            at = max(stamps)
            for start, end, path, times in edits:
                if start <= at <= end and not within([at], exact) and (up := next((i for i, above in enumerate(path.parents, 1) if fold(above.name) == fold(folder.name)), 0)):
                    at = max(times[up]) if times else -1.0          # the undo tool does not say what was there
            return at

        def ours(path: str, sight=None) -> bool:
            """sight: of an edit tool that came to the path, for the time then instead of now."""
            made = False
            for i, (place, stamps) in enumerate(zip([Path(path), *Path(path).parents][:-1], sight.times if sight else trail(self.root, path))):       # not the workspace itself: that something in it has changed says nothing about this path
                if i or path.endswith("/"):
                    if (who := log.placed(str(place), sight.start if sight else float("inf"))) is not None:
                        return who
                    at = before_edits(place, stamps)
                    made |= not i and at == 0.0 < max(stamps)
                    if at >= begun:
                        return within([at], commands)
                elif (since := [t for t in stamps if t >= begun]) and (within(since, commands) or not within(since, edits)):        # a file saved right before the turn may lie in the slack of its first command
                    return within(since, commands)
            return made         # what is older than the turn, or was written by an edit tool, came to its place with a folder
        log.look()
        return ours, begun

    def _work(self, before: str, after: str, log) -> Work:
        """What changed between two snapshots. Only the edit tools say for certain what they did (log.sights). Any other change is the turn's when a command of it was running."""
        raw, renamed = self._diff(before, after)
        was, now, (ours, begun), commands = self._about(before), self._about(after), self._clock(log), log.busy()
        sights = {fold(path): s for path, s in log.sights.items()}
        put_back = {old for old, _ in log.along.values()}          # from where the undo tool has moved something in this turn
        found = find(self.root, was, now, [c.path for c in raw if c.new], ours, begun, lambda path: any(s.found == "" for s in sights.get(fold(path), [])[:1]), log.names, put_back)
        full = any(_may_hold_work(path) and path not in was["inside"] for path in was["left_out"])
        emptied = tuple(path + "/" for path, s in sights.items() if s[0].found in ("folder", None))
        fresh, before_it = {fold(c.path) for c in raw if not c.old}, {fold(c.path): c.old for c in raw if c.old}
        had = {folder for path in (*was["left_out"], *was["empty"], *(c.path for c in raw if c.old)) for folder in above(path)}       # a folder that is missing here holds files that did not change, so it is neither empty nor gone

        def happened(c: Change) -> Change | None:
            """The change as it was on disk. A file that only came into view, or went out of it, was neither made nor deleted."""
            if not c.old and _covers(was["left_out"], c.path) and not any(s.found == "" for s in sights.get(fold(c.path), [])[:1]):
                return None
            if c.old and not c.new and fold(c.path) not in fresh and (there := self._at(c.path)) not in ("", "folder", "link"):      # a name that only changed its case is still found under the old one
                return c._replace(new=there) if there != c.old else None
            return c

        def untouched(c: Change, edits: list) -> bool:
            """Whether nobody else was at a file: each time an edit tool came to it, and at the end, it was as the turn had left it, or had changed while a command ran."""
            known = c.old or ("" if c.path.rstrip("/") in log.returned else before_it.get(fold(c.path), ""))         # a name that only changed its case is a new one here, and the file was there
            for s in edits:
                if None not in (known, s.found) and s.found != known and not ours(c.path, s):
                    return False
                known = s.left
            return bool(edits) and known in (None, c.new) or ours(c.path)

        more, modes = self._beyond_git(raw, was, now, had)
        folders = lambda places: tuple(place for place in places if place.endswith("/"))

        def was_moved(c: Change) -> bool:
            """Neither made nor deleted. What a moved file has replaced is told as changed."""
            if c.old:
                return not c.new and c.path not in log.returned and (c.path in put_back or c.path.startswith(folders(put_back)))
            return c.path in found.came or c.path.endswith("/") and c.path.startswith(folders(found.moved))
        changes = {c.path: c for c in [*filter(None, map(happened, raw)), *more] if not was_moved(c)}
        renamed = {new: old for new, old in renamed.items() if new in changes and old in changes}
        other_half = renamed | {old: new for new, old in renamed.items()}
        ignored = was["ignored"] | now["ignored"]
        own, quiet, shared, others = {}, {}, {}, {}
        for path, c in sorted(changes.items(), key=lambda item: (not item[1].new, item[0])):
            name = path.rstrip("/")
            edits = log.sights.get(name, []) if name in log.returned else log.sights.get(name) or sights.get(fold(name), [])        # undo can have been at two names that differ in their case alone
            by_tool = not c.new and (name in log.returned or fold(path).startswith(emptied) or bool(edits) and edits[-1].left in (None, ""))        # deleted
            beside = path in ignored and not edits and not by_tool and other_half.get(path, path) in ignored        # a test run rewrites logs and databases on the way
            if not edits and log.left_by_another(name, c.new):
                mine = False
            elif c.new:
                mine = untouched(c, edits) and (not beside or path in renamed)
                if mine and full and not c.old and not edits and path not in renamed and (st := stat_of(self.root, path)) and st.st_mtime < begun:
                    mine = False        # older than the turn, and it may have come from a folder that nobody could list
            else:       # nothing can be lost by taking back what a command may have deleted, unless somebody else gave the file another name
                mine = by_tool or bool(commands) and other_half.get(path) not in others
            ((quiet if beside else own) if mine else shared if edits else others)[path] = c
        moved = self._moved({new: old for new, old in renamed.items() if {new, old} <= own.keys() | quiet.keys()})
        pairs = set(moved.values())
        explained = lambda new, old: next((b for a, b in pairs if (b == "." or new.startswith(b + "/")) and old == (f"{a}/{new}" if b == "." else a + new[len(b):])), "")
        by_name = {p: old for p in now["left_out"] - was["left_out"] for a, b in pairs if (b == "." or p.startswith(b + "/")) and (old := f"{a}/{p}" if b == "." else a + p[len(b):]) in was["left_out"]}         # also a copy, when the old folder is gone
        by_undo = {p: old for p, (old, _) in log.along.items() if old != p and stat_of(self.root, p)}
        along = []
        for place, old in sorted((by_name | found.moved | by_undo).items()):
            home = explained(place, old) or log.along.get(place, ("", ""))[1] or next((m.home for m in reversed(along) if m.now.endswith("/") and place.startswith(m.now)), "")
            if st := stat_of(self.root, place):
                along.append(Move(place, old, home, st.st_mtime_ns if place in found.came else 0, st.st_ino))
        olds = {m.old for m in along}
        emptied_out = [folder for folder, files in was["inside"].items() if files and all(folder + name in olds for name in files)]
        known = [*changes, *found.came, *found.came.values(), *found.along, *(m.now for m in along if m.now not in found.over), *(old for old in olds if not stat_of(self.root, old)), *emptied_out]
        lost = self._lost(log, set(map(fold, known)), was, now, ours, {c.path for c in raw if c.old} | found.altered)
        lost += [("M", path) for m in along if (path := m.now) in found.over | found.altered - found.came.keys() or was["unheld"].get(m.old) != now["unheld"].get(path, was["unheld"].get(m.old))]         # it can go back, but not to its old content
        lost = list(dict.fromkeys(lost))
        made = {folder for path in (*(c.path for c in (*own.values(), *quiet.values()) if not c.old), *(m.now for m in along)) for folder in above(path)} - had
        beside = {path for _, path in lost if path in was["beside"] | now["beside"] and fold(path) not in sights}
        return Work(*(list(kind.values()) for kind in (own, quiet, shared, others)), lost, beside, renamed, moved, along, found, [c for c in raw if not c.old and c.path in found.changed], modes, made, had)

    def _lost(self, log, known: set[str], was: dict, now: dict, ours, held=frozenset()) -> list[tuple[str, str]]:
        """(mark, path) of what the turn changed although no snapshot shows it: credentials, very large files, whatever lies in an ignored folder. held: other files that were there before."""
        def renamed(path: str) -> bool:
            """Whether only the case of a name on its way has changed."""
            one, other = (was["unheld"], now["unheld"]) if path in was["unheld"] else (now["unheld"], was["unheld"])
            return any(about == one[path] and p != path and fold(p) == fold(path) for p, about in other.items())

        out, emptied, commands = {}, [], log.busy()
        for path, sights in log.sights.items():
            found, there = sights[0].found, self._at(path).replace("link", "")         # what lies behind a link that has taken the place of a folder is not what was here
            if found == "folder" and not there:
                emptied.append(path + "/")
                if _covers(was["left_out"], path + "/"):
                    out[path + "/"] = "D"
            elif found not in (None, there) and "folder" not in (found, there):
                out[path] = "A" if not found else "M" if there else "D"
        for path in was["left_out"] - now["left_out"]:
            # A command may delete single files that git ignores on the way.
            if (path.startswith(tuple(emptied)) or (commands or log.blind) and (path.endswith("/") or path in was["unheld"])) and (log.blind or not _comes_back(path)):
                if not (there := self._at(path)) or path.endswith("/") and there != "folder":
                    out[path] = "D"
        for path in was["unheld"].keys() | now["unheld"].keys():        # known by size, time and mode
            if path not in out and was["unheld"].get(path) != now["unheld"].get(path) and not renamed(path) and (log.blind or ours(path)):
                out[path] = "M" if path in held or _covers(was["left_out"], path) else "A"
        return sorted((mark, path) for path, mark in out.items() if fold(path) not in known)

    def _moved(self, renamed: dict[str, str]) -> dict[str, tuple[str, str]]:
        """{new name: (old folder, new folder)} of the files that got their name with a folder. The old one is gone."""
        out = {}
        for new, old in renamed.items():
            a, b = Path(old).parent, Path(new).parent
            if Path(old).name != Path(new).name or a == Path(".") or self._at(str(a)) == "folder":       # b can be the workspace itself: everything one step up
                continue
            while a.name == b.name and Path(".") not in (a.parent, b.parent) and self._at(str(a.parent)) != "folder":
                a, b = a.parent, b.parent
            out[new] = str(a), str(b)
        return out

    @staticmethod
    def _listed(work: Work) -> list[str]:
        """The changes of a turn, one per line, renamed files and folders as such."""
        mine = {c.path: c for c in work.own + work.shared}
        renamed = {new: old for new, old in work.renamed.items() if new in mine and old in mine}
        folders = Counter(work.moved[new] for new in renamed if new in work.moved)
        lines = [f"R {old}/ → {new}/ (폴더 이름이 바뀜, 파일 {n}개)" for (old, new), n in sorted(folders.items())]
        for path in sorted(mine.keys() - set(renamed.values())):
            c = mine[path]
            note = (f" (권한 {work.modes[path]})" if path in work.modes else "") + " (이 턴 말고 다른 곳에서도 고쳤다)" * (c in work.shared) + _NOT_KEPT * c.unshown
            if old := renamed.get(path):
                same = mine[old].old == c.new
                if not (same and path in work.moved):
                    lines.append(f"R {old} → {path} ({'이름만 바뀜' if same else '이름과 내용이 바뀜'}){note}")
            else:
                lines.append(f"{c.mark} {path}{note}")
        folder = lambda path: f"{str(Path(path).parent)}/"
        alone = [m for m in work.along if not m.home]
        together = Counter((folder(m.old), folder(m.now)) for m in alone if not m.now.endswith("/") and Path(m.old).name == Path(m.now).name)
        for m in alone:
            n = together.get((folder(m.old), folder(m.now)), 0) if Path(m.old).name == Path(m.now).name and not m.now.endswith("/") else 0
            lines.append(f"R {folder(m.old)} → {folder(m.now)} (그 안의 파일 {n}개를 옮김)" if n > 5 else f"R {m.old} → {m.now} (이름만 바뀜)")
        lines += [f"D {path}{_NOT_KEPT}" if len(paths) <= _FEW else f"D {folder} 에 있던 파일 {len(paths)}개{_NOT_KEPT}" for folder, paths in sorted(work.found.missing.items()) for path in paths[:_FEW if len(paths) <= _FEW else 1]]
        return list(dict.fromkeys(lines))

    def evidence(self, before, after, log, room: int = 0) -> tuple[list[str], str]:
        """(changed files, diff) for the verifier. A long diff gives every file a share instead of showing only the first ones. room: characters the diff may have."""
        nothing = {"left_out": set(), "unheld": {}}
        if before == TOO_SLOW:      # an empty list would say that nothing was done
            lines, diff = ["(폴더가 너무 커서 변경 목록을 만들지 못했다. 수정 도구가 바꾼 파일만 적으니, 여기 없다고 바뀌지 않은 것은 아니다)"], ""
            lost = self._lost(log, set(), nothing, nothing, None)
        elif isinstance(before, str):
            work, text = self._work(before, after, log), ""
            lines, lost = self._listed(work), [(mark, path) for mark, path in work.lost if path not in work.beside or names_secret(path)]
            lines += [f"M {c.path}{_NOT_KEPT if c.unshown else _ALL_OF_IT}" for c in work.came]
            if paths := [c.path for c in work.own + work.shared + work.came if not c.unshown]:
                changes = lambda around: decode_lines(self._git("diff-tree", "-r", "-p", "-M", "-l200", "--no-color", "--no-ext-diff", f"-U{around}", f"{before}:files", f"{after}:files", "--", *paths[:200]))
                text = changes(3)
                if len(text) <= _WIDE_CHARS // 2 and len(wide := changes(_WIDE)) <= min(_WIDE_CHARS, room or _WIDE_CHARS) and "PRIVATE KEY-----" not in wide:        # one that has to be cut shows less than the plain one, and half a key is hard to tell
                    text = wide
            diff = fair_share([c for c in re.split(r"(?m)^(?=diff --git )", text) if c.strip()], room)
        else:
            sights, (ours, _) = set(map(fold, log.sights)), self._clock(log)
            lines, diff = diff_report(before, after, lambda path: fold(path) in sights or not os.path.lexists(self.root / path) or ours(path), room)
            lost = self._lost(log, {fold(line[2:]) for line in lines}, nothing, nothing, ours)
        lines += [f"{mark} {path}{_NOT_KEPT}" for mark, path in lost]
        if len(lines) > _MAX_LISTED:
            lines = [*lines[:_MAX_LISTED], f"(외 {len(lines) - _MAX_LISTED}개)"]
        return list(map(readable, lines)), redact_diff(printable(diff))

    def _texts(self, blobs: set[str]) -> dict[str, str]:
        """{id: text} of contents in the store, read by one git process. What is no text is left out."""
        out, order = {}, sorted(blobs)
        with tempfile.TemporaryFile() as contents:
            if order:
                self._git("cat-file", "--batch", stdin=b"".join(blob.encode() + b"\n" for blob in order), stdout=contents)
                contents.seek(0)
            for blob in order:
                if len(head := contents.readline().split()) == 3:        # <id> blob <size>, or <id> missing
                    data = contents.read(int(head[2]) + 1)[:-1]
                    with suppress(NotTextError):
                        out[blob] = decode(data)[0]
        return out

    def old_tests(self, before, after, log, records=()) -> dict[str, int]:
        """{path: lines that are gone} of the tests that were there before the request and that koda alone has changed. records: of the requests this one goes on with. Counted, not judged: whether a line held an expectation, and whether it had to go, is for the reader to see."""
        put_back = lambda path: path in log.returned and any(not s.times and s.left == self._at(path) for s in log.sights.get(path, []))
        if isinstance(before, dict):
            (ours, _), sights, came = self._clock(log), set(map(fold, log.sights)), {f["sha"] for path, f in after.items() if path not in before}
            mine = lambda path, f: fold(path) in sights or ours(path) if path in after else f["sha"] not in came       # one that is gone may stand under another name
            texts = [(path, f["text"], after[path]["text"] if path in after else "") for path, f in before.items() if is_test(path) and f["sha"] != after.get(path, {}).get("sha") and mine(path, f) and not put_back(path)]
            return {path: n for path, old, new in texts if None not in (old, new) and (n := _gone(old, new))}
        parts = [(self.files(record), self._kept(record)["renamed"]) for record in records]
        if TOO_SLOW not in (before, after) and any(c.old and is_test(c.path) for c in self._diff(before, after)[0]):
            work = self._work(before, after, log)
            parts.append((work.own, work.renamed))
        pairs, made = [], set()
        for changes, renamed in parts:
            now, went = {c.path: c.new for c in changes}, {old: new for new, old in renamed.items()}
            pairs += [(c.path, c.old, c.new or now.get(went.get(c.path), "")) for c in changes if c.old and is_test(c.path) and c.path not in made and not c.unshown and "folder" not in (c.old, c.new) and not put_back(c.path)]
            made |= {c.path for c in changes if not c.old and c.path not in renamed}
        texts, found = self._texts({blob for _, *both in pairs for blob in both if blob}), Counter()
        for path, old, new in pairs:
            if old in texts and (not new or new in texts):
                found[path] += _gone(texts[old], texts.get(new, ""))
        return dict(+found)

    # --- undo ---

    def record(self, before: str, after: str, log) -> str | None:
        """Keep what taking back a turn needs, and say where. The old contents may lie only in the project's repository until now, which can drop them. None when the turn changed nothing."""
        work = self._work(before, after, log)
        nows = {m.now for m in work.along}
        if not (work.own or work.shared or any(m.old in nows or names_secret(m.old) or not stat_of(self.root, m.old) for m in work.along) or any(path not in work.beside or mark == "D" and names_secret(path) for mark, path in work.lost)):
            return None
        moved = {m.now for m in work.along}
        lost = {path for _, path in work.lost if path not in moved}
        places = {folder for path in lost for folder in above(path)}
        stays = {c.path for c in work.own + work.quiet if c.path + "/" in places}       # what took the place of a folder that cannot come back ...
        behind = lambda path: any(path.startswith(p + "/") for p in stays)
        stays |= {c.path for c in work.own + work.quiet if behind(c.path) or behind(work.renamed.get(c.path, ""))}          # ... and what it leads to, when it is a link
        files = [c for c in work.own + work.quiet if c.path not in stays]
        if self._borrowed and (old := {c.blob for c in files if c.blob}):
            with tempfile.TemporaryFile() as pack:
                self._git("pack-objects", "-q", "--stdout", "--window=0", stdin=self._lines(old), stdout=pack)
                pack.seek(0)
                self._git("unpack-objects", "-q", stdin=pack, borrow=False)
        paths, modes, was = {c.path for c in files}, self._about(before)["modes"], set(map(fold, self._about(before)["left_out"]))
        carried = tuple(place for place in moved if place.endswith("/"))
        stays |= {path for path in self._about(after)["left_out"] - moved if not path.startswith(carried) and fold(path) not in was and path.startswith(tuple(work.made))}        # packages and the history of a new app
        files = [c._replace(new="", new_mode=_NO_FILE) if c.old and c.path in work.found.came else c for c in files]          # a file that was moved has its place, so it is free when that has gone back
        told = {path for folder, paths in [*work.found.touched.items(), *work.found.missing.items()] for path in (paths if len(paths) <= _FEW else [folder])}         # a build changes them all
        told |= {path for path in self._about(after)["left_out"] - self._about(before)["left_out"] - moved - work.had if _may_hold_work(path) and not path.startswith(carried)}
        told -= {c.path for c in files} | moved
        came = {path: st.st_mtime_ns for path in work.found.came if path not in moved and path.startswith(carried) and (st := stat_of(self.root, path))} if len(work.found.came) <= _MOST_INSIDE else {}
        return self._store({"files": files, "renamed": {new: old for new, old in work.renamed.items() if {new, old} <= paths}, "modes": {path: mode for path, mode in modes.items() if path in paths}, "made": sorted(work.made), "quiet": [c.path for c in work.quiet], "shared": [c.path for c in work.shared],
                            "moves": [m for m in work.along if m.now not in work.found.over], "over": {m.now: m.old for m in work.along if m.now in work.found.over}, "came": came,
                            "left": sorted({c.path for c in work.shared + work.others} | work.found.changed | stays | {path for _, path in work.lost} | told)})

    def files(self, record: str) -> list[Change]:
        """What a turn has changed itself."""
        return [Change(*c) for c in self._kept(record)["files"]]

    def shown(self, record: str, room: int = 0) -> tuple[list[str], str]:
        """(changed files, diff) of a turn, from what its record keeps for undo()."""
        before, after = {}, {}
        for c in [c for c in self.files(record) if not c.unshown and not names_secret(c.path) and "folder" not in (c.old, c.new)][:_MAX_LISTED]:
            for side, content in ((before, c.old), (after, c.new)):
                if content:
                    data, text = self._git("cat-file", "blob", content), None
                    with suppress(NotTextError):
                        text = decode(data)[0]
                    side[c.path] = {"sha": content, "size": len(data), "text": text}
        lines, diff = diff_report(before, after, limit=room)
        return list(map(readable, lines)), redact_diff(printable(diff))

    def _kept(self, record: str) -> dict:
        try:
            return {"renamed": {}, "quiet": [], "shared": [], "moves": [], "over": {}, "came": {}, **json.loads(self._git("cat-file", "blob", record))}
        except TimeoutError:
            raise
        except OSError:
            raise OSError("이 턴의 기록이 더는 남아 있지 않다") from None

    def _open(self, record: str) -> tuple[list[Change], list[Move], list[str], dict]:
        """(the changes that can be taken back now, what no snapshot has and can go back to its place, paths to leave alone, the record)."""
        kept = self._kept(record)
        files = [Change(*c) for c in kept["files"]]
        names, listed = Counter(fold(c.path) for c in files), {}

        def spelled(path: str) -> bool:
            """Whether the disk has a path by exactly this name. One that ignores case finds it by another, too."""
            at = self.root
            for name in Path(path).parts:
                if at not in listed:
                    listed[at] = {unicodedata.normalize("NFC", n) for n in (os.listdir(at) if at.is_dir() else ())}
                if unicodedata.normalize("NFC", name) not in listed[at]:
                    return False
                at /= name
            return True

        def there(c: Change) -> bool:
            """Whether a place is as the turn has left it."""
            if self._at(c.path) != c.new or c.new and names[fold(c.path)] > 1 and not spelled(c.path):
                return False
            if c.new == "folder":       # one that has got something in it since stays
                return not any((self.root / c.path).iterdir())
            return c.old != c.new or stat.S_IMODE((self.root / c.path).lstat().st_mode) != _mode_before(c, kept)

        leaving = [c.path for c in files if not c.old and there(c)]

        def as_left(c: Change) -> bool:
            # What the turn added can have the place of a deleted file: as a folder of that name, as a file or link in place of a folder, or by the same name in other case.
            return there(c) or (not c.new and any(fold(p) == fold(c.path) or p.startswith(c.path + "/") or c.path.startswith(p + "/") for p in leaving))

        moves = [Move(*m) for m in kept["moves"]]
        single, whole = {m.now for m in moves}, tuple(m.now for m in moves if m.now.endswith("/"))
        waits = lambda c: not c.new and (c.path in single or c.path.startswith(whole))        # something that was moved has its place
        going = {c.path for c in files if as_left(c)}
        before = {c.path: c.old for c in files}
        going -= {new for new, old in kept["renamed"].items() if old not in going and self._at(old) != before[old]}        # somebody has taken the old name since, so the file would be nowhere
        todo = [c for c in files if c.path in going]
        work = [c for c in files if c.path not in kept["quiet"] and not _APP_DATA.search(c.path)]       # a log or a database the app has written since says nothing: the app needs its .env where its code is
        stays = [c for c in work if c.path not in going and not waits(c) and os.path.lexists(self.root / c.path)]

        @lru_cache(None)
        def held_up(home: str) -> bool:
            """Whether something no snapshot holds, as a .env, stays where the turn has put it. What has come to a folder with its code goes where most of that goes. What was moved by itself ("") goes only when all else goes, because something that stays may name its place."""
            if not home:
                return bool(stays) or any(os.path.lexists(self.root / path) for path in kept["shared"])
            in_it = lambda c: not c.old and c.path.startswith("" if home == "." else home + "/")
            return 0 < sum(map(in_it, work)) <= 2 * sum(map(in_it, stays))

        moving = possible(self.root, moves, held_up, {c.path for c in todo if not c.old}) if todo or all(map(waits, files)) else {}
        back = {now: m.old for now, m in moving.items()}
        builds = tuple(now for now, old in back.items() if _is_build(old))
        folders = tuple(sorted((now for now in back if now.endswith("/")), key=len, reverse=True))
        todo += [c for c in files if c.path not in going and waits(c) and (c.path in back or c.path.startswith(folders))]
        named = lambda path: back.get(path) or next((back[f] + path[len(f):] for f in folders if path.startswith(f)), path)
        theirs = self._written_since(kept, folders)
        since = [path for path, written in kept["came"].items() if (st := stat_of(self.root, path)) and st.st_mtime_ns != written]
        away = {named(now): old for now, old in ({m.now: m.old for m in moves if m.now not in moving} | kept["over"]).items() if stat_of(self.root, now)}
        left = {c.path for c in files} - {c.path for c in todo} | set(map(named, [*kept["left"], *since])) | away.keys() | {path if path.startswith(builds) else named(path) for path in theirs}
        return todo, list(moving.values()), sorted(_of_old(path, away.get(path, "")) for path in left), kept

    def _written_since(self, kept: dict, folders: tuple[str, ...]) -> list[str]:
        """Files that somebody has put since into a folder that will go back, as far as they are in sight."""
        known = kept["came"].keys() | {row[0] for row in kept["files"] + kept["moves"]}
        listed = tuple(folder for folder in folders if any(path.startswith(folder) for path in kept["came"]))
        return [path for path in list_project(self.root, _TIMEOUT_S).files if path.startswith(listed) and path not in known] if listed else []

    def plan(self, record: str) -> tuple[list[tuple[str, str]], list[str]]:
        """([(mark, path)] an undo would put back, paths it would leave alone). R: what no snapshot has goes back to this place. Left alone is what the turn did not change itself, what changed again since and what nobody can bring back."""
        todo, moving, left, _ = self._open(record)
        return [*((c.mark, c.path) for c in todo), *(("R", old) for old in sorted(m.old for m in moving))], left

    def undo(self, record: str) -> tuple[list[str], list[str], str]:
        """Put the files of a turn back. (restored, left alone, the folder where the replaced files are now). What was added goes first: on a file system that ignores case, or where a file or a link became a folder, the old one needs its place."""
        todo, moving, left, kept = self._open(record)
        todo.sort(key=lambda c: c.old != "")
        made, added, whole = set(kept["made"]), sum(not c.old for c in todo), tuple(m.now for m in moving if m.now.endswith("/"))
        theirs = self._written_since(kept, tuple(m.now for m in moving if _is_build(m.old)))
        restored, aside = [], self.dir.parent / "undone" / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:4]}"
        with tempfile.TemporaryFile() as contents:
            if any(c.blob for c in todo):
                self._git("cat-file", "--batch", stdin=b"".join(c.blob.encode() + b"\n" for c in todo if c.blob), stdout=contents)
                contents.seek(0)
            for at in range(len(todo) + 1):
                if at == added:
                    for i, late in enumerate(todo[at:], at):
                        if late.new and late.path.startswith(whole):        # it would go along with the folder
                            with suppress(OSError):
                                self._set_aside(late, aside)
                                todo[i] = late._replace(new="")
                    left += self._take_back(moving, made, theirs)
                if at == len(todo):
                    break
                c, data = todo[at], None
                if c.blob and len(head := contents.readline().split()) == 3:     # <id> blob <size>, or <id> missing
                    data = contents.read(int(head[2]))
                    contents.read(1)
                try:
                    self._put_back(c, data, aside, _mode_before(c, kept))
                    if not c.old:
                        self._prune(c.path, made - {m.now for m in moving})
                    restored.append(c.path)
                except (OSError, ValueError):       # the others can still go back
                    left.append(c.path)
        respelled = {fold(c[0]) for c in kept["files"] if not c[1]}         # the turn has given it a name that differs in its case alone
        self._respell({str(Path(c.path).parent) for c in todo if c.old and c.path in restored and fold(c.path) in respelled})
        old = time.strftime("%Y%m%d", time.localtime(time.time() - _KEEP_UNDONE_S))
        for folder in sorted(aside.parent.glob("????????-??????-????"))[:-_KEPT_UNDONE]:
            if folder.name < old:       # what lies there was moved and not copied, so it may be the user's only one
                shutil.rmtree(folder, ignore_errors=True)
        return sorted([*restored, *self.along]), sorted({*left}), str(aside) if aside.exists() else ""

    def _take_back(self, moves: list[Move], made: set[str], theirs: list[str]) -> list[str]:
        """What no snapshot holds goes back to its place. Returns what had to stay. theirs: files in moved folders that stay where they are."""
        done, stays = take_back(self.root, moves)
        for path in theirs:         # a page somebody has written beside a build that was moved: the next one would clear it away
            m = next((m for m in done if path.startswith(m.now) and m.now.endswith("/")), None)
            if m and not os.path.lexists(self.root / path):
                with suppress(OSError):
                    (self.root / path).parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(self.root / m.old / path[len(m.now):], self.root / path)
        for m in done:
            self._prune(m.now, made)
            rest = m.now if m.home == "." else m.now[len(m.home) + 1:]
            self.along[m.old] = m.now, (m.old[:-len(rest)].rstrip("/") or ".") if m.home and m.old.endswith(rest) else ""
        return [_of_old(at, m.old) for m, at in stays.items() if stat_of(self.root, at)]

    def _respell(self, folders: set[str]) -> None:
        """Where only the case of a folder's name has changed and something nobody recorded has kept it from going away, it still has the new one."""
        for folder in folders - {"."}:
            at = self.root
            for name in Path(folder).parts:
                names = os.listdir(at)
                if name not in names and (other := next((n for n in names if fold(n) == fold(name) and unicodedata.normalize("NFC", n) != unicodedata.normalize("NFC", name)), "")):
                    with suppress(OSError):
                        os.rename(at / other, at / name)
                at /= name

    def _put_back(self, c: Change, data: bytes | None, aside: Path, mode: int) -> None:
        target, place = self.root / c.path, aside / c.path
        if self._at(c.path) != c.new or (c.blob and data is None):
            raise OSError(c.path)
        if c.old == "folder":
            return target.mkdir(parents=True)
        if c.new == "folder":
            return target.rmdir()       # fails when somebody has put something into it
        if c.new:
            self._set_aside(c, aside, keep=bool(c.old) and c.old_mode != _LINK and not target.is_symlink())       # the old content then takes its place in one step, and a koda that is killed here leaves no hole
        try:
            if c.old_mode == _LINK:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(os.fsdecode(data))
            elif c.old:
                write_atomic(target, data)
                target.chmod(mode)
        except BaseException:
            if c.new and not os.path.lexists(target):
                shutil.move(place, target)
            raise

    def _set_aside(self, c: Change, aside: Path, keep: bool = False) -> None:
        """Moved, never deleted: the turn may only have brought the file here, and then it is the user's only copy."""
        if self._at(c.path) != c.new:
            raise OSError(c.path)
        (aside / c.path).parent.mkdir(parents=True, exist_ok=True)
        (shutil.copy2 if keep else shutil.move)(self.root / c.path, aside / c.path)

    def _prune(self, path: str, made: set[str]) -> None:
        """Take away the folders above a path that are empty now, as far as the turn has made them."""
        for folder in reversed(above(path.rstrip("/"))):
            if folder not in made:
                return
            try:
                (self.root / folder).rmdir()
            except OSError:
                return
