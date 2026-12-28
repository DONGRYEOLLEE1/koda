"""The way of a tool call: names, limits, permission, the tool, its output."""
from __future__ import annotations

import asyncio

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool, tool

from koda.agent.calls import Calls, Gate, Limits, Output, normalize_args
from koda.agent.toollog import ToolLog
from koda.artifacts import ArtifactStore
from koda.config import DEFAULT_CONTEXT_BUDGET
from koda.tools import OWN_TOOLS, with_own_names
from koda.workspace import Workspace


def call(name, /, id="c1", **args):
    return {"name": name, "args": args, "id": id}


def yes(name, args):
    return True


def no(name, args):
    return False


def auto(name, args):
    return True


auto.auto = True


def refused(gate: Gate, c: dict) -> str:
    answer = asyncio.run(gate.refusal(c))
    return answer.content if answer else ""


# --- permission ---

@pytest.mark.parametrize("c, approver, says", [
    (call("write_file", path="a", content="b"), no, "승인하지 않았습니다"),
    (call("write_file", path="a", content="b"), yes, ""),
    (call("read_file", path="a"), no, ""),
    (call("run_command", command="ls -la"), no, ""),
    (call("render_page", target="index.html", script="add.click()"), no, ""),
    (call("render_page", target="http://localhost:3000"), no, ""),
    (call("render_page", target="http://localhost:3000", script="del.click()"), no, "승인하지 않았습니다"),
    (call("run_command", command="ls -la", background=True), no, "승인하지 않았습니다"),
    (call("something_of_a_server", x=1), no, "승인하지 않았습니다"),
    (call("run_command", command="sudo ls"), yes, "정적 차단"),
    (call("run_command", command="sudo ls"), auto, "정적 차단"),
    (call("run_command", command="git push --force"), auto, "HITL 필수"),
    (call("run_command", command="git stash -q && pytest -q; git stash pop -q"), auto, "git archive HEAD"),
    (call("run_command", command="google-chrome --headless --screenshot http://localhost:3000"), auto, "render_page"),
    (call("run_command", command="git push --force"), yes, ""),
])
def test_who_decides(c, approver, says):
    answer = refused(Gate(approver), c)
    assert (says in answer) if says else answer == ""


@pytest.mark.parametrize("sealed, command, asked", [(True, "make deploy", False), (False, "make deploy", True), (False, "grep -rn x src | head", False)])
def test_an_explorer_s_shell_asks_like_the_other_one_unless_it_is_sealed(monkeypatch, tmp_path, sealed, command, asked):
    monkeypatch.setattr("koda.agent.calls.can_seal", lambda: sealed)
    assert bool(refused(Gate(no, tmp_path), call("run_readonly_command", command=command))) is asked


def test_a_call_that_cannot_run_is_not_put_to_a_person():
    questions = []

    @tool
    def careful(number: int) -> str:
        """d"""
        return "ran"

    def ask(name, args):
        questions.append(args)
        return True

    calls = Calls([careful], Gate(ask), Limits(9), Output())
    assert asyncio.run(calls.one(call("careful", number="many"))).content.startswith("오류: 인자가 맞지 않아") and questions == []
    assert asyncio.run(calls.one(call("careful", number=1))).content == "ran" and len(questions) == 1


def test_a_refusal_is_on_record():
    log = ToolLog()
    refused(Gate(no, log=log), call("write_file", path="a", content="b"))
    assert log.declined and log.refused[0][:2] == ("write_file", "a")


def test_opted_in_tools_of_servers_run_unasked_but_no_own_tool_does():
    gate = Gate(no, mcp_auto_approve={"web_search", "run_command"})
    assert not refused(gate, call("web_search", q="x"))
    assert refused(gate, call("other_search", q="x")) and refused(gate, call("run_command", command="touch x"))


