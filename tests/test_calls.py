"""The way of a tool call: arguments, limits, permission, the tool, its output."""
from __future__ import annotations

import asyncio
import base64
import re
from pathlib import Path

import pytest
from harness import PNG, Run, calls, says
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool, ToolException, tool

from koda.agent.calls import Calls, Gate, Limits, Output, Ways, change_in_words
from koda.agent.run import _opted_in
from koda.agent.toollog import ToolLog
from koda.artifacts import ArtifactStore, Drawn
from koda.tools.artifact import make_artifact_tools
from koda.workspace import Workspace


def call(name, /, id="c1", **args):
    return {"name": name, "args": args, "id": id}


def yes(name, args, why=""):
    return True


def no(name, args, why=""):
    return False


def auto(name, args, why=""):
    return True


auto.auto = True


def refused(gate: Gate, c: dict) -> str:
    answer = asyncio.run(gate.refusal(c))
    return answer.content if answer else ""


# --- permission ---

@pytest.mark.parametrize("c, approver, says", [
    (call("write_file", path="a", content="b"), no, "did not approve"),
    (call("write_file", path="a", content="b"), yes, ""),
    (call("read_file", path="a"), no, ""),
    (call("run_command", command="ls -la"), no, ""),
    (call("render_page", target="index.html", script="add.click()"), no, ""),
    (call("render_page", target="http://localhost:3000"), no, ""),
    (call("render_page", target="http://localhost:3000", script="del.click()"), no, "did not approve"),
    (call("run_command", command="ls -la", background=True), no, "did not approve"),
    (call("something_of_a_server", x=1), no, "did not approve"),
    (call("run_command", command="sudo ls"), yes, "whether it is approved or not"),
    (call("run_command", command="sudo ls"), auto, "whether it is approved or not"),
    (call("run_command", command="git push --force"), auto, "needs the approval of a person"),
    (call("run_command", command="echo '[REDACTED]-by-koda' > .env"), yes, "not the real content"),
    (call("run_command", command="git push --force"), yes, ""),
])
def test_who_decides(c, approver, says):
    answer = refused(Gate(approver), c)
    assert (says in answer) if says else answer == ""


@pytest.mark.parametrize("mark", ["…(long line cut: ", "…(긴 줄 생략: "])
def test_a_line_that_koda_has_cut_is_not_copied_into_a_command(mark):
    # The second mark is that of koda 0.5, and an old session still shows it.
    said = refused(Gate(yes), call("run_command", command=f"echo 'key = 12{mark}3000' > a.txt"))
    assert said.startswith(f"(koda: The {mark.strip()}") and "not the real content" in said


@pytest.mark.parametrize("sealed, command, asked", [(True, "make deploy", False), (False, "make deploy", True), (False, "grep -rn x src | head", False)])
def test_an_explorer_s_shell_asks_like_the_other_one_unless_it_is_sealed(monkeypatch, tmp_path, sealed, command, asked):
    monkeypatch.setattr("koda.agent.calls.can_seal", lambda: sealed)
    assert bool(refused(Gate(no, tmp_path), call("run_readonly_command", command=command))) is asked


def test_a_refusal_is_on_record_with_who_has_refused():
    log, c = ToolLog(), call("write_file", path="a", content="b")
    refused(Gate(auto, log=log), call("run_command", command="sudo ls"))
    assert not log.declined
    refused(Gate(no, log=log), c)
    assert log.declined and [(name, arg) for name, arg, _ in log.refused] == [("run_command", "sudo ls"), ("write_file", "a")]
    assert "write_file(a): blocked by the user" in log.evidence() and "run_command(sudo ls): blocked by koda" in log.evidence()


def test_what_would_throw_away_the_user_s_work_is_asked_about_or_held_back_once():
    shown, log, c = [], ToolLog(), call("run_command", command="git checkout a.py")
    asked = Gate(lambda name, args, why: shown.append(why) or True, takes_away=lambda call: ["a.py"])
    assert refused(asked, c) == "" and "a.py 에는 이 요청 전부터 커밋하지 않은 내용이" in shown[0]
    alone = Gate(auto, log=log, takes_away=lambda call: ["a.py"])
    assert "to throw that content away as well, make the same call again" in refused(alone, c) and log.refused and not log.declined
    assert refused(alone, c) == ""              # the agent has heard it and means it


