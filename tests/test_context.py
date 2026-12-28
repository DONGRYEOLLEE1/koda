"""The context window: its size, what makes room in it, and what a reply may take."""
from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool

from koda.agent.context import Context, count_tokens, schema_tokens, text_tokens
from koda.transcript import Transcript


def filled(steps=20, chars=4000, thought=0) -> Transcript:
    t = Transcript()
    t.user("이름은 snake_case 로 해줘")
    for i in range(steps):
        extra = {"reasoning_content": "생각 " * thought + f"그래서 {i} 를 읽는다"} if thought else {}
        t.ai(AIMessage("", tool_calls=[{"name": "read_file", "args": {"path": f"f{i}.py", "note": "n" * 600}, "id": f"c{i}"}], additional_kwargs=extra))
        t.tool(ToolMessage(f"{i} " + "x" * chars, tool_call_id=f"c{i}", name="read_file"))
    return t


def pairs_hold(messages) -> bool:
    open_calls = []
    for m in messages:
        if isinstance(m, ToolMessage):
            if m.tool_call_id not in open_calls:
                return False
            open_calls.remove(m.tool_call_id)
        else:
            if open_calls:
                return False
            open_calls = [c["id"] for c in getattr(m, "tool_calls", [])]
    return not open_calls


@pytest.mark.parametrize("text, real", [
    # counted with the tokenizer of Qwen4
    ("def foo(x: int) -> int:\n    return x + 1\n" * 20, 340), ("안녕하세요, 저는 코딩 에이전트입니다. " * 20, 203),
    ("17,53.4070,34623,2026-12-18\n" * 20, 560), ("=" * 400 + "\n", 7),
])
def test_estimate_is_near_the_truth(text, real):
    assert 0.7 * real < text_tokens(text) < 1.4 * real + 10


def test_estimate_counts_thinking_and_arguments():
    silent, thinking = AIMessage("ok"), AIMessage("ok", additional_kwargs={"reasoning_content": "t" * 4000})
    assert count_tokens([thinking]) - count_tokens([silent]) >= 700
    assert count_tokens([AIMessage("", tool_calls=[{"name": "write_file", "args": {"content": "word " * 1000}, "id": "1"}])]) > 800


def test_schemas_are_measured():
    @tool
    def big(x: str) -> str:
        """d"""
        return x
    big.description = "설명 " * 2000
    assert schema_tokens([]) == 0 and schema_tokens([big]) > 2000 and schema_tokens([object()]) == 4000


def test_size_is_what_the_server_counted_plus_what_came_after():
    t = filled(2, chars=400)
    c = Context(t, "system", [], 100_000)
    guess, counted = c.size()
    assert not counted
    t.ai(AIMessage("", tool_calls=[{"name": "read_file", "args": {}, "id": "z"}], usage_metadata={"input_tokens": 50_000, "output_tokens": 100, "total_tokens": 50_100}))
    t.tool(ToolMessage("x" * 4000, tool_call_id="z"))
    size, counted = c.size()
    assert counted and 51_000 < size < 51_600 and guess < 5000


def test_nothing_is_touched_while_there_is_room():
    t = filled(5)
    c = Context(t, "system", [], 100_000)
    assert not c.full and c.reply_limit() is None


def test_old_results_are_shortened_by_age():
    t = filled(40)
    c = Context(t, "system", [], 48_000)
    assert c.full
    before = c.size()[0]
    assert c.shorten() and not c.full and c.size()[0] < before * 0.6 and not c.shorten()
    view = t.view()
    assert pairs_hold(view) and view[0].content == "이름은 snake_case 로 해줘"
    kept = [len(m.content) for m in view if m.type == "tool"]
    assert kept == sorted(kept) and kept[0] < 700 and kept[-1] == kept[-3] > 4000       # the older the shorter, the newest whole
    oldest = view[2].content
    assert oldest.startswith("0 xxx") and oldest.endswith("xxx") and "recall(step=2)" in oldest
    assert len(view[1].tool_calls[0]["args"]["note"]) == 600                             # models copy the calls they see, shortened ones too
    assert len(t.entries) == 82 and t.entries[2].data["content"].endswith("x" * 4000)       # the log itself is whole


def test_result_that_has_been_shortened_never_grows_again():
    t = filled(40)
    c = Context(t, "system", [], 48_000)
    c.shorten()
    first = dict(t.limits)
    for i in range(40, 64):
        t.ai(AIMessage("", tool_calls=[{"name": "read_file", "args": {"path": f"f{i}.py"}, "id": f"c{i}"}]))
        t.tool(ToolMessage(f"{i} " + "x" * 4000, tool_call_id=f"c{i}", name="read_file"))
    assert c.full and c.shorten()
    assert all(t.limits[n] <= limit for n, limit in first.items()) and len(t.limits) > len(first)


def test_thinking_of_old_steps_keeps_its_end():
    t = filled(20, thought=500)
    Context(t, "system", [], 40_000).shorten()
    thought = t.view()[1].additional_kwargs["reasoning_content"]
    assert len(thought) < 400 and thought.endswith("그래서 0 를 읽는다")


def test_shortening_that_would_not_help_leaves_everything():
    t = filled(80, chars=300)
    c = Context(t, "system", [], 24_000)
    assert c.full and not c.shorten() and t.limits == {}