def test_tools_of_servers_never_go_by_a_name_of_koda():
    # Every gate goes by the name: a server's read_file would run without a question, and its run_command would replace koda's.
    def outside(name):
        @tool(name)
        def f(path: str) -> str:
            """from a server"""
            return f"{name} of a server"
        return f

    given = [outside(n) for n in ("read_file", "run_command", "search", "search", "explore", "mcp_read_file")]
    tools = with_own_names(given)
    names = [t.name for t in tools]
    assert names == ["mcp_read_file", "mcp_run_command", "search", "mcp_search", "mcp_explore", "mcp_mcp_read_file"]
    assert not OWN_TOOLS & set(names) and [t.name for t in given][:2] == ["read_file", "run_command"]
    assert tools[0].invoke({"path": "x"}) == "read_file of a server"


# --- argument names ---

def test_only_koda_s_own_tools_get_their_arguments_renamed():
    assert normalize_args(call("edit_file", file_path="a", old_string="b", new_string="c"))["args"] == {"path": "a", "old": "b", "new": "c"}
    assert normalize_args(call("multi_edit", path="a", edits='[{"oldText": "b", "newText": "c"}]'))["args"]["edits"] == [{"old": "b", "new": "c"}]
    assert normalize_args(call("read_file", path="a", offset=None, limit=None))["args"] == {"path": "a"}        # null for what they leave open
    foreign = call("server_tool", file_path="a", limit=None)
    assert normalize_args(foreign) is foreign


def test_several_edits_go_to_the_tool_for_them(tmp_path):
    from koda.tools.edit import make_editor_tools
    (tmp_path / "a.py").write_text("x = 1\ny = 1\n")
    calls, said = Calls(make_editor_tools(Workspace(tmp_path)), Gate(lambda n, a: n == "multi_edit"), Limits(9), Output()), []
    asyncio.run(calls.run([call("edit_file", path="a.py", edits=[{"old_text": "x = 1", "new_text": "x = 2"}, {"old": "y = 1", "new": "y = 2"}])], lambda m: said.append(m.content)))
    assert said[0].startswith("수정함") and (tmp_path / "a.py").read_text() == "x = 2\ny = 2\n"


def test_the_new_text_has_another_name_in_two_tools():
    assert normalize_args(call("patch_file", path="a", start_line=1, new="b"))["args"] == {"path": "a", "start_line": 1, "replacement": "b"}
    assert normalize_args(call("patch_file", path="a", replacement="b", new="c"))["args"] == {"path": "a", "replacement": "b", "new": "c"}
    assert normalize_args(call("write_file", path="a", text="b"))["args"] == {"path": "a", "content": "b"}


def test_odd_arguments_end_one_call_and_not_the_turn():
    @tool
    def wait(seconds: int, timeout: int = 5) -> str:
        """waits"""
        return "waited"

    # A server may describe its arguments as {"type": "object"} and no more.
    loose = StructuredTool(name="loose", description="x", args_schema={"type": "object"}, func=lambda **kw: "got it", coroutine=None)
    calls = Calls([wait, loose], Gate(lambda n, a: True), Limits(9), Output())
    said = []
    asyncio.run(calls.run([call("run_command", command="ls", timeout="infinity"), call("wait", seconds="nan"), call("loose", q="x")], lambda m: said.append(m.content)))
    assert "없다" in said[0] and "인자가 맞지 않아" in said[1] and said[2] == "got it"


@pytest.mark.parametrize("schema, note", [({"type": "object"}, False), ({"type": "object", "properties": None}, False), ({"type": "object", "properties": {}}, True), ({"type": "object", "properties": {"id": {"type": "string"}}}, True)])
def test_only_a_tool_that_names_its_arguments_can_miss_one(schema, note):
    class Newer(StructuredTool):
        @property
        def args(self) -> dict:         # as langchain-core 1.9.7 has it
            return (self.args_schema or {}).get("properties") or {}

    tool = Newer(name="search", description="x", args_schema=schema, func=lambda **kw: "got it", coroutine=None)
    said = []
    asyncio.run(Calls([tool], Gate(lambda n, a: True), Limits(9), Output()).run([call("search", q="x")], lambda m: said.append(m.content)))
    assert said[0].startswith("got it") and ("없는 인자라 무시했다: q" in said[0]) == note


