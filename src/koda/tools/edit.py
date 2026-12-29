from __future__ import annotations

import difflib
import re
import shutil
from pathlib import Path
from typing import NamedTuple

from langchain_core.tools import ToolException, tool
from pydantic import validate_call

from ..credentials import MASK, redact
from ..diffs import counts, unified
from ..notes import AGREED
from ..prompts import section
from ..textfile import STRAY_MARK, NotTextError, TextFormat, decode, encode, write_atomic
from ..toolnames import EDIT_TOOLS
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
    near = "\n".join(f"  {i}| {ln}" for r, i, ln in scored[:3] if r > 0.5)
    return "\n".join([section("files", "no_match", path=path), *[section("files", "near", lines=near)] * bool(near)])


def _multi_match_help(text: str, old: str, path: str) -> str:
    """old 다중 일치 시 각 위치(줄번호)와 대안(더 긴 문맥/replace_all)을 제시."""
    starts, idx = [], text.find(old)
    while idx != -1 and len(starts) < 5:
        starts.append(text.count("\n", 0, idx) + 1)
        idx = text.find(old, idx + 1)
    total = text.count(old)
    locs = ", ".join(map(str, starts)) + (" 등" if total > 5 else "")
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


def _without_places(diff: str) -> str:
    """Lines above it can have come or gone, and it is the same change."""
    return re.sub(r"^@@ .*$", "@@", diff, flags=re.M)