def test_what_is_left_out_of_a_script_that_the_person_has_changed_is_said_in_their_language():
    # The screen shows this as words of the person. The script has no Latin letters, so any in it would be koda's.
    script = "\n".join(f"./빌드 {n}" for n in range(900))
    said = change_in_words(script, script.replace("빌드", "배포"))
    assert said.count("\n…(생략)\n") == 2 and said.endswith("\n+ ./배포 899") and not re.search("[A-Za-z]", said)


def test_opted_in_tools_of_servers_run_unasked_but_no_own_tool_does():
    gate = Gate(no, mcp_auto_approve={"mcp__docs__query", "run_command", "future_tool"})
    assert not refused(gate, call("mcp__docs__query", q="x"))
    assert refused(gate, call("mcp__exa__other", q="x")) and refused(gate, call("run_command", command="touch x"))
    assert refused(gate, call("future_tool"))


def test_a_tool_of_a_server_can_be_named_without_it_while_there_is_one():
    names = ["read_file", "mcp__docs__query", "mcp__db__query", "mcp__exa__web_search"]
    assert _opted_in(frozenset({"query", "web_search", "read_file"}), names) == {"mcp__exa__web_search", "read_file"}          # of two, nobody knows which was meant
    assert _opted_in(frozenset({"mcp__db__query"}), names) == {"mcp__db__query"}


@pytest.mark.parametrize("first, second", [
    (("docs", "archive__read"), ("docs__archive", "read")),
    (("docs_", "read"), ("docs", "_read")),
])
def test_mcp_names_keep_the_boundary_between_server_and_tool(first, second):
    from koda.mcp import name_of

    names = [name_of(*first), name_of(*second)]
    old = f"mcp__{first[0]}__{first[1]}"
    assert len(set(names)) == 2 and all(len(n) <= 64 for n in names)
    assert not _opted_in(frozenset({old, "read", "_read"}), names)
    assert _opted_in(frozenset({names[0]}), names) == {names[0]}
    assert not _opted_in(frozenset({names[0]}), [names[0], names[0]])
    # An ambiguous label supplied directly by a client must not inherit a suffix-only grant either.
    assert not _opted_in(frozenset({"read"}), [old])


# --- arguments ---

@pytest.mark.parametrize("name, args, wrong", [
    ("run_command", {"command": "rm -rf dist", "cwd": "web"}, "no such argument: cwd"),        # dropped without a word it would run in the wrong folder
    ("run_command", {"cmd": "ls"}, "command: Field required"),
    ("run_command", {"command": "make", "timeout": 120000}, "timeout: Input should be less than or equal to 600"),
    ("edit_file", {"file_path": "a.py", "old_string": "x = 1", "new_string": "x = 2"}, "Arguments of edit_file: path, old, new, replace_all"),
    ("multi_edit", {"path": "a.py", "edits": '[{"old": "x = 1", "new": "x = 2"}]'}, "edits: Input should be a valid list"),
])
def test_arguments_are_checked_before_anybody_is_asked_and_never_guessed(tmp_path, name, args, wrong):
    from koda.tools import make_all_tools
    (tmp_path / "a.py").write_text("x = 1\n")
    asked = []
    [said] = play(Calls(make_all_tools(Workspace(tmp_path)), Gate(lambda n, a: asked.append(n) or True), Limits(9), Output()), call(name, **args))
    assert said.status == "error" and wrong in said.content and not asked and (tmp_path / "a.py").read_text() == "x = 1\n"


