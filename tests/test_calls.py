"""The way of a tool call: names, limits, permission, the tool, its output."""
from __future__ import annotations

import asyncio

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from koda.agent.calls import Calls, Gate, Limits, Output, normalize_args
from koda.agent.toollog import ToolLog
from koda.artifacts import ArtifactStore
from koda.config import DEFAULT_CONTEXT_BUDGET
from koda.tools import OWN_TOOLS, with_own_names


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
    (call("run_command", command="ls -la", background=True), no, "승인하지 않았습니다"),
    (call("something_of_a_server", x=1), no, "승인하지 않았습니다"),
    (call("run_command", command="sudo ls"), yes, "정적 차단"),
    (call("run_command", command="sudo ls"), auto, "정적 차단"),
    (call("run_command", command="git push --force"), auto, "HITL 필수"),
    (call("run_command", command="git push --force"), yes, ""),
])
def test_who_decides(c, approver, says):
    answer = refused(Gate(approver), c)
    assert (says in answer) if says else answer == ""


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
    foreign = call("server_tool", file_path="a")
    assert normalize_args(foreign) is foreign


@pytest.mark.parametrize("given, runs", [
    ({"command": "npm install", "cwd": "front end"}, {"command": "cd 'front end' && npm install"}),
    ({"command": "ls", "workdir": "."}, {"command": "ls"}),
    ({"cmd": "npm run dev", "run_in_background": True}, {"command": "npm run dev", "background": True}),
    ({"command": "make", "timeout": 120000}, {"command": "make", "timeout": 120}),
    ({"command": "make", "timeout": 600}, {"command": "make", "timeout": 600}),
])
def test_shell_arguments_of_other_harnesses(given, runs):
    assert normalize_args(call("run_command", **given))["args"] == runs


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
    assert "연속" not in texts[1] and "3번 연속" in texts[2]
    assert [bool(limits.refusal(call("t", x=1))) for _ in range(3)] == [True] * 3 and "되풀이해" in limits.over
    other = Limits(100)
    for i in range(20):
        assert other.refusal(call("t", x=1)) is None
        other.noted(call("t", x=1), result(str(i)))         # something new every time


def test_same_blocks_with_new_ids_are_the_same_result():
    limits = Limits(100)
    for i in range(5):
        assert limits.refusal(call("snapshot")) is None
        limits.noted(call("snapshot"), ToolMessage([{"type": "text", "text": "loading", "id": f"lc_{i}"}], tool_call_id="c1"))
    assert limits.refusal(call("snapshot"))


# --- output ---

def test_long_output_is_cut_with_a_way_back(tmp_path):
    store = ArtifactStore(tmp_path, "run1")
    full = "\n".join(f"line{i}" for i in range(200))
    r = Output(store, max_chars=100).fit(result(full, "run_command"))
    assert "read_artifact('001-run_command'" in r.content and "line0" in r.content and "line199" in r.content       # the end of a test run counts most
    assert "line150" in store.read_range("001-run_command", 145, 155)


def test_list_of_blocks_is_cut_and_masked():
    blocks = [{"type": "text", "text": "a" * 80}, {"type": "text", "text": "ghp_" + "a1" * 12 + " " + "b" * 80}, {"type": "image", "url": "x"}]
    out = Output(max_chars=140).fit(ToolMessage(blocks, tool_call_id="c", name="t")).content
    assert sum(len(b.get("text", "")) for b in out) < 260 and "절단" in out[-1]["text"] and "ghp_" not in str(out)
    kept = Output().fit(ToolMessage(blocks, tool_call_id="c", name="t")).content
    assert "[REDACTED]" in kept[1]["text"] and [b["type"] for b in kept] == ["text"] * 3 and "image" in kept[2]["text"]      # a text-only model refuses a request with a picture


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
    assert c.content == "a*2" and [m.tool_call_id for m in (a, b, c)] == ["1", "2", "3"] and [ok for _, _, ok, _ in log.calls] == [False, True]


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
