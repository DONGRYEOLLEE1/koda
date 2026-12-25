from __future__ import annotations

from langchain_core.tools import tool

from ..files import content_id
from ..textfile import NotTextError, decode, printable
from ..workspace import SandboxError, Workspace
from .sandbox import find_file, temp_file

_MAX_LINES = 400        # 범위 미지정 시 한 응답 최대 줄 수 (hard cap). 문자 수 상한은 agent/calls.py 의 Output 이 줄 단위로 집행한다
MAX_LINE_CHARS = 2_000
CUT_MARK = "…(긴 줄 생략: "
_MAX_HITS = 200         # search_text 반환 히트 하드 상한 (인자로도 못 넘김)


def as_shown(line: str) -> str:
    """A line as read_file shows it."""
    line = printable(line)
    return line if len(line) <= MAX_LINE_CHARS else f"{line[:MAX_LINE_CHARS]}{CUT_MARK}이 줄은 {len(line)}자다. 셸의 `cut -c{MAX_LINE_CHARS + 1}-` 나 search_text 로 나머지를 볼 수 있다)"


def _format_numbered(lines: list[str], start: int) -> str:
    """1-기반 줄번호를 붙여 렌더한다. start = 첫 줄의 실제 줄번호."""
    width = len(str(start + len(lines) - 1)) if lines else 1
    return "\n".join(f"{start + i:>{width}}| {as_shown(ln)}" for i, ln in enumerate(lines))


def paging_note(first: int, last: int, total: int) -> str:
    return f"\n…(총 {total}줄 중 {first}–{last} 표시. 더 보려면 offset={last + 1} 로 재호출)"


def _last(total: int, offset: int, limit: int | None) -> int:
    """The last line of a page."""
    return min(total, max(1, offset) - 1 + min(_MAX_LINES, _MAX_LINES if limit is None else max(1, limit)))


def _page(text: str, path: str, offset: int = 1, limit: int | None = None) -> str:
    lines = text.splitlines()
    total = len(lines)
    if total == 0:
        return f"(빈 파일: {path}, 0줄)"
    start = max(1, offset)
    if start > total:
        return f"오류: offset {offset} 이 파일 총 {total}줄을 넘는다."
    end = _last(total, start, limit)
    body = _format_numbered(lines[start - 1:end], start)
    return body + paging_note(start, end, total) if end < total else body


def not_found_help(ws: Workspace, path: str) -> str:
    """파일 없음 오류 + 유사 파일 후보 + 복구 안내. 유일 후보면 내용까지 반환해 재탐색 스텝에서 빈 응답으로 죽는 것을 막는다."""
    if temp_file(path, ws.root):
        return f"오류: 파일이 없음: {path}"
    similar = ws.suggest_similar(path)
    if len(similar) == 1:
        try:
            content = _page(ws.read_file(similar[0]), similar[0])
            return (
                f"오류: '{path}' 파일은 없다. 이름이 가장 비슷한 파일은 '{similar[0]}' 하나뿐이다. "
                f"사용자가 파일명을 잘못 썼을 가능성이 높다. 아래 '{similar[0]}' 내용을 보고 판단하라.\n\n"
                f"--- {similar[0]} ---\n{content}"
            )
        except (OSError, NotTextError):
            pass
    hint = f" 이름이 비슷한 파일: {', '.join(similar)}." if similar else ""
    return (
        f"오류: 파일이 없음: {path}.{hint} "
        "search_text 로 실제 경로를 확인한 뒤 다시 시도하라."
    )