def test_an_edit_is_asked_about_as_it_will_be_and_not_at_all_when_it_cannot_be_made(tmp_path):
    (tmp_path / "a.py").write_text("import os\n\nx = int(a)\ny = 1\n")
    asked = []
    run = Run(tmp_path, [
        calls(("read_file", {"path": "a.py"})), calls(("edit_file", {"path": "a.py", "old": "z = 1", "new": "z = 2"}), ("write_file", {"path": ".git/config", "content": "x"})),
        calls(("edit_file", {"path": "a.py", "old": "int(a)", "new": "int(a.strip())"})), calls(("patch_file", {"path": "a.py", "start_line": "4", "end_line": "4", "replacement": "", "expected_head": "y = 1"})),
        calls(("write_file", {"path": "b.py", "content": "new\n"})), says("고쳤다")], approver=lambda name, args, why="": asked.append((name, args)) or name != "write_file")
    run()
    assert asked == [
        ("edit_file", {"path": "a.py", "diff": "@@ -1,4 +1,4 @@\n import os\n \n-x = int(a)\n+x = int(a.strip())\n y = 1"}), ("patch_file", {"path": "a.py", "diff": "@@ -1,4 +1,3 @@\n import os\n \n x = int(a.strip())\n-y = 1"}),
        ("write_file", {"path": "b.py", "diff": "@@ -0,0 +1 @@\n+new"})]
    assert [(name, ok) for name, _, ok, _ in run.log.calls] == [("read_file", True), ("edit_file", False), ("write_file", False), ("edit_file", True), ("patch_file", True)] and not run.log.refused[:-1]         # on record like any call that fails
    results = [e.data for e in run.transcript.entries if e.kind == "tool"]
    assert "old was not found in a.py" in results[1]["content"] and "internals of the git repository" in results[2]["content"] and [bool(d.get("diff")) for d in results] == [False, False, False, True, True, False]
    assert (tmp_path / "a.py").read_text() == "import os\n\nx = int(a.strip())\n" and not (tmp_path / "b.py").exists()


def test_null_is_an_argument_left_open(tmp_path):
    from koda.tools import make_all_tools
    (tmp_path / "a.py").write_text("x = 1\n")
    [said] = play(Calls(make_all_tools(Workspace(tmp_path)), Gate(yes), Limits(9), Output()), call("read_file", path="a.py", offset=None, limit=None))
    assert said.content == "1| x = 1"


@pytest.mark.parametrize("schema", [{"type": "object"}, {"type": "object", "properties": {"id": {"type": "string"}}}])
def test_the_tool_of_a_server_gets_what_it_was_called_with(schema):
    # Its schema may allow more than it lists, and null may mean something there.
    got = []
    tool = StructuredTool(name="search", description="x", args_schema=schema, func=lambda **kw: got.append(kw) or "ok", coroutine=None)
    [said] = play(Calls([tool], Gate(yes), Limits(9), Output()), call("search", q="x", limit=None))
    assert said.content == "ok" and got == [{"q": "x", "limit": None}]


def test_half_a_character_is_replaced_and_never_written_into_a_file(tmp_path):
    # {"content": "\\ud83d"} with one backslash. No request could carry it back, and no file takes it.
    from koda.tools import make_all_tools
    calls = Calls(make_all_tools(Workspace(tmp_path)), Gate(yes), Limits(9), Output())
    ran, written = play(calls, call("run_command", command="echo '\ud83d'"), call("write_file", path="a.js", content="\ud83d"))
    assert ran.content == "exit_code=0\n\ufffd" and written.status == "error" and not (tmp_path / "a.js").exists()


# --- limits ---

def result(text="same", name="t"):
    return ToolMessage(text, tool_call_id="c1", name=name)


def test_a_request_has_so_many_calls():
    limits = Limits(5)
    for i in range(5):
        assert not limits.over and limits.refusal(call("t", i=i)) is None
        limits.noted(call("t", i=i), result(str(i)))
    assert limits.spent and "are used up (limit: 5)" in limits.refusal(call("t", i=9)).content


@pytest.mark.parametrize("names", ["a", "abc"])
def test_a_round_that_brings_nothing_new_is_refused_and_then_ends(names):
    limits, ran = Limits(1000), 0
    for name in (names * 40):
        if not limits.refusal(call("t", x=name)):
            ran += 1
            limits.noted(call("t", x=name), result(name))
        if limits.over:
            break
    assert ran == len(names) + 10 and limits.used == len(names) + 20
    limits.forgive()                        # new instructions have come
    assert not limits.over and limits.refusal(call("t", x="a")) is None


def test_waiting_for_something_goes_on_in_another_way():
    # `gh pr checks` says "pending" until it is over. That must not end the work.
    limits, checks = Limits(1000), call("run_command", command="gh pr checks")
    for _ in range(11):
        assert limits.refusal(checks) is None
        limits.noted(checks, result("pending"))
    assert "sleep" in limits.refusal(checks).content
    waits = call("run_command", command="sleep 60; gh pr checks")
    assert limits.refusal(waits) is None
    limits.noted(waits, result("pending"))
    assert limits.refusal(checks) is None and not limits.over


