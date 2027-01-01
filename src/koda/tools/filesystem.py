from __future__ import annotations

import os

from langchain_core.tools import ToolException, tool

from ..artifacts import ROOM, fitting
from ..credentials import redact, redact_start
from ..files import blob_id
from ..prompts import section
from ..seen import Portion
from ..textfile import NotTextError, decode, printable
from ..workspace import Workspace
from .sandbox import find_file

_LINES = 400        # of a file, unless the agent asks for more or less. What there is room for is told by fitting()
MAX_LINE_CHARS = 2_000
CUT_MARK = "…(long line cut: "
CUT_MARKS = CUT_MARK, section("korean", "cut_line")         # what an old session has shown can still be copied out of it


def _portion(line: str, number: int, start: int, room: int) -> tuple[str, Portion]:
    """A column page of one line. Redact before splitting a credential across two pages."""
    line = printable(line)
    if start or len(line) > min(MAX_LINE_CHARS, room):
        line = redact_start(line, start + 2 * MAX_LINE_CHARS)
    if start and start >= len(line):
        raise ToolException(section("files", "past_column", line=number, column=start + 1))
    end, more = len(line), ""
    if end - start > min(MAX_LINE_CHARS, room):
        def mark(at: int) -> str:
            return CUT_MARK + section("files", "more_columns", total=len(line), next=at)

        end = start + max(1, min(MAX_LINE_CHARS, room - len(mark(len(line)))))
        more = mark(end + 1)
    return line[start:end] + more, Portion(number, start, end, len(line))


def as_shown(line: str) -> str:
    """A line as read_file shows it."""
    return _portion(line, 1, 0, ROOM.get())[0]


def _page(text: str, path: str, offset: int, limit: int, column: int, prefix: str) -> tuple[str, list[Portion], int]:
    """(the numbered lines, which characters were shown, how many lines the file has)"""
    lines, start = text.splitlines(), max(1, offset)
    total = len(lines)
    if total == 0:
        return prefix + f"(empty file: {path}, 0 lines)", [], 0
    if start > total:
        raise ToolException(section("files", "behind_the_end", offset=offset, total=total))
    wanted = lines[start - 1:start - 1 + (1 if column > 1 else max(1, limit))]
    width = len(str(start + len(wanted) - 1))

    def footer(end: int) -> str:
        if end == total:
            return ""
        if ROOM.get() < 300:
            return "\n" + section("files", "next_line", next=end + 1)
        return "\n" + section("files", "more_lines", start=start, end=end, total=total, next=end + 1)

    # fitting() always keeps at least one row. In a small window even that row must leave room for the next offset.
    room = ROOM.get() - len(prefix) - width - 2 - len(footer(start))
    pages, used = [], 0
    for n, line in enumerate(wanted, start):
        pages.append(_portion(line, n, max(0, column - 1), room))
        if (used := used + width + 3 + len(pages[-1][0])) > ROOM.get():         # the rest has no place anyway
            break
    shown = fitting([f"{number:>{width}}| {line}" for number, (line, _) in enumerate(pages, start)])
    end = start + len(shown) - 1
    page = prefix + "\n".join(shown) + footer(end)
    return page, [part for _, part in pages[:len(shown)]], total


def not_found(ws: Workspace, path: str) -> ToolException:
    similar = ws.suggest_similar(path)
    return ToolException(section("files", "none", path=path, similar=" " + section("files", "similar", files=", ".join(similar)) if similar else ""))