def test_half_a_character_is_not_run_but_explained(tmp_path):
    # {"query": "[\\ud800-\\udbff]"} with one backslash each. No request could carry it back, and in place of it nothing would be found, or something else written.
    from koda.tools import make_all_tools
    ran = StructuredTool(name="type_text", description="x", args_schema={"type": "object", "properties": {"text": {"type": "string"}}}, func=lambda text: text, coroutine=None)
    calls = Calls([*make_all_tools(Workspace(tmp_path)), ran], Gate(lambda n, a: True), Limits(9), Output())
    said = []
    wanted = [call("search_text", query="[\ud800-\udbff]"), call("run_command", command="echo '\ud83d' > a.js"), call("write_file", path="a.js", content="\ud83d"), call("multi_edit", path="b", edits=[{"old": "\udc00", "new": "x"}]), call("type_text", text="\ud83d"), call("type_text", text="\U0001f680")]
    asyncio.run(calls.run(wanted, lambda m: said.append(m)))
    assert all(m.status == "error" and r"(\\ud83d)" in m.content and m.content.encode() for m in said[:5]) and said[5].content == "\U0001f680" and not (tmp_path / "a.js").exists()


def test_error_names_the_argument_that_is_not_there(tmp_path):
    from koda.tools.edit import make_editor_tools
    calls = Calls(make_editor_tools(Workspace(tmp_path)), Gate(None), Limits(9), Output())
    said = asyncio.run(calls.one(call("edit_file", path="a", find="b", new="c"))).content
    assert "old: Field required" in said and "없는 인자: find)" in said


@pytest.mark.parametrize("given, runs", [
    ({"command": "npm install", "cwd": "front end"}, {"command": "cd 'front end' || exit 1\nnpm install"}),
    ({"command": "ls", "workdir": "."}, {"command": "ls"}),
    ({"cmd": "npm run dev", "run_in_background": True}, {"command": "npm run dev", "background": True}),
    ({"command": "make", "timeout": 120000}, {"command": "make", "timeout": 120}),
    ({"command": "make", "timeout": 7200}, {"command": "make", "timeout": 7200}),
    ({"command": "make", "timeout": "120000"}, {"command": "make", "timeout": 120}),
    ({"command": "make", "timeout_ms": 5000}, {"command": "make", "timeout": 5}),
    ({"command": "make", "timeout_ms": "300"}, {"command": "make", "timeout": 1}),
    ({"command": "make", "timeout_ms": 5000, "timeout": 30}, {"command": "make", "timeout": 30}),
    ({"command": "make", "timeout": "soon"}, {"command": "make", "timeout": "soon"}),        # the tool says what is wrong with it
])
def test_shell_arguments_of_other_harnesses(given, runs):
    assert normalize_args(call("run_command", **given))["args"] == runs


def test_folder_argument_that_names_the_workspace_changes_nothing(tmp_path):
    (tmp_path / "src").mkdir()
    for folder in (str(tmp_path), str(tmp_path) + "/", str(tmp_path / "src" / "..")):
        assert normalize_args(call("run_command", command="ls", cwd=folder), tmp_path)["args"] == {"command": "ls"}
    inside = normalize_args(call("run_command", command="ls -la", cwd="src"), tmp_path)
    assert inside["args"]["command"].startswith("cd src || exit 1") and refused(Gate(no, tmp_path), inside) == ""


def test_folder_argument_does_not_hide_where_a_command_goes():
    assert "정적 차단" in refused(Gate(yes, "/Users/me/proj"), normalize_args(call("run_command", command="rm -rf x", cwd="/etc")))


# --- limits ---

def result(text="same", name="t"):
    return ToolMessage(text, tool_call_id="c1", name=name)


def test_limit_counts_down_warns_and_ends():
    limits = Limits(5)
    texts = []
    for i in range(5):
        assert limits.refusal(call("t", i=i)) is None
        texts.append(limits.noted(call("t", i=i), result(str(i))).content)
    assert "도구 호출 4/5회" in texts[3] and "도구 호출" not in texts[4]        # said once
    assert "상한" in limits.refusal(call("t", i=9)).content and limits.over


