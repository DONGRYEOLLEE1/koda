"""The workspace before and after an edit turn: the verifier's evidence and the source of /undo.

A snapshot is a tree in a private git directory under .koda, so the user's repository, index and stash are never touched, and an unchanged file costs nothing the second time. Which files count is decided by files.list_project, not by git add, because git add does not look into a repository inside another folder. Next to the files every snapshot keeps what it left out: a path that is missing from a snapshot is not the same as a file that is missing on disk, and taking one for the other would make an undo delete the user's work.

Without git, or when a snapshot takes too long, the in-memory snapshot of diffscan still gives the verifier its diff.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import threading
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from .artifacts import redact
from .denygate import names_secret
from .diffscan import diff_report, fair_share, snapshot
from .files import list_project
from .textfile import write_atomic

_TIMEOUT_S = 30
_MAX_FILE_BYTES = 10 * 1024 * 1024      # datasets and model weights are left out
_MAX_IGNORED_BYTES, _MAX_IGNORED = 1024 * 1024, 2000    # files git ignores one by one: only small ones, and not when there are masses of them
_MAX_STORE_KB = 1024 * 1024
_MAX_LISTED = 60                        # changed files named to the verifier
_NOISE = (".pyc", ".DS_Store")
_PLAIN_MODES = (0o644, 0o755)
_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)     # several sessions can edit one workspace


def _covers(left_out: set[str], path: str) -> bool:
    """Whether path, or a folder above it, was left out of a snapshot."""
    parts = path.split("/")
    return path in left_out or any("/".join(parts[:i]) + "/" in left_out for i in range(1, len(parts)))


class Checkpoints:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.dir = self.root / ".koda" / "checkpoints"
        self._lock = _locks[str(self.root)]
        self._borrowed = self._project_objects()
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

    def _git(self, *args: str, stdin: bytes | None = None, borrow: bool = True) -> bytes:
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
               "GIT_DIR": str(self.dir), "GIT_WORK_TREE": str(self.root), "GIT_INDEX_FILE": str(self._index), "GIT_LITERAL_PATHSPECS": "1",
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C", **(self._borrowed if borrow else {})}
        try:
            r = subprocess.run(["git", *args], cwd=str(self.root), env=env, capture_output=True, timeout=_TIMEOUT_S,
                               **({"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}))
        except subprocess.TimeoutExpired:
            raise OSError(f"git {args[0]} 이(가) {_TIMEOUT_S}초 안에 끝나지 않았다") from None
        if r.returncode:
            raise OSError(r.stderr.decode("utf-8", "replace").strip()[:300])
        return r.stdout

    def _ready(self, may_empty: bool) -> None:
        """may_empty: no snapshot of the running turn is in the store yet, so a store that grew too large can start over."""
        if (self.dir / "HEAD").is_file():
            if not may_empty:
                return
            counts = dict(line.split(": ") for line in self._git("count-objects", "-v").decode().splitlines() if ": " in line)
            if int(counts.get("size", 0)) < _MAX_STORE_KB:
                self._adopt_index()
                return
            shutil.rmtree(self.dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        ignore = self.root / ".koda" / ".gitignore"
        if not ignore.exists():
            ignore.write_text("*\n")        # koda's own data never shows up in the user's git status
        self._git("init", "-q")
        for key, value in {"core.autocrlf": "false", "core.quotePath": "false", "gc.auto": "0", "core.fsmonitor": "false"}.items():
            self._git("config", key, value)
        (self.dir / "info").mkdir(exist_ok=True)
        # Bytes in, bytes out: no line-ending conversion, LFS or other filter of the project's .gitattributes.
        (self.dir / "info" / "attributes").write_text("* -text -filter -ident !diff !working-tree-encoding\n")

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
        self._index.with_name(self._index.name + ".lock").unlink(missing_ok=True)

    # --- snapshots ---

    def take(self, like=None):
        """An id for the current state, or an in-memory snapshot when git cannot do it. like: the snapshot this one will be compared with."""
        if isinstance(like, dict):
            return snapshot(self.root)
        with self._lock:
            try:
                return self._take(like is None)
            except (OSError, ValueError, RecursionError):
                pass
            # A lock left by a killed git, an index that names objects of a repository that is gone: start clean and keep the objects here.
            self._borrowed = {}
            try:
                self._forget_index()
                return self._take(like is None)
            except (OSError, ValueError, RecursionError):
                if like is not None:
                    raise OSError("작업 뒤의 상태를 기록하지 못했다") from None
        return snapshot(self.root)

    def _take(self, first: bool) -> str:
        self._ready(first)
        listing = list_project(self.root)
        ignored = {}
        for name in listing.left_out:
            if name.endswith("/") or name.startswith(".koda/"):
                continue
            try:
                ignored[name] = os.lstat(self.root / name)
            except OSError:
                continue
        small = {n: st for n, st in ignored.items() if st.st_size <= _MAX_IGNORED_BYTES}
        candidates = {**listing.files, **(small if len(small) <= _MAX_IGNORED else {})}
        files = {n: st for n, st in candidates.items() if self._can_hold(n, st)}
        left_out = sorted((listing.left_out | set(candidates)) - set(files))
        about = {"left_out": left_out, "ignored": sorted(set(files) & set(ignored)),
                 "modes": {n: stat.S_IMODE(st.st_mode) for n, st in files.items() if stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) not in _PLAIN_MODES}}
        known = {n.decode("utf-8", "surrogateescape") for n in self._git("ls-files", "-z").split(b"\0") if n}
        if gone := known - set(files):
            self._git("update-index", "--force-remove", "-z", "--stdin", stdin=self._list(gone))
        self._git("update-index", "--add", "--remove", "--replace", "-z", "--stdin", stdin=self._list(files))
        tree = self._git("write-tree").decode().strip()
        blob = self._git("hash-object", "-w", "--stdin", stdin=json.dumps(about).encode()).decode().strip()
        return self._git("mktree", stdin=f"100644 blob {blob}\tabout\n040000 tree {tree}\tfiles\n".encode()).decode().strip()

    def _can_hold(self, name: str, st: os.stat_result) -> bool:
        """Credentials are never copied: neither into .koda nor, through the diff, to a model."""
        if name.endswith(_NOISE) or names_secret(name) or st.st_size > _MAX_FILE_BYTES:
            return False
        return stat.S_ISLNK(st.st_mode) or (stat.S_ISREG(st.st_mode) and os.access(self.root / name, os.R_OK))

    @staticmethod
    def _list(names) -> bytes:
        return b"\0".join(n.encode("utf-8", "surrogateescape") for n in sorted(names)) + b"\0"

    def _read_about(self, snap: str) -> dict:
        about = json.loads(self._git("cat-file", "blob", f"{snap}:about"))
        return {**about, "left_out": set(about["left_out"]), "ignored": set(about["ignored"])}

    # --- what changed ---

    def _differences(self, before: str, after: str) -> list[tuple[str, str]]:
        fields = self._git("diff-tree", "-r", "-z", "--no-renames", "--name-status", f"{before}:files", f"{after}:files").decode("utf-8", "surrogateescape").split("\0")
        return [("M" if mark == "T" else mark, path) for mark, path in zip(fields[0::2], fields[1::2]) if path]

    def changes(self, before: str, after: str) -> list[tuple[str, str]]:
        """[("A"|"M"|"D", path)]. A file that only came into view, or went out of it, was neither made nor deleted."""
        hidden = {"A": self._about(before)["left_out"], "D": self._about(after)["left_out"]}
        return [(mark, path) for mark, path in self._differences(before, after) if not _covers(hidden.get(mark, set()), path)]

    def _inside(self, path: str) -> str:
        return os.path.relpath(self.root / path, self.root)

    def own_changes(self, before: str, after: str, log) -> list[tuple[str, str]]:
        """The changes that are this turn's work, by its tool log. Of the files git ignores only those it edited: a test run rewrites logs and databases on the way."""
        if log is None:
            return self.changes(before, after)
        edited, ignored = {self._inside(p) for p in log.edited}, self._about(after)["ignored"] | self._about(before)["ignored"]
        return [(mark, path) for mark, path in self.changes(before, after) if log.changed_it(self.root / path) and (path not in ignored or path in edited)]

    def unrecorded(self, after: str, log) -> list[str]:
        """Files the turn edited of which no snapshot has the content: credentials, very large ones, whatever lies in an ignored folder."""
        left_out = self._about(after)["left_out"]
        return sorted(p for p in {self._inside(p) for p in log.edited} if (names_secret(p) or _covers(left_out, p)) and (self.root / p).is_file())

    def evidence(self, before, after, log=None) -> tuple[list[str], str]:
        """(changed files, diff) for the verifier. A long diff gives every file a share instead of showing only the first ones."""
        if isinstance(before, dict):
            changed, diff = diff_report(before, after, lambda path: log is None or log.changed_it(self.root / path))
            return changed, redact(diff)[0]
        changed = self.own_changes(before, after, log)
        listed = [f"{mark} {path}" for mark, path in changed[:_MAX_LISTED]]
        if len(changed) > _MAX_LISTED:
            listed.append(f"(외 {len(changed) - _MAX_LISTED}개)")
        listed += [f"M {path} (비밀값 파일이거나 git 이 무시하는 폴더의 파일이라 내용은 기록하지 않음)" for path in (self.unrecorded(after, log) if log else [])]
        if not changed:
            return listed, ""
        text = self._git("diff-tree", "-r", "-p", "--no-renames", "--no-color", "--no-ext-diff", "-U3", f"{before}:files", f"{after}:files",
                         "--", *[path for _, path in changed[:200]]).decode("utf-8", "replace")
        return listed, redact(fair_share([c for c in re.split(r"(?m)^(?=diff --git )", text) if c.strip()]))[0]

    # --- undo ---

    def keep(self, snap: str, paths) -> None:
        """Copy the content of these files into koda's own store. Until then it may lie only in the project's repository, which can drop it."""
        for path in paths:
            try:
                self._git("hash-object", "-w", "--stdin", stdin=self._git("cat-file", "blob", f"{snap}:files/{path}"), borrow=False)
            except OSError:
                continue        # the file is new in the turn

    def plan(self, before, after, paths=None) -> tuple[list[tuple[str, str]], list[str]]:
        """([(mark, path)] an undo would put back, paths it would leave alone). Left alone is what the turn did not change itself (paths: what it did) and what changed again since."""
        if not isinstance(before, str) or not isinstance(after, str):
            raise OSError("이 턴은 되돌릴 수 있는 기록이 없다")
        changed = self.changes(before, after)
        keep = {path for _, path in self._differences(after, self.take(like=after))}
        if paths is not None:
            keep |= {path for _, path in changed} - set(paths)
        return [(mark, path) for mark, path in changed if path not in keep], [path for _, path in changed if path in keep]

    def undo(self, before, after, paths=None) -> tuple[list[str], list[str]]:
        """Put the files of a turn back. (restored, left alone). What was added goes first: on a file system that ignores case, or where a file became a folder, the old file needs its place."""
        todo, skipped = self.plan(before, after, paths)
        restored = []
        for mark, path in sorted(todo, key=lambda t: t[0] != "A"):
            target = self.root / path
            try:
                if mark == "A":
                    target.unlink(missing_ok=True)
                    self._prune(target.parent)
                else:
                    self._write_back(before, path, target)
                restored.append(path)
            except (OSError, ValueError):       # the others can still go back
                skipped.append(path)
        return sorted(restored), sorted(skipped)

    def _write_back(self, snap: str, path: str, target: Path) -> None:
        kind = self._git("ls-tree", "-z", f"{snap}:files", "--", path).split(b" ", 1)[0]
        data = self._git("cat-file", "blob", f"{snap}:files/{path}")
        if kind == b"120000":
            target.parent.mkdir(parents=True, exist_ok=True)
            target.unlink(missing_ok=True)
            target.symlink_to(data.decode("utf-8", "surrogateescape"))
            return
        if target.is_symlink():
            target.unlink()
        write_atomic(target, data)
        target.chmod(self._about(snap)["modes"].get(path, 0o755 if kind == b"100755" else 0o644))

    def _prune(self, folder: Path) -> None:
        while folder != self.root and self.root in folder.parents:
            try:
                folder.rmdir()
            except OSError:
                return
            folder = folder.parent
