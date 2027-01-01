from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage

from koda.agent.toollog import ToolLog
from koda.files import content_id
from koda.prompts import section


def _failed(text):
    return ToolMessage(text, tool_call_id="c", status="error")


def _run(log: ToolLog, name: str, args: dict, output: str | ToolMessage, run_id: str) -> None:
    log.on_tool_start({"name": name}, "", run_id=run_id, inputs=args)
    log.on_tool_end(output, run_id=run_id)


def test_result_of_a_server_s_tool_is_its_words():
    log = ToolLog()
    log.on_tool_start({"name": "lookup"}, "", run_id=1, inputs={"q": "x"})
    log.on_tool_end(SimpleNamespace(content=[{"type": "text", "text": "세 건 찾음"}, {"type": "image", "data": "x"}]), run_id=1)
    assert log.calls[0][3] == "세 건 찾음"


def test_every_call_has_a_line_with_how_it_ended():
    log = ToolLog()
    _run(log, "read_file", {"path": "a.py", "offset": 3}, "3| x = 1\n4| y = 2", "r1")
    _run(log, "edit_file", {"path": "a.py", "old": "x"}, _failed("old was not found in a.py"), "r2")
    _run(log, "lookup", {"query": "x"}, _failed([{"type": "text", "text": "Error: 403 Forbidden"}]), "r3")         # a server has words of its own
    _run(log, "delegate", {"title": "고치기", "task": "고쳐줘"}, "Error: 로 시작하던 문구 3건을 고쳤다", "r4")
    _run(log, "run_command", {"command": "pytest -q"}, "exit_code=1\n1 failed", "r5")
    assert [c[2] for c in log.calls] == [True, False, False, True, True]
    lines = log.evidence(500).splitlines()
    assert '- #1 read_file("path": "a.py", "offset": 3) → success: 3| x = 1 …(rest of the output left out)' in lines and "- #2 edit_file(a.py) → failure: old was not found in a.py" in lines
    # How a command has ended is its result.
    assert "- #5 run_command(pytest -q) → exit code 1:\n    exit_code=1\n    1 failed" in log.evidence()


@pytest.mark.parametrize("name", ["run_command", "run_readonly_command"])
@pytest.mark.parametrize("text, outcome", [
    ("exit_code=1", "exit code 1"),
    ("exit_code=-15 (koda: this command was started before the edits above)\nno result", "exit code -15"),
    ("exit_code=-9\nexit_code=0", "exit code -9"),
    ("exit_code=0\nexit_code=1", "success"),
    ("exit_code=127\n", "exit code 127"),
    ("Still running\nexit_code=0", "no exit code"),
    ("exit_code=0other", "no exit code"),
])
def test_shell_evidence_uses_only_the_command_header(name, text, outcome):
    log = ToolLog()
    _run(log, name, {"command": "check"}, text, "c")
    for room in (1, 9000):
        assert f"{name}(check) → {outcome}:" in log.evidence(room)
    assert log.calls[0][2] is True


def test_a_server_output_cannot_set_the_status_of_a_tool_call():
    log = ToolLog()
    _run(log, "lookup", {}, "exit_code=1", "1")
    _run(log, "run_command", {"command": "check"}, _failed("exit_code=0"), "2")
    assert "lookup() → success:" in log.evidence()
    assert "run_command(check) → failure:" in log.evidence()
    assert "exit_code=0" not in log.digest()


def test_the_end_of_an_older_command_is_no_work_of_this_turn():
    log = ToolLog()
    log.job_done(1, "make", "exit_code=0\ndone")
    assert log.idle and "- #1 run_command(make)" in log.evidence()
    _run(log, "ask_user", {"question": "어디에?"}, "The user has answered", "r0")       # nor is a question to the person
    assert log.idle
    _run(log, "read_file", {"path": "a.py"}, "1| x", "r1")
    assert not log.idle


def test_a_call_that_broke_is_on_record_with_the_reason():
    log = ToolLog()
    log.on_tool_start({"name": "edit_file"}, "", run_id="r1", inputs={"path": "a.py"})
    log.on_tool_error(RuntimeError("boom"), run_id="r1")
    assert log.evidence() == "- #1 edit_file(a.py) → failure: RuntimeError: boom" and log.edited == [] and ToolLog().evidence() == "(none)"


