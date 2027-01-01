from __future__ import annotations

import difflib
import re
import shutil
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

from langchain_core.tools import ToolException, tool
from pydantic import validate_call

from ..credentials import MASK, names_secret, redact
from ..diffs import counts, unified
from ..editlock import writing
from ..files import LARGE_BYTES, blob_id, content_id
from ..notes import AGREED
from ..prompts import section
from ..textfile import STRAY_MARK, NotTextError, TextFormat, decode, encode, write_atomic
from ..toolnames import EDIT_TOOLS
from ..workspace import Workspace
from .filesystem import CUT_MARKS, MAX_LINE_CHARS, as_shown, not_found
from .sandbox import find_file

# What koda shows in place of something else. The file does not have it.
MARKS = {MASK: "a secret that it has masked", **dict.fromkeys(CUT_MARKS, "the end of a long line that it has cut off"), STRAY_MARK: "a character that is not UTF-8"}


def _apply_patch(text: str, start: int, end: int, replacement: str) -> str:
    """The text with the replacement in the place of the lines start to end. No other line changes, whatever it ends with."""
    lines, new = text.splitlines(keepends=True), replacement
    if new and not new.endswith("\n"):
        new += "\n"
    near = min(start, end)          # the first line that goes, or the one in front of new ones
    if "".join(lines[near - 1:near]).endswith("\r\n"):
        new = new.replace("\r\n", "\n").replace("\n", "\r\n")
    if new and lines and end == len(lines) and lines[-1].splitlines() == lines[-1:]:
        lines[-1] += "\n"       # for the new ones that come behind it
        new = new[:-1]
    return "".join([*lines[:start - 1], new, *lines[end:]])


def _no_match_help(text: str, old: str, path: str) -> str:
    """The nearest real lines when old does not match, or a local model tries again without end over a blank."""
    lines = text.splitlines()
    needle = next((ln for ln in old.splitlines() if ln.strip()), old).strip()
    scored = sorted(
        ((difflib.SequenceMatcher(None, needle, ln.strip()).ratio(), i, ln)
         for i, ln in enumerate(lines, 1)),
        key=lambda t: t[0], reverse=True,
    )
    near = "\n".join(f"  {i}| {ln}" for r, i, ln in scored[:3] if r > 0.5)
    return "\n".join([section("files", "no_match", path=path), *[section("files", "near", lines=near)] * bool(near)])


def _multi_match_help(text: str, old: str, path: str) -> str:
    """Where old matches, and what to do about it."""
    starts, idx = [], text.find(old)
    while idx != -1 and len(starts) < 5:
        starts.append(text.count("\n", 0, idx) + 1)
        idx = text.find(old, idx + 1)
    total = text.count(old)
    locs = ", ".join(map(str, starts)) + (" and more" if total > 5 else "")
    return section("files", "matches", path=path, total=total, lines=locs)


def _refuse_marks(before: str, after: str) -> None:
    """None of koda's own marks is written: the file would hold it in place of what is really there."""
    if mark := next((m for m in MARKS if after.count(m) > before.count(m)), ""):
        raise ToolException(section("files", "mark", mark=mark, what=MARKS[mark]))


def _same_line(wanted: str, line: str) -> bool:
    """Whether the model means this line. It knows what read_file shows: a secret masked, a stray byte replaced, a long line cut."""
    return wanted.rstrip() in (line.rstrip(), redact(as_shown(line))[0].rstrip()) or (len(line) > MAX_LINE_CHARS and bool(wanted.strip()) and line.startswith(wanted))


def _same_but_line_ends(text: str, old: str) -> str:
    """What old is in a file that mixes CRLF and LF. "" unless exactly one place fits."""
    if "\r\n" not in text or "\n" not in old:
        return ""
    found = re.findall(re.escape(old).replace("\\\n", "\n").replace("\n", "\r?\n"), text)
    return found[0] if len(found) == 1 else ""


def _covered(text: str) -> dict[int, str]:
    """The lines with a value that koda masks, by the number at which read_file shows the mask: of a private key of several lines that is the first."""
    lines = text.splitlines()
    shown = redact("\n".join(f"{n}| {line}" for n, line in enumerate(lines, 1)))[0].splitlines()
    numbers = [int(line.partition("|")[0]) for line in shown]
    return {n: "\n".join(lines[n - 1:next_ - 1]) for n, next_, line in zip(numbers, [*numbers[1:], len(lines) + 1], shown) if MASK in line}


