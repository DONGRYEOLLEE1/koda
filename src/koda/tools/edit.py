from __future__ import annotations

import ast
import difflib
import json
import re
import shutil
import tomllib
import warnings
from pathlib import Path

from langchain_core.tools import tool

from ..artifacts import MASK, redact
from ..textfile import STRAY_MARK, NotTextError, TextFormat, decode, encode, write_atomic
from ..workspace import Workspace
from .filesystem import CUT_MARK, MAX_LINE_CHARS, as_shown, not_found_help
from .sandbox import find_file

# 승인이 필요한 위험 도구 이름
DANGEROUS_TOOLS = {
    "write_file", "edit_file", "multi_edit", "patch_file",
    "create_dir", "delete_path",
}

# What koda shows in place of something else. The file does not have it.
MARKS = {MASK: "비밀값을 가린 표시", CUT_MARK: "긴 줄의 뒷부분을 줄인 표시", STRAY_MARK: "UTF-8 이 아닌 글자를 대신한 표시"}


def _apply_patch(text: str, start: int, end: int, replacement: str) -> str:
    """[start, end](1-기반,inclusive) 줄을 replacement 로 교체한다. 삭제=replacement="", 삽입=start==end+1. 개행 스타일과 EOF 개행 유무를 보존한다."""
    def _nl_of(s: str) -> str | None:
        return "\r\n" if s.endswith("\r\n") else ("\n" if s.endswith("\n") else None)

    lines = text.splitlines(keepends=True)
    total = len(lines)
    before, after = lines[:start - 1], lines[end:]
    orig_final_nl = (not text) or text.endswith("\n")
    # 개행 스타일: 교체/삭제는 교체 대상 첫 줄, 삽입은 앞 줄(없으면 뒤 줄)에서, 없으면 전체 우세로.
    if start <= end and start - 1 < total:
        span_nl = _nl_of(lines[start - 1])
    elif before:
        span_nl = _nl_of(before[-1])
    elif after:
        span_nl = _nl_of(after[0])
    else:
        span_nl = None
    nl = span_nl or ("\r\n" if "\r\n" in text else "\n")
    block = [] if replacement == "" else [ln + nl for ln in replacement.splitlines()]
    # 뒤에 내용이 오는데 앞 줄이 개행으로 안 끝나면(무-EOF 마지막 줄) 개행을 붙여 줄 병합을 막는다
    if before and (block or after) and _nl_of(before[-1]) is None:
        before = before[:-1] + [before[-1] + nl]
    result = "".join(before + block + after)
    # 원본이 EOF 개행이 없었으면 결과의 마지막 개행을 떼어 그 상태를 보존한다
    if result and not orig_final_nl and _nl_of(result):
        result = result[: -len(_nl_of(result))]
    return result


def _first_match_line(text: str, sub: str) -> int:
    return text.count("\n", 0, text.find(sub)) + 1


def _no_match_help(text: str, old: str, path: str) -> str:
    """The nearest real lines when old does not match, or a local model tries again without end over a blank."""
    if mark := next((m for m in MARKS if m in old and m not in text), ""):
        return f"실패: old 에 든 {mark} 는 koda 가 {MARKS[mark]}라 {path} 에는 없는 글자다. 그 부분이 없는 줄만 old 로 잡거나, patch_file 에 줄번호를 주어라."
    lines = text.splitlines()
    needle = next((ln for ln in old.splitlines() if ln.strip()), old).strip()
    scored = sorted(
        ((difflib.SequenceMatcher(None, needle, ln.strip()).ratio(), i, ln)
         for i, ln in enumerate(lines, 1)),
        key=lambda t: t[0], reverse=True,
    )
    cand = "\n".join(f"  {i}| {ln}" for r, i, ln in scored[:3] if r > 0.5)
    hint = f"\n가장 비슷한 줄:\n{cand}" if cand else ""
    return (f"실패: old 를 {path} 에서 찾지 못했다. old 는 공백·개행까지 정확히 일치해야 한다 — "
            f"read_file 로 대상 줄을 확인해 그대로 복사하라.{hint}")


def _multi_match_help(text: str, old: str, path: str) -> str:
    """old 다중 일치 시 각 위치(줄번호)와 대안(더 긴 문맥/replace_all)을 제시."""
    starts, idx = [], text.find(old)
    while idx != -1 and len(starts) < 5:
        starts.append(text.count("\n", 0, idx) + 1)
        idx = text.find(old, idx + 1)
    total = text.count(old)
    locs = ", ".join(map(str, starts)) + (" 등" if total > 5 else "")
    return (f"실패: old 가 {path} 에서 {total}회 일치한다(기본은 유일해야 함). 시작 줄: {locs}. "
            f"더 긴 문맥으로 유일하게 만들거나 replace_all=true 를 써라.")


