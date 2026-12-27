from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from koda.agent.toollog import ToolLog, _brief
from koda.files import content_id

RENDER_OK = ("렌더 완료 · .koda/renders/before.png · 1280x800 · 콘솔 에러 0건 · 외부 차단 0건\n"
             "파일: file:///ws/.koda/renders/before.png\nDOM 요소 12개 · .koda/renders/before.dom.json")
DIFF_EQUAL = "동등 · DOM 비교 · 요소 12/12 일치 · 이동 0 · 글자 변경 0 (허용 2px)"
DIFF_CHANGED = ("차이 2건 · DOM 비교 · 누락 1 · 추가 0 · 글자 변경 1 · 이동 0 (허용 2px)\n"
                '누락: d4 BUTTON "받기" [700,600,820,660]\n글자 변경: d2 "오늘의 추천" → "오늘 추천"')
BEFORE, AFTER = ".koda/renders/before.png", ".koda/renders/after.png"


def _run(log: ToolLog, name: str, args: dict, output: str, run_id: str) -> None:
    log.on_tool_start({"name": name}, "", run_id=run_id, inputs=args)
    log.on_tool_end(output, run_id=run_id)


def _screen_block(log: ToolLog) -> list[str]:
    ev = log.evidence()
    return ev[ev.index("[화면 증거]"):].splitlines()


def test_result_of_a_server_s_tool_is_its_words():
    log = ToolLog()
    log.on_tool_start({"name": "lookup"}, "", run_id=1, inputs={"q": "x"})
    log.on_tool_end(SimpleNamespace(content=[{"type": "text", "text": "세 건 찾음"}, {"type": "image", "data": "x"}]), run_id=1)
    assert log.calls[0][3] == "세 건 찾음"


def test_brief_reads_target_name_and_before_after():
    assert _brief("parse_screen", {"path": "shots/bug.png", "focus": ""}) == "shots/bug.png"
    assert _brief("render_page", {"target": "site/index.html", "name": "before"}) == "site/index.html → before"
    assert _brief("render_page", {"target": "http://localhost:5173", "name": ""}) == "http://localhost:5173"
    assert _brief("screen_diff", {"before": BEFORE, "after": AFTER, "tolerance": 0}) == f"{BEFORE} vs {AFTER}"
    assert _brief("search_text", {"query": "받기"}) == "받기"
    assert _brief("explore", {"question": "어디?"}) == "어디?"
    assert _brief("some_tool", {"name": "x"}) == ""      # a name alone is not a target
    assert _brief("read_file", None) == ""


def test_error_output_is_recorded_as_failure_for_every_tool():
    log = ToolLog()
    _run(log, "render_page", {"target": "site/index.html"},
         "오류: playwright 가 설치되어 있지 않다. uv sync --extra tui --extra visual 뒤 .venv/bin/python -m playwright install chromium 을 실행하라", "r1")
    _run(log, "edit_file", {"path": "a.py"}, "오류: old 가 파일에 없다", "r2")
    _run(log, "run_command", {"command": "pytest -q"}, "exit_code=1\nstdout:\n1 failed", "r3")
    assert [c[2] for c in log.calls] == [False, False, True]      # a non-zero exit code is not an 오류: output
    ev = log.evidence()
    assert "- #1 render_page(site/index.html)\n  → 실패: 오류: playwright 가 설치되어 있지 않다" in ev
    assert "- #2 edit_file(a.py)\n  → 실패: 오류: old 가 파일에 없다" in ev
    assert "- #3 run_command(pytest -q)\n  → 성공: exit_code=1 · 1 failed" in ev
    assert log.screen_calls[0].ok is False
    assert "render_page 성공 0/실패 1 · parse_screen 성공 0/실패 0 · screen_diff 성공 0/실패 0" in ev


def test_ordinals_count_every_call_in_completion_order():
    log = ToolLog()
    _run(log, "read_file", {"path": "a.py"}, "x", "r1")
    log.on_tool_start({"name": "edit_file"}, "", run_id="r2", inputs={"path": "a.py"})
    log.on_tool_error(RuntimeError("boom"), run_id="r2")
    _run(log, "write_file", {"path": "b.py"}, "wrote", "r3")
    assert [c[2] for c in log.calls] == [True, False, True]
    assert log.first_edit_ordinal == 3          # the one that failed changed nothing
    ev = log.evidence()
    assert ev.startswith("- #1 read_file(a.py)\n  → 성공: x")
    assert "- #2 edit_file(a.py)\n  → 실패: RuntimeError: boom" in ev
    assert "- #3 write_file(b.py)\n  → 성공: wrote" in ev


