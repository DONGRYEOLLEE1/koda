"""Which files belong to a project, which were left out of that answer, and what is at a path."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import time
import unicodedata
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from .textfile import printable

# 순회에서 제외할 무거운/무관한 디렉토리. .koda 는 koda 산출물(세션·메모리·artifact)이라 노출하지 않는다.
IGNORE_DIRS = {
    ".git", ".venv", "venv", "__pycache__", "node_modules", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".idea", ".vscode", ".tox", "dist", "build", ".koda",
}
LARGE_BYTES = 10 * 1024 * 1024      # datasets and model weights: their content is never kept
_TIMEOUT_S = 30
_CLOSED = re.compile(r"could not open directory '(.*/)'")


def is_ignored_dir(name: str) -> bool:
    return name in IGNORE_DIRS or name.endswith(".egg-info")


def fold(path: str) -> str:
    """One text for all spellings a file system can take for the same name: other case, or Korean in decomposed form."""
    return unicodedata.normalize("NFC", path).casefold()


_CODE = re.compile(r"\.(?:py|[cm]?[jt]sx?|vue|svelte|go|rs|java|kts?|scala|groovy|swift|rb|php|cs|fs|c|cc|cpp|cxx|h|hpp|mm?|exs?|erl|clj[sc]?|dart|lua|pl|r|jl|sh|bats|hs|ml|nim|zig)\Z", re.I)
_TEST_NAME = re.compile(r"(?:^|[._-])tests?[._-]|Tests?\.\w+\Z|[._-](?:spec|cy)\.(?:[cm]?[jt]sx?|rb|vue|svelte)\Z|Spec\.(?:java|kts?|scala|groovy|swift|hs|cs|fs|php)\Z|^conftest\.py\Z")
_TEST_FOLDER = re.compile(r"(?i:(?:^|[._-])(?:tests?|specs?)_*\Z)|[a-z]Tests?\Z")
_RESULTS = {"snapshots", "golden", "goldens", "expected"}        # in a folder of tests


def is_test(path: str) -> bool:
    """Whether a file of the project is a test, or a result that tests compare with. A CI workflow called test.yml and a spec.md are neither."""
    *folders, name = path.split("/")
    among_tests = any(map(_TEST_FOLDER.search, folders))
    return bool(_CODE.search(name) and (among_tests or _TEST_NAME.search(name)) or name.endswith(".snap") or {"__snapshots__", "testdata"} & {*folders} or among_tests and _RESULTS & {*folders})


def readable(path: str) -> str:
    """A path for people and models: Korean composed, and bytes that are not UTF-8, which no request can carry, replaced."""
    return unicodedata.normalize("NFC", printable(path))


# --- what is at a path ---

def blob_id(data: bytes) -> str:
    """The id git gives this content."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def content_id(path: str | Path) -> str:
    """The id of a file's content, "folder", or "" when nothing is there. A file too large to keep goes by its size and time."""
    try:
        st = os.lstat(path)
        if stat.S_ISDIR(st.st_mode):
            return "folder"
        if stat.S_ISLNK(st.st_mode):
            return blob_id(os.fsencode(os.readlink(path)))
        if stat.S_ISREG(st.st_mode) and st.st_size <= LARGE_BYTES:
            return blob_id(Path(path).read_bytes())
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except (OSError, ValueError):
        return "unreadable"
    return f"{st.st_size}-{st.st_mtime_ns}"


def trail(root: Path, path: str) -> list[tuple[float, float]]:
    """(mtime, ctime) of a file and of each folder above it up to root. A file with old times that is new to its place came there with one of these folders."""
    out = []
    for place in (Path(path), *Path(path).parents):
        try:
            st = os.lstat(root / place)
            out.append((st.st_mtime, st.st_ctime))
        except (OSError, ValueError):
            out.append((0.0, 0.0))
    return out


def above(path: str) -> list[str]:
    """The folders on a path, the outermost first: a/ and a/b/ for a/b/c and for a/b/ itself."""
    parts = path.split("/")
    return ["/".join(parts[:i]) + "/" for i in range(1, len(parts))]


def behind_link(root: Path, path: str) -> bool:
    """Whether a folder above a path is a link: what lies behind it is something else, perhaps outside the workspace."""
    return any((root / folder).is_symlink() for folder in Path(path).parents[:-1])


def stat_of(root: Path, path: str) -> os.stat_result | None:
    """None when nothing is there, or only something behind a link."""
    try:
        return None if behind_link(root, path) else os.lstat(root / path)
    except OSError:
        return None


_MOST_FOLDERS = 3000        # that are looked at before and after a command, which then takes some 70 ms each time