def make_filesystem_tools(ws: Workspace, seen=None) -> list:
    """워크스페이스에 바인딩된 읽기 전용 파일 도구 목록. seen: where it is noted what the agent has read."""

    @tool
    def read_file(path: str, offset: int = 1, limit: int | None = None) -> str:
        """텍스트 파일을 줄번호를 붙여 읽는다. path 는 워크스페이스 루트 기준 상대경로거나 `/tmp/…`.

        큰 파일은 offset(1-기반 시작 줄)·limit(최대 줄 수)로 필요한 범위만 발췌하라. 한 번에 최대 400줄을
        돌려주며, 잘리면 끝에 총 줄 수와 이어 읽을 offset 을 알려 준다.
        """
        try:
            file = find_file(ws, path)
            if file.exists() and not file.is_file() and not file.is_dir():      # nothing may ever come out of it
                return f"오류: '{path}' 은(는) 파일이 아니라 파이프나 장치라 읽지 않는다."
            content = content_id(file) if seen else ""
            data = file.read_bytes()
        except SandboxError as e:
            return f"오류: {e}"
        except IsADirectoryError:
            return f"오류: '{path}' 은(는) 폴더다. list_files 로 보라."
        except (FileNotFoundError, NotADirectoryError):
            return not_found_help(ws, path)
        try:
            text, fmt = decode(data)
        except NotTextError:
            return "오류: 바이너리/비텍스트 파일로 보인다. 이 도구로 읽지 마라(텍스트 파일만)."
        # Without this a model that knows the file is in CP949 looks at its bytes and patches them with a script.
        kept = f"(koda: 이 파일의 형식은 {fmt} 이다. edit_file 같은 파일 도구로 고치면 그대로 유지되니 바이트를 직접 다루지 않아도 된다)\n" if str(fmt) else ""
        page, total = kept + _page(text, path, offset, limit), len(text.splitlines())
        if seen and max(1, offset) <= max(1, total) and total == _last(total, offset, limit) and seen.whole("read_file", page):       # whoever has read the first page only, or the part of it there was room for, would put it in place of the whole file
            seen.note(file, content)
        return page

    @tool
    def search_text(query: str, path: str = ".", max_hits: int = 80, glob: str | None = None) -> str:
        """워크스페이스에서 글자 그대로 또는 정규식으로 검색해 'file:line:내용' 을 반환한다.

        path 는 디렉터리나 파일 하나. query 가 전부 소문자면 대소문자를 가리지 않는다. .gitignore 대상은 제외한다.
        고빈도 쿼리는 max_hits(기본 80, 하드 상한 200)에서 잘리고 생략 개수를 안내한다.
        glob 으로 검색 대상 파일을 좁힐 수 있다(예: '*.py', '*.{ts,tsx}', 'src/**/*.ts').
        """
        cap = min(max(1, max_hits), _MAX_HITS)
        try:
            hits, files, whole, too_big = ws.search_text(query, path, glob=glob)
        except SandboxError as e:
            return f"오류: {e}"
        except FileNotFoundError:
            similar = ws.suggest_similar(path)
            return f"오류: 검색할 경로가 없다: {path}." + (f" 이름이 비슷한 파일: {', '.join(similar)}." if similar else "")
        total = len(hits)
        if not total and "\\|" in query:       # the "or" of grep
            query = query.replace("\\|", "|")
            hits, files, whole, too_big = ws.search_text(query, path, glob=glob)
            total = len(hits)
        meta = f"query='{query}' path='{path}'" + (f" glob='{glob}'" if glob else "")
        left = "" if whole else "\n(시간이 다 되어 끝까지 찾지 못했다. path 나 glob 으로 좁히거나 셸의 grep 을 써라)"
        if too_big:
            left += f"\n(너무 커서 찾아보지 않은 파일 {len(too_big)}개: {', '.join(too_big[:3])}{' 등' if len(too_big) > 3 else ''}. 필요하면 셸의 grep 으로 보라)"
        if total == 0:
            return f"[0 히트] {meta}" + (left or ("" if files else "\n(찾아볼 파일이 하나도 없었다. path 와 glob 을 확인하라)"))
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
        except (SandboxError, TimeoutError) as e:
            return f"오류: {e}"
        if not files:
            deeper = ws.list_files(path)
            if deeper:
                return f"(깊이 {max_depth} 안에는 파일이 없다. 더 아래에 {len(deeper)}개가 있다. 예: {', '.join(deeper[:5])})"
            return f"(비어 있거나 없는 경로: {path})"
        total = len(files)
        body = "\n".join(files[:max_entries])
        if total > max_entries:
            body += f"\n…({total}개 중 {max_entries}개 표시 — path 를 좁히거나 max_depth 를 줄여라)"
        return body

    return [read_file, search_text, list_files]