def test_the_same_check_after_different_edits_is_ordinary_work():
    limits = Limits(1000)
    for i in range(30):
        for c, said in ((call("edit", i=i), "ok"), (call("check"), "All checks passed!")):
            assert limits.refusal(c) is None
            limits.noted(c, result(said))


def test_same_blocks_with_new_ids_are_the_same_result():
    limits = Limits(100)
    for i in range(11):
        assert limits.refusal(call("snapshot")) is None
        limits.noted(call("snapshot"), Output().fit(ToolMessage([{"type": "text", "text": "loading", "id": f"lc_{i}"}], tool_call_id="c1", name="snapshot")))
    assert limits.refusal(call("snapshot"))


# --- how a command is run here ---

def _told(root, *steps, name="run_command") -> str:
    """What the last step brings along. steps: (command, exit code), or a file that an edit changes and None."""
    ways = Ways(root)
    for command, code in steps:
        c = call("edit_file", path=command) if code is None else call(name, command=command)
        got = ways.noted(c, result("Edited" if code is None else f"exit_code={code}\nout"))
    return got.content.partition("out")[2].strip()


@pytest.mark.parametrize("steps, failed", [
    ([("pytest", -9), ("pytest -x", 0)], "pytest"),
    ([("./dev test", 7), ("cat dev", 0), ("./dev unlock && PROFILE=ci ./dev test 2>&1 | tail -5", 0)], "./dev test"),
    ([("mix test 2>&1 | tail -20", 1), ("MIX_ENV=prueba mix test", 0)], "mix test"),
    ([("gradle  check", 1), ("gradle check --offline", 0)], "gradle check"),
    ([("cd app && npm test", 1), ("cd app && CI=1 npm test", 0)], "cd app && npm test"), ([("sed -i s/a/b/ x.txt", 1), ("sed -i '' s/a/b/ x.txt", 0)], "sed -i s/a/b/ x.txt"),
])
def test_the_agent_hears_that_a_command_has_needed_something_more(tmp_path, steps, failed):
    code = next(code for command, code in steps if code)
    assert f"`{failed}` ended with exit_code={code}" in (said := _told(tmp_path, *steps)) and "remember" in said
    assert _told(tmp_path, *steps, steps[-1]) == ""         # once


@pytest.mark.parametrize("steps", [
    [("pytest", 1), ("a.py", None), ("pytest -x", 0)],             # the edit has done it
    [("pytest", 1), ("pytest", 0)], [("pytest", 1), ("ruff check .", 0)], [("cat a.txt", 1), ("touch a.txt && cat a.txt", 0)],
    [("pytest", 1), ("python - <<'EOF'\n" + "x = 1\n" * 20 + "EOF\npytest", 0)], [("pytest tests/a.py", 1), ("pytest tests/b.py -x", 0)], [("npm t", 1), ("npm test", 0)],
])
def test_other_work_says_nothing_of_how_a_command_is_run(tmp_path, steps):
    assert _told(tmp_path, *steps) == ""


# --- output ---

def test_a_long_output_keeps_both_ends_and_a_way_to_the_whole(tmp_path):
    store = ArtifactStore(tmp_path, "run1")
    full = "\n".join(f"line{i}" for i in range(200))
    said = Output(store, most=100).fit(result(full, "run_command")).content
    assert said.startswith("line0\n") and "\nline199\n(koda: " in said and "line100" not in said
    assert "read_artifact('001-run_command'" in said and "Lines in all: 200" in said
    assert "line150" in store.read_range("001-run_command", 145, 155)


def test_page_of_a_stored_output_says_where_to_go_on(tmp_path):
    store = ArtifactStore(tmp_path, "run1")
    store.save("run_command", "\n".join(f"line {i} " + "x" * 60 for i in range(300)))
    [page] = play(Calls(make_artifact_tools(store), Gate(yes), Limits(9), Output(store, most=1000)), call("read_artifact", artifact_id="001-run_command"))
    page = page.content
    last = int(page.rsplit("start_line=", 1)[1].split(")")[0])
    assert f"{last - 1}: line {last - 2} " in page and f"\n{last}: " not in page and "lines in all: 300" in page
    assert len(list(store.dir.glob("*.txt"))) == 1          # and is not stored once more