def folders(root: Path) -> dict[int, str] | None:
    """{the number the disk has given a folder: its path}. A folder keeps its number under every name. None when there are too many."""
    out, todo = {}, [(root, "")]
    while todo:
        folder, prefix = todo.pop()
        try:
            with os.scandir(folder) as entries:
                inner = [(e.path, prefix + e.name, e.inode()) for e in entries if e.is_dir(follow_symlinks=False) and not is_ignored_dir(e.name)]
        except OSError:
            continue
        out |= {number: path for _, path, number in inner}
        todo += [(at, path + "/") for at, path, _ in inner]
        if len(out) > _MOST_FOLDERS:
            return None
    return out


def inner(folder: Path, most: int) -> dict[str, list[int]] | None:
    """{path of a file in a folder: [its number on the disk, when it was written]}, as far as the folders in it can be read. None when there are more than most."""
    out, todo = {}, [(folder, "")]
    while todo:
        at, prefix = todo.pop()
        try:
            with os.scandir(at) as entries:
                for e in entries:
                    if e.is_dir(follow_symlinks=False):
                        todo.append((e.path, f"{prefix}{e.name}/"))
                    else:
                        with suppress(OSError):         # an app at work has taken it away meanwhile
                            st = e.stat(follow_symlinks=False)
                            out[prefix + e.name] = [st.st_ino, st.st_mtime_ns]
                    if len(out) + len(todo) > most:
                        return None
        except OSError:
            if not prefix:
                return None
    return out


# --- the project's files ---

@dataclass
class Listing:
    until: float                                                        # when to give up
    files: dict[str, os.stat_result] = field(default_factory=dict)      # by path relative to the folder, spelled as on disk
    left_out: set[str] = field(default_factory=set)                     # what is there but not in files; a folder ends with "/"
    empty: set[str] = field(default_factory=set)                        # folders without anything in them

    def add(self, name: str, entry: os.DirEntry) -> None:
        try:
            self.files[name] = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            pass
        except OSError:
            self.left_out.add(name)


def _ask_git(folder: Path, *args: str, **env: str) -> subprocess.CompletedProcess | None:
    """None when git has no answer. One that comes too late is not the same as none: files it did not name would count as deleted. The repository can have come with an archive, so no program its config names is started. For the same reason git need not refuse one of another user, as a folder mounted into a container is."""
    try:
        r = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", "safe.directory=*", "-C", str(folder), *args], capture_output=True, stdin=subprocess.DEVNULL, timeout=_TIMEOUT_S,
                           env={**os.environ, "LC_ALL": "C", "GIT_NO_LAZY_FETCH": "1", **env})
    except subprocess.TimeoutExpired:
        raise _too_slow(folder) from None
    except OSError:
        return None
    return r if r.returncode == 0 else None


def _too_slow(folder: Path) -> TimeoutError:
    return TimeoutError(f"{folder} 에 파일이 너무 많아 목록을 제때 만들지 못했다. 더 좁은 폴더를 지정하라")


def _split(output: bytes) -> list[str]:
    return [n.decode("utf-8", "surrogateescape") for n in output.split(b"\0") if n]


def _above(folder: Path) -> str | None:
    """Where folder lies in the repository around it, "" at its top. None without one, or when it ignores the folder as a whole: asked about its files git would then answer that there are none."""
    r = _ask_git(folder, "rev-parse", "--show-prefix")
    above = r and r.stdout.decode("utf-8", "surrogateescape").rstrip("\n")
    return None if above and _ask_git(folder, "check-ignore", "-q", ".") else above


class _Disk:
    """The folders below one root as they are on disk, each read once. git names tracked files as its index spells them, whatever their case is now, and also those behind a folder that has become a link."""

    def __init__(self, root: Path):
        self.root, self.closed = root, set()
        self._folders: dict[str, tuple[str, dict[str, os.DirEntry]]] = {"": self._read("")}

    def find(self, path: str) -> tuple[str, os.DirEntry] | None:
        """(the path as it is spelled on disk, its entry), or None when nothing is there."""
        folder, _, name = path.rpartition("/")
        if folder not in self._folders:
            self._folders[folder] = self._read(folder)
        real, entries = self._folders[folder]
        entry = entries.get(name) or entries.get(fold(name) + "/")
        return (real + entry.name, entry) if entry else None

    def _read(self, folder: str) -> tuple[str, dict[str, os.DirEntry]]:
        real = ""
        if folder:
            found = self.find(folder)
            if not found or not found[1].is_dir(follow_symlinks=False):
                return "", {}
            real = found[0] + "/"
        try:
            entries = list(os.scandir(self.root / real))
        except OSError:
            self.closed.add(real)
            return real, {}
        return real, {**{fold(e.name) + "/": e for e in entries}, **{e.name: e for e in entries}}       # no name on disk ends with "/"

    def rest(self, known: set[str]) -> dict[str, os.DirEntry]:
        """The folders nothing was looked for in, beside those where something was."""
        known = known | {real for real, _ in self._folders.values()}
        return {place: e for real, entries in self._folders.values() for e in entries.values() if e.is_dir(follow_symlinks=False) and (place := f"{real}{e.name}/") not in known and not is_ignored_dir(e.name)}