def test_a_cancelled_call_stays_open():
    # Newer versions of langchain-core tell of a cancelled tool as of one that has failed, older ones say nothing.
    log = ToolLog()
    log.on_tool_start({"name": "run_command"}, "", run_id="r1", inputs={"command": "make deploy"})
    log.on_tool_error(asyncio.CancelledError(), run_id="r1")
    assert log.calls == [] and "도중에 멈춘 호출" in log.digest() and "make deploy" in log.digest()


def test_screen_evidence_block_is_always_appended():
    log = ToolLog()
    assert log.evidence() == ("(없음: 이 턴에서 실행된 도구가 하나도 없다)\n\n"
                              "[화면 증거]\n(없음: 이 턴에서 화면 도구 호출이 없다)")
    _run(log, "edit_file", {"path": "a.py"}, "ok", "r1")
    ev = log.evidence()
    assert "- #1 edit_file(a.py)" in ev
    assert ev.endswith("\n\n[화면 증거]\n(없음: 이 턴에서 화면 도구 호출이 없다)")


def test_screen_evidence_with_baseline_before_first_edit():
    log = ToolLog()
    _run(log, "render_page", {"target": "site/index.html", "name": "before"}, RENDER_OK, "r1")
    _run(log, "edit_file", {"path": "site/index.html"}, "ok", "r2")
    _run(log, "render_page", {"target": "site/index.html", "name": "after"}, RENDER_OK.replace("before", "after"), "r3")
    _run(log, "screen_diff", {"before": BEFORE, "after": AFTER}, DIFF_CHANGED, "r4")
    _run(log, "edit_file", {"path": "site/index.html"}, "ok", "r5")
    _run(log, "render_page", {"target": "site/index.html", "name": "after"}, RENDER_OK.replace("before", "after"), "r6")
    _run(log, "screen_diff", {"before": BEFORE, "after": AFTER}, DIFF_EQUAL, "r7")
    lines = _screen_block(log)
    assert lines[0] == "[화면 증거]"
    assert lines[1] == "render_page 성공 3/실패 0 · parse_screen 성공 0/실패 0 · screen_diff 성공 2/실패 0"
    assert lines[2] == "기준 렌더: 첫 편집(#2) 이전 render_page 호출 있음(#1)"
    assert lines[3] == ("#1 render_page(site/index.html → before) 성공: 렌더 완료 · .koda/renders/before.png"
                        " · 1280x800 · 콘솔 에러 0건 · 외부 차단 0건")
    assert lines[5] == f"#4 screen_diff({BEFORE} vs {AFTER}) 성공: {DIFF_CHANGED.splitlines()[0]}"
    assert [ln.split()[0] for ln in lines if ln.startswith("#")] == ["#1", "#3", "#4", "#6", "#7"]
    assert f"첫 screen_diff(#4): {DIFF_CHANGED.splitlines()[0]}" in lines
    assert "\n".join(lines).endswith(f"마지막 screen_diff(#7) 전문:\n{DIFF_EQUAL}")


def test_screen_evidence_marks_missing_baseline():
    log = ToolLog()
    _run(log, "edit_file", {"path": "site/index.html"}, "ok", "r1")
    _run(log, "render_page", {"target": "site/index.html", "name": "before"}, RENDER_OK, "r2")
    _run(log, "render_page", {"target": "site/index.html", "name": "after"}, RENDER_OK.replace("before", "after"), "r3")
    _run(log, "screen_diff", {"before": BEFORE, "after": AFTER}, DIFF_EQUAL, "r4")
    assert "기준 렌더: 첫 편집(#1) 이전 render_page 호출 없음(비교 기준으로 쓴 렌더가 첫 편집 뒤의 #2)" in _screen_block(log)

    failed = ToolLog()   # a render that returned 오류: is not a baseline either
    _run(failed, "render_page", {"target": "site/index.html", "name": "before"}, "오류: playwright 가 설치되어 있지 않다", "r1")
    _run(failed, "edit_file", {"path": "site/index.html"}, "ok", "r2")
    assert "기준 렌더: 첫 편집(#2) 이전 render_page 호출 없음" in _screen_block(failed)


