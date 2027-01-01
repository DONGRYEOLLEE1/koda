"""Which files belong to a project, which were left out of that answer, and what is at a path."""
from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import stat
import subprocess
import time
import unicodedata
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from .textfile import printable

# Nobody keeps work of their own in these. What else is build output, the .gitignore of a project says.
IGNORE_DIRS = {".git", ".koda", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox"}
NOISE = (".pyc", ".DS_Store")       # how the names of files end that no person has made
LARGE_BYTES = 10 * 1024 * 1024      # datasets and model weights: their content is never kept
GIT_TIMEOUT_S = 30


def is_ignored_dir(name: str) -> bool:
    return name in IGNORE_DIRS or name.endswith(".egg-info")


def fold(path: str) -> str:
    """One text for all spellings a file system can take for the same name: other case, or Korean in decomposed form."""
    return unicodedata.normalize("NFC", path).casefold()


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


def locked(file, seconds: float, *, required: bool = False) -> bool:
    """Hold the lock until close. Only non-destructive callers may opt to work on a disk without locks."""
    until = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except (BlockingIOError, PermissionError):
            if time.monotonic() >= until:
                return False
            time.sleep(0.02)
        except OSError as error:
            if required or error.errno not in (errno.ENOLCK, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
                raise
            return True


# --- the project's files ---

@dataclass
class Listing:
    until: float                                                        # when to give up
    files: dict[str, os.stat_result] = field(default_factory=dict)      # by path relative to the folder
    left_out: set[str] = field(default_factory=set)                     # what git ignores, and packages. A folder ends with "/"


def _ask_git(folder: Path, *args: str, **env: str) -> subprocess.CompletedProcess | None:
    """None when git has no answer. TimeoutError when it takes too long: files it did not name would count as deleted."""
    # The repository can have come with an archive, so no program that its config names is started. Then git need not refuse one
    # of another user either, as a folder mounted into a container is.
    settings = ["-c", "core.fsmonitor=false", "-c", "safe.directory=*"]
    try:
        r = subprocess.run(["git", *settings, "-C", str(folder), *args], capture_output=True, stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT_S,
                           env={**os.environ, "LC_ALL": "C", "GIT_NO_LAZY_FETCH": "1", **env})
    except subprocess.TimeoutExpired:
        raise _too_slow(folder) from None
    except OSError:
        return None
    return r if r.returncode == 0 else None


def _too_slow(folder: Path) -> TimeoutError:
    return TimeoutError(f"There are too many files in {folder}, so the list could not be made in time. Name a narrower folder")


def split_names(output: bytes) -> list[str]:
    """What git prints with -z."""
    return [n.decode("utf-8", "surrogateescape") for n in output.split(b"\0") if n]


def _above(folder: Path) -> str | None:
    """Where folder lies in the repository around it, "" at its top. None without one, or when that ignores the folder as a whole."""
    r = _ask_git(folder, "rev-parse", "--show-prefix")
    above = r and r.stdout.decode("utf-8", "surrogateescape").rstrip("\n")
    return None if above and _ask_git(folder, "check-ignore", "-q", ".") else above


def _packages(path: str) -> str:
    """The first folder on a path that nobody keeps work of their own in, "" when there is none."""
    folders = path.split("/")[:-1]
    at = next((i for i, name in enumerate(folders) if is_ignored_dir(name)), None)
    return "" if at is None else "/".join(folders[:at + 1]) + "/"


def _with_git(folder: Path, prefix: str, out: Listing) -> bool:
    """False when git has no answer: no repository here, or a submodule that is not checked out, for which git answers "./"."""
    above = _above(folder)
    if above is None or (tracked := _ask_git(folder, "ls-files", "-z")) is None:
        return False
    # Only status tells a folder that is ignored from one that just holds nothing but ignored files. Without an index it goes by
    # names alone; with one it would read every file whose time stamp is new.
    seen = _ask_git(folder, "--no-optional-locks", "status", "--porcelain", "-z", "-uall", "--no-renames", "--ignored=matching",
                    "--ignore-submodules=all", "--", ".", GIT_INDEX_FILE="/nonexistent/index")
    names = dict.fromkeys(split_names(tracked.stdout))
    if seen is None or "./" in names:
        return False
    own = {"", *map(_packages, names)}      # installed packages are the project's only where it tracks some of them
    shown = [(line[:2], line[3:].removeprefix(above)) for line in split_names(seen.stdout) if line[0] in "?!"]        # the rest is what HEAD has
    there = {name.rstrip("/") for _, name in shown}
    spelled = set(map(fold, there))
    for name in names.keys() - there:       # a disk that ignores case has a renamed file under both names, and git's index knows the old one
        if fold(name) in spelled:
            del names[name]
    for mark, name in shown:
        if name.rstrip("/") in names:
            continue
        if (packages := _packages(name)) not in own:
            out.left_out.add(prefix + packages)
        elif mark == "!!" and not name.endswith(NOISE):
            out.left_out.add(prefix + name)
        elif mark == "??" and not name.endswith(NOISE):
            names[name] = None
    linked = {"": False}

    def behind(place: str) -> bool:
        """Whether a folder is a link or lies behind one: what git has tracked there is somewhere else now."""
        if place not in linked:
            linked[place] = behind(place.rpartition("/")[0]) or os.path.islink(folder / place)
        return linked[place]

    for name in names:
        if behind(name.rstrip("/").rpartition("/")[0]):
            continue
        try:
            st = os.lstat(os.path.join(folder, name))
        except OSError:         # tracked, but deleted on the disk
            continue
        if stat.S_ISDIR(st.st_mode):        # a submodule or another repository inside this one
            _collect(folder / name, f"{prefix}{name.rstrip('/')}/", out, True)
        else:
            out.files[prefix + name] = st
    if prefix and os.path.lexists(folder / ".git"):       # its history, which goes where the folder goes
        out.left_out.add(f"{prefix}.git" + "/" * (folder / ".git").is_dir())
    return True


def _collect(folder: Path, prefix: str, out: Listing, ask_git: bool) -> None:
    if time.monotonic() > out.until:
        raise _too_slow(folder)
    if ask_git and _with_git(folder, prefix, out):
        return
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    for e in entries:
        if e.is_dir(follow_symlinks=False):
            if is_ignored_dir(e.name):
                out.left_out.add(f"{prefix}{e.name}/")
            else:
                _collect(Path(e.path), f"{prefix}{e.name}/", out, os.path.lexists(os.path.join(e.path, ".git")))
        elif e.name == ".git":          # of a worktree or a submodule whose repository is gone
            out.left_out.add(prefix + e.name)
        elif not e.name.endswith(NOISE):
            with suppress(OSError):         # it has just been deleted
                out.files[prefix + e.name] = e.stat(follow_symlinks=False)


def list_project(folder: Path, seconds: float = float("inf")) -> Listing:
    """The project's own files. Every repository, also one inside another folder, applies its own ignore rules."""
    folder, out = Path(folder), Listing(time.monotonic() + seconds)
    _collect(folder, "", out, True)
    out.files = {name: st for name, st in sorted(out.files.items()) if not name.startswith(".koda/")}
    return out


def project_files(folder: Path, seconds: float = float("inf")) -> dict[str, os.stat_result]:
    return list_project(folder, seconds).files
