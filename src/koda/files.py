from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

# 순회에서 제외할 무거운/무관한 디렉토리. .koda 는 koda 산출물(세션·메모리·artifact)이라 노출하지 않는다.
IGNORE_DIRS = {
    ".git", ".venv", "venv", "__pycache__", "node_modules", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".idea", ".vscode", ".tox", "dist", "build", ".koda",
}


def is_ignored_dir(name: str) -> bool:
    return name in IGNORE_DIRS or name.endswith(".egg-info")


def _git_names(folder: Path) -> list[str] | None:
    """Tracked files and new files that no ignore rule covers, relative to folder. None outside a repository."""
    try:
        r = subprocess.run(["git", "-C", str(folder), "ls-files", "-co", "--exclude-standard", "-z"],
                           capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [n.decode("utf-8", "surrogateescape") for n in r.stdout.split(b"\0") if n] if r.returncode == 0 else None


def _git_ignores(folder: Path) -> bool:
    """Whether the repository around folder ignores it as a whole. Asked about its files git would then answer that there are none."""
    try:
        return subprocess.run(["git", "-C", str(folder), "check-ignore", "-q", "."], capture_output=True, stdin=subprocess.DEVNULL, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def ignored_files(folder: Path) -> dict[str, int]:
    """{path: size} of files the repository ignores one by one, such as config.local.json. What lies in an ignored folder (dependencies, build output) is not listed."""
    try:
        r = subprocess.run(["git", "-C", str(folder), "ls-files", "-oi", "--exclude-standard", "--directory", "--no-empty-directory", "-z"],
                           capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out = {}
    for name in (n.decode("utf-8", "surrogateescape") for n in r.stdout.split(b"\0") if n and not n.endswith(b"/")):
        try:
            out[name] = os.lstat(Path(folder) / name).st_size
        except OSError:
            continue
    return out


def _collect(folder: Path, prefix: str, out: dict[str, int], ask_git: bool) -> None:
    names = _git_names(folder) if ask_git else None
    if names is not None:
        for name in names:
            path = folder / name
            try:
                st = os.lstat(path)
            except OSError:         # tracked but deleted on disk
                continue
            if stat.S_ISDIR(st.st_mode):    # a submodule or another repository inside this one
                _collect(path, prefix + name.rstrip("/") + "/", out, True)
            else:
                out[prefix + name] = st.st_size
        return
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    for e in entries:
        if e.is_dir(follow_symlinks=False):
            if not is_ignored_dir(e.name):
                _collect(Path(e.path), f"{prefix}{e.name}/", out, os.path.lexists(os.path.join(e.path, ".git")))
        else:
            try:
                out[prefix + e.name] = e.stat(follow_symlinks=False).st_size
            except OSError:
                continue


def project_files(folder: Path) -> dict[str, int]:
    """{path relative to folder: size} of the project's own files. Every repository, also one inside another folder, applies its own ignore rules."""
    out: dict[str, int] = {}
    _collect(Path(folder), "", out, not _git_ignores(Path(folder)))
    return {name: size for name, size in sorted(out.items()) if not name.startswith(".koda/")}