def test_baseline_is_the_render_the_last_diff_compared():
    # A pre-edit render that is overwritten under the same name after the first edit is no baseline: the diff
    # compared the later files.
    log = ToolLog()
    _run(log, "render_page", {"target": "site/index.html", "name": "before"}, RENDER_OK, "r1")
    _run(log, "edit_file", {"path": "site/index.html"}, "ok", "r2")
    _run(log, "render_page", {"target": "site/index.html", "name": "before"}, RENDER_OK, "r3")
    _run(log, "edit_file", {"path": "site/index.html"}, "ok", "r4")
    _run(log, "render_page", {"target": "site/index.html", "name": "after"}, RENDER_OK.replace("before", "after"), "r5")
    _run(log, "screen_diff", {"before": BEFORE, "after": AFTER}, DIFF_EQUAL, "r6")
    assert "기준 렌더: 첫 편집(#2) 이전 render_page 호출 없음(비교 기준으로 쓴 렌더가 첫 편집 뒤의 #3)" in _screen_block(log)

    # A pre-edit render of another page does not stand in for the one the diff used.
    other = ToolLog()
    _run(other, "render_page", {"target": "site/other.html", "name": "o"}, RENDER_OK.replace("before", "o"), "r1")
    _run(other, "edit_file", {"path": "site/index.html"}, "ok", "r2")
    _run(other, "render_page", {"target": "site/index.html", "name": "before"}, RENDER_OK, "r3")
    _run(other, "render_page", {"target": "site/index.html", "name": "after"}, RENDER_OK.replace("before", "after"), "r4")
    _run(other, "screen_diff", {"before": BEFORE, "after": AFTER}, DIFF_EQUAL, "r5")
    assert "기준 렌더: 첫 편집(#2) 이전 render_page 호출 없음(비교 기준으로 쓴 렌더가 첫 편집 뒤의 #3)" in _screen_block(other)

    # The dom.json spelling of the before input and a render after the diff do not change the answer.
    later = ToolLog()
    _run(later, "render_page", {"target": "site/index.html", "name": "before"}, RENDER_OK, "r1")
    _run(later, "edit_file", {"path": "site/index.html"}, "ok", "r2")
    _run(later, "render_page", {"target": "site/index.html", "name": "after"}, RENDER_OK.replace("before", "after"), "r3")
    _run(later, "screen_diff", {"before": ".koda/renders/before.dom.json", "after": AFTER}, DIFF_EQUAL, "r4")
    _run(later, "render_page", {"target": "site/index.html", "name": "before"}, RENDER_OK, "r5")
    assert "기준 렌더: 첫 편집(#2) 이전 render_page 호출 있음(#1)" in _screen_block(later)

    # No render by that name at all: plain 없음. A diff of a workspace image falls back to any pre-edit render.
    none = ToolLog()
    _run(none, "render_page", {"target": "site/index.html", "name": "x"}, RENDER_OK.replace("before", "x"), "r1")
    _run(none, "edit_file", {"path": "site/index.html"}, "ok", "r2")
    _run(none, "screen_diff", {"before": BEFORE, "after": AFTER}, DIFF_EQUAL, "r3")
    assert "기준 렌더: 첫 편집(#2) 이전 render_page 호출 없음" in _screen_block(none)
    design = ToolLog()
    _run(design, "render_page", {"target": "site/index.html", "name": "x"}, RENDER_OK.replace("before", "x"), "r1")
    _run(design, "edit_file", {"path": "site/index.html"}, "ok", "r2")
    _run(design, "screen_diff", {"before": "design.png", "after": ".koda/renders/x.png"}, DIFF_EQUAL, "r3")
    assert "기준 렌더: 첫 편집(#2) 이전 render_page 호출 있음(#1)" in _screen_block(design)


def test_screen_evidence_without_edit_or_diff():
    log = ToolLog()
    _run(log, "parse_screen", {"path": "bug.png"},
         "요소 3개 · 이슈 1개 · 크기 1280x800 · 저장 .koda/renders/src__bug.parse.json\n장면: 페이지\n이슈: overlap e1·e2 (62%)", "r1")
    lines = _screen_block(log)
    assert lines[2] == "기준 렌더: 편집 없음"
    assert lines[3] == "#1 parse_screen(bug.png) 성공: 요소 3개 · 이슈 1개 · 크기 1280x800 · 저장 .koda/renders/src__bug.parse.json"
    assert not any("screen_diff(#" in ln for ln in lines)     # no diff lines without a diff call


def test_last_screen_diff_output_is_cut_to_limit():
    log = ToolLog()
    long = DIFF_CHANGED + "\n" + "\n".join(f'누락: d{i} TEXT "항목 {i}" [0,0,10,10]' for i in range(100))
    _run(log, "screen_diff", {"before": "a.png", "after": "b.png"}, long, "r1")
    tail = log.evidence().split("전문:\n")[1]
    assert tail.endswith("…") and len(tail) == 601
    summary = log.calls[0][3]                                     # the main block keeps its own 3-line, 160-char cap
    assert summary.startswith("차이 2건") and "항목 0" not in summary and len(summary) <= 161