def make_filesystem_tools(ws: Workspace, seen=None) -> list:
    """The tools that only read. seen: where it is noted what the agent has read."""

    @tool
    def read_file(path: str, offset: int = 1, limit: int = _LINES, encoding: str = "", column: int = 1) -> str:
        """Reads a text file with line numbers. path is relative to the workspace root, or `/tmp/…`.

        Of a large file take only the range you need, with offset (the first line, counted from 1) and limit (the number of lines). When it is cut, the end tells you the total number of lines and the offset to read on from.
        To continue a long line, give its line number as offset and the next column (counted from 1) as column. This reads just that line.
        The encoding of a file that is not UTF-8 is a guess. If the characters make no sense, read the file again with encoding set to the right one (for example gb18030).
        Later edits are written in that encoding as well.
        """
        try:
            file = find_file(ws, path)
            if file.exists() and not file.is_file() and not file.is_dir():      # nothing may ever come out of it
                raise ToolException(section("files", "device", path=path))
            data = file.read_bytes()
        except IsADirectoryError as e:
            raise ToolException(section("files", "folder", path=path)) from e
        except (FileNotFoundError, NotADirectoryError) as e:
            raise not_found(ws, path) from e
        try:
            text, fmt = decode(data, encoding or ws.encodings.get(file, ""))
        except NotTextError as e:
            raise ToolException(section("files", "no_text", why=e)) from e
        if encoding:
            ws.encodings[file] = encoding
        prefix = f"(format: {fmt})\n" if str(fmt) else ""
        shown, portions, total = _page(text, path, offset, limit, column, prefix)
        if seen and len(shown) <= ROOM.get():
            seen.note_lines(file, blob_id(data), fmt.encoding, portions, total)
        return shown

    @tool
    def search_text(query: str, path: str = ".", max_hits: int = 80, glob: str | None = None) -> str:
        """Searches the workspace letter for letter or by a regular expression ('or' is |) and returns 'file:line:content'.

        path is a directory or a single file. If query is all in lower case, case is ignored. What .gitignore names is left out.
        Of the hits beyond max_hits only the number is given.
        glob can narrow down the files that are searched (for example '*.py', '*.{ts,tsx}', 'src/**/*.ts').
        """
        cap = max(1, max_hits)
        try:
            hits, whole, said = ws.search_text(query, path, glob=glob)
        except FileNotFoundError as e:
            raise not_found(ws, path) from e
        total = len(hits)
        meta = f"query='{query}' path='{path}'" + (f" glob='{glob}'" if glob else "")
        left = "" if whole else "\n(The search did not get to the end, because it took too long or there was too much. Narrow it down with path or glob)"
        left += "" if query.isascii() else "\n(In files that are not UTF-8 these characters are not found)"
        left += f"\n({said})" if said else ""
        if total == 0:
            if "\\|" in query:         # whoever writes "or" as grep does would read that nobody uses either word
                left += "\n(\\| was searched for as the character |. 'or' is written as |)"
            return f"[0 hits] {meta}{left}"
        shown = hits[:cap]
        note = (f"\n…(hits left out: {total - cap}. Narrow down path/glob or make query more specific)"
                if total > cap else "") + left
        return f"[hits 1-{len(shown)} of {total}] {meta}\n" + "\n".join(shown) + note

    @tool
    def list_files(path: str = ".", max_depth: int = 3, max_entries: int = 200) -> str:
        """Returns the list of files of a directory in the workspace (leaves out what .gitignore names, and .git/.venv/.koda and the like).

        max_depth: how many levels of subdirectories at most. Beyond max_entries the list is cut, and it says so.
        """
        try:
            files = ws.list_files(path, max_depth=max_depth)
        except TimeoutError as e:
            raise ToolException(str(e)) from e
        if not files:
            deeper = ws.list_files(path)
            if deeper:
                return f"(no files within depth {max_depth}. Files further down: {len(deeper)}. For example: {', '.join(deeper[:5])})"
            try:
                os.scandir(ws.resolve(path)).close()
            except PermissionError as e:        # as macOS keeps a terminal out of ~/Documents until its user has agreed
                raise ToolException(f"PermissionError: {e}") from e
            except OSError:
                pass
            return f"(this path is empty or does not exist: {path})"
        total = len(files)
        body = "\n".join(files[:max_entries])
        if total > max_entries:
            body += f"\n…({max_entries} of {total} shown. Narrow down path or lower max_depth)"
        return body

    return [read_file, search_text, list_files]
