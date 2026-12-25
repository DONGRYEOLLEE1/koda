"""`git checkout <file>` takes a file back to the last commit. The agent means its own changes, but whatever the user had not committed goes with them: a day's entries in a data file, half of a new feature."""
from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator
from pathlib import Path

from ..approvals import command_text, with_folders
from ..files import LARGE_BYTES, _ask_git, blob_id, content_id
from ..shellwords import keywords, read_line

_WANTED = re.compile(r"되돌|버려|버리|원래대로|원상|취소|복구|checkout|restore|revert|discard|undo|reset", re.I)
_WITH_VALUE = "-C", "-c", "--git-dir", "--work-tree", "--namespace"
_MOST_FILES = 5000


def _taken_back(command: str, start: Path) -> Iterator[tuple[Path, str, str]]:
    """(file, what the last commit has of it, what is staged or "") of the files that a line writes over with what git has. staged: only where it is that which comes back. git says itself which files these are: a word can as well be a branch, or hold a wildcard. It only reads its index and its objects, which starts nothing."""
    for c, here in with_folders(read_line(command).commands, start):
        words = c.words[len(keywords(c.words)):]
        for cwd in here:
            for inner in c.nested:
                yield from _taken_back(inner, cwd)
            if words[:1] != ["git"]:
                continue
            args, folder = words[1:], cwd
            while args and args[0].startswith("-"):
                folder = folder / args[1] if args[0] == "-C" and args[1:] else folder
                args = args[2 if args[0] in _WITH_VALUE else 1:]
            names = [w for w in args[1:] if not w.startswith("-")]
            if args[:1] not in (["checkout"], ["restore"]) or not names or {"--staged", "-S"} & {*args} and not {"--worktree", "-W"} & {*args}:
                continue
            of_a_commit = any(w == "HEAD" or w.startswith(("HEAD~", "HEAD^", "HEAD@")) for w in names) or any(a.startswith(("-s", "--source")) for a in args)
            index, top = _ask_git(folder, "ls-files", "-s", "-z", "--full-name", "--", *names), _ask_git(folder, "rev-parse", "--show-toplevel")
            staged = {os.fsdecode(name): about.split()[1].decode() for line in index.stdout.split(b"\0")[:_MOST_FILES] if (about := line.partition(b"\t")[0]) and (name := line.partition(b"\t")[2])} if index and top else {}
            if staged and (committed := _ask_git(root := Path(os.fsdecode(top.stdout.rstrip(b"\n"))), "ls-tree", "-r", "-z", "HEAD", "--", *staged)):
                for line in committed.stdout.split(b"\0"):
                    about, _, name = line.partition(b"\t")
                    if name:
                        yield root / os.fsdecode(name), about.split()[2].decode(), "" if of_a_commit else staged.get(os.fsdecode(name), "")


def discards(call: dict, said: str, root: Path, at_start: Callable[[str], bytes | None] | None) -> dict[str, bytes]:
    """{path: what was in it when the request began} of the files whose uncommitted content of that time a call would take away. Empty when the user has asked for something like it. at_start(path): the content then, None when nobody knows it; no function while the request has not changed anything."""
    command = command_text(call.get("args")) if call["name"] == "run_command" else ""
    if not re.search(r"\bgit\b.*\b(checkout|restore)\b", command, re.S) or _WANTED.search(said):
        return {}
    root, lost = root.resolve(), {}
    for path, committed, staged in _taken_back(command, root):
        if not path.resolve().is_relative_to(root) or not path.is_file() or path.stat().st_size > LARGE_BYTES or content_id(path) == (staged or committed):
            continue
        name = str(path.resolve().relative_to(root))
        then, last = at_start(name) if at_start else path.read_bytes(), _ask_git(path.parent, "cat-file", "blob", committed)
        if then is not None and blob_id(then) not in (committed, staged) and last and then.replace(b"\r\n", b"\n") != last.stdout.replace(b"\r\n", b"\n"):
            lost[name] = then
    return lost