def test_list_of_blocks_is_cut_and_masked():
    blocks = [{"type": "text", "text": "a" * 80}, {"type": "text", "text": "ghp_" + "a1" * 12 + " " + "b" * 80}, {"type": "image", "url": "x"}]
    out = Output(most=140).fit(ToolMessage(blocks, tool_call_id="c", name="t")).content
    assert len(out) < 260 and "characters left out" in out and "ghp_" not in out
    kept = Output().fit(ToolMessage(blocks, tool_call_id="c", name="t")).content
    assert "[REDACTED]" in kept and "image" in kept      # one text, because a text-only model refuses a request with a picture


def test_output_that_cannot_be_stored_is_still_cut():
    class Full:
        def save(self, name, content):
            raise OSError("read-only file system")

    assert "characters left out" in Output(Full(), most=100).fit(result("x" * 5000)).content


def test_credentials_never_reach_the_model():
    assert "sk-ABCDEFGHIJKLMNOP1234" not in Output().fit(result("api_key=sk-ABCDEFGHIJKLMNOP1234", "read_file")).content


def test_every_tool_has_the_same_length_and_a_small_window_gives_a_tenth():
    size = lambda name, **kw: len(Output(**kw).fit(result("x" * 100_000, name)).content)
    assert size("web_search_exa") == size("run_command") == size("read_file") and 12_000 < size("read_file") < 12_100
    assert 3200 < size("read_file", window=32_000) < 3300 and size("read_file", window=1_000_000, most=30_000) > 30_000


# --- running ---

def runner(*tools, approver=yes, **kw):
    log = ToolLog()
    return Calls(list(tools), Gate(approver, log=log), Limits(50), Output(), [log], **kw), log


def play(calls: Calls, *wanted) -> list[ToolMessage]:
    out: list[ToolMessage] = []
    asyncio.run(calls.run(list(wanted), out.append))
    return out


@tool
def touchy(path: str, times: int) -> str:
    """changes something"""
    return f"{path}*{times}"


def test_unknown_tool_and_wrong_arguments_are_explained():
    calls, log = runner(touchy)
    a, b, c = play(calls, call("nothing_like_it", "1"), call("touchy", "2", path="a"), call("touchy", "3", path="a", times=2))
    assert "There is no tool 'nothing_like_it'" in a.content and "touchy" in a.content and a.status == "error"
    assert "times" in b.content and "Arguments of touchy: path, times" in b.content
    assert c.content == "a*2" and [m.tool_call_id for m in (a, b, c)] == ["1", "2", "3"] and [ok for _, _, ok, _ in log.calls] == [True]


@pytest.mark.parametrize("kind", [ToolException, RuntimeError])
def test_the_words_of_a_failure_are_masked_and_cut_like_any_other(kind):
    from koda.tui.tool_handler import ToolActivityHandler
    secret, screen = "ghp_" + "a1" * 12, []

    @tool
    def lookup(query: str) -> str:
        """breaks"""
        raise kind(f"token {secret} was refused\n" + "x" * 50_000)

    calls, log = runner(lookup)
    calls._config["callbacks"].append(ToolActivityHandler(screen.append))
    [said] = play(calls, call("lookup", query="x"))
    assert said.status == "error" and "was refused" in said.content and len(said.content) < 12_100
    assert not log.calls[0][2] and "was refused" in log.evidence() and not screen[-1].ok and "was refused" in screen[-1].output
    assert secret not in said.content + log.evidence() + screen[-1].output


def test_snapshot_comes_before_the_first_change_only():
    order = []

    async def before():
        order.append("snapshot")

    @tool
    def read_file(path: str) -> str:
        """read"""
        order.append("read")
        return path

    @tool
    def write_file(path: str, content: str) -> str:
        """write"""
        order.append("write")
        return "ok"

    calls, _ = runner(read_file, write_file, before_change=before)
    play(calls, call("read_file", "1", path="a"), call("write_file", "2", path="a", content="b"))
    assert order == ["read", "snapshot", "write"]


def test_finished_reads_count_when_the_turn_is_cancelled():
    @tool
    async def read_file(path: str) -> str:
        """read"""
        await asyncio.sleep(0 if path == "fast" else 5)
        return path

    calls, _ = runner(read_file)
    done = []

    async def main():
        task = asyncio.create_task(calls.run([call("read_file", "1", path="fast"), call("read_file", "2", path="slow")], done.append))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert [m.content for m in done] == ["fast"]