def test_stray_bytes_do_not_reach_the_verifier():
    log = ToolLog()
    _run(log, "read_file", {"path": "a.py"}, "1| # \udca9 회사", "r1")
    assert log.evidence().encode() and "회사" in log.evidence()


# --- when the turn was at work, and at which files ---

@pytest.mark.parametrize("name, args, hint, counts", [
    ("run_command", {"command": "make"}, None, True), ("run_command", {"command": "git log -3"}, None, False), ("run_command", {"command": "cd . && ls"}, None, False),
    ("web_search", {"query": "x"}, {"readOnlyHint": True}, False), ("web_search", {"query": "x"}, {"readOnlyHint": False}, True), ("move_file", {"path": "x"}, None, True),
    ("analyze_image", {}, None, False), ("render_page", {}, None, False), ("read_file", {"path": "a"}, None, False), ("job", {"action": "wait"}, None, False), ("edit_file", {"path": "a"}, None, False)])
def test_only_what_can_change_any_file_counts_as_busy(tmp_path, name, args, hint, counts):
    log = ToolLog(tmp_path)
    log.on_tool_start({"name": name}, "", run_id=1, inputs=args, metadata=hint)
    assert bool(log.busy()) == counts           # a call that was cut off never ends
    log.on_tool_end("ok", run_id=1)
    assert bool(log.busy()) == counts


def test_commands_behind_their_call_count_unless_they_only_read(tmp_path):
    log, now = ToolLog(tmp_path), time.time()
    running, tail = SimpleNamespace(started=now - 50), SimpleNamespace(started=now - 40)
    log.jobs = SimpleNamespace(busy=lambda: [(now - 90, now - 60), (now - 50, None), (now - 40, None), (reading, None)],
                               all=lambda: [SimpleNamespace(command=running, text="npm run build"), SimpleNamespace(command=tail, text="tail -f app.log")])
    log.on_tool_start({"name": "run_command"}, "", run_id=1, inputs={"command": "tail -f server.log"})
    reading = time.time()
    log.on_tool_end("아직 실행 중이다", run_id=1)
    (start, end), = log.busy()                  # only the build, and only since this turn began: the first job ended before
    assert start == log.began and end >= log.began


def test_edit_tools_are_seen_at_the_file_they_really_change(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "real/a.py").write_text("1\n")
    (tmp_path / "link").symlink_to("real")
    log = ToolLog(tmp_path)

    def call(name, path, act, out="ok"):
        found = content_id(tmp_path / path)
        log.on_tool_start({"name": name}, "", run_id=path, inputs={"path": path})
        act()
        log.on_tool_end(out, run_id=path)
        return found, content_id(tmp_path / path)

    ids = call("edit_file", "link/a.py", lambda: (tmp_path / "real/a.py").write_text("2\n"))
    assert [(s.found, s.left) for s in log.sights["real/a.py"]] == [ids] and list(log.sights) == ["real/a.py"]
    call("edit_file", "real/b.py", lambda: None, "오류: 파일이 없음")
    assert "real/b.py" not in log.sights                # nothing was changed
    assert call("delete_path", "link", (tmp_path / "link").unlink)[1] == "" and log.sights["link"][0].left == ""      # the link, not what it points to
    call("write_file", "real/a\0b.py", lambda: None, "오류: ValueError")        # a path no file system takes
    log.on_tool_start({"name": "write_file"}, "", run_id="cut", inputs={"path": "c.py"})
    assert log.sights["c.py"][0].left is None           # stopped halfway: nobody knows


def test_a_file_is_known_by_every_spelling_of_its_path(home):
    root = home / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n")
    for i, path in enumerate(("~/proj/a.py", str(root / "a.py"), *([str(home / "PROJ/a.py")] if (home / "PROJ").exists() else []))):
        log = ToolLog(root)
        log.on_tool_start({"name": "edit_file"}, "", run_id="1", inputs={"path": path})
        (root / "a.py").write_text(f"x = {i + 2}\n")
        log.on_tool_end("수정함", run_id="1")
        assert list(log.sights) == ["a.py"] and log.edited == [path]


def test_helper_script_is_no_change_of_the_project(tmp_path, monkeypatch):
    log, script = ToolLog(tmp_path), tmp_path.parent / "check.py"
    _run(log, "write_file", {"path": "a.py"}, "생성함: a.py", "1")
    _run(log, "run_command", {"command": "pytest -q"}, "exit_code=0\n3 passed", "2")
    log.on_tool_start({"name": "write_file"}, "", run_id="3", inputs={"path": str(script)})
    script.write_text("print(1)")
    log.on_tool_end(f"생성함: {script}", run_id="3")
    assert log.edited == ["a.py"] and not log.sights and "마지막 수정 이후에 실행됨" in log.last_check() and log.first_edit_ordinal == 1
    assert str(script) in log.evidence()


