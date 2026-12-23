"""The workspace before and after an edit turn: the verifier's evidence and the source of /undo.

Snapshots are trees in a private git directory under .koda, so the user's repository, index and stash are never touched, and an unchanged file costs nothing the second time. Which files count is decided by files.project_files, not by git add, because git add does not look into a repository inside another folder. Without git, or when a snapshot takes too long, the in-memory snapshot of diffscan still gives the verifier its diff.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from collections import defaultdict
from pathlib import Path

from .denygate import names_secret
from .diffscan import diff_report, fair_share, snapshot
from .files import ignored_files, project_files

_TIMEOUT_S = 30
_MAX_FILE_BYTES = 10 * 1024 * 1024      # datasets and model weights are left out
_MAX_IGNORED_BYTES, _MAX_IGNORED = 1024 * 1024, 2000    # files git ignores one by one: only small ones, and not when there are masses of them
_MAX_STORE_KB = 1024 * 1024
_NOISE = (".pyc", ".DS_Store")
_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)     # several sessions can edit one workspace


class Checkpoints:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.dir = self.root / ".koda" / "checkpoints"
        self.ignored: set[str] = set()      # files in the last snapshot that the project's own git ignores
        self._lock = _locks[str(self.root)]
        self._borrowed = self._project_objects()

    # --- git plumbing ---

    def _project_objects(self) -> dict:
        """Read access to the objects the project's own repository already has, so the first snapshot does not store every file again."""
        try:
            r = subprocess.run(["git", "-C", str(self.root), "rev-parse", "--path-format=absolute", "--git-path", "objects"],
                               capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return {}
        return {"GIT_ALTERNATE_OBJECT_DIRECTORIES": r.stdout.strip()} if r.returncode == 0 else {}

    def _git(self, *args: str, stdin: bytes | None = None, check: bool = True) -> bytes:
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
               "GIT_DIR": str(self.dir), "GIT_WORK_TREE": str(self.root), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C", **self._borrowed}
        try:
            r = subprocess.run(["git", *args], cwd=str(self.root), env=env, capture_output=True, timeout=_TIMEOUT_S,
                               **({"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}))
        except subprocess.TimeoutExpired:
            raise OSError(f"git {args[0]} 이(가) {_TIMEOUT_S}초 안에 끝나지 않았다") from None
        if check and r.returncode:
            raise OSError(r.stderr.decode("utf-8", "replace").strip()[:300])
        return r.stdout

    def _ready(self) -> None:
        if (self.dir / "HEAD").is_file():
            counts = dict(line.split(": ") for line in self._git("count-objects", "-v").decode().splitlines() if ": " in line)
            if int(counts.get("size", 0)) < _MAX_STORE_KB:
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

    # --- snapshots ---

    def take(self, like=None):
        """An id for the current state: a git tree, or an in-memory snapshot when git cannot do it. like: the snapshot this one will be compared with."""
        if isinstance(like, dict):
            return snapshot(self.root)
        try:
            with self._lock:
                self._ready()
                ignored = {n for n, size in ignored_files(self.root).items() if size <= _MAX_IGNORED_BYTES and not n.startswith(".koda/")}
                files = {n for n, size in project_files(self.root).items() if size <= _MAX_FILE_BYTES}
                self.ignored = ignored - files if len(ignored) <= _MAX_IGNORED else set()
                # Credentials are never copied: neither into .koda nor, through the diff, to a model.
                files = {n for n in files | self.ignored if not n.endswith(_NOISE) and not names_secret(n)}
                known = {n.decode("utf-8", "surrogateescape") for n in self._git("ls-files", "-z").split(b"\0") if n}
                gone = known - files
                if gone:
                    self._git("update-index", "--force-remove", "-z", "--stdin", stdin=self._list(gone))
                self._git("update-index", "--add", "--remove", "-z", "--stdin", stdin=self._list(files))
                return self._git("write-tree").decode().strip()
        except (OSError, subprocess.SubprocessError, ValueError):
            if like is not None:
                raise OSError("작업 뒤의 상태를 기록하지 못했다") from None
            return snapshot(self.root)

    @staticmethod
    def _list(names) -> bytes:
        return b"\0".join(n.encode("utf-8", "surrogateescape") for n in sorted(names)) + b"\0"

    def changes(self, before: str, after: str) -> list[tuple[str, str]]:
        """[("A"|"M"|"D", path)] between two trees."""
        fields = self._git("diff-tree", "-r", "-z", "--no-renames", "--name-status", before, after).decode("utf-8", "surrogateescape").split("\0")
        return [("M" if mark == "T" else mark, path) for mark, path in zip(fields[0::2], fields[1::2]) if path]

    def own_changes(self, before: str, after: str, log) -> list[tuple[str, str]]:
        """The changes that are this turn's work, by its tool log. Of the files git ignores only those it edited: a test run rewrites logs and databases on the way."""
        edited = {self._inside(path) for path in log.edited} if log else set()
        return [(mark, path) for mark, path in self.changes(before, after)
                if log is None or (log.changed_it(self.root / path) and (path not in self.ignored or path in edited))]

    def _inside(self, path: str) -> str:
        return os.path.relpath(self.root / path, self.root)

    def evidence(self, before, after, log=None) -> tuple[list[str], str]:
        """(changed files, diff) for the verifier. A long diff gives every file a share instead of showing only the first ones."""
        if isinstance(before, dict):
            return diff_report(before, after, lambda path: log is None or log.changed_it(self.root / path))
        changed = self.own_changes(before, after, log)
        unseen = sorted({self._inside(p) for p in log.edited} - {path for _, path in changed}) if log else []
        unseen = [f"M {path} (비밀값을 담거나 너무 큰 파일이라 내용은 기록하지 않음)" for path in unseen if (self.root / path).is_file() and (names_secret(path) or (self.root / path).stat().st_size > _MAX_IGNORED_BYTES)]
        if not changed:
            return unseen, ""
        text = self._git("--literal-pathspecs", "diff-tree", "-r", "-p", "--no-renames", "--no-color", "--no-ext-diff", "-U3", before, after,
                         "--", *([path for _, path in changed] if len(changed) <= 200 else [])).decode("utf-8", "replace")
        return [f"{mark} {path}" for mark, path in changed] + unseen, fair_share([c for c in re.split(r"(?m)^(?=diff --git )", text) if c.strip()])

    # --- undo ---

    def plan(self, before, after, paths=None) -> tuple[list[tuple[str, str]], list[str]]:
        """([(mark, path)] an undo would put back, paths it would leave alone). Left alone is what the turn did not change itself (paths: what it did) and what changed again since."""
        if not isinstance(before, str) or not isinstance(after, str):
            raise OSError("이 턴은 되돌릴 수 있는 기록이 없다")
        changed = self.changes(before, after)
        keep = {path for _, path in self.changes(after, self.take(like=after))}
        if paths is not None:
            keep |= {path for _, path in changed} - set(paths)
        return [(mark, path) for mark, path in changed if path not in keep], [path for _, path in changed if path in keep]

    def undo(self, before, after, paths=None) -> tuple[list[str], list[str]]:
        """Put the files of a turn back. (restored, left alone)"""
        todo, skipped = self.plan(before, after, paths)
        for mark, path in todo:
            target = self.root / path
            if mark == "A":
                target.unlink(missing_ok=True)
                self._prune(target.parent)
            else:
                self._write_back(before, path, target)
        return [path for _, path in todo], skipped

    def _write_back(self, tree: str, path: str, target: Path) -> None:
        mode, _, rest = self._git("ls-tree", "-z", tree, "--", path).decode("utf-8", "surrogateescape").partition(" ")
        data = self._git("cat-file", "blob", rest.split()[1])
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or mode == "120000":
            target.unlink(missing_ok=True)
        if mode == "120000":
            target.symlink_to(data.decode("utf-8", "surrogateescape"))
            return
        target.write_bytes(data)
        bits = target.stat().st_mode
        target.chmod(bits | 0o111 if mode == "100755" else bits & ~0o111)

    def _prune(self, folder: Path) -> None:
        while folder != self.root and self.root in folder.parents:
            try:
                folder.rmdir()
            except OSError:
                return
            folder = folder.parent
