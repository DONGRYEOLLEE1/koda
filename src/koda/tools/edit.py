from __future__ import annotations

import difflib
import re
import shutil
from pathlib import Path

from langchain_core.tools import ToolException, tool

from ..credentials import MASK, redact
from ..textfile import STRAY_MARK, NotTextError, TextFormat, decode, encode, write_atomic
from ..workspace import Workspace
from .filesystem import CUT_MARK, MAX_LINE_CHARS, as_shown, not_found
from .sandbox import find_file

# What koda shows in place of something else. The file does not have it.
MARKS = {MASK: "비밀값을 가린 표시", CUT_MARK: "긴 줄의 뒷부분을 줄인 표시", STRAY_MARK: "UTF-8 이 아닌 글자를 대신한 표시"}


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
    cand = "\n".join(f"  {i}| {ln}" for r, i, ln in scored[:3] if r > 0.5)
    hint = f"\n가장 비슷한 줄:\n{cand}" if cand else ""
    return f"old 를 {path} 에서 찾지 못했다. 공백과 줄바꿈까지 똑같아야 한다. read_file 로 대상 줄을 확인해 그대로 옮겨라.{hint}"


def _multi_match_help(text: str, old: str, path: str) -> str:
    """old 다중 일치 시 각 위치(줄번호)와 대안(더 긴 문맥/replace_all)을 제시."""
    starts, idx = [], text.find(old)
    while idx != -1 and len(starts) < 5:
        starts.append(text.count("\n", 0, idx) + 1)
        idx = text.find(old, idx + 1)
    total = text.count(old)
    locs = ", ".join(map(str, starts)) + (" 등" if total > 5 else "")
    return (f"old 가 {path} 에서 {total}회 일치한다(기본은 유일해야 함). 시작 줄: {locs}. "
            f"더 긴 문맥으로 유일하게 만들거나 replace_all=true 를 써라.")


def _changed(said: str, before: str, after: str) -> tuple[str, str]:
    """(a line for the agent, who has written the change itself, the whole diff for the screen)"""
    diff = list(difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm=""))[2:]
    added, gone = (sum(line.startswith(sign) for line in diff) for sign in "+-")
    return f"{said} (+{added}/-{gone})", "\n".join(diff)


def _refuse_marks(before: str, after: str) -> None:
    """None of koda's own marks is written: the file would hold it in place of what is really there."""
    if mark := next((m for m in MARKS if after.count(m) > before.count(m)), ""):
        raise ToolException(f"{mark} 는 koda 가 {MARKS[mark]}이지 파일의 내용이 아니다. 그 줄은 빼고 고쳐라.")


def _same_line(wanted: str, line: str) -> bool:
    """Whether the model means this line. It knows what read_file shows: a secret masked, a stray byte replaced, a long line cut."""
    return wanted.rstrip() in (line.rstrip(), redact(as_shown(line))[0].rstrip()) or (len(line) > MAX_LINE_CHARS and bool(wanted.strip()) and line.startswith(wanted))


def _same_but_line_ends(text: str, old: str) -> str:
    """What old is in a file that mixes CRLF and LF. "" unless exactly one place fits."""
    if "\r\n" not in text or "\n" not in old:
        return ""
    found = re.findall(re.escape(old).replace("\\\n", "\n").replace("\n", "\r?\n"), text)
    return found[0] if len(found) == 1 else ""


