"""`git checkout <file>` takes a file back to the last commit. The agent means its own changes, and whatever the user had not committed goes with them."""
from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator
from pathlib import Path

from ..approvals import command_text, with_folders
from ..files import LARGE_BYTES, _ask_git, blob_id, content_id
from ..shellwords import git_call, keywords, read_line

_MOST_FILES = 5000      # looked at for one command, or a question about a huge folder would take minutes


def _in_git(folder: Path, names: list[str], staged_wins: bool) -> Iterator[tuple[Path, str, str]]:
    """(file, what the last commit has of it, what is staged or "") for the files these names stand for.
    git says which those are, because a word can be a branch or hold a wildcard. It only reads its index and its objects, which starts no program."""
    index, top = _ask_git(folder, "ls-files", "-s", "-z", "--full-name", "--", *names), _ask_git(folder, "rev-parse", "--show-toplevel")
    if not index or not top:
        return
    lines = [line.partition(b"\t") for line in index.stdout.split(b"\0")[:_MOST_FILES] if line]
    staged = {os.fsdecode(name): about.split()[1].decode() for about, _, name in lines}
    root = Path(os.fsdecode(top.stdout.rstrip(b"\n")))
    committed = _ask_git(root, "ls-tree", "-r", "-z", "HEAD", "--", *staged) if staged else None
    for line in committed.stdout.split(b"\0") if committed else ():
        about, _, name = line.partition(b"\t")
        if name:
            yield root / os.fsdecode(name), about.split()[2].decode(), staged.get(os.fsdecode(name), "") if staged_wins else ""


def _taken_back(command: str, start: Path) -> Iterator[tuple[Path, str, str]]:
    """The files that a line writes over with what git has, see _in_git(). What is staged only where it is that which comes back."""
    for c, here in with_folders(read_line(command).commands, start):
        words = c.words[len(keywords(c.words)):]
        for cwd in here:
            for inner in c.nested:
                yield from _taken_back(inner, cwd)
            folders, sub, args = git_call(words[1:]) if words[:1] == ["git"] else ([], "", [])
            names = [w for w in args if not w.startswith("-")]
            index_alone = bool({"--staged", "-S"} & {*args}) and not {"--worktree", "-W"} & {*args}
            if sub == "stash" and (not args or args[0].startswith("-") or args[0] in ("push", "save")):         # it is put away, also when nobody brings it back
                yield from _in_git(cwd.joinpath(*folders), [":/"], False)
            if sub in ("checkout", "restore") and names and not index_alone:
                of_a_commit = any(re.fullmatch(r"HEAD([~^@].*)?", w) for w in names) or any(a.startswith(("-s", "--source")) for a in args)
                yield from _in_git(cwd.joinpath(*folders), names, not of_a_commit)


def discards(call: dict, root: Path, at_start: Callable[[str], bytes | None] | None) -> list[str]:
    """The files whose uncommitted content from before the request a call would take away.
    at_start(path): that content, None when nobody knows it. No function while the request has not changed anything."""
    command = command_text(call.get("args")) if call["name"] == "run_command" else ""
    if not re.search(r"\bgit\b.*\b(checkout|restore|stash)\b", command, re.S):
        return []
    root, lost = root.resolve(), []
    for path, committed, staged in _taken_back(command, root):
        if not path.resolve().is_relative_to(root) or not path.is_file() or path.stat().st_size > LARGE_BYTES or content_id(path) == (staged or committed):
            continue
        name = str(path.resolve().relative_to(root))
        then, last = at_start(name) if at_start else path.read_bytes(), _ask_git(path.parent, "cat-file", "blob", committed)
        if then is None or blob_id(then) in (committed, staged) or not last:
            continue
        if then.replace(b"\r\n", b"\n") != last.stdout.replace(b"\r\n", b"\n"):
            lost.append(name)
    return list(dict.fromkeys(lost))
