"""The context window: its size, what makes room in it, and what a reply may take."""
from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool

from koda.agent.context import Context, count_tokens, schema_tokens, text_tokens
from koda.transcript import SUMMARY, Transcript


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
])
def test_estimate_is_near_the_truth(text, real):
    assert 0.5 * real < text_tokens(text) < 1.5 * real


def test_a_name_that_is_no_utf8_has_a_size():
    assert text_tokens("caf\udce9.txt") == 3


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
    assert schema_tokens([]) == 0 and schema_tokens([big]) > 2000


def test_size_is_what_the_server_counted_plus_what_came_after():
    t = filled(2, chars=400)
    c = Context(t, "system", [], 100_000)
    guess = c.size()
    # Most of the reply was a thought that is not sent again.
    used = {"input_tokens": 3 * guess, "output_tokens": 9000, "total_tokens": 3 * guess + 9000}
    t.ai(AIMessage("", tool_calls=[{"name": "read_file", "args": {}, "id": "z"}], usage_metadata=used))
    t.tool(ToolMessage("1 2 3 4 " * 500, tool_call_id="z"))
    assert abs(c.size() - 3 * (guess + 1000)) < 100         # what has come since is counted as the server counts


def test_nothing_is_touched_while_there_is_room():
    t = filled(5)
    c = Context(t, "system", [], 100_000)
    assert not c.full and c.reply_limit() is None


def test_old_results_keep_their_two_ends_and_the_newest_stay_whole():
    t = filled(40, chars=8000)
    c = Context(t, "system", [], 100_000)
    before = c.size()
    assert c.full and c.shorten() and not c.full and c.size() < c.limit / 2 + 100 < before
    view = t.view()
    assert pairs_hold(view) and view[0].content == "이름은 snake_case 로 해줘"
    kept = [len(m.content) for m in view if m.type == "tool"]
    assert set(kept[:30]) <= {999, 1000} and kept[-1] == kept[-5] > 8000
    oldest = view[2].content
    assert oldest.startswith("0 xxx") and oldest.endswith("xxx") and "recall(step=2)" in oldest
    assert len(view[1].tool_calls[0]["args"]["note"]) == 600                             # models copy the calls they see, shortened ones too
    assert len(t.entries) == 82 and t.entries[2].data["content"].endswith("x" * 8000)       # the log itself is whole


@pytest.mark.parametrize("steps, chars, whole", [(26, 16_000, range(5, 7)), (85, 4600, range(7, 11))])        # 24,000 tokens, and 12,000 where so many ends are left
def test_more_steps_stay_whole_where_that_frees_enough(steps, chars, whole):
    t = filled(steps, chars=chars)
    c = Context(t, "system", [], 122_000)
    assert c.full and c.shorten() and c.size() < c.limit - c.space // 2 + 100
    assert sum(len(m.content) > 1000 for m in t.view() if m.type == "tool") in whole


def test_shortening_that_would_not_last_leaves_everything():
    t = filled(80, chars=300)
    c = Context(t, "system", [], 24_000)
    assert c.full and not c.shorten() and t.limits == {}


def test_thoughts_of_old_steps_go_and_the_newest_stay():
    t = filled(45, thought=700)
    Context(t, "system", [], 100_000).shorten()
    thoughts = [m.additional_kwargs.get("reasoning_content", "") for m in t.view() if m.type == "ai"]
    assert not any(thoughts[:30]) and thoughts[-1].endswith("그래서 44 를 읽는다")


def test_a_summary_stands_for_what_it_replaces():
    t = filled(20)
    c = Context(t, "system", [], 32_000)
    t.add(SUMMARY, text="요약: 0부터 읽었다", keep=c.recent())
    view = t.view()
    assert view[0].content == "요약: 0부터 읽었다" and pairs_hold(view) and len(view) < 12 and not c.full
    t.user("다음")
    assert t.view()[-1].content == "다음"


def test_newest_step_stays_even_when_it_is_large():
    t = filled(3, chars=30_000)
    c = Context(t, "system", [], 16_000)
    assert c.recent() == 5 and t.entries[5].kind == "ai"


def test_first_request_alone_can_not_be_cut():
    t = Transcript()
    t.user("가" * 90_000)
    c = Context(t, "system", [], 32_000)
    assert not c.shorten() and not c.squeeze() and c.recent() == 0


def test_results_of_a_step_that_is_too_large_share_the_room():
    t = Transcript()
    t.user("다 읽어줘")
    sizes = [30_000] * 6 + [400]
    t.ai(AIMessage("", tool_calls=[{"name": "read_file", "args": {}, "id": str(i)} for i in range(7)]))
    for i, n in enumerate(sizes):
        t.tool(ToolMessage("가나다 " * (n // 4), tool_call_id=str(i), name="read_file"))
    c = Context(t, "system", [], 32_000)
    assert c.squeeze() and c.size() < c.limit * 1.02
    shown = [len(m.content) for m in t.view() if m.type == "tool"]
    assert len(set(shown[:6])) == 1 and shown[0] > 4500 and shown[6] == 400


def test_reply_gets_what_the_prompt_leaves():
    c = Context(filled(36), "system", [], 60_000)
    assert 15_000 < c.reply_limit() < 60_000 - c.size() and c.reply_limit(short=True) == 10_000
    small = Context(filled(1), "system", [], 32_000)
    assert 20_000 < small.reply_limit() < 32_000


@pytest.mark.parametrize("ended", ["answer", "stop"])
def test_a_step_of_an_older_request_holds_nothing_back(ended):
    t = filled(1)
    t.ai(AIMessage("읽었다")) if ended == "answer" else t.note("stopped", "멈췄다")
    for i in range(30):
        t.user(f"질문 {i}")
        t.ai(AIMessage("의견 " * 1500))
    c = Context(t, "system", [], 32_000)
    c.request = t.user("마지막 질문").n
    assert c.full and c.recent() > 40 and c.old(c.recent())


def test_shares_are_of_what_the_tools_leave():
    t = filled(12)
    small, large = Context(t, "system", [], 48_000), Context(t, "규칙 " * 12_000, [], 48_000)
    assert large.space < small.space / 2 and large.recent() > small.recent()
    assert large.summary_room < small.summary_room / 2 and large.memo_room < small.memo_room