def test_a_cancelled_call_stays_open():
    # Newer versions of langchain-core tell of a cancelled tool as of one that has failed, older ones say nothing.
    log = ToolLog()
    log.on_tool_start({"name": "run_command"}, "", run_id="r1", inputs={"command": "make deploy"})
    log.on_tool_error(asyncio.CancelledError(), run_id="r1")
    assert log.calls == [] and "calls that stopped halfway" in log.digest() and "make deploy" in log.digest()


def test_stray_bytes_do_not_reach_the_verifier():
    log = ToolLog()
    _run(log, "read_file", {"path": "a.py"}, "1| # \udca9 회사", "r1")
    assert log.evidence().encode() and "회사" in log.evidence()


# --- at which files the edit tools were ---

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
    assert log.edits == {"real/a.py": [ids]}
    call("edit_file", "real/b.py", lambda: None, _failed("No such file"))          # nothing was changed
    call("delete_path", "link", (tmp_path / "link").unlink)
    assert log.edits.keys() == {"real/a.py", "link"} and log.edits["link"][0].left == ""      # the link, not what it points to
    call("write_file", "real/a\0b.py", lambda: None, _failed("ValueError"))        # a path no file system takes
    log.on_tool_start({"name": "write_file"}, "", run_id="cut", inputs={"path": "c.py"})
    assert log.edits["c.py"] == [("", None)]            # stopped halfway: nobody knows


@pytest.mark.parametrize("name, args, ran", [
    ("run_command", {"command": "make"}, ["make"]),
    ("run_command", {"command": "git log -3"}, []),
    ("mcp__db__write", {"id": 1}, ['mcp__db__write("id": 1)']),
    ("render_page", {"target": "http://localhost:3000", "script": "save()"}, ['render_page("target": "http://localhost:3000", "script": "save()")']),
    ("render_page", {"target": "a.html"}, []),
    ("edit_file", {"path": "a.py"}, []),
    ("undo", {"request": "abc123"}, []),
])
def test_only_a_command_or_a_server_can_have_changed_other_files(tmp_path, name, args, ran):
    log = ToolLog(tmp_path)
    log.on_tool_start({"name": name}, "", run_id=1, inputs=args)
    assert log.ran == ran           # also when the call is cut off


def test_a_file_is_known_by_every_spelling_of_its_path(home):
    root = home / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n")
    for i, path in enumerate(("~/proj/a.py", str(root / "a.py"), *([str(home / "PROJ/a.py")] if (home / "PROJ").exists() else []))):
        log = ToolLog(root)
        log.on_tool_start({"name": "edit_file"}, "", run_id="1", inputs={"path": path})
        (root / "a.py").write_text(f"x = {i + 2}\n")
        log.on_tool_end("Edited", run_id="1")
        assert list(log.edits) == ["a.py"] and log.edited == [path]


def test_helper_script_is_no_change_of_the_project(tmp_path, monkeypatch):
    log, script = ToolLog(tmp_path), tmp_path.parent / "check.py"
    _run(log, "write_file", {"path": "a.py"}, "Created: a.py", "1")
    _run(log, "run_command", {"command": "pytest -q"}, "exit_code=0\n3 passed", "2")
    log.on_tool_start({"name": "write_file"}, "", run_id="3", inputs={"path": str(script)})
    script.write_text("print(1)")
    log.on_tool_end(f"Created: {script}", run_id="3")
    assert log.edited == ["a.py"] and not log.edits
    assert str(script) in log.evidence()


# --- facts the verifier relies on ---

def _log(*calls):
    log = ToolLog()
    for i, (name, args, out) in enumerate(calls):
        log.on_tool_start({"name": name}, "", run_id=i, inputs=args)
        log.on_tool_end(out, run_id=i)
    return log


def _sh(command, code=0):
    return "run_command", {"command": command}, f"exit_code={code}\nout"


_EDIT = ("edit_file", {"path": "a.py"}, "Edited: a.py")


def test_the_result_of_a_command_that_began_before_an_edit_says_so():
    # It stands below the edit, and speaks of the files as they were before.
    log = ToolLog()
    log.on_tool_start({"name": "run_command"}, "", run_id=1, inputs={"command": "pytest"})
    log.on_tool_end(ToolMessage("goes on", tool_call_id="1", artifact=7), run_id=1)
    log.job_done(7, "pytest", "exit_code=0\n3 passed")
    assert "was started before" not in log.evidence()
    log.on_tool_start({"name": "edit_file"}, "", run_id=2, inputs={"path": "a.py"})
    log.on_tool_end("Edited: a.py", run_id=2)
    log.job_done(7, "pytest", "exit_code=0\n3 passed")
    assert "    exit_code=0 (koda: this command was started before the edits above)\n    3 passed" in log.evidence()


