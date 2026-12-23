"""Which files belong to a project, and which were left out of that answer."""
from __future__ import annotations

import os
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

# 순회에서 제외할 무거운/무관한 디렉토리. .koda 는 koda 산출물(세션·메모리·artifact)이라 노출하지 않는다.
IGNORE_DIRS = {
    ".git", ".venv", "venv", "__pycache__", "node_modules", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".idea", ".vscode", ".tox", "dist", "build", ".koda",
}


def is_ignored_dir(name: str) -> bool:
    return name in IGNORE_DIRS or name.endswith(".egg-info")


@dataclass
class Listing:
    files: dict[str, os.stat_result] = field(default_factory=dict)      # by path relative to the folder
    left_out: set[str] = field(default_factory=set)                     # what is there but not in files; a folder ends with "/"


def _ask_git(folder: Path, *args: str) -> list[str] | None:
    try:
        r = subprocess.run(["git", "-C", str(folder), "ls-files", *args, "-z"], capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [n.decode("utf-8", "surrogateescape") for n in r.stdout.split(b"\0") if n] if r.returncode == 0 else None


def _git_ignores(folder: Path) -> bool:
    """Whether the repository around folder ignores it as a whole. Asked about its files git would then answer that there are none."""
    try:
        return subprocess.run(["git", "-C", str(folder), "check-ignore", "-q", "."], capture_output=True, stdin=subprocess.DEVNULL, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _with_git(folder: Path, prefix: str, out: Listing) -> bool:
    """False when git has no answer: no repository here, or a submodule that is not checked out, for which git answers "./"."""
    tracked = _ask_git(folder, "-c")
    if tracked is None or "./" in tracked:
        return False
    names = dict.fromkeys(tracked)
    for name in _ask_git(folder, "-o", "--exclude-standard") or []:
        # Installed packages count as the project's files only when the project tracks them, with an ignore rule or without.
        parts = name.split("/")
        at = next((i for i, part in enumerate(parts[:-1]) if is_ignored_dir(part)), None)
        if at is None:
            names[name] = None
        else:
            out.left_out.add(prefix + "/".join(parts[:at + 1]) + "/")
    out.left_out |= {prefix + name for name in _ask_git(folder, "-oi", "--exclude-standard", "--directory", "--no-empty-directory") or []}
    links: dict[str, bool] = {}
    for name in names:
        path = folder / name
        parent = os.path.dirname(name.rstrip("/"))
        if parent and links.setdefault(parent, any(os.path.islink(folder / p) for p in _parents(parent))):
            continue            # a folder became a link: what lies behind it is not the tracked file
        try:
            st = os.lstat(path)
        except OSError:         # tracked but deleted on disk
            continue
        if stat.S_ISDIR(st.st_mode):    # a submodule or another repository inside this one
            _collect(path, prefix + name.rstrip("/") + "/", out, True)
        else:
            out.files[prefix + name] = st
    return True


def _parents(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:i + 1]) for i in range(len(parts))]


def _collect(folder: Path, prefix: str, out: Listing, ask_git: bool) -> None:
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
        else:
            try:
                out.files[prefix + e.name] = e.stat(follow_symlinks=False)
            except OSError:
                continue


def list_project(folder: Path) -> Listing:
    """The project's own files. Every repository, also one inside another folder, applies its own ignore rules."""
    folder, out = Path(folder), Listing()
    _collect(folder, "", out, not _git_ignores(folder))
    out.files = {name: st for name, st in sorted(out.files.items()) if not name.startswith(".koda/")}
    return out


def project_files(folder: Path) -> dict[str, os.stat_result]:
    return list_project(folder).files
