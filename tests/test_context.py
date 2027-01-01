"""The context window: its size, what makes room in it, and what a reply may take."""
from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool

from koda.agent.context import MEMO, Context, count_tokens, schema_tokens, text_tokens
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


@pytest.mark.parametrize("cut", [False, True])
@pytest.mark.parametrize("measured", [False, True])
def test_one_size_calculation_looks_up_the_last_cut_once(monkeypatch, cut, measured):
    t = filled(80, chars=80)
    if cut:
        t.add("short", limits={2: 60})
    c = Context(t, "system", [], 100_000)
    expected = c.fixed + count_tokens(t.view())
    if measured:
        t.ai(AIMessage("text", usage_metadata={"input_tokens": 4000, "output_tokens": 10, "total_tokens": 4010}))
        expected = int((expected + count_tokens([t.last("ai").message])) * (4000 / expected))
    marker, lookups = Transcript.changed_at, []
    monkeypatch.setattr(Transcript, "changed_at", property(lambda log: lookups.append(1) or marker.fget(log)))
    assert c.size() == expected and len(lookups) == 1


def test_new_system_prompt_after_compaction_updates_the_budget(tmp_path):
    from harness import Run

    loop = Run(tmp_path, []).agent.loop
    before, schemas = loop.context.fixed, loop.context.fixed - count_tokens([loop.system])
    loop.transcript.user("Please continue")
    longer = loop.system.content + "x" * 16000
    loop._new_head = lambda: longer
    loop.start_over(1)
    assert loop.context.fixed == before + 4000 == schemas + count_tokens([loop.system])
    assert loop.context.size() == loop.context.fixed + count_tokens(loop.transcript.view())


def test_token_counts_and_summary_calibration_follow_the_model_after_resume(tmp_path):
    t = Transcript(tmp_path / "session.jsonl")
    t.user("message")
    guess = Context(t, "system", [], 100_000).size()
    usage = {"input_tokens": 3 * guess, "output_tokens": 20, "total_tokens": 3 * guess + 20}
    t.ai(AIMessage("answer", usage_metadata=usage), meter="a")
    t = Transcript.load(t.path)
    assert t.counted_by("a") == t.counted == usage["total_tokens"] and t.counted_by("b") == 0

    def sized(meter):
        context = Context(t, "system", [], 100_000, meter=meter)
        return context.size(), context.fixed + count_tokens(t.view())

    for meter, ratio in (("a", 3), ("b", 1)):
        size, estimate = sized(meter)
        assert size == estimate * ratio
    t.add(SUMMARY, text="summary", keep=1, ratio=3, meter="a")
    t = Transcript.load(t.path)
    assert t.counted_by("a") == 0
    for meter, ratio in (("a", 3), ("b", 1)):
        size, estimate = sized(meter)
        assert size == estimate * ratio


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
    t.add(SUMMARY, text="Summary: read from 0 on", keep=c.recent())
    view = t.view()
    assert view[0].content == "Summary: read from 0 on" and pairs_hold(view) and len(view) < 12 and not c.full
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


