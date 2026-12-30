"""What tools have given and the conversation has no place for: outputs that were too long, kept as a whole for read_artifact, and pictures, for the person."""
from __future__ import annotations

import hashlib
import os
import re
from contextvars import ContextVar
from itertools import accumulate
from pathlib import Path
from typing import NamedTuple

from langchain_core.tools import ToolException

from .config import store_of
from .credentials import redact
from .textfile import write_atomic

_LONGEST_LINE = 2000        # a page of an output is a range of lines, so one endless line could not be read on
MAX_ARTIFACT_BYTES = 2 * 1024 * 1024  # 파일당 hard cap
ROOM: ContextVar[int] = ContextVar("room", default=10**9)       # characters the result of the running call may have
_PICTURES = {"png": rb"\x89PNG\r\n\x1a\n", "jpg": rb"\xff\xd8\xff", "gif": rb"GIF8[79]a", "webp": rb"RIFF....WEBP"}      # by their first bytes
_AROUND = 300       # of them for what stands around a page: where it is from, and where it goes on


class Drawn(NamedTuple):
    """What a tool has drawn or looked at, as it was at that moment: its file can be another one a second later."""

    data: bytes
    name: str


class Kept(tuple):
    """Files of the store with pictures, in place of what is in them."""


def fitting(lines: list[str]) -> list[str]:
    """As many of these lines as there is room for, at least one. A tool ends its page itself, because it alone knows where the next one begins."""
    return lines[:max(1, sum(size <= ROOM.get() - _AROUND for size in accumulate(len(line) + 1 for line in lines)))]


class ArtifactStore:
    """세션(또는 run) 단위 artifact 저장소. 저장 전 redaction·size cap 을 집행한다."""

    def __init__(self, ws_root: Path, run_id: str):
        self.dir = store_of(ws_root) / "artifacts" / run_id
        # 같은 세션의 다음 턴이 같은 디렉터리를 이어 쓴다 — 기존 최대 번호+1 로 이어 충돌 방지.
        nums = [int(n) for p in self.dir.glob("*.txt") if (n := p.name.partition("-")[0]).isdecimal()] \
            if os.path.isdir(self.dir) else []
        self._seq = max(nums, default=0)
        self._saved: dict[tuple[str, str], dict] = {}

    def save(self, tool_name: str, content: str) -> dict:
        """{"id": how to ask for it, "lines": how many it has}, credentials masked. The same output again is the same artifact."""
        content = "\n".join(line[i:i + _LONGEST_LINE] for line in redact(content)[0].split("\n") for i in range(0, max(1, len(line)), _LONGEST_LINE))
        data = content.encode("utf-8")[:MAX_ARTIFACT_BYTES]
        key = tool_name, hashlib.sha256(data).hexdigest()
        if key not in self._saved:
            self._seq += 1
            aid = f"{self._seq:03d}-{re.sub(r'[^\w.-]', '_', tool_name)}"      # a tool of a server can have any name
            self.dir.mkdir(parents=True, exist_ok=True)
            (self.dir / f"{aid}.txt").write_bytes(data)
            self._saved[key] = {"id": aid, "lines": len(data.decode("utf-8", errors="replace").splitlines())}       # counted as read_range() does
        return self._saved[key]

    def picture(self, data: bytes, name: str) -> Path:
        """The file of a picture as it is now: the next render of the same name writes over the first. The same picture again is the same file.
        ValueError when it is none. A click opens it, so its ending says what it is, and never what a server has called it: a Mac runs a .command."""
        if (kind := next((kind for kind, begins in _PICTURES.items() if re.match(begins, data, re.S)), None)) is None:
            raise ValueError("no picture")
        name = "".join("_" if c in "/\\:" or not c.isprintable() else c for c in name)[:60].strip(". ")       # a person reads it, in any language
        path = self.dir / hashlib.sha256(data).hexdigest()[:8] / f"{name or 'image'}.{kind}"
        if not os.path.exists(path):
            write_atomic(path, data)
        return path

    def read_range(self, artifact_id: str, start: int = 1, end: int = 200) -> str:
        """Lines start to end, counted from 1. The id comes from the model and nobody is asked, so it is looked up and never becomes part of a path."""
        have = {p.stem: p for p in sorted(self.dir.glob("*.txt"))}
        if artifact_id not in have:
            raise ToolException(f"artifact '{artifact_id}' 없음. 사용 가능: {', '.join(have) or '(없음)'}")
        lines = have[artifact_id].read_text(encoding="utf-8", errors="replace").splitlines()
        start, end = max(1, start), min(len(lines), end)
        if start > len(lines):
            raise ToolException(f"시작 줄 {start} 이 총 {len(lines)}줄을 벗어남")
        shown = fitting([f"{i}: {line}" for i, line in enumerate(lines[start - 1:end], start)])
        last = start + len(shown) - 1
        go_on = f"read_artifact('{artifact_id}', start_line={last + 1})"
        more = f"\n…(여기까지 보였다. 이어서 보려면 {go_on}, 총 {len(lines)}줄)" if last < end else ""
        return f"[{artifact_id} {start}-{last}/{len(lines)}줄]\n" + "\n".join(shown) + more
