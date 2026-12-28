"""Something with a similar name is not what the user has named.

Asked to tidy a folder "inbox" where only "inbox_backup_2025" lies, a model takes the one it finds. For a question or an edit that is mostly what was meant. To move or delete what is in there is another matter, and the prompt alone does not keep a model from it, so koda looks at such a call.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from fnmatch import fnmatch
from functools import lru_cache
from pathlib import Path

from ..approvals import command_text, with_folders
from ..shellwords import read_line

_FOLDER = re.compile(r"[\"'`“”‘’「」]?\s?(?:폴더|디렉터리|디렉토리)(?!들)|\s(?:folder|directory)\b", re.I)
_PATH = re.compile(r"(?<![\w가-힣./~-])([\w가-힣.~-]+(?:/[\w가-힣.-]+)*)/(?![\w가-힣/])")
_FILE = re.compile(r"[\w가-힣.()-]*[\w가-힣)]\.[A-Za-z][A-Za-z0-9]{0,4}(?![A-Za-z0-9])")
_FILE_AT = re.compile(rf"(?:[\w가-힣.~()-]+/)*{_FILE.pattern}")
_NO_NAME = set("작업 현재 프로젝트 상위 하위 루트 최상위 새로운 모든 다른 해당 같은 원래 워크스페이스 working current this that the project root parent new same whole every each other workspace".split())
_BETWEEN = re.compile(r"[\s_\-.()]+")
_TAKES_AWAY = re.compile(r"(?<![\w./-])(?:mv|rm|rmdir|unlink|trash|shred)(?![\w-])|\s-delete\b|--remove-source-files|--delete\b"
                         r"|\bshutil\.(?:move|rmtree)|\bos\.(?:rename|renames|replace|remove|unlink|rmdir|removedirs)\b|\.(?:rename|unlink|rmdir)\(|\b(?:rename|unlink|rm|rmdir)Sync\(")
_OF_A_SERVER = re.compile(r"move|rename|delete|remove|trash", re.I)
_SCRIPTS, _LONGEST_SCRIPT = {".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl"}, 200_000
_SKIPPED = {".git", ".koda", ".venv", "node_modules", "__pycache__"}
_MOST_NAMES, _DEEPEST = 20_000, 5


@lru_cache(maxsize=50_000)
def _plain(name: str) -> str:
    return _BETWEEN.sub("", unicodedata.normalize("NFC", name)).lower()


def _named(said: str) -> tuple[set[str], set[str]]:
    """(folders, files) that a request names, as far as its form says so: the words in front of "folder", up to three for a name with blanks, a path that ends in a stroke, and what has an ending."""
    folders = {m[1].rpartition("/")[2] for m in _PATH.finditer(said)}
    for m in _FOLDER.finditer(said):
        words = re.sub(r"[\"'`“”‘’「」]", " ", re.split(r"[\n,.;:()](?=\s|$)|\n", said[:m.start()])[-1]).split()[-3:]
        folders |= {" ".join(words[n:]) for n in range(len(words))}
    return {f for f in folders if f.lower() not in _NO_NAME and len(_plain(f)) >= 2}, {f for f in _FILE.findall(said) if len(_plain(Path(f).stem)) >= 2}


def _more_than(named: str, entry: str) -> bool:
    """Whether an entry has the name and something more, as a backup has. Not one letter more: that is a slip or a plural."""
    a, b = _plain(named), _plain(entry)
    return len(b) >= len(a) + 2 and (b.startswith(a) or a in map(_plain, _BETWEEN.split(entry)))


def files_named(said: str) -> list[str]:
    """The files a request names, with their folders where it gives them."""
    return list(dict.fromkeys(name if name.count("(") == name.count(")") else name.lstrip("(") for name in _FILE_AT.findall(said)))


def names_something(said: str) -> bool:
    return any(_named(said))


def names_in(root: Path) -> tuple[set[str], set[str]]:
    """(folders, files): the names there are in the workspace."""
    folders, files = set(), set()
    for at, below, here in os.walk(root):
        below[:] = [d for d in below if d not in _SKIPPED] if len(Path(at).relative_to(root).parts) < _DEEPEST else []
        folders.update(below)
        files.update(here)
        if len(folders) + len(files) > _MOST_NAMES:
            break
    return folders, files


def _is_there(name: str, root: Path, found: tuple[set[str], set[str]]) -> bool:
    folders, files = found
    return any(_plain(name) == _plain(e) for e in (*folders, *files, *(Path(f).stem for f in files))) or os.path.lexists(root / os.path.expanduser(name))


def _others(said: str, known: str, root: Path, found: tuple[set[str], set[str]]) -> dict[str, str]:
    """{an entry that has more to its name than what the user has named: that name}, where nothing has just this name and nobody has spoken of the entry."""
    (folders, files), known, out = found, unicodedata.normalize("NFC", known), {}
    for names, entries in zip(_named(said), (folders, files)):
        for name in names:
            if _is_there(name, root, found):
                continue
            for e in entries:
                alike = _more_than(name, e) if entries is folders else Path(e).suffix.lower() == Path(name).suffix.lower() and _more_than(Path(name).stem, Path(e).stem)
                if alike and unicodedata.normalize("NFC", e) not in known:
                    out.setdefault(e, name)
    return out


def _taken(command: str, root: Path, start: Path) -> list[str]:
    """What the commands of a line that take something away may mean by it: paths below root, and the text of the scripts they run. start: the folder the line begins in."""
    taken, fed = [], []
    for c, here in with_folders(read_line(command).commands, start):
        scripts = list(c.given)
        for path in (cwd / os.path.expanduser(w) for cwd in here for w in c.words):
            if path.suffix in _SCRIPTS and path.is_file() and path.stat().st_size <= _LONGEST_SCRIPT:
                scripts.append(path.read_text(encoding="utf-8", errors="replace"))
        if _TAKES_AWAY.search(" ".join([*c.words, *scripts])):
            what = c.words[next((n for n, w in enumerate(c.words, 1) if _TAKES_AWAY.fullmatch(w)), 1):]          # behind mv, or all that a program is given
            paths = [Path(os.path.realpath(p) if w.startswith("/") else os.path.normpath(p)) for cwd in here for w in what if not w.startswith("-") and (p := cwd / os.path.expanduser(w))]
            taken += [*(str(p.relative_to(root)) for p in paths if p.is_relative_to(root)), *scripts, *(w for w in what if re.search(r"\s", w))]
        elif c.in_pipe or c.words[:1] in (["for"], ["find"]) or c.words and all("=" in w for w in c.words):          # they say to others what it is about
            fed += c.words
        taken += [t for inner in c.nested for cwd in here for t in _taken(inner, root, cwd)]
    return [*taken, *fed] if taken else []


def taken_for(call: dict, said: str, known: str, root: Path, found: tuple[set[str], set[str]] | None = None) -> tuple[str, str] | None:
    """(what the user has named, what this call would move or delete in its place), or None. said: the request. known: what the user has said in this session and been told before the request. found: names_in(root) as the request has found them, because what the agent has made or renamed since is its own. A call that speaks of what was named as well is about that, as one that makes the folder."""
    args, root = call.get("args") or {}, Path(root).resolve()
    try:
        if call["name"] == "run_command":
            whole = command_text(args)
            taken = "\n".join(_taken(whole, root, root))
        else:
            whole = taken = json.dumps(args, ensure_ascii=False) if _OF_A_SERVER.search(call["name"]) else ""
        if not taken or not names_something(said) or not (others := _others(said, f"{known}\n{said}", root, found or names_in(root))):
            return None
        whole, taken = unicodedata.normalize("NFC", whole), unicodedata.normalize("NFC", taken)
        patterns = [part for part in re.split(r"[/\s'\"]+", taken) if re.search(r"[*?\[]", part) and part.strip("*")]
        for entry, name in others.items():
            entry = unicodedata.normalize("NFC", entry)
            if not _alone(name, whole) and (_alone(entry, taken) or any(fnmatch(entry, p) for p in patterns)) and not _is_there(name, root, names_in(root)):
                return name, entry
    except (OSError, ValueError):       # a name no system takes
        pass
    return None


def _alone(name: str, text: str) -> bool:
    """Whether a text has this name, and not only as a part of another."""
    return re.search(rf"(?<![\w가-힣]){re.escape(name)}(?![\w가-힣])", text) is not None