def make_editor_tools(ws: Workspace, seen=None) -> list:
    """워크스페이스에 바인딩된 파일 변경 도구 목록 (위험). seen: what the agent knows of the files. The other tools name what they replace, write_file would take away what nobody has read."""

    def _guarded(p: Path, path: str) -> Path:
        """.git holds the user's history, in the workspace and in every repository below it, and .koda the sessions and what /undo needs, so no tool writes there."""
        parts = [part.lower() for part in (p.relative_to(ws.root) if p.is_relative_to(ws.root) else p).parts]
        if ".git" in parts:
            raise ToolException(f"'{path}' 는 git 저장소 내부라 수정하지 않는다")
        if parts[:1] == [".koda"]:
            raise ToolException(f"'{path}' 는 koda 의 세션과 되돌리기 기록이 있는 곳이라 수정하지 않는다")
        return p

    def _target(path: str) -> Path:
        """Resolved path of something the model may change."""
        return _guarded(find_file(ws, path), path)

    def _read(path: str) -> tuple[Path, str, TextFormat]:
        """(대상, 텍스트, 저장 형식)"""
        p = _target(path)
        try:
            return p, *decode(p.read_bytes(), ws.encodings.get(p, ""))
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError) as e:
            raise not_found(ws, path) from e
        except NotTextError as e:
            raise ToolException(f"{path}: {e}. 이 도구로 수정할 수 없다.") from e

    def _write(p: Path, path: str, before: str, after: str, fmt: TextFormat, whole: bool = False) -> None:
        """whole: all of the text comes from the agent."""
        _refuse_marks(before, after)
        known = seen and (whole or seen.current(p))
        try:
            write_atomic(p, encode(after, fmt))
        except UnicodeEncodeError as e:
            raise ToolException(f"{path} 는 {fmt.encoding} 인코딩이라 {after[e.start:e.end]!r} 를 저장할 수 없다 (무변경). "
                                f"그 문자를 쓰지 않거나, 사용자가 원하면 파일을 UTF-8 로 바꾸는 작업을 따로 하라.") from e
        if known:
            seen.note(p)

    @tool
    def write_file(path: str, content: str) -> str:
        """파일을 생성하거나 전체를 content 로 덮어쓴다(원자적). path 는 루트 기준 상대경로다. 확인용 임시 파일은 `/tmp/…` 에 쓴다.

        기존 파일의 인코딩·줄바꿈 형식은 유지된다. 일부만 바꿀 때는 edit_file 을 써라.
        """
        p, before, fmt, existed = _target(path), "", TextFormat(), False
        if p.is_file():
            existed = True
            if seen and p.stat().st_size and not (current := seen.current(p)):
                if current is None:
                    missing = f" 아직 보지 않은 줄: {lines}." if (lines := seen.not_shown(p)) else ""
                    raise ToolException(f"{path} 는 이미 있는 파일인데 네가 그 내용을 모두 본 기록이 없다 (무변경).{missing} "
                                        "먼저 read_file 로 모든 줄을 보고(길면 offset 으로 이어서), 그래도 전체를 바꿀 것이면 다시 write_file 하라. 일부만 바꿀 것이면 edit_file 을 써라.")
                raise ToolException(f"{path} 는 네가 마지막으로 본 뒤에 바뀌었다 (무변경). "
                                    "사용자나 다른 프로그램이 고쳤을 수 있으니 read_file 로 모든 줄을 다시 보고, 그 변경을 살려서 써라.")
            try:
                before, fmt = decode(p.read_bytes(), ws.encodings.get(p, ""))
            except NotTextError:
                pass
        _write(p, path, before, content, fmt, whole=True)
        return f"{'덮어씀' if existed else '생성함'}: {path} ({len(content)} chars, {len(content.splitlines())} lines)"

    @tool(response_format="content_and_artifact")
    def edit_file(path: str, old: str, new: str, replace_all: bool = False) -> tuple[str, str]:
        """파일에서 old 를 new 로 바꾼다(부분 수정, 원자적).

        기본은 old 가 파일에 **정확히 1회** 나타나야 한다. replace_all=True 면 모든 일치를 바꾼다.
        실패 시 근접 후보나 각 일치 위치를 안내하니 그 정보로 다시 시도하라.
        """
        p, text, fmt = _read(path)
        if not old:
            raise ToolException("old 가 비어 있다. 새 파일은 write_file 로 만들고, 삽입은 앞뒤 줄을 old 에 넣어라.")
        if old == new:
            raise ToolException(f"old 와 new 가 같다. {path} 는 바뀌지 않았다.")
        count = text.count(old)
        if count == 0 and (really := _same_but_line_ends(text, old)):
            old, new, count = really, new.replace("\r\n", "\n").replace("\n", "\r\n" if "\r\n" in really else "\n"), 1
        if count == 0:
            _refuse_marks(text, old)
            raise ToolException(_no_match_help(text, old, path))
        if count > 1 and not replace_all:
            raise ToolException(_multi_match_help(text, old, path))
        new_text = text.replace(old, new) if replace_all else text.replace(old, new, 1)
        _write(p, path, text, new_text, fmt)
        where = f", {count}곳" if count > 1 else f":{text[:text.find(old)].count("\n") + 1}"
        return _changed(f"수정함: {path}{where}", old, new)

    @tool(response_format="content_and_artifact")
    def multi_edit(path: str, edits: list) -> tuple[str, str]:
        """한 파일에 여러 수정을 한 콜로 적용한다(원자적, 전부 성공해야 반영).

        edits: [{"old": ..., "new": ...}, ...]. 순서대로 적용하며 각 old 는 그 시점 텍스트에서
        정확히 1회 일치해야 한다. 하나라도 실패하면 **전부 롤백**(부분 적용 없음).
        """
        p, text, fmt = _read(path)
        if not isinstance(edits, list) or not edits:
            raise ToolException("edits 는 비어있지 않은 [{old, new}] 리스트여야 한다.")
        work = text
        for i, e in enumerate(edits):
            if not isinstance(e, dict) or not e.get("old") or "new" not in e:
                raise ToolException(f"edits[{i}] 는 비어 있지 않은 old 와 new 를 가진 {{old, new}} 형태여야 한다 (롤백, 무변경).")
            c = work.count(e["old"])
            if c != 1:
                why = "를 찾지 못함" if c == 0 else f"가 {c}회 일치(유일해야 함)"
                raise ToolException(f"edits[{i}] 의 old {why} (롤백, 무변경). read_file 로 확인하라.")
            work = work.replace(e["old"], e["new"], 1)
        _write(p, path, text, work, fmt)
        return _changed(f"수정함: {path}, {len(edits)}건", text, work)

    @tool(response_format="content_and_artifact")
    def patch_file(path: str, start_line: int, end_line: int, replacement: str, expected_head: str) -> tuple[str, str]:
        """파일의 [start_line, end_line] 줄 범위를 replacement 로 교체한다(1-기반, end 포함, 원자적).

        줄번호는 read_file 이 붙여준 번호를 그대로 쓴다. 앞의 수정으로 줄 수가 달라지면 그 아래 번호는 밀린다.
        - 삭제: replacement="" (범위 제거).
        - 삽입: start_line = end_line + 1 (end 다음 앞 삽입). 파일 끝 삽입은 start=총줄수+1, end=총줄수.
          빈 파일은 start=1, end=0.
        - expected_head: 지금 start_line 에 있는 줄(삽입이면 그 자리에서 밀려날 줄, 파일 끝이면 ""). 파일의 줄이
          이와 다르면 변경하지 않고 실제 줄을 돌려준다.
        """
        p, text, fmt = _read(path)
        lines = text.splitlines()
        total = len(lines)
        is_insert = start_line == end_line + 1
        if is_insert:
            if not (1 <= start_line <= total + 1):
                raise ToolException(f"삽입 위치 start_line={start_line} 범위 밖(1..{total + 1}).")
        elif not (1 <= start_line <= end_line <= total):
            raise ToolException(f"잘못된 범위 start={start_line} end={end_line} (파일 {total}줄; 1<=start<=end<=총줄수, 삽입은 start=end+1).")
        head = expected_head.splitlines() or [""]       # models give one line or the first few

        def fits(at: int) -> bool:
            here = lines[at - 1:at - 1 + len(head)]
            return len(here) == len(head) and all(map(_same_line, head, here))

        if start_line <= total and not fits(start_line):        # behind the last line nothing can be overwritten
            now = [at for at in range(1, total + 1) if fits(at)]
            raise ToolException(f"앵커 불일치: {path}:{start_line} 이 expected_head 와 다르다. "
                                f"파일이 밀렸을 수 있다(드리프트).\n  기대: {expected_head.rstrip(chr(10))}\n"
                                f"  실제: {as_shown(lines[start_line - 1])}\n"
                                + (f"기대한 줄은 지금 {now[0]}번째 줄에 있다. start_line 과 end_line 을 그만큼 옮겨 다시 호출하라." if len(now) == 1 else "read_file 로 현재 줄번호를 다시 확인하라."))
        new_text = _apply_patch(text, start_line, end_line, replacement)
        _write(p, path, text, new_text, fmt)
        return _changed(f"패치함: {path}, {start_line}-{end_line}줄", text, new_text)

    @tool
    def delete_path(path: str) -> str:
        """파일 또는 디렉토리를 삭제한다. 링크는 링크만 지운다. 워크스페이스 루트와 .git, .koda 는 지울 수 없다."""
        named = ws.place(path)
        # Only the folder it lies in is resolved. Resolving the name itself would delete what a link points to and leave the link.
        p = _target(path) if named.name in ("", "..") or named == ws.root else _guarded(ws.resolve(str(named.parent)) / named.name, path)
        if p == ws.root:
            raise ToolException("워크스페이스 루트는 지울 수 없다")
        if p.is_symlink():
            p.unlink()
            return f"링크를 지움: {path} (가리키던 대상은 그대로다)"
        if not p.exists():
            return f"없음: {path}"
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink()
        return f"삭제함: {path}"

    return [write_file, edit_file, multi_edit, patch_file, delete_path]
