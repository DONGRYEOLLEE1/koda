from __future__ import annotations

import os
from pathlib import Path

from ..files import is_ignored_dir
from ..workspace import Workspace

MAX_INDEX = 20_000


def index_paths(ws: Workspace, limit: int = MAX_INDEX) -> list[str]:
    """Files and folders of the workspace, a folder with a / at its end, those near the top first."""
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(ws.root):
        dirnames[:] = sorted(d for d in dirnames if not is_ignored_dir(d))
        rel = Path(dirpath).relative_to(ws.root)
        prefix = "" if rel == Path(".") else f"{rel.as_posix()}/"
        out += [f"{prefix}{d}/" for d in dirnames]
        out += [f"{prefix}{f}" for f in sorted(filenames)]
        if len(out) >= limit:
            break
    return sorted(out[:limit], key=lambda p: (p.count("/") - p.endswith("/"), not p.endswith("/"), p.lower()))


def _subsequence(q: str, s: str) -> bool:
    it = iter(s)
    return all(any(c == x for x in it) for c in q)


def match_paths(query: str, paths: list[str], limit: int = 5) -> list[str]:
    """Paths that begin with the query come first, then names that do, then paths that hold it, then those with its letters in that order."""
    q = query.lower()
    if not q:
        return paths[:limit]
    if query in paths and not query.endswith("/"):         # a file that is typed out in full. Enter sends the request then
        return []
    scored = []
    for p in paths:
        pl = p.lower()
        if pl == q:             # it is typed already, and what is in a folder should come up
            continue
        name = pl.rstrip("/").rsplit("/", 1)[-1]
        if pl.startswith(q):
            rank = 0
        elif name.startswith(q):
            rank = 1
        elif q in pl:
            rank = 2
        elif _subsequence(q, pl):
            rank = 3
        else:
            continue
        scored.append((rank, len(p), p))
    return [p for _, _, p in sorted(scored)[:limit]]