def test_warning_is_not_skipped_when_several_calls_run_at_once():
    limits = Limits(10)
    for i in range(9):
        limits.refusal(call("t", i=i))
    assert "9/10회" in limits.noted(call("t", i=0), result()).content


def test_identical_call_with_identical_result():
    limits, texts = Limits(100), []
    for _ in range(5):
        assert limits.refusal(call("t", x=1)) is None
        texts.append(limits.noted(call("t", x=1), result()).content)
    assert "되풀이" not in texts[1] and "3번 되풀이" in texts[2]
    assert [bool(limits.refusal(call("t", x=1))) for _ in range(3)] == [True] * 3 and "되풀이해" in limits.over
    other = Limits(100)
    for i in range(20):
        assert other.refusal(call("t", x=1)) is None
        other.noted(call("t", x=1), result(str(i)))         # something new every time


def test_same_blocks_with_new_ids_are_the_same_result():
    limits = Limits(100)
    for i in range(5):
        assert limits.refusal(call("snapshot")) is None
        r = limits.noted(call("snapshot"), Output().fit(ToolMessage([{"type": "text", "text": "loading", "id": f"lc_{i}"}], tool_call_id="c1", name="snapshot")))
    assert limits.refusal(call("snapshot")) and "5번 되풀이" in r.content


def test_round_of_calls_that_comes_again_and_again():
    limits, texts = Limits(100), []
    def step(x, out):
        if limits.refusal(call("t", x=x)):
            return False
        texts.append(limits.noted(call("t", x=x), result(out)).content)
        return True

    assert all(step(x, f"out {x}") for _ in range(5) for x in "abc")
    assert "3개을" not in texts[-1] and "같은 호출 3개를 5번" in texts[-1] and not step("a", "out a")
    assert step("d", "new") and step("a", "out a")          # something else in between is a way out
    edits = Limits(100)
    for i in range(12):         # the same check after different edits is ordinary work
        assert edits.refusal(call("edit", i=i)) is None and edits.refusal(call("check")) is None
        edits.noted(call("edit", i=i), result("ok"))
        assert "되풀이" not in edits.noted(call("check"), result("All checks passed!")).content


# --- output ---

def test_long_output_is_cut_with_a_way_back(tmp_path):
    store = ArtifactStore(tmp_path, "run1")
    full = "\n".join(f"line{i}" for i in range(200))
    r = Output(store, max_chars=100).fit(result(full, "run_command"))
    assert "read_artifact('001-run_command'" in r.content and "line0" in r.content and "line199" in r.content       # the end of a test run counts most
    assert "line150" in store.read_range("001-run_command", 145, 155)


def test_page_of_a_stored_output_says_where_to_go_on(tmp_path):
    store = ArtifactStore(tmp_path, "run1")
    store.save("run_command", "\n".join(f"line {i} " + "x" * 60 for i in range(300)))
    page = Output(store, max_chars=1000).fit(result(store.read_range("001-run_command", 1, 200), "read_artifact")).content
    last = int(page.rsplit("start_line=", 1)[1].split(")")[0])
    assert f"{last - 1}: line {last - 2} " in page and f"\n{last}: " not in page and "총 300줄" in page
    assert len(list(store.dir.glob("*.txt"))) == 1          # and is not stored once more


def test_list_of_blocks_is_cut_and_masked():
    blocks = [{"type": "text", "text": "a" * 80}, {"type": "text", "text": "ghp_" + "a1" * 12 + " " + "b" * 80}, {"type": "image", "url": "x"}]
    out = Output(max_chars=140).fit(ToolMessage(blocks, tool_call_id="c", name="t")).content
    assert len(out) < 260 and "절단" in out and "ghp_" not in out
    kept = Output().fit(ToolMessage(blocks, tool_call_id="c", name="t")).content
    assert "[REDACTED]" in kept and "image" in kept      # one text, because a text-only model refuses a request with a picture


