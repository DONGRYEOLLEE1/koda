from __future__ import annotations

import subprocess
from pathlib import Path


def _git(root: str | Path, *args: str) -> str:
    """What git says to this, "" when it fails or there is no repository."""
    try:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, encoding="utf-8", errors="replace", timeout=2)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def git_ref(root: str | Path) -> str:
    """The branch, also before its first commit. "" for a detached HEAD, and where there is no repository."""
    return _git(root, "symbolic-ref", "--short", "-q", "HEAD")