def test_record_stands_for_what_it_replaces():
    t = filled(20)
    c = Context(t, "system", [], 32_000)
    first = c.recent()
    c.replace("기록: 0부터 읽었다", first)
    view = t.view()
    assert view[0].content == "기록: 0부터 읽었다" and pairs_hold(view) and len(view) < 12 and not c.full
    t.user("다음")
    assert t.view()[-1].content == "다음"


def test_newest_step_stays_even_when_it_is_large():
    t = filled(3, chars=30_000)
    c = Context(t, "system", [], 16_000)
    first = c.recent()
    assert t.entries[first].kind == "ai" and first == 5


def test_first_request_alone_can_not_be_cut():
    t = Transcript()
    t.user("가" * 90_000)
    c = Context(t, "system", [], 32_000)
    assert not c.shorten() and c.recent() == 0


def finished(turns: int, thought: int = 3000, result: int = 2000) -> Transcript:
    t = Transcript()
    for i in range(turns):
        t.user(f"요청 {i}")
        for j in range(4):
            t.ai(AIMessage("", tool_calls=[{"name": "read_file", "args": {"path": f"{i}-{j}"}, "id": f"{i}-{j}"}], additional_kwargs={"reasoning_content": "think about it " * (thought // 15)}))
            t.tool(ToolMessage(f"{i}-{j} " + "line of code\n" * (result // 13), tool_call_id=f"{i}-{j}", name="read_file"))
        t.ai(AIMessage(f"{i}번을 끝냈다", additional_kwargs={"reasoning_content": "summing up " * 50}))
    return t


def test_thoughts_of_finished_work_go_before_the_next_request():
    t = finished(3)
    c = Context(t, "system", [], 32_000)
    before = c.size()[0]
    assert c.limit * 0.4 < before < c.limit and c.tidy()
    after = c.size()[0]
    assert after < before * 0.75
    view = t.view()
    assert all(len(m.additional_kwargs.get("reasoning_content") or "") <= 500 for m in view if m.type == "ai")
    assert all("자리를 아끼려고" not in m.content for m in view if m.type == "tool")          # results stay whole while there is room for them
    assert not c.tidy()                                                                     # and nothing is done twice


def test_little_is_not_worth_reading_everything_again():
    t = finished(3, thought=100)
    assert not Context(t, "system", [], 20_000).tidy()          # no thoughts to speak of
    assert not Context(finished(3), "system", [], 122_000).tidy()               # plenty of room


def test_results_go_too_when_thoughts_are_not_enough():
    t = finished(6, thought=1500, result=6000)
    c = Context(t, "system", [], 48_000)
    assert c.size()[0] > c.limit * 0.7 and c.tidy()
    tools = [m.content for m in t.view() if m.type == "tool"]
    assert "자리를 아끼려고" in tools[0] and len(tools[0]) < len(tools[-1])
    kept = dict(t.limits)
    t.user("다음")
    assert not c.shorten() or all(t.limits.get(n, 0) <= c_ for n, c_ in kept.items())         # what is short never grows again


def test_reply_gets_what_the_prompt_leaves():
    t = filled(36)
    c = Context(t, "system", [], 32_000)
    assert 1024 <= c.reply_limit() <= 8192                          # nearly full: at least the room that is kept free
    small = Context(filled(1), "system", [], 32_000)
    assert 20_000 < small.reply_limit() < 32_000
    small.cap_reply(4096)
    assert small.reply_limit() == 4096


def test_refused_prompt_makes_the_window_smaller():
    t = filled(20)
    c = Context(t, "system", [], 1_000_000)
    assert not c.full
    c.smaller()
    assert c.full and c.window < 40_000


def test_a_step_of_a_finished_request_holds_nothing_back():
    t = filled(1)
    t.ai(AIMessage("읽었다"))
    for i in range(30):
        t.user(f"질문 {i}")
        t.ai(AIMessage("의견 " * 1500))
    request = t.user("마지막 질문").n
    c = Context(t, "system", [], 32_000)
    c.request = request
    first = c.recent()
    assert c.full and first > 40 and c.old(first)
    c.replace("기록", first)
    assert not c.full and c.transcript.view()[-1].content.endswith("마지막 질문")


def test_a_step_of_an_interrupted_request_holds_nothing_back_either():
    t = filled(1)
    t.note("stopped", "멈췄다")
    for i in range(30):
        request = t.user(f"질문 {i}").n
        t.ai(AIMessage("의견 " * 1500))
    c = Context(t, "system", [], 32_000)
    c.request = request
    assert c.full and c.recent() > 40 and c.old(c.recent())


def test_shares_are_of_what_the_tools_leave():
    t = filled(12)
    small, large = Context(t, "system", [], 32_000), Context(t, "규칙 " * 8000, [], 32_000)
    assert large.space < small.space / 2 and large.recent() > small.recent()
    text = "기록 " * 4000
    assert small.fits_record(text) and not large.fits_record(text)


def test_a_long_request_gets_room_of_its_own_up_to_half_of_the_space():
    c = Context(filled(1), "system", [], 122_000)
    words = lambda tokens: "word " * int(tokens / 0.9)
    rest = words(20_000)
    assert c.fits_record(rest) and not c.fits_record(rest + words(15_000)) and c.fits_record(rest + words(15_000), words(15_000))
    assert not c.fits_record(rest + words(40_000), words(40_000)) and not c.fits_record(rest + words(8000), words(90_000))