_DIFF_MAX_LINES = 40


def _diff_block(before: str, after: str) -> tuple[str, int, int]:
    """편집 전/후를 (unified diff 훅, 추가줄 수, 삭제줄 수)로. 수치는 절단 전 전체 기준이라 요약이 실제와 일치한다. splitlines()로 CRLF 를 diff 에 안 싣고(TUI 렌더 보호), 파일헤더(---/+++)는 요약줄에 경로가 있어 제거한다."""
    d = list(difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=3))[2:]
    add = sum(1 for ln in d if ln.startswith("+"))
    rem = sum(1 for ln in d if ln.startswith("-"))
    if len(d) > _DIFF_MAX_LINES:
        d = d[:_DIFF_MAX_LINES] + [f"… ({len(d) - _DIFF_MAX_LINES}줄 더)"]
    return "\n".join(d), add, rem


def _edit_success(path: str, orig: str, old: str, new: str, n: int) -> str:
    tag = f"replace_all {n}회" if n != 1 else f"replace 1회 ({_first_match_line(orig, old)}번째 줄)"
    hunk, add, rem = _diff_block(old, new)
    summary = f"수정함: {path} ({tag}, +{add}/-{rem})"
    return f"{summary}\n{hunk}" if hunk else summary


def _patch_success(path: str, text: str, new_text: str, start: int, end: int, replacement: str) -> str:
    """패치 전/후를 unified diff(줄번호 포함)로 보여준다."""
    kind = "삭제" if replacement == "" else ("삽입" if start == end + 1 else "교체")
    n_repl = 0 if replacement == "" else len(replacement.splitlines())
    hunk, add, rem = _diff_block(text, new_text)
    summary = f"패치함: {path} ({kind} {start}-{end} → {n_repl}줄, +{add}/-{rem})"
    return f"{summary}\n{hunk}" if hunk else summary


def _kept(result: str, fmt: TextFormat) -> str:
    """The first line of a result, with word that an unusual format has survived."""
    line, end, rest = result.partition("\n")
    return f"{line} · 형식 유지({fmt}){end}{rest}" if str(fmt) else result


def _mark_error(path: str, before: str, after: str) -> str:
    """Refuse to write one of koda's own marks: the file would hold it in place of what is really there."""
    mark = next((m for m in MARKS if after.count(m) > before.count(m)), "")
    if not mark:
        return ""
    return (f"실패: {path} 에 {mark} 를 쓰려고 했다. 이것은 koda 가 {MARKS[mark]}이지 파일의 실제 내용이 아니다. "
            f"그 줄은 건드리지 말고 더 좁은 범위만 수정하라. 그런 줄을 다른 파일로 옮길 때는 원래 줄을 지우기 전에 셸 명령으로 옮겨라(예: `sed -n '5,9p' a.yml >> b.yml`)."
            + (" 이 글자 자체가 필요하면 이스케이프(\\ufffd)로 적어라." if mark == STRAY_MARK else ""))


def _same_line(wanted: str, line: str) -> bool:
    """Whether the model means this line. It knows what read_file shows: a secret masked, a stray byte replaced, a long line cut."""
    return wanted.rstrip() in (line.rstrip(), redact(as_shown(line))[0].rstrip()) or (len(line) > MAX_LINE_CHARS and bool(wanted.strip()) and line.startswith(wanted))


def _parse_error(path: str, text: str) -> str:
    kind = Path(path).suffix.lower()
    try:
        if kind in (".py", ".pyi"):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                ast.parse(text)
        elif kind == ".json":
            json.loads(text)
        elif kind == ".toml":
            tomllib.loads(text)
    except (SyntaxError, ValueError, RecursionError) as e:
        return f"{type(e).__name__}: {e}"
    return ""


