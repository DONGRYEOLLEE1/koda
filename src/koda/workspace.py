from __future__ import annotations

import fnmatch
import os
import re
import stat
from pathlib import Path

from .files import is_ignored_dir, project_files
from .textfile import NotTextError, decode

_SEARCH_MAX_BYTES = 2_000_000
_HIT_CHARS = 300   # a hit in a minified file must not fill the whole answer


class SandboxError(Exception):
    pass


def _around(line: str, at: int) -> str:
    """The line, or the part of a very long one that holds the match."""
    if len(line) <= _HIT_CHARS:
        return line.strip()
    start = max(0, min(at - _HIT_CHARS // 3, len(line) - _HIT_CHARS))
    end = start + _HIT_CHARS
    return ("…" if start else "") + line[start:end].strip() + ("…" if end < len(line) else "")


class Workspace:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()

    def resolve(self, rel: str) -> Path:
        p = (self.root / rel).resolve()
        if p != self.root and self.root not in p.parents:
            raise SandboxError(f"경로가 워크스페이스 밖입니다: {rel}")
        parts = p.relative_to(self.root).parts if p != self.root else ()
        if parts and parts[0].lower() == ".koda":  # koda 내부 저장소(세션·메모리·artifact) 비노출
            raise SandboxError("'.koda' 는 koda 내부 저장소다 — artifact 는 read_artifact 로 조회하라")
        return p

    def read_file(self, rel: str) -> str:
        return decode(self.resolve(rel).read_bytes())[0]

    def list_files(self, rel: str = ".", max_depth: int | None = None) -> list[str]:
        base = self.resolve(rel)
        if not base.exists():
            return []
        out: list[str] = []
        for dirpath, dirnames, filenames in os.walk(base):
            # 무거운/무관한 디렉토리는 순회 자체를 가지친다 (.venv 등)
            dirnames[:] = [d for d in dirnames if not is_ignored_dir(d)]
            if max_depth is not None and len(Path(dirpath).relative_to(base).parts) >= max_depth:
                dirnames[:] = []  # 이 깊이 아래로는 더 내려가지 않는다
            for name in filenames:
                out.append(str((Path(dirpath) / name).relative_to(self.root)))
        return sorted(out)

    def suggest_similar(self, rel: str, n: int = 3) -> list[str]:
        """없는 경로에 대해 이름이 비슷한 실제 파일을 제안한다 (파일명 오질의 복구용)."""
        import difflib
        base = os.path.basename(rel)
        files = self.list_files(".")
        close = difflib.get_close_matches(base, {os.path.basename(f) for f in files}, n=n, cutoff=0.5)
        return [f for f in files if os.path.basename(f) in close][:n]

    def search_text(self, query: str, rel: str = ".", glob: str | None = None) -> list[str]:
        """'file:line:text' for every line that contains query or matches it as a regular expression. rel is a directory or a single file; a query in lower case ignores case."""
        base = self.resolve(rel)
        if not base.exists():
            raise FileNotFoundError(rel)
        if base.is_file():
            files = {str(base.relative_to(self.root)): base.stat()}
        else:
            prefix = "" if base == self.root else str(base.relative_to(self.root)) + "/"
            files = {prefix + name: st for name, st in project_files(base).items()}
        fold = query == query.lower()
        needle = query.lower() if fold else query
        try:
            pattern = re.compile(query, re.IGNORECASE if fold else 0)
        except re.error:
            pattern = None
        hits: list[str] = []
        for f, st in files.items():
            if st.st_size > _SEARCH_MAX_BYTES or f.startswith(".koda/"):
                continue
            if stat.S_ISLNK(st.st_mode) and not (self.root / f).resolve().is_relative_to(self.root):
                continue        # read_file refuses it too
            if glob and not (fnmatch.fnmatch(f, glob) or fnmatch.fnmatch(os.path.basename(f), glob)):
                continue
            try:
                text, _ = decode((self.root / f).read_bytes())
            except (OSError, NotTextError):
                continue
            for i, line in enumerate(text.splitlines(), 1):
                at = (line.lower() if fold else line).find(needle)
                if at < 0:
                    found = pattern.search(line) if pattern else None
                    if not found:
                        continue
                    at = found.start()
                hits.append(f"{f}:{i}:{_around(line, at)}")
        return hits
