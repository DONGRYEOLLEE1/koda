from __future__ import annotations

import codecs
import fnmatch
import os
import re
import stat
import time
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

import regex        # like re, with a time limit

from .files import project_files
from .textfile import NotTextError, _guess, decode

_SEARCH_MAX_BYTES = 2_000_000
_SEARCH_S = 20      # nobody can stop a search, so it stops by itself
_LINE_S = 1         # one line can keep a pattern like (a+)+b busy for ever
_PIECE, _OVERLAP = 6000, 1000       # of a file that is one long line
_HIT_CHARS = 300   # a hit in a minified file must not fill the whole answer
_NOT_ASCII = bytes(range(128, 256))
_BRACES = re.compile(r"\\(?:[pPN]\{[^}]*\}|.)|\{(?!\d*,?\d*\})", re.S)      # what a backslash belongs to, or a brace that is no number of repeats


class SandboxError(Exception):
    pass


def _around(line: str, at: int) -> str:
    """The line, or the part of a very long one that holds the match."""
    if len(line) <= _HIT_CHARS:
        return line.strip()
    start = max(0, min(at - _HIT_CHARS // 3, len(line) - _HIT_CHARS))
    end = start + _HIT_CHARS
    return ("…" if start else "") + line[start:end].strip() + ("…" if end < len(line) else "")


class Found(NamedTuple):
    hits: list[str] = []        # 'file:line:text'
    files: int = 0              # that were looked through
    whole: bool = True          # False when time ran out
    too_big: tuple[str, ...] = ()       # files that were not looked into


def _spelled_out(pattern: str) -> list[str]:
    """'*.{ts,tsx}' and '*.ts,*.tsx' as single patterns."""
    if m := re.search(r"\{([^{}]*)\}", pattern):
        return [p for part in m[1].split(",") for p in _spelled_out(pattern[:m.start()] + part + pattern[m.end():])]
    return [pattern, *(p.strip() for p in pattern.split(",") if "," in pattern and p.strip())]


def _matcher(pattern: str):
    """A test for a path as seen from the root and from the folder that is searched. In doubt it lets a file pass: one hit too many can be seen, a file that was left out cannot."""
    patterns = set()
    for p in _spelled_out(unicodedata.normalize("NFC", pattern)):
        p = p.removeprefix("./").lstrip("/")
        p += "*" if p.endswith("/") else ""
        patterns |= {p, p.replace("**/", "")}       # * takes in a slash here, but **/ would ask for at least one

    def matches(*paths: str) -> bool:
        paths = {unicodedata.normalize("NFC", p) for p in paths}
        return any(fnmatch.fnmatch(p, pattern) for path in paths for p in (path, os.path.basename(path)) for pattern in patterns)
    return matches


def _match(pattern: regex.Pattern, line: str) -> int:
    """Where the pattern matches, or -1. A very long line is taken in pieces, because the time for something like a.*b grows with the square of the length. TimeoutError when it takes too long."""
    end = time.monotonic() + _LINE_S
    for i in range(0, max(1, len(line) - _OVERLAP), _PIECE - _OVERLAP):
        if m := pattern.search(line, i, i + _PIECE, timeout=max(0.001, end - time.monotonic()), concurrent=True):
            return m.start()
    return -1


def _as_in_re(query: str) -> str:
    """regex takes x{e}, x{i}, x{s} and x{d} for "x with any number of errors". People who look for f"{e}" or ${i} mean the brace."""
    return _BRACES.sub(lambda m: m[0] if m[0][0] == "\\" else r"\{", query)


def _encoding(file: Path) -> str:
    """The encoding of a large file as decode() would find it for the whole: by its lines that are not ASCII, wherever they begin."""
    with open(file, "rb") as f:
        head = f.read(8192)
        if head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            return "utf-16"
        decode(head)        # NotTextError when it is binary
        f.seek(0)
        found, left, end = [], _SEARCH_MAX_BYTES, time.monotonic() + _SEARCH_S / 10
        while left > 0 and time.monotonic() < end and (line := f.readline(_SEARCH_MAX_BYTES)):
            if not line.isascii():
                found.append(line.rstrip(_NOT_ASCII) if len(line) == _SEARCH_MAX_BYTES else line)       # one that is cut can end inside a letter
                left -= len(line)
    encoding = _guess(b"".join(found))[1]
    return "utf-8-sig" if encoding == "utf-8" else encoding


def _lines(file: Path, size: int) -> Iterator[tuple[int, str]]:
    """(number, text) of every line, as read_file has them. A large file is never in memory as a whole."""
    if size <= _SEARCH_MAX_BYTES:
        yield from enumerate(decode(file.read_bytes())[0].splitlines(), 1)
        return
    with open(file, encoding=_encoding(file), errors="replace", newline="\n") as f:
        number = 1
        while piece := f.read(_SEARCH_MAX_BYTES) + f.readline(_SEARCH_MAX_BYTES):       # up to the end of a line, unless it has none
            lines = piece.splitlines()
            yield from enumerate(lines, number)
            number += len(lines) - (not piece.endswith(("\n", "\r")))


class Workspace:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()

    def place(self, rel: str | Path) -> Path:
        """The path as people and models write it: with ~, or absolute in another spelling than the root has (Korean in decomposed form, other case)."""
        p = Path(os.path.expanduser(rel) if str(rel) == "~" or str(rel).startswith("~/") else rel)
        n = len(self.root.parts)
        if p.is_absolute() and p.parts[:n] != self.root.parts and len(p.parts) >= n:
            try:
                if os.path.samefile(Path(*p.parts[:n]), self.root):
                    p = self.root.joinpath(*p.parts[n:])
            except OSError:
                pass
        return self.root / p

    def _as_on_disk(self, p: Path) -> Path:
        """A Mac writes Korean names in decomposed form into archives, and elsewhere that is another name than the one people type."""
        if str(p).isascii() or os.path.lexists(p) or not p.is_relative_to(self.root):
            return p
        at = self.root
        for name in p.relative_to(self.root).parts:
            if not os.path.lexists(at / name) and at.is_dir():
                name = next((n for n in os.listdir(at) if unicodedata.normalize("NFC", n) == unicodedata.normalize("NFC", name)), name)
            at /= name
        return at

    def resolve(self, rel: str) -> Path:
        p = self._as_on_disk(self.place(rel)).resolve()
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
        if base.is_file():
            return [str(base.relative_to(self.root))]
        prefix = "" if base == self.root else str(base.relative_to(self.root)) + "/"
        return [prefix + name for name in project_files(base, _SEARCH_S) if (max_depth is None or name.count("/") <= max_depth) and not (prefix + name).startswith(".koda/")]

    def suggest_similar(self, rel: str, n: int = 3) -> list[str]:
        """없는 경로에 대해 이름이 비슷한 실제 파일을 제안한다 (파일명 오질의 복구용)."""
        import difflib
        base = os.path.basename(rel)
        try:
            files = self.list_files(".")
        except TimeoutError:
            return []
        close = difflib.get_close_matches(base, {os.path.basename(f) for f in files}, n=n, cutoff=0.5)
        return [f for f in files if os.path.basename(f) in close][:n]

    def search_text(self, query: str, rel: str = ".", glob: str | None = None) -> Found:
        """Every line that contains query or matches it as a regular expression. rel is a directory or a single file; a query in lower case ignores case."""
        end, wanted = time.monotonic() + _SEARCH_S, _matcher(glob) if glob else None
        base = self.resolve(rel)
        if not base.exists():
            raise FileNotFoundError(rel)
        if base.is_file():
            files = {str(base.relative_to(self.root)): base.stat()}
        else:
            prefix = "" if base == self.root else str(base.relative_to(self.root)) + "/"
            try:
                files = {prefix + name: st for name, st in project_files(base, _SEARCH_S).items()}
            except TimeoutError:
                return Found(whole=False)
        fold = query == query.lower()
        needle = query.lower() if fold else query
        try:
            pattern = regex.compile(_as_in_re(query), regex.IGNORECASE if fold else 0)
        except regex.error:
            pattern = None
        hits, looked, whole, too_big = [], 0, True, []
        for f, st in files.items():
            if time.monotonic() > end:
                whole = False
                break
            if f.startswith(".koda/"):
                continue
            if stat.S_ISLNK(st.st_mode) and not (self.root / f).resolve().is_relative_to(self.root):
                continue        # read_file refuses it too
            if not stat.S_ISREG(st.st_mode) and not (self.root / f).is_file():
                continue        # reading a pipe waits for somebody to write
            if wanted and not wanted(f, f.removeprefix(prefix) if base != self.root and not base.is_file() else f):
                continue
            if st.st_size > _SEARCH_MAX_BYTES and not base.is_file():
                too_big.append(f)
                continue
            looked += 1
            hit = 0
            try:
                for i, line in _lines(self.root / f, st.st_size):
                    if time.monotonic() > end:
                        whole = False
                        break
                    if i == hit:        # more of the same long line
                        continue
                    at = (line.lower() if fold else line).find(needle)
                    if at < 0 and pattern:
                        try:
                            at = _match(pattern, line)
                        except TimeoutError:
                            whole = False
                    if at >= 0:
                        hits.append(f"{f}:{i}:{_around(line, at)}")
                        hit = i
            except (OSError, NotTextError):
                continue
        return Found(hits, looked, whole, tuple(too_big))
