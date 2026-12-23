from __future__ import annotations

import difflib
import os
import stat
from pathlib import Path

from .denygate import names_secret
from .files import blob_id
from .textfile import NotTextError, decode

EXCLUDE_DIRS = {".git", ".venv", ".koda", "node_modules", "__pycache__"}
KEEP_TEXT_BYTES = 256 * 1024  # 이하 텍스트 파일만 원문 보관 (diff 생성용)
MAX_TOTAL_CHARS = 48_000
_LEAST_CHARS = 300          # a part of a diff that says anything


def snapshot(root: Path) -> dict:
    """{relative path: {"sha", "size", "text"}} in memory. text is None for a binary or large file and for one that holds credentials. A large file is known by its size and time instead of its content: it is never shown, and reading a disk image would take its size in memory."""
    snap: dict = {}
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
        for name in names:
            path = os.path.join(folder, name)
            rel, text = os.path.relpath(path, root), None
            try:
                st = os.lstat(path)
                if not stat.S_ISREG(st.st_mode):
                    continue
                if st.st_size > KEEP_TEXT_BYTES:
                    sha = f"{st.st_size}-{st.st_mtime_ns}"
                else:
                    data = Path(path).read_bytes()
                    sha = blob_id(data)
                    if not names_secret(rel):
                        text = decode(data)[0]
            except NotTextError:
                pass
            except OSError:
                continue
            snap[rel] = {"sha": sha, "size": st.st_size, "text": text}
    return snap


def fair_share(chunks: list[str], limit: int = 0) -> str:
    """One diff text from per-file diffs. Cutting at the end would hide every file after the first large one, so small ones stay whole and the large ones share what is left."""
    room = limit or MAX_TOTAL_CHARS
    if sum(map(len, chunks)) <= room:
        return "".join(chunks)
    share = 0
    for i, size in enumerate(sorted(map(len, chunks))):
        share = room // (len(chunks) - i)
        if size > share:
            break
        room -= size
    if share < _LEAST_CHARS:        # so many files that nobody could read a part of each: the others are named
        return "".join(c if len(c) <= share else c.split("\n", 1)[0][:200] + "\n" for c in chunks)
    return "".join(c if len(c) <= share else f"{c[:share * 2 // 3]}\n... (이 파일의 diff 가운데 {len(c) - share}자 생략)\n{c[-(share // 3):]}" for c in chunks)


def diff_report(before: dict, after: dict, own=lambda rel: True, limit: int = 0) -> tuple[list[str], str]:
    """(변경 목록, unified diff). 신규(A)·삭제(D) 파일도 보관 원문 기준으로 diff 를 만든다 — git diff 가 untracked 를 못 보는 구멍을 막는다. own 이 거짓인 파일은 이 턴의 변경이 아니라 뺀다."""
    changed: list[str] = []
    chunks: list[str] = []
    for rel in sorted(filter(own, set(before) | set(after))):
        b, a = before.get(rel), after.get(rel)
        if b and a and b["sha"] == a["sha"]:
            continue
        mark = "A" if b is None else ("D" if a is None else "M")
        changed.append(f"{mark} {rel}")
        binary = (b is not None and b["text"] is None) or (a is not None and a["text"] is None)
        if binary:
            size = (a or b)["size"]  # type: ignore[index]
            kind = "holds credentials, content not shown" if names_secret(rel) else "binary/large"
            chunks.append(f"--- {rel}: {kind} changed ({mark}, {size} bytes)\n")
            continue
        old = b["text"] if b else ""
        new = a["text"] if a else ""
        chunks.append("".join(difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True), fromfile=f"a/{rel}", tofile=f"b/{rel}", n=3)))
    return changed, fair_share(chunks, limit)