def test_summary_counts_tools():
    log = ToolLog()
    _run(log, "render_page", {"target": "a.html"}, RENDER_OK, "r1")
    _run(log, "render_page", {"target": "a.html"}, RENDER_OK, "r2")
    _run(log, "screen_diff", {"before": "a", "after": "b"}, DIFF_EQUAL, "r3")
    assert log.summary() == "render_page×2 · screen_diff"


# --- facts the verifier relies on ---

def _log(*calls):
    log = ToolLog()
    for i, (name, args, out) in enumerate(calls):
        log.on_tool_start({"name": name}, "", run_id=i, inputs=args)
        log.on_tool_end(out, run_id=i)
    return log


def _sh(command, code=0):
    return "run_command", {"command": command}, f"exit_code={code}\nout"


_EDIT = ("edit_file", {"path": "a.py"}, "수정함: a.py")


def test_only_programs_that_check_count_as_a_check():
    for command in ('grep -n "pytest" pyproject.toml', "pip show pytest", "which ruff", "git commit -m 'run pytest'", "echo pytest"):
        assert _log(_EDIT, _sh(command)).last_check() == "", command
    for command in ("pytest -q", "cd x && timeout 60 python -m pytest 2>&1 | tail -5", "uv run ruff check .", "node --check a.js", "make test", "python3 -m py_compile a.py"):
        assert "exit_code=1, 마지막 수정 이후에 실행됨" in _log(_EDIT, _sh(command, 1)).last_check(), command


def test_exit_code_is_only_given_to_the_check_it_belongs_to():
    assert "출력으로 봐야" in _log(_sh("pytest -q; echo done")).last_check()
    assert "출력으로 봐야" in _log(_sh('pytest -q || true')).last_check()
    assert "exit_code=0" in _log(_sh("pytest -q && echo done")).last_check()


def test_reading_after_a_check_does_not_count_as_a_change():
    assert _log(_EDIT, _sh("pytest"), _sh("awk '$3 > 5' data.csv | head"), _sh("grep '-> int' a.py")).last_check().count("다른 명령이 1건") == 1      # awk can write, grep cannot
    assert _log(_sh("pytest"), _EDIT, _EDIT).last_check().endswith("그 뒤에 파일이 더 수정됨: a.py")


def test_long_command_is_judged_whole():
    assert "exit_code=0" in _log(_sh("echo " + "x" * 400 + " && pytest -q")).last_check()


def test_what_is_left_out_is_counted_by_kind():
    log = _log(*[_sh(f"python -m pytest tests/test_{i}.py " + "x" * 150) for i in range(60)], *[_EDIT] * 5)
    block = log.evidence()
    assert "길이 때문에 뺀 앞선 호출: 명령" in block and "실행되지 않았다는 뜻이 아니다" in block
    assert "(출력 생략)" in block and len(block) < 14000


def test_what_was_seen_before_the_last_change_is_marked(tmp_path):
    log, mark = ToolLog(tmp_path), "마지막 수정이다"
    (tmp_path / "a.py").write_text("1")
    look, mend = ("run_command", {"command": "python3 a.py"}, "exit_code=0\n12345"), ("edit_file", {"path": "a.py"}, "수정함: a.py")
    for i, call in enumerate((look, mend)):
        _run(log, *call, f"r{i}")
    assert mark not in log.evidence()           # nothing has shown yet how it is now
    _run(log, look[0], look[1], "exit_code=0\nNone", "r2")
    seen = log.evidence()
    assert seen.index("12345") < seen.index(mark) < seen.index("None")


def test_the_check_behind_a_long_script_is_named():
    log = ToolLog()
    script = "python - <<'PY'\n" + "assert run('item', 'list')\n" * 60 + "PY\npython -m compileall -q depot"
    _run(log, "run_command", {"command": script}, "exit_code=0\nPASS\n", "1")
    line = next(ln for ln in log.evidence().splitlines() if ln.startswith("- #1"))
    assert line.startswith("- #1 run_command(python - <<'PY' assert run(") and line.endswith("PY python -m compileall -q depot)") and " … " in line and len(line) < 360
    _run(log, "run_command", {"command": "pytest -q " + "a" * 300}, "exit_code=0\n", "2")
    assert "a" * 300 + ")" in log.evidence()