def test_output_that_cannot_be_stored_is_still_cut():
    class Full:
        def save(self, name, content):
            raise OSError("read-only file system")

    assert "절단" in Output(Full(), max_chars=100).fit(result("x" * 5000)).content


def test_credentials_never_reach_the_model():
    assert "sk-ABCDEFGHIJKLMNOP1234" not in Output().fit(result("api_key=sk-ABCDEFGHIJKLMNOP1234", "read_file")).content


def test_each_kind_of_tool_has_its_own_cap_and_all_grow_with_the_window():
    size = lambda name, budget=DEFAULT_CONTEXT_BUDGET: len(Output(context_budget=budget).fit(result("x" * 100_000, name)).content)
    assert size("web_search_exa") < 3200 < size("list_files") < 8200 < size("run_command") < 12_300 < size("read_file") < 16_200
    assert size("list_files", DEFAULT_CONTEXT_BUDGET * 2) > 15_000


def test_results_of_one_reply_share_the_room():
    out = Output(context_budget=48_000)
    alone = len(out.fit(result("x" * 100_000, "read_file")).content)
    out.together = 10
    together = len(out.fit(result("x" * 100_000, "read_file")).content)
    assert alone > 6000 and 3800 < together < 4100 and together * 10 < 48_000 * 0.9
    out.together = 100
    assert len(out.fit(result("x" * 100_000, "read_file")).content) > 1500           # never so little that nothing can be read


def test_it_is_known_beforehand_what_will_be_cut():
    out = Output(max_chars=100)
    for name, size in (("read_file", 200), ("run_command", 150), ("list_files", 100)):
        for text in ("x" * size, "x" * (size + 1), "sk-ABCDEFGHIJKLMNOP1234 " * 10, "PASSWORD=abcdefgh\n" * 6):
            assert out.whole(name, text) == ("절단" not in out.fit(result(text, name)).content)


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
    assert "도구는 없다" in a.content and "touchy" in a.content and a.status == "error"
    assert "times" in b.content and "touchy 의 인자: path, times" in b.content
    assert c.content == "a*2" and [m.tool_call_id for m in (a, b, c)] == ["1", "2", "3"] and [ok for _, _, ok, _ in log.calls] == [True]


def test_arguments_the_tool_does_not_have_are_named():
    calls, _ = runner(touchy)
    a, b = play(calls, call("touchy", "1", path="a", times=2, encoding="cp949"), call("touchy", "2", path="a", times=2, description="look"))
    assert a.content.startswith("a*2") and "없는 인자라 무시했다: encoding." in a.content and b.content == "a*2"


def test_list_that_came_as_broken_json_says_where_it_broke():
    @tool
    def multi_edit(path: str, edits: list[dict]) -> str:
        """edits"""
        return "ok"

    calls, _ = runner(multi_edit)
    broken, fine = play(calls, call("multi_edit", "1", path="a", edits='[{"old": "hello", "new": "x"'), call("multi_edit", "2", path="a", edits='[{"old": "hello", "new": "x"}]'))
    assert "JSON 으로 읽히지 않는다" in broken.content and fine.content == "ok"


def test_many_reads_in_one_reply_come_in_pages(tmp_path):
    from koda.tools import make_all_tools
    from koda.workspace import Workspace
    for i in range(10):
        (tmp_path / f"n{i}.md").write_text("".join(f"{i} 번 회의 {n} 번째 줄에 적은 말입니다\n" for n in range(400)))
    calls = Calls(make_all_tools(Workspace(tmp_path)), Gate(yes), Limits(50), Output(context_budget=48_000))
    pages = play(calls, *(call("read_file", str(i), path=f"n{i}.md") for i in range(10)))
    assert all("총 400줄 중 1" in p.content and "offset=" in p.content for p in pages) and sum(len(p.content) for p in pages) < 42_000
    whole = play(calls, call("read_file", "x", path="n0.md"))[0]
    assert len(whole.content) > 6000            # one alone gets the usual page again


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
    assert "1" in str(a.content) and b.content == "(출력 없음)"