def test_half_a_character_in_a_result_can_be_sent():
    @tool
    def page() -> str:
        """a text that a program has cut"""
        return "launch \ud83d"

    calls, log = runner(page)
    [said] = play(calls, call("page", "1"))
    assert said.content == "launch \ufffd" and log.evidence().encode()


def test_result_that_is_not_text():
    @tool
    def odd() -> dict:
        """gives a dict"""
        return {"a": 1}

    @tool
    def silent() -> str:
        """says nothing"""
        return ""

    calls, _ = runner(odd, silent)
    a, b = play(calls, call("odd", "1"), call("silent", "2"))
    assert "1" in str(a.content) and b.content == "(no output)"


# --- pictures ---

def test_a_picture_is_kept_as_it_was_and_only_named_for_the_model(tmp_path):
    # The next render of the same name writes over the file, and a tool of a server has no file at all.
    output, kept = Output(ArtifactStore(tmp_path, "s")), []
    light, dark = PNG + b"light", PNG + b"dark"
    for data in (light, dark, light):
        result = output.fit(ToolMessage("Rendered", tool_call_id="1", name="render_page", artifact=Drawn(data, "home")))
        assert result.content == "Rendered"
        kept += result.additional_kwargs["pictures"]
    assert [Path(p).read_bytes() for p in kept] == [light, dark, light] and kept[0] == kept[2] and {Path(p).name for p in kept} == {"home.png"}

    shot = {"type": "image", "base64": base64.b64encode(PNG + b"shot").decode(), "mime_type": "image/png"}
    result = output.fit(ToolMessage([{"type": "text", "text": "찍었다"}, shot, {"type": "image", "url": "x"}], tool_call_id="1", name="mcp__web__shot"))
    picture, = map(Path, result.additional_kwargs["pictures"])
    assert picture.read_bytes() == PNG + b"shot" and picture.name == "mcp__web__shot.png" and isinstance(result.content, str) and shot["base64"] not in result.content


@pytest.mark.parametrize("name", ["하루 지출", "हिन्दी", "สวัสดี", "نَص", "Übersicht é", "🎨 design", "v1.2 home", "x" * 60])
def test_a_picture_keeps_the_name_a_person_has_given_it(tmp_path, name):
    assert ArtifactStore(tmp_path, "s").picture(PNG, name).stem == name


@pytest.mark.parametrize("data, mime, name, ending", [
    (b"#!/bin/sh\nopen -a Calculator\n", "image/command", "shot", None),        # a click would run it in the Terminal of a Mac
    (b"#!/bin/sh\n", "image/png", "shot", None), (b"", "image/png", "shot", None), (b"<svg onload='x'/>", "image/svg+xml", "shot", None),
    (PNG + b"x", "image/command", "a/../../b.command", "png"), (b"\xff\xd8\xff\xe0x", "image/png", "photo", "jpg"), (b"RIFF\x04\0\0\0WEBPx", "", "", "webp"), (b"GIF89ax", "x/y", "-rf", "gif"),
])
def test_what_a_server_calls_a_picture_decides_nothing(tmp_path, data, mime, name, ending):
    store = ArtifactStore(tmp_path, "s")
    result = Output(store).fit(ToolMessage([{"type": "image", "base64": base64.b64encode(data).decode(), "mime_type": mime}], tool_call_id="1", name=name))
    kept = [Path(p) for p in result.additional_kwargs.get("pictures", [])]
    assert [p.suffix for p in kept] == ([f".{ending}"] if ending else []) and all(p.resolve().parent.parent == store.dir.resolve() and p.is_file() for p in kept)
    assert ending or not list(store.dir.rglob("*.*"))


def test_a_picture_that_cannot_be_kept_keeps_no_result_from_the_model(tmp_path, monkeypatch):
    (tmp_path / "full").write_text("a file where its folder should be")
    full = ArtifactStore(tmp_path, "s")
    full.dir = tmp_path / "full"
    for output, artifact in ((Output(), Drawn(PNG, "a")), (Output(full), Drawn(PNG, "a")), (Output(ArtifactStore(tmp_path, "s")), "@@ -1 +1 @@")):
        result = output.fit(ToolMessage("Rendered", tool_call_id="1", name="render_page", artifact=artifact))
        assert result.content == "Rendered" and not result.additional_kwargs.get("pictures")