def _packages(path: str) -> str:
    """The first folder on a path that usually holds installed packages or build output, "" when there is none."""
    folders = path.split("/")[:-1]
    at = next((i for i, name in enumerate(folders) if is_ignored_dir(name)), None)
    return "" if at is None else "/".join(folders[:at + 1]) + "/"


def _with_git(folder: Path, prefix: str, out: Listing) -> bool:
    """False when git has no answer: no repository here, or a submodule that is not checked out, for which git answers "./"."""
    above = _above(folder)
    if above is None or (tracked := _ask_git(folder, "ls-files", "-z")) is None:
        return False
    # Only status tells a folder that is ignored from one that just holds nothing but ignored files. Without an index it goes by names alone; with one it would read every file whose time stamp is new.
    seen = _ask_git(folder, "--no-optional-locks", "status", "--porcelain", "-z", "-uall", "--no-renames", "--ignored=matching", "--ignore-submodules=all", "--", ".",
                    GIT_INDEX_FILE="/nonexistent/index")
    names = dict.fromkeys(_split(tracked.stdout))
    if seen is None or "./" in names:
        return False
    disk, untracked, repositories = _Disk(folder), {}, set()
    for line in _split(seen.stdout):
        mark, name = line[:2], line[3:].removeprefix(above)
        if mark == "!!":
            found = disk.find(name.rstrip("/"))
            out.left_out.add(prefix + (found[0] if found else name.rstrip("/")) + ("/" if name.endswith("/") else ""))
        elif mark == "??" and name.rstrip("/") not in names:
            untracked[name] = _packages(name)
    # Installed packages and build output count as the project's files only where the project tracks some of them.
    own = {"", *map(_packages, names)}
    for name, packages in untracked.items():
        if packages in own:
            names[name] = None
        else:
            out.left_out.add(prefix + packages)
    for name in names:
        if found := disk.find(name.rstrip("/")):        # else tracked but deleted on disk
            real, entry = found
            if entry.is_dir(follow_symlinks=False):     # a submodule or another repository inside this one
                repositories.add(real + "/")
                _collect(folder / real, f"{prefix}{real}/", out, True)
            else:
                out.add(prefix + real, entry)
    if prefix and os.path.lexists(folder / ".git"):       # its history, which goes where the folder goes
        out.left_out.add(f"{prefix}.git" + "/" * (folder / ".git").is_dir())
    closed = _CLOSED.findall(seen.stderr.decode("utf-8", "surrogateescape"))
    out.left_out |= {prefix + name.removeprefix(above) for name in closed} | {prefix + name for name in disk.closed}
    for real, entry in disk.rest(repositories).items():     # git does not speak of folders without files
        if prefix + real not in out.left_out and _packages(real) in own:
            _collect(Path(entry.path), prefix + real, out, False)
    return True


def _collect(folder: Path, prefix: str, out: Listing, ask_git: bool) -> None:
    if time.monotonic() > out.until:
        raise _too_slow(folder)
    try:
        entries = list(os.scandir(folder))
    except OSError:
        out.left_out.add(prefix)
        return
    if prefix and not entries:
        out.empty.add(prefix)
        return
    if ask_git and _with_git(folder, prefix, out):
        return
    for e in entries:
        if not e.is_dir(follow_symlinks=False):
            out.add(prefix + e.name, e)
        elif is_ignored_dir(e.name):
            out.left_out.add(f"{prefix}{e.name}/")
        else:
            _collect(Path(e.path), f"{prefix}{e.name}/", out, os.path.lexists(os.path.join(e.path, ".git")))


def list_project(folder: Path, seconds: float = float("inf")) -> Listing:
    """The project's own files. Every repository, also one inside another folder, applies its own ignore rules. TimeoutError when it takes longer than seconds."""
    folder, out = Path(folder), Listing(time.monotonic() + seconds)
    _collect(folder, "", out, True)
    out.files = {name: st for name, st in sorted(out.files.items()) if not name.startswith(".koda/")}
    return out


def project_files(folder: Path, seconds: float = float("inf")) -> dict[str, os.stat_result]:
    return list_project(folder, seconds).files