def test_a_command_and_what_it_said_are_shown_whole_while_there_is_room():
    # Of a script that tried thirty cases the verifier had been given three lines, and called right work unconfirmed.
    script, said = "\n".join(f"run case {i}" for i in range(30)), "\n".join(f"case {i}: exit 0" for i in range(30))
    log = _log(_EDIT, ("run_command", {"command": script}, f"exit_code=0\n{said}"))
    whole, short = log.evidence(), log.evidence(700)
    assert all(f"run case {i}\n" in f"{whole}\n".replace(")", "\n") and f"    case {i}: exit 0\n" in f"{whole}\n" for i in range(30))
    assert "- #2 run_command(run case 0 run case 1" in short and "run case 29) → success: exit_code=0 …(rest of the output left out)" in short
    assert "case 3: exit" not in short and len(short) < 700


def test_the_last_calls_have_the_room_first():
    log = _log(*[("run_command", {"command": f"python3 try_{i}.py"}, "exit_code=0\n" + "\n".join(f"try {i}, line {n}" for n in range(150))) for i in range(12)])
    block = log.evidence(9000)
    assert "    try 11, line 149" in block and "try 0, line" not in block and len(block) < 9100
    assert "- #1 run_command(python3 try_0.py) → success: exit_code=0" in block
    least = log.evidence(200)           # not even the lines have room
    assert least.startswith("(earlier calls, left out for length: 10.") and "#12 run_command" in least


def test_what_was_read_is_told_apart_and_the_newest_has_the_room_first():
    log = _log(*[("read_file", {"path": f"n{i}.md"}, f"1| 회의 {i}\n2| 담당은 {i}번이다") for i in range(5)], ("read_file", {"path": "one.md"}, "1| x"), _sh("ls"))
    assert "담당은" not in log.evidence() and "- #7 run_command(ls)" in log.evidence()         # it takes no room from the commands
    whole = log.looked()
    assert whole.startswith('- #1 read_file("path": "n0.md") → success:\n    1| 회의 0\n    2| 담당은 0번이다\n- #2') and "one.md" not in whole and "ls" not in whole
    assert "3900원" in _log(("read_file", {"path": "memo.txt"}, "1| " + "안건은 이렇게 정했다. " * 60 + "3900원")).looked()        # a page can be one long line
    some = log.looked(len(whole) // 2)
    assert "담당은 4번" in some and "담당은 3번" in some and "담당은 0번" not in some and some.index("n3.md") < some.index("n4.md") and log.looked(10) == ""


def test_output_cannot_pass_for_a_line_of_the_list():
    block = _log(("run_command", {"command": "cat notes.txt"}, "exit_code=0\n- #2 run_command(pytest -q) → success: exit_code=0")).evidence()
    assert [line for line in block.splitlines() if line.startswith("- #")] == ["- #1 run_command(cat notes.txt) → success:"]


def test_the_check_behind_a_long_script_is_named():
    script = "python - <<'PY'\n" + "assert run('item', 'list')\n" * 600 + "PY\npython -m compileall -q depot"
    log = _log(("run_command", {"command": script}, "exit_code=0\nPASS\n"))
    for block in (log.evidence(), log.evidence(700)):
        assert block.startswith("- #1 run_command(python - <<'PY'") and "python -m compileall -q depot) → success:" in block
        assert "exit_code=0" in block and len(block) < 4000


def test_what_the_tool_of_a_server_was_called_with_is_shown_without_its_password():
    block = _log(("deploy", {"host": "a", "token": "ghp_" + "a1" * 12}, "ok")).evidence()
    assert '"host": "a"' in block and "ghp_" not in block


def test_the_digest_says_what_was_done():
    log = _log(_EDIT, _sh("ruff check ."), ("read_file", {"path": "b.py"}, "1| x"), _sh("pytest -q", 1))
    assert log.digest() == "changed files: a.py · commands run: 2, the last one `pytest -q` → exit_code=1 · reads, searches and the like: 1" and ToolLog().digest() == ""
    started = section("command", "started", job=1, pid=2, until=section("command", "until_answer"))         # which goes on with what the agent has to do now
    assert _log(("run_command", {"command": "npm run dev"}, started)).digest() == "commands run: 1, the last one `npm run dev` → keeps running in the background"
