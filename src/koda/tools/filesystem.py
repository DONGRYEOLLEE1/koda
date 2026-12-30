from __future__ import annotations

import os

from langchain_core.tools import ToolException, tool

from ..artifacts import fitting
from ..files import content_id
from ..prompts import section
from ..textfile import NotTextError, decode, printable
from ..workspace import Workspace
from .sandbox import find_file

_LINES = 400        # of a file, unless the agent asks for more or less. What there is room for is told by fitting()
MAX_LINE_CHARS = 2_000
CUT_MARK = "…(긴 줄 생략: "


def as_shown(line: str) -> str:
    """A line as read_file shows it."""
    line = printable(line)
    return line if len(line) <= MAX_LINE_CHARS else f"{line[:MAX_LINE_CHARS]}{CUT_MARK}이 줄은 {len(line)}자다. 셸의 `cut -c{MAX_LINE_CHARS + 1}-` 나 search_text 로 나머지를 볼 수 있다)"


def _page(text: str, path: str, offset: int, limit: int) -> tuple[str, range, int]:
    """(lines of a file with their numbers, which they are, how many the file has)"""
    lines, start = text.splitlines(), max(1, offset)
    total = len(lines)
    if total == 0:
        return f"(빈 파일: {path}, 0줄)", range(0), 0
    if start > total:
        raise ToolException(section("files", "behind_the_end", offset=offset, total=total))
    wanted = lines[start - 1:][:max(1, limit)]
    width = len(str(start + len(wanted) - 1))
    shown = fitting([f"{number:>{width}}| {as_shown(line)}" for number, line in enumerate(wanted, start)])
    end = start + len(shown) - 1
    more = f"\n…(총 {total}줄 중 {start}–{end} 표시. 더 보려면 offset={end + 1} 로 재호출)" if end < total else ""
    return "\n".join(shown) + more, range(start, end + 1), total


def not_found(ws: Workspace, path: str) -> ToolException:
    similar = ws.suggest_similar(path)
    return ToolException(section("files", "none", path=path, similar=" " + section("files", "similar", files=", ".join(similar)) if similar else ""))


def make_filesystem_tools(ws: Workspace, seen=None) -> list:
    """워크스페이스에 바인딩된 읽기 전용 파일 도구 목록. seen: where it is noted what the agent has read."""

    @tool
    def read_file(path: str, offset: int = 1, limit: int = _LINES, encoding: str = "") -> str:
        """텍스트 파일을 줄번호를 붙여 읽는다. path 는 워크스페이스 루트 기준 상대경로거나 `/tmp/…`.

        큰 파일은 offset(1-기반 시작 줄)·limit(줄 수)로 필요한 범위만 발췌하라. 잘리면 끝에 총 줄 수와 이어 읽을 offset 을 알려 준다.
        UTF-8 이 아닌 파일의 인코딩은 추정한 것이다. 글자가 말이 되지 않으면 맞는 인코딩을 encoding 에 적어 다시 읽는다(예: gb18030).
        그 뒤의 수정도 그 인코딩으로 쓴다.
        """
        try:
            file = find_file(ws, path)
            if file.exists() and not file.is_file() and not file.is_dir():      # nothing may ever come out of it
                raise ToolException(section("files", "device", path=path))
            content = content_id(file) if seen else ""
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
        shown, lines, total = _page(text, path, offset, limit)
        if str(fmt):        # the text comes without its BOM and with LF, so nobody could see it
            shown = f"(형식: {fmt})\n{shown}"
        if seen:
            seen.note_lines(file, content, lines, total)
        return shown

    @tool
    def search_text(query: str, path: str = ".", max_hits: int = 80, glob: str | None = None) -> str:
        """워크스페이스에서 글자 그대로 또는 정규식('또는' 은 |)으로 검색해 'file:line:내용' 을 반환한다.

        path 는 디렉터리나 파일 하나. query 가 전부 소문자면 대소문자를 가리지 않는다. .gitignore 대상은 제외한다.
        max_hits 를 넘는 것은 개수만 알려 준다.
        glob 으로 검색 대상 파일을 좁힐 수 있다(예: '*.py', '*.{ts,tsx}', 'src/**/*.ts').
        """
        cap = max(1, max_hits)
        try:
            hits, whole, said = ws.search_text(query, path, glob=glob)
        except FileNotFoundError as e:
            raise not_found(ws, path) from e
        total = len(hits)
        meta = f"query='{query}' path='{path}'" + (f" glob='{glob}'" if glob else "")
        left = "" if whole else "\n(너무 오래 걸리거나 많아서 끝까지 찾지 못했다. path 나 glob 으로 좁혀라)"
        left += "" if query.isascii() else "\n(UTF-8 이 아닌 파일에서는 이 글자를 찾지 못한다)"
        left += f"\n({said})" if said else ""
        if total == 0:
            if "\\|" in query:         # whoever writes "or" as grep does would read that nobody uses either word
                left += "\n(\\| 는 글자 | 로 찾았다. '또는' 은 | 로 쓴다)"
            return f"[0 히트] {meta}{left}"
        shown = hits[:cap]
        note = (f"\n…({total - cap} 히트 생략 — path/glob 을 좁히거나 query 를 구체화)"
                if total > cap else "") + left
        return f"[1-{len(shown)}/총 {total} 히트] {meta}\n" + "\n".join(shown) + note

    @tool
    def list_files(path: str = ".", max_depth: int = 3, max_entries: int = 200) -> str:
        """워크스페이스 디렉터리의 파일 목록을 반환한다(.gitignore 대상과 .git/.venv/.koda 등은 제외).

        max_depth: 하위 디렉터리 깊이 상한. max_entries 초과 시 절단하고 안내한다.
        """
        try:
            files = ws.list_files(path, max_depth=max_depth)
        except TimeoutError as e:
            raise ToolException(str(e)) from e
        if not files:
            deeper = ws.list_files(path)
            if deeper:
                return f"(깊이 {max_depth} 안에는 파일이 없다. 더 아래에 {len(deeper)}개가 있다. 예: {', '.join(deeper[:5])})"
            try:
                os.scandir(ws.resolve(path)).close()
            except PermissionError as e:        # as macOS keeps a terminal out of ~/Documents until its user has agreed
                raise ToolException(f"PermissionError: {e}") from e
            except OSError:
                pass
            return f"(비어 있거나 없는 경로: {path})"
        total = len(files)
        body = "\n".join(files[:max_entries])
        if total > max_entries:
            body += f"\n…({total}개 중 {max_entries}개 표시 — path 를 좁히거나 max_depth 를 줄여라)"
        return body

    return [read_file, search_text, list_files]