class Plan(NamedTuple):
    """An edit that can be made as things are now."""

    file: Path
    path: str           # as the agent has named it
    said: str           # for the agent, who has written the change itself
    diff: str           # for the person
    data: bytes         # of the file afterwards
    whole: bool = False         # all of the text comes from the agent, so it has seen all of it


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

    def _read(self, path: str) -> tuple[Path, str, TextFormat]:
        """(대상, 텍스트, 저장 형식)"""
        p = self.target(path)
        try:
            return p, *decode(p.read_bytes(), self._ws.encodings.get(p, ""))
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError) as e:
            raise not_found(self._ws, path) from e
        except NotTextError as e:
            raise ToolException(section("files", "no_text_to_change", path=path, why=e)) from e

    @staticmethod
    def _plan(p: Path, path: str, said: str, before: str, after: str, fmt: TextFormat, whole: bool = False) -> Plan:
        _refuse_marks(before, after)
        try:
            data = encode(after, fmt)
        except UnicodeEncodeError as e:
            raise ToolException(section("files", "encoding", path=path, encoding=fmt.encoding, letters=repr(after[e.start:e.end]))) from e
        diff = unified(before, after)
        return Plan(p, path, said if whole else "{} (+{}/-{})".format(said, *counts(diff)), diff, data, whole)

    def make(self, plan: Plan) -> tuple[str, str]:
        if (agreed := AGREED.get()) is not None and _without_places(agreed) != _without_places(plan.diff):
            raise ToolException(section("files", "changed_while_asked", path=plan.path))
        known = self._seen and (plan.whole or self._seen.current(plan.file))
        write_atomic(plan.file, plan.data)
        if known:
            self._seen.note(plan.file)
        return plan.said, plan.diff

    def write_file(self, path: str, content: str) -> Plan:
        p, before, fmt, existed = self.target(path), "", TextFormat(), False
        if p.is_file():
            existed = True
            if self._seen and p.stat().st_size and not (current := self._seen.current(p)):
                if current is None:
                    missing = " " + section("files", "lines_not_seen", lines=lines) if (lines := self._seen.not_shown(p)) else ""
                    raise ToolException(section("files", "not_seen", path=path, missing=missing))
                raise ToolException(section("files", "changed_since", path=path))
            try:
                before, fmt = decode(p.read_bytes(), self._ws.encodings.get(p, ""))
            except NotTextError:
                pass
        said = f"{'덮어씀' if existed else '생성함'}: {path} ({len(content)} chars, {len(content.splitlines())} lines)"
        return self._plan(p, path, said, before, content, fmt, whole=True)

    def edit_file(self, path: str, old: str, new: str, replace_all: bool = False) -> Plan:
        p, text, fmt = self._read(path)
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
        where = f", {count}곳" if count > 1 else f":{text[:text.find(old)].count("\n") + 1}"
        return self._plan(p, path, f"수정함: {path}{where}", text, new_text, fmt)

    def multi_edit(self, path: str, edits: list) -> Plan:
        p, text, fmt = self._read(path)
        if not isinstance(edits, list) or not edits:
            raise ToolException(section("files", "edits_empty"))
        work = text
        for i, e in enumerate(edits):
            if not isinstance(e, dict) or not e.get("old") or "new" not in e:
                raise ToolException(section("files", "edits_shape", i=i))
            c = work.count(e["old"])
            if c != 1:
                raise ToolException(section("files", "edits_matches", i=i, total=c) if c else section("files", "edits_no_match", i=i))
            work = work.replace(e["old"], e["new"], 1)
        return self._plan(p, path, f"수정함: {path}, {len(edits)}건", text, work, fmt)

    def patch_file(self, path: str, start_line: int, end_line: int, replacement: str, expected_head: str) -> Plan:
        p, text, fmt = self._read(path)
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
            raise ToolException(section("files", "patch_anchor", path=path, start=start_line, wanted=expected_head.rstrip("\n"), really=as_shown(lines[start_line - 1]), advice=advice))
        return self._plan(p, path, f"패치함: {path}, {start_line}-{end_line}줄", text, _apply_patch(text, start_line, end_line, replacement), fmt)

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
    """워크스페이스에 바인딩된 파일 변경 도구 목록 (위험). seen: see Editor."""
    editor = Editor(ws, seen)

    @tool(response_format="content_and_artifact")
    def write_file(path: str, content: str) -> tuple[str, str]:
        """파일을 생성하거나 전체를 content 로 덮어쓴다(원자적). path 는 루트 기준 상대경로다. 확인용 임시 파일은 `/tmp/…` 에 쓴다.

        기존 파일의 인코딩·줄바꿈 형식은 유지된다. 일부만 바꿀 때는 edit_file 을 써라.
        """
        return editor.make(editor.write_file(path, content))

    @tool(response_format="content_and_artifact")
    def edit_file(path: str, old: str, new: str, replace_all: bool = False) -> tuple[str, str]:
        """파일에서 old 를 new 로 바꾼다(부분 수정, 원자적).

        기본은 old 가 파일에 **정확히 1회** 나타나야 한다. replace_all=True 면 모든 일치를 바꾼다.
        실패 시 근접 후보나 각 일치 위치를 안내하니 그 정보로 다시 시도하라.
        """
        return editor.make(editor.edit_file(path, old, new, replace_all))

    @tool(response_format="content_and_artifact")
    def multi_edit(path: str, edits: list) -> tuple[str, str]:
        """한 파일에 여러 수정을 한 콜로 적용한다(원자적, 전부 성공해야 반영).

        edits: [{"old": ..., "new": ...}, ...]. 순서대로 적용하며 각 old 는 그 시점 텍스트에서
        정확히 1회 일치해야 한다. 하나라도 실패하면 **전부 롤백**(부분 적용 없음).
        """
        return editor.make(editor.multi_edit(path, edits))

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
        return editor.make(editor.patch_file(path, start_line, end_line, replacement, expected_head))

    @tool
    def delete_path(path: str) -> str:
        """파일 또는 디렉토리를 삭제한다. 링크는 링크만 지운다. 워크스페이스 루트와 .git, .koda 는 지울 수 없다."""
        named = ws.place(path)
        # Only the folder it lies in is resolved. Resolving the name itself would delete what a link points to and leave the link.
        p = editor.target(path) if named.name in ("", "..") or named == ws.root else editor.guarded(ws.resolve(str(named.parent)) / named.name, path)
        if p == ws.root:
            raise ToolException(section("files", "root"))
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