def _without_places(diff: str) -> str:
    """Lines above it can have come or gone, and it is the same change."""
    return re.sub(r"^@@ .*$", "@@", diff, flags=re.M)


class Plan(NamedTuple):
    """An edit that can be made as things are now."""

    file: Path
    path: str           # as the agent has named it
    said: str           # for the agent, who has written the change itself
    diff: str           # for the person
    base: str           # id of the bytes the plan was built on, "" for a new file
    data: bytes         # of the file afterwards
    whole: bool = False         # all of the text comes from the agent, so it has seen all of it


class Written(NamedTuple):
    """What this edit committed. The file may have changed again by the time the callbacks run."""

    diff: str
    file: Path
    found: str
    left: str


class Editor:
    """What the edit tools make of a file. The same way leads to the question about an edit and to the edit itself, so a person sees what will be written, and is not asked
    about something that cannot be done. seen: what the agent knows of the files. The other tools name what they replace, write_file would take away what nobody has read."""

    def __init__(self, ws: Workspace, seen=None):
        self._ws, self._seen = ws, seen

    def guarded(self, p: Path, path: str) -> Path:
        """.git holds the user's history, in the workspace and in every repository below it, and .koda the sessions and what /undo needs, so no tool writes there."""
        parts = [part.lower() for part in (p.relative_to(self._ws.root) if p.is_relative_to(self._ws.root) else p).parts]
        if ".git" in parts:
            raise ToolException(section("files", "in_git", path=path))
        if parts[:1] == [".koda"]:
            raise ToolException(section("files", "in_koda", path=path))
        return p

    def target(self, path: str) -> Path:
        """Resolved path of something the model may change."""
        return self.guarded(find_file(self._ws, path), path)

    def _read(self, path: str) -> tuple[Path, str, str, TextFormat]:
        """(the file, its content id, its text, how it is stored)"""
        p = self.target(path)
        try:
            data = p.read_bytes()
            return p, blob_id(data), *decode(data, self._ws.encodings.get(p, ""))
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError) as e:
            raise not_found(self._ws, path) from e
        except NotTextError as e:
            raise ToolException(section("files", "no_text_to_change", path=path, why=e)) from e

    @staticmethod
    def _plan(p: Path, base: str, path: str, said: str, before: str, after: str, fmt: TextFormat, whole: bool = False) -> Plan:
        _refuse_marks(before, after)
        try:
            data = encode(after, fmt)
        except UnicodeEncodeError as e:
            raise ToolException(section("files", "encoding", path=path, encoding=fmt.encoding, letters=repr(after[e.start:e.end]))) from e
        diff = unified(before, after)
        return Plan(p, path, said if whole else "{} (+{}/-{})".format(said, *counts(diff)), diff, base, data, whole)

    @contextmanager
    def _writing(self, file: Path, path: str):
        try:
            with writing(self._ws.root, file):
                yield
        except BlockingIOError:
            raise ToolException(section("files", "busy", path=path)) from None

    def make(self, plan: Plan) -> tuple[str, Written]:
        if (agreed := AGREED.get()) is not None and _without_places(agreed) != _without_places(plan.diff):
            raise ToolException(section("files", "changed_while_asked", path=plan.path))
        with self._writing(plan.file, plan.path):
            p = self.target(plan.path)
            if p != plan.file or (blob_id(p.read_bytes()) if p.is_file() else "") != plan.base:
                raise ToolException(section("files", "changed_since", path=plan.path))
            known = self._seen and (plan.whole or self._seen.current(p, plan.base))
            found = content_id(p) if plan.base and p.stat().st_size > LARGE_BYTES else plan.base
            write_atomic(p, plan.data)
            written = Written(plan.diff, p, found, content_id(p) if len(plan.data) > LARGE_BYTES else blob_id(plan.data))
            if known:
                self._seen.note(p, blob_id(plan.data))
            elif self._seen:
                self._seen.became(p, plan.base, blob_id(plan.data))
        return plan.said, written

    def _keeps_secrets(self, p: Path, path: str, text: str, after: str, first: int = 1, last: int = 10**9, named: int = 0) -> None:
        """Of a .env and the like no content is ever recorded, so /undo could not bring back a key that goes unseen with the lines around it.
        after: what takes the place of the lines from first to last. named: how many of them the call has given. That counts where it begins at the key or takes
        lines out: whoever replaces others may only have copied it."""
        if not self._seen or not names_secret(str(p.relative_to(self._ws.root) if p.is_relative_to(self._ws.root) else p)):
            return
        covered = _covered(text)
        first += named if not after or first in covered else 0
        if lines := [n for n, secret in covered.items() if first <= n <= last and secret not in after]:
            raise ToolException(section("files", "covered", path=path, lines=", ".join(map(str, lines[:20]))))

    def write_file(self, path: str, content: str) -> Plan:
        p, base, before, fmt = self.target(path), "", "", TextFormat()
        if p.is_file():
            data = p.read_bytes()
            base = blob_id(data)
            if self._seen and data and not (current := self._seen.current(p, base)):
                if current is None:
                    missing = " " + section("files", "lines_not_seen", lines=lines) if (lines := self._seen.not_shown(p, base)) else ""
                    raise ToolException(section("files", "not_seen", path=path, missing=missing))
                raise ToolException(section("files", "changed_since", path=path))
            try:
                before, fmt = decode(data, self._ws.encodings.get(p, ""))
            except NotTextError:
                pass
        self._keeps_secrets(p, path, before, content)
        said = f"{'Overwritten' if base else 'Created'}: {path} ({len(content)} chars, {len(content.splitlines())} lines)"
        return self._plan(p, base, path, said, before, content, fmt, whole=True)

    def edit_file(self, path: str, old: str, new: str, replace_all: bool = False) -> Plan:
        p, base, text, fmt = self._read(path)
        if not old:
            raise ToolException(section("files", "old_empty"))
        if old == new:
            raise ToolException(section("files", "old_is_new", path=path))
        count = text.count(old)
        if count == 0 and (really := _same_but_line_ends(text, old)):
            old, new, count = really, new.replace("\r\n", "\n").replace("\n", "\r\n" if "\r\n" in really else "\n"), 1
        if count == 0:
            _refuse_marks(text, old)
            raise ToolException(_no_match_help(text, old, path))
        if count > 1 and not replace_all:
            raise ToolException(_multi_match_help(text, old, path))
        new_text = text.replace(old, new) if replace_all else text.replace(old, new, 1)
        where = f", {count} places" if count > 1 else f":{text[:text.find(old)].count("\n") + 1}"
        return self._plan(p, base, path, f"Edited: {path}{where}", text, new_text, fmt)

    def multi_edit(self, path: str, edits: list) -> Plan:
        p, base, text, fmt = self._read(path)
        if not isinstance(edits, list) or not edits:
            raise ToolException(section("files", "edits_empty"))
        work = text
        for i, e in enumerate(edits):
            if not isinstance(e, dict) or not e.get("old") or "new" not in e:
                raise ToolException(section("files", "edits_shape", i=i))
            c = work.count(e["old"])
            if c != 1:
                _refuse_marks(work, e["old"])
                raise ToolException(section("files", "edits_matches", i=i, total=c) if c else section("files", "edits_no_match", i=i))
            work = work.replace(e["old"], e["new"], 1)
        return self._plan(p, base, path, f"Edited: {path}, edits: {len(edits)}", text, work, fmt)

    def patch_file(self, path: str, start_line: int, end_line: int, replacement: str, expected_head: str) -> Plan:
        p, base, text, fmt = self._read(path)
        lines = text.splitlines()
        total = len(lines)
        is_insert = start_line == end_line + 1
        if is_insert:
            if not (1 <= start_line <= total + 1):
                raise ToolException(section("files", "patch_insert", start=start_line, last=total + 1))
        elif not (1 <= start_line <= end_line <= total):
            raise ToolException(section("files", "patch_range", start=start_line, end=end_line, total=total))
        head = expected_head.splitlines() or [""]       # models give one line or the first few

        def fits(at: int) -> bool:
            here = lines[at - 1:at - 1 + len(head)]
            return len(here) == len(head) and all(map(_same_line, head, here))

        if start_line <= total and not fits(start_line):        # behind the last line nothing can be overwritten
            now = [at for at in range(1, total + 1) if fits(at)]
            advice = section("files", "patch_moved", line=now[0]) if len(now) == 1 else section("files", "patch_look_again")
            raise ToolException(section("files", "patch_anchor", path=path, start=start_line, wanted=expected_head.rstrip("\n"), really=redact(as_shown(lines[start_line - 1]))[0], advice=advice))
        if self._seen and AGREED.get() is None:
            # Of a line that read_file cuts, a prefix tells the place but not all that would go.
            for i, number in enumerate(range(start_line, end_line + 1)):
                if CUT_MARKS[0] not in as_shown(lines[number - 1]) or i < len(head) and head[i] == lines[number - 1] or self._seen.knows_line(p, base, number):
                    continue
                missing = section("files", "lines_not_seen", lines=number)
                raise ToolException(section("files", "not_seen", path=path, missing=" " + missing))
        self._keeps_secrets(p, path, text, replacement, start_line, end_line, named=len(head))
        return self._plan(p, base, path, f"Patched: {path}, lines {start_line}-{end_line}", text, _apply_patch(text, start_line, end_line, replacement), fmt)

    @property
    def about(self) -> dict:
        """For the question whether an edit may be made, see Gate. A ToolException says that it cannot."""
        def asks(plan):
            plan = validate_call(plan)          # reads the arguments the way LangChain does before it runs a tool: some models write a number as a text

            def shows(args):
                try:
                    return {"path": args["path"], "diff": plan(**args).diff}
                except (OSError, ValueError) as e:          # a file that may not be read, or a name no file can have
                    raise ToolException(f"{type(e).__name__}: {e}") from e
            return shows
        return {name: asks(getattr(self, name)) for name in EDIT_TOOLS}


