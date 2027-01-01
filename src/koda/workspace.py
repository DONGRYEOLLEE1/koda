from __future__ import annotations

import glob as globs
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unicodedata
from itertools import islice
from pathlib import Path
from typing import NamedTuple

from langchain_core.tools import ToolException

from .credentials import redact, redact_start
from .files import IGNORE_DIRS, _ask_git, project_files

_SEARCH_S = 20              # nobody can stop a search, so it stops by itself
_MOST_HITS = 10_000
_HIT_CHARS = 300            # a hit in a minified file must not fill the whole answer
_HIT = re.compile(rb"(.+?)\0(\d+)[\0:](\d+)[\0:](.*)", re.S)         # path, line, column and text, as rg and git write them


class SandboxError(ToolException):
    """A path no tool goes to."""


class Found(NamedTuple):
    hits: list[str] = []        # 'file:line:text'
    whole: bool = True          # False when time ran out or there were too many
    said: str = ""              # by the program that searched, as of a pattern it cannot read


def _around(line: bytes, at: int) -> str:
    """The line, or the part of a very long one that holds the match. Masked before it is cut and before its path stands in front, or a key would not be known for one."""
    text, before = line.decode("utf-8", "replace"), line[:at].decode("utf-8", "replace")
    text, at = redact_start(text, len(before) + 2 * _HIT_CHARS), len(redact(before)[0])
    start = max(0, min(at - _HIT_CHARS // 3, len(text) - _HIT_CHARS))
    end = start + _HIT_CHARS
    return ("…" if start else "") + text[start:end].strip() + ("…" if end < len(text) else "")


def _spelled_out(pattern: str) -> list[str]:
    """'*.{ts,tsx}' and '*.ts,*.tsx' as single patterns."""
    if m := re.search(r"\{([^{}]*)\}", pattern):
        return [p for part in m[1].split(",") for p in _spelled_out(pattern[:m.start()] + part + pattern[m.end():])]
    return [p.strip() for p in pattern.split(",") if p.strip()]


def _from_root(glob: str, folder: str) -> set[str]:
    """The patterns of a glob as seen from the workspace. It may be written as seen from there or from the folder that is searched."""
    out = set()
    for p in _spelled_out(glob):
        p = p.removeprefix("./").lstrip("/")
        p += "**" if p.endswith("/") else ""
        out |= {globs.escape(folder) + (p if "/" in p else f"**/{p}"), *([p] if p.startswith(folder) and "/" in p else [])}
    return {unicodedata.normalize(form, p) for p in out for form in ("NFC", "NFD")}         # a Mac may have taken the letters of a name apart


class Workspace:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.encodings: dict[Path, str] = {}        # of files whose encoding was guessed wrong, as the agent has named it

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
            raise SandboxError(f"The path is outside the workspace: {rel}")
        parts = p.relative_to(self.root).parts if p != self.root else ()
        if parts and parts[0].lower() == ".koda":           # koda's own sessions, memory and outputs
            raise SandboxError("'.koda' is koda's internal store. Look up artifacts with read_artifact")
        return p

    def list_files(self, rel: str = ".", max_depth: int | None = None) -> list[str]:
        return self.files_at_depth(rel, max_depth)[0]

    def files_at_depth(self, rel: str, max_depth: int | None) -> tuple[list[str], int, list[str]]:
        """Files to show, the number below the cutoff and up to five examples from the same scan."""
        base = self.resolve(rel)
        if not base.exists():
            return [], 0, []
        if base.is_file():
            return [str(base.relative_to(self.root))], 0, []
        prefix = "" if base == self.root else str(base.relative_to(self.root)) + "/"
        files, count, examples = [], 0, []
        for name in project_files(base, _SEARCH_S):
            if max_depth is None or name.count("/") <= max_depth:
                files.append(prefix + name)
            else:
                count += 1
                if len(examples) < 5:
                    examples.append(prefix + name)
        return files, count, examples

    def suggest_similar(self, rel: str, n: int = 3) -> list[str]:
        """Files whose names come close to one that does not exist."""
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
        base = self.resolve(rel)
        if not base.exists():
            raise FileNotFoundError(rel)
        fold = ["--ignore-case"] if query == query.lower() else []
        found = self._grep([*fold, "-e", query, "-e", re.escape(query)], base, glob)
        if found.hits or not found.said:
            return found
        plain = self._grep([*fold, "--fixed-strings", "-e", query], base, glob)         # it may be no regular expression
        return plain if plain.hits else found

    def _grep(self, words: list[str], base: Path, glob: str | None) -> Found:
        command = self._command(words, base, glob)
        with (tempfile.TemporaryFile() as errors,
              subprocess.Popen(command, cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors) as p):
            timer = threading.Timer(_SEARCH_S, p.kill)
            timer.daemon = True
            timer.start()
            hits = [(os.fsdecode(m[1]), int(m[2]), _around(m[4], int(m[3]) - 1)) for m in map(_HIT.match, islice(p.stdout, _MOST_HITS)) if m]
            if more := bool(p.stdout.read(1)):
                p.kill()
            p.wait()
            timer.cancel()
            errors.seek(0)
            said = errors.read(_HIT_CHARS).decode("utf-8", "replace").strip()
        return Found([f"{file}:{line}:{text}" for file, line, text in sorted(hits)], not more and p.returncode >= 0, said)

    def _command(self, words: list[str], base: Path, glob: str | None) -> list[str]:
        """rg, or git where that is not installed. Both leave out what .gitignore names, and neither needs a repository."""
        at = "" if base == self.root else str(base.relative_to(self.root))
        folder = f"{at}/" if at else ""
        wanted = _from_root(glob, folder) if glob and base.is_dir() else ()
        left_out = [f"{globs.escape(folder)}**/{name}" for name in IGNORE_DIRS] if base.is_dir() else ()
        # Rules that ignore the folder as a whole say nothing about what is in it: it was asked for by name, or the home folder around it is a repository.
        ignored = bool(_ask_git(self.root, "check-ignore", "-q", "--", at or "."))
        words = ["--null", "--line-number", "--column", "--color=never", *words]
        if rg := shutil.which("rg"):
            return [rg, "--no-config", "--hidden", "--no-require-git", *["--no-ignore-parent"] * ignored, "--with-filename", "--no-heading", "--engine=auto",
                    *words, *(f"--glob={p}" for p in wanted), *(f"--glob=!{p}" for p in left_out), *(["--", at] if at else [])]
        if git := shutil.which("git"):
            return [git, "grep", "--no-index", *["--exclude-standard"] * (base.is_dir() and not ignored), "-I", "--perl-regexp", *words, "--",
                    *([f":(glob){p}" for p in wanted] or [f":(literal){at}"] * bool(at)), *(f":(exclude,glob){p}/**" for p in left_out)]
        raise SandboxError("Searching needs rg or git")
