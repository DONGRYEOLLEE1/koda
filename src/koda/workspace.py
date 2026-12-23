from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from pathlib import Path

from .textfile import NotTextError, decode

# 순회에서 제외할 무거운/무관한 디렉토리. .koda 는 koda 산출물(세션·메모리·artifact)이라 노출하지 않는다.
_IGNORE_DIRS = {
    ".git", ".venv", "venv", "__pycache__", "node_modules", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".idea", ".vscode", ".tox", "dist", "build", ".koda",
}

_HIT_CHARS = 300   # a hit in a minified file must not fill the whole answer


def _is_ignored_dir(name: str) -> bool:
    return name in _IGNORE_DIRS or name.endswith(".egg-info")


class SandboxError(Exception):
    pass


class Workspace:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()

    def resolve(self, rel: str) -> Path:
        p = (self.root / rel).resolve()
        if p != self.root and self.root not in p.parents:
            raise SandboxError(f"경로가 워크스페이스 밖입니다: {rel}")
        parts = p.relative_to(self.root).parts if p != self.root else ()
        if parts and parts[0] == ".koda":  # koda 내부 저장소(세션·메모리·artifact) 비노출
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
            dirnames[:] = [d for d in dirnames if not _is_ignored_dir(d)]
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

    def tracked_files(self, rel: str = ".") -> list[str] | None:
        """Files git tracks or would add under rel, so .gitignore decides what is noise. None outside a git repository."""
        base = self.resolve(rel)
        try:
            r = subprocess.run(["git", "-C", str(base), "ls-files", "-co", "--exclude-standard", "-z", "."],
                               capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if r.returncode:
            return None
        names = {os.path.relpath(base / n.decode("utf-8", "surrogateescape"), self.root) for n in r.stdout.split(b"\0") if n}
        return sorted(n for n in names if not n.startswith(".koda" + os.sep))

    def search_text(self, query: str, rel: str = ".", glob: str | None = None) -> list[str]:
        """'file:line:text' for every line that contains query or matches it as a regular expression. rel is a directory or a single file; a query in lower case ignores case."""
        base = self.resolve(rel)
        if not base.exists():
            raise FileNotFoundError(rel)
        if base.is_file():
            files = [str(base.relative_to(self.root))]
        else:
            files = self.tracked_files(rel)
            if files is None:
                files = self.list_files(rel)
        fold = query == query.lower()
        needle = query.lower() if fold else query
        try:
            pattern = re.compile(query, re.IGNORECASE if fold else 0)
        except re.error:
            pattern = None
        hits: list[str] = []
        for f in files:
            if glob and not (fnmatch.fnmatch(f, glob) or fnmatch.fnmatch(os.path.basename(f), glob)):
                continue
            p = self.root / f
            try:
                if p.stat().st_size > 2_000_000:
                    continue
                text, _ = decode(p.read_bytes())
            except (OSError, NotTextError):
                continue
            for i, line in enumerate(text.splitlines(), 1):
                if needle in (line.lower() if fold else line) or (pattern and pattern.search(line)):
                    line = line.strip()
                    hits.append(f"{f}:{i}:{line[:_HIT_CHARS]}{'…' if len(line) > _HIT_CHARS else ''}")
        return hits