def read_at_once(*sizes, before=0) -> Transcript:
    """Files of so many characters read in one step, behind another step that took `before` characters."""
    t = Transcript()
    t.user("다 읽어줘")
    if before:
        t.ai(AIMessage("", tool_calls=[{"name": "run_command", "args": {"command": "./once"}, "id": "first"}]))
        t.tool(ToolMessage("한" * before, tool_call_id="first", name="run_command"))
    t.ai(AIMessage("", tool_calls=[{"name": "read_file", "args": {}, "id": str(i)} for i in range(len(sizes))]))
    for i, n in enumerate(sizes):
        t.tool(ToolMessage("가나다 " * (n // 4), tool_call_id=str(i), name="read_file"))
    return t


def lengths(t: Transcript) -> list[int]:
    return [len(m.content) for m in t.view() if m.type == "tool"]


@pytest.mark.parametrize("sizes, whole", [
    ([30_000] * 6 + [400], [6]),                    # not one of the large ones fits, so they share the room
    ([6_600] * 8 + [400], [0, 1, 2, 3, 8]),         # as many as there is room for, in their order
    ([90_000, 6_000, 6_000, 400], [1, 2, 3]),       # one that fits nowhere takes nothing from the others, and has what they leave
])
def test_files_read_at_once_stay_whole_as_far_as_there_is_room(sizes, whole):
    # Of 24 notes read in one step each kept 40 %, the agent took the halves for the whole, and a table made from them was wrong in every fourth field.
    t = read_at_once(*sizes)
    c = Context(t, "system", [], 32_000)
    assert c.squeeze() and c.size() < c.limit * 1.02
    seen = lengths(t)
    assert [i for i, n in enumerate(seen) if n == sizes[i]] == whole
    cut = [n for i, n in enumerate(seen) if i not in whole]
    assert max(cut) - min(cut) <= 4 and min(cut) > 900 and (len(cut) != 1 or cut[0] > 6_000)


def test_what_came_before_a_burst_of_results_stays_word_for_word():
    # The one thing that could be read only once stood in front of 24 files, and its 1,400 characters went for a summary while they stayed.
    t = read_at_once(*[6_000] * 12, before=1_400)
    c = Context(t, "system", [], 32_000)
    assert c.full and c.burst() and not c.full and lengths(t)[0] == 1_400 and t.last(SUMMARY) is None
    small = filled(6, chars=8_000)
    small.add(SUMMARY, text="summary " * 5_000, keep=1)
    for more in (read_at_once(*[6_000] * 12, before=12_000), filled(20), small):          # there is something to win in front of them, or they are not what is too much
        c = Context(more, "system", [], 32_000)
        assert c.full and not c.burst() and more.last("short") is None


def test_unread_results_wait_while_the_agent_writes_its_memo():
    t = read_at_once(*[6_000] * 40, before=12_000)
    c = Context(t, "system", [], 32_000)
    assert c.reply_limit() < 2000
    with c.room_for_a_memo():
        assert c.reply_limit() > c.memo_room and max(lengths(t)[1:]) <= 100 and lengths(t)[0] == 12_000
        assert c.reply_limit(beside=1000) == c.reply_limit() - 1000
        t.note("memo", "what it has written down")
    assert lengths(t) == [12_000] + [6_000] * 40 and t.last("short") is None         # nor does a koda that is killed meanwhile find them cut
    small = read_at_once(6_000, before=60_000)
    with Context(small, "system", [], 80_000).room_for_a_memo():        # there is room for a memo as it is
        assert small.last("short") is None


def test_results_nobody_has_read_outlive_the_request_that_was_stopped():
    t = read_at_once(*[6_000] * 3, before=30_000)
    read = t.last("ai").n
    t.note("stopped", "stopped")
    c = Context(t, "system", [], 32_000)
    c.request = t.user("계속해").n
    assert c.recent() == read
    t.ai(AIMessage("이어서 하겠다"))
    assert c.recent() > read          # now it has


def test_reply_gets_what_the_prompt_leaves():
    c = Context(filled(36), "system", [], 60_000)
    assert 15_000 < c.reply_limit() < 60_000 - c.size() and c.reply_limit(short=True) == 10_000
    small = Context(filled(1), "system", [], 32_000)
    assert 20_000 < small.reply_limit() < 32_000


def test_what_a_server_counts_holds_for_a_reply_that_is_kept_without_its_usage():
    c = Context(filled(5), "system", [], 100_000, meter="another")
    guess = c.size()
    c.measure({"input_tokens": 2 * guess})
    c.transcript.ai(AIMessage("cut"), meter="another")
    assert abs(c.size() - 2 * guess) < 20
    c.measure(None)
    assert abs(c.size() - 2 * guess) < 20


def test_a_memo_gets_half_of_a_short_reply():
    t = Transcript()
    t.user("a" * 112_000)
    c = Context(t, "system", [], 32_000)
    assert 3_000 < c.reply_limit() < 4_000 and c.memo_room == c.reply_limit() // 2
    assert Context(t, "system", [], 80_000).memo_room == MEMO


@pytest.mark.parametrize("ended", ["answer", "stop"])
def test_a_step_of_an_older_request_holds_nothing_back(ended):
    t = filled(1)
    t.ai(AIMessage("읽었다")) if ended == "answer" else t.note("stopped", "stopped")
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


def test_a_medium_local_window_has_space_for_more_history_before_compacting():
    t = Transcript()
    t.user("a" * 190_000)
    local = Context(t, "system", [], 65_536, local=True)
    assert not local.full and Context(t, "system", [], 65_536).full
    assert 12_000 < local.reply_limit() < 19_000
    assert local.limit == 52_429
    assert Context(t, "system", [], 16_384, local=True).limit == 16_384 - 16_384 // 3
    assert Context(t, "system", [], 122_000).limit == 96_000


def test_a_legacy_measurement_does_not_override_a_known_servers_budget():
    t = Transcript()
    t.user("original request")
    t.ai(AIMessage("answer", usage_metadata={"input_tokens": 9000, "output_tokens": 500, "total_tokens": 9500}))
    assert t.counted == 9500 and t.counted_by("new server") == 0
    t.add(SUMMARY, text="before", keep=1, ratio=5)
    assert t.ratio == 5 and t.ratio_for("new server") == 1
    assert "answer" in t.view()[-1].text