def make_editor_tools(ws: Workspace, seen=None) -> list:
    """The tools that change files. seen: see Editor."""
    editor = Editor(ws, seen)

    @tool(response_format="content_and_artifact")
    def write_file(path: str, content: str) -> tuple[str, Written]:
        """Creates a file, or overwrites the whole of it with content (atomic). path is relative to the root. Temporary files for a check are written to `/tmp/…`.

        The encoding and the line endings of an existing file are kept. To change only a part, use edit_file.
        """
        return editor.make(editor.write_file(path, content))

    @tool(response_format="content_and_artifact")
    def edit_file(path: str, old: str, new: str, replace_all: bool = False) -> tuple[str, Written]:
        """Replaces old with new in a file (changes a part of it, atomic).

        By default old has to appear **exactly once** in the file. With replace_all=True every match is replaced.
        When it fails, it names close candidates or the place of each match, so try again with that information.
        """
        return editor.make(editor.edit_file(path, old, new, replace_all))

    @tool(response_format="content_and_artifact")
    def multi_edit(path: str, edits: list) -> tuple[str, Written]:
        """Applies several edits to one file in one call (atomic, written only if all of them succeed).

        edits: [{"old": ..., "new": ...}, ...]. They are applied in order, and each old has to match exactly once
        in the text as it is at that point. If any one fails, **all are rolled back** (nothing is applied in part).
        """
        return editor.make(editor.multi_edit(path, edits))

    @tool(response_format="content_and_artifact")
    def patch_file(path: str, start_line: int, end_line: int, replacement: str, expected_head: str) -> tuple[str, Written]:
        """Replaces the range of lines [start_line, end_line] of a file with replacement (counted from 1, end included, atomic).

        Use the line numbers just as read_file has put them. When an earlier edit changes the number of lines, the numbers below it shift.
        - Delete: replacement="" (removes the range).
        - Insert: start_line = end_line + 1 (goes in behind end, in front of the next line). At the end of the file start=total lines+1, end=total lines.
          In an empty file start=1, end=0.
        - expected_head: the line that is at start_line now (for an insert the line that will be pushed down from there, at the end of the file "").
          If the line in the file is different, nothing is changed and the actual line is given back.
        """
        return editor.make(editor.patch_file(path, start_line, end_line, replacement, expected_head))

    @tool(response_format="content_and_artifact")
    def delete_path(path: str) -> tuple[str, Written]:
        """Deletes a file or a directory. Of a link only the link is deleted. The workspace root, .git and .koda cannot be deleted."""
        named = ws.place(path)
        # Only the folder it lies in is resolved. Resolving the name itself would delete what a link points to and leave the link.
        p = editor.target(path) if named.name in ("", "..") or named == ws.root else editor.guarded(ws.resolve(str(named.parent)) / named.name, path)
        if p == ws.root:
            raise ToolException(section("files", "root"))
        with editor._writing(p, path):
            removed = Written("", p, content_id(p), "")
            if p.is_symlink():
                p.unlink()
                return f"Deleted the link: {path} (its target is untouched)", removed
            if not p.exists():
                return f"Does not exist: {path}", removed
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
            return f"Deleted: {path}", removed

    return [write_file, edit_file, multi_edit, patch_file, delete_path]