def _broke_syntax(path: str, before: str, after: str) -> str:
    """A note when this change made a file unparsable. A file that did not parse before is left without comment."""
    error = _parse_error(path, after)
    if not error or (before.strip() and _parse_error(path, before)):
        return ""
    return f"\n(koda: 이 수정으로 {path} 가 파싱되지 않는다. {error}. 이어서 고쳐라)"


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
            raise PermissionError(f"'{path}' 는 git 저장소 내부라 수정하지 않는다")
        if parts[:1] == [".koda"]:
            raise PermissionError(f"'{path}' 는 koda 의 세션과 되돌리기 기록이 있는 곳이라 수정하지 않는다")
        return p

    def _target(path: str) -> Path:
        """Resolved path of something the model may change."""
        return _guarded(find_file(ws, path), path)

    def _read(path: str) -> tuple[Path, str, TextFormat, str]:
        """(대상, 텍스트, 저장 형식, 오류). 오류가 있으면 그대로 모델에 돌려준다."""
        p = _target(path)
        try:
            text, fmt = decode(p.read_bytes())
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            return p, "", TextFormat(), not_found_help(ws, path)
        except NotTextError as e:
            return p, "", TextFormat(), f"오류: {path}: {e}. 이 도구로 수정할 수 없다."
        return p, text, fmt, ""

    def _write(p: Path, path: str, before: str, after: str, fmt: TextFormat, whole: bool = False) -> str:
        """저장하고 빈 문자열, 저장할 수 없으면 오류 문자열. whole: all of the text comes from the agent."""
        if err := _mark_error(path, before, after):
            return err
        known = seen and (whole or seen.current(p))
        try:
            write_atomic(p, encode(after, fmt))
        except UnicodeEncodeError as e:
            return (f"실패: {path} 는 {fmt.encoding} 인코딩이라 {after[e.start:e.end]!r} 를 저장할 수 없다 (무변경). "
                    f"그 문자를 쓰지 않거나, 사용자가 원하면 파일을 UTF-8 로 바꾸는 작업을 따로 하라.")
        if known:
            seen.note(p)
        return ""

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
                    return f"실패: {path} 는 이미 있는 파일인데 네가 그 내용을 끝까지 본 기록이 없다 (무변경). 먼저 read_file 로 마지막 줄까지 보고(길면 offset 으로 이어서), 그래도 전체를 바꿀 것이면 다시 write_file 하라."
                return f"실패: {path} 는 네가 마지막으로 본 뒤에 바뀌었다 (무변경). 사용자나 다른 프로그램이 고쳤을 수 있으니 read_file 로 마지막 줄까지 다시 보고, 그 변경을 살려서 써라."
            try:
                before, fmt = decode(p.read_bytes())
            except NotTextError:
                pass
        if err := _write(p, path, before, content, fmt, whole=True):
            return err
        return _kept(f"{'덮어씀' if existed else '생성함'}: {path} ({len(content)} chars, {len(content.splitlines())} lines)", fmt) + _broke_syntax(path, before, content)

    @tool
    def edit_file(path: str, old: str, new: str, replace_all: bool = False) -> str:
        """파일에서 old 를 new 로 바꾼다(부분 수정, 원자적).

        기본은 old 가 파일에 **정확히 1회** 나타나야 한다. replace_all=True 면 모든 일치를 바꾼다.
        실패 시 근접 후보나 각 일치 위치를 안내하니 그 정보로 다시 시도하라.
        """
        p, text, fmt, err = _read(path)
        if err:
            return err
        if not old:
            return "실패: old 가 비어 있다. 새 파일은 write_file 로 만들고, 삽입은 앞뒤 줄을 old 에 넣어라."
        if old == new:
            return f"실패: old 와 new 가 같다. {path} 는 바뀌지 않았다."
        count = text.count(old)
        if count == 0 and (really := _same_but_line_ends(text, old)):
            old, new, count = really, new.replace("\r\n", "\n").replace("\n", "\r\n" if "\r\n" in really else "\n"), 1
        if count == 0:
            if len(new) >= 20 and new in text:
                return f"실패: old 는 없고 new 가 이미 {path} 에 있다. 이 수정은 앞에서 적용된 것으로 보인다 (무변경)."
            return _no_match_help(text, old, path)
        if count > 1 and not replace_all:
            return _multi_match_help(text, old, path)
        new_text = text.replace(old, new) if replace_all else text.replace(old, new, 1)
        if err := _write(p, path, text, new_text, fmt):
            return err
        return _kept(_edit_success(path, text, old, new, count if replace_all else 1), fmt) + _broke_syntax(path, text, new_text)

    @tool
    def multi_edit(path: str, edits: list) -> str:
        """한 파일에 여러 수정을 한 콜로 적용한다(원자적, 전부 성공해야 반영).

        edits: [{"old": ..., "new": ...}, ...]. 순서대로 적용하며 각 old 는 그 시점 텍스트에서
        정확히 1회 일치해야 한다. 하나라도 실패하면 **전부 롤백**(부분 적용 없음).
        """
        p, text, fmt, err = _read(path)
        if err:
            return err
        if not isinstance(edits, list) or not edits:
            return "실패: edits 는 비어있지 않은 [{old, new}] 리스트여야 한다."
        work = text
        for i, e in enumerate(edits):
            if not isinstance(e, dict) or not e.get("old") or "new" not in e:
                return f"실패: edits[{i}] 는 비어 있지 않은 old 와 new 를 가진 {{old, new}} 형태여야 한다 (롤백, 무변경)."
            c = work.count(e["old"])
            if c != 1:
                why = "를 찾지 못함" if c == 0 else f"가 {c}회 일치(유일해야 함)"
                return f"실패: edits[{i}] 의 old {why} (롤백, 무변경). read_file 로 확인하라."
            work = work.replace(e["old"], e["new"], 1)
        if err := _write(p, path, text, work, fmt):
            return err
        hunk, add, rem = _diff_block(text, work)
        summary = f"수정함: {path} (multi_edit {len(edits)}건 적용, +{add}/-{rem})"
        return _kept(f"{summary}\n{hunk}" if hunk else summary, fmt) + _broke_syntax(path, text, work)

    @tool
    def patch_file(path: str, start_line: int, end_line: int, replacement: str, expected_head: str) -> str:
        """파일의 [start_line, end_line] 줄 범위를 replacement 로 교체한다(1-기반, end 포함, 원자적).

        줄번호는 read_file 이 붙여준 번호를 그대로 쓴다. 앞의 수정으로 줄 수가 달라지면 그 아래 번호는 밀린다.
        - 삭제: replacement="" (범위 제거).
        - 삽입: start_line = end_line + 1 (end 다음 앞 삽입). 파일 끝 삽입은 start=총줄수+1, end=총줄수.
          빈 파일은 start=1, end=0.
        - expected_head: 지금 start_line 에 있는 줄(삽입이면 그 자리에서 밀려날 줄, 파일 끝이면 ""). 파일의 줄이
          이와 다르면 변경하지 않고 실제 줄을 돌려준다.
        """
        p, text, fmt, err = _read(path)
        if err:
            return err
        lines = text.splitlines()
        total = len(lines)
        is_insert = start_line == end_line + 1
        if is_insert:
            if not (1 <= start_line <= total + 1):
                return f"실패: 삽입 위치 start_line={start_line} 범위 밖(1..{total + 1})."
        elif not (1 <= start_line <= end_line <= total):
            return (f"실패: 잘못된 범위 start={start_line} end={end_line} "
                    f"(파일 {total}줄; 1<=start<=end<=총줄수, 삽입은 start=end+1).")
        head = expected_head.splitlines() or [""]       # models give one line or the first few

        def fits(at: int) -> bool:
            here = lines[at - 1:at - 1 + len(head)]
            return len(here) == len(head) and all(map(_same_line, head, here))

        if start_line <= total and not fits(start_line):        # behind the last line nothing can be overwritten
            now = [at for at in range(1, total + 1) if fits(at)]
            return (f"실패(앵커 불일치): {path}:{start_line} 이 expected_head 와 다르다. "
                    f"파일이 밀렸을 수 있다(드리프트).\n  기대: {expected_head.rstrip(chr(10))}\n"
                    f"  실제: {as_shown(lines[start_line - 1])}\n"
                    + (f"기대한 줄은 지금 {now[0]}번째 줄에 있다. start_line 과 end_line 을 그만큼 옮겨 다시 호출하라." if len(now) == 1 else "read_file 로 현재 줄번호를 다시 확인하라."))
        new_text = _apply_patch(text, start_line, end_line, replacement)
        if err := _write(p, path, text, new_text, fmt):
            return err
        return _kept(_patch_success(path, text, new_text, start_line, end_line, replacement), fmt) + _broke_syntax(path, text, new_text)

    @tool
    def create_dir(path: str) -> str:
        """디렉토리를 생성한다(부모 포함)."""
        _target(path).mkdir(parents=True, exist_ok=True)
        return f"디렉토리 생성: {path}"

    @tool
    def delete_path(path: str) -> str:
        """파일 또는 디렉토리를 삭제한다(되돌릴 수 없음). 링크는 링크만 지운다. 워크스페이스 루트와 .git, .koda 는 지울 수 없다."""
        named = ws.place(path)
        # Only the folder it lies in is resolved. Resolving the name itself would delete what a link points to and leave the link.
        p = _target(path) if named.name in ("", "..") or named == ws.root else _guarded(ws.resolve(str(named.parent)) / named.name, path)
        if p == ws.root:
            raise PermissionError("워크스페이스 루트는 지울 수 없다")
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

    return [write_file, edit_file, multi_edit, patch_file, create_dir, delete_path]
