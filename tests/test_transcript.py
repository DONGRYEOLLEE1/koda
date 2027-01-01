"""The log of a session and the view a model gets of it."""
from __future__ import annotations

import json
import os

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from koda.notes import note_kind
from koda.transcript import Transcript


def step(t: Transcript, i: int, text="내용", **extra) -> None:
    t.ai(AIMessage("", tool_calls=[{"name": "read_file", "args": {"path": f"f{i}"}, "id": f"c{i}"}], additional_kwargs=extra, response_metadata={"finish_reason": "tool_calls", "logprobs": 1}))
    t.tool(ToolMessage(text, tool_call_id=f"c{i}", name="read_file"))


def shape(messages):
    return [(m.type, m.content, getattr(m, "tool_calls", None), dict(m.additional_kwargs), getattr(m, "status", "")) for m in messages]


def test_a_line_that_a_full_disk_has_cut_does_not_spoil_the_next(tmp_path, monkeypatch):
    t = Transcript(tmp_path / "s.jsonl")
    t.user("하나")
    write, room = os.write, [10]

    def full(fd, data):
        if room[0] == 0:
            raise OSError(28, "No space left on device")
        n = write(fd, data[:room[0]])
        room[0] -= n
        return n

    monkeypatch.setattr(os, "write", full)
    with pytest.raises(OSError):
        t.ai(AIMessage("이 줄은 반만 들어간다"))
    monkeypatch.setattr(os, "write", write)
    t.ai(AIMessage("둘"))
    assert [e.kind for e in Transcript.load(t.path).entries] == ["user", "ai"] and not t.outdated and len(t.entries) == 2


def test_an_answer_that_was_cut_and_went_on_is_one(tmp_path):
    t = Transcript(tmp_path / "s.jsonl")
    t.user("설명해줘")
    step(t, 1)
    t.ai(AIMessage("값은 1"))
    t.note("cut", "go on writing")
    t.note("cut", "go on writing")
    t.ai(AIMessage("0 이다."))
    assert t.answer == "값은 10 이다."
    t.note("verify", "not so")
    step(t, 2)
    assert t.answer == "값은 10 이다."          # the newest there is, whatever became of it
    t.ai(AIMessage("단위는 m"))
    t.note("cut", "go on writing")
    assert t.answer == ""                       # half of one
    t.user("표도 붙여줘")                       # said while the first half was written
    t.ai(AIMessage("m 다."))
    assert t.answer == "단위는 mm 다." == t.answer_since(7) and t.answer_since(len(t.entries)) == ""


def test_an_answer_that_koda_has_sent_back_is_none(tmp_path):
    t = Transcript(tmp_path / "s.jsonl")
    t.user("고쳐줘")
    t.ai(AIMessage("다 고쳤습니다."))
    t.note("no_work", "nothing was done")
    step(t, 1)
    assert t.answer == ""
    t.ai(AIMessage("이제 고쳤습니다."))
    assert t.answer == "이제 고쳤습니다."


def test_what_is_read_back_is_what_was_sent(tmp_path):
    t = Transcript(tmp_path / "s" / "a.jsonl")
    t.user("고쳐줘 👍")
    step(t, 1, reasoning_content="먼저 본다")
    t.note("verify", "something is missing")
    t.ai(AIMessage([{"type": "text", "text": "끝"}, {"type": "reasoning", "id": "r1"}], usage_metadata={"input_tokens": 5, "output_tokens": 1, "total_tokens": 6}))
    back = Transcript.load(t.path)
    assert shape(back.view()) == shape(t.view()) and back.counted == 6
    assert os.stat(t.path).st_mode & 0o077 == 0         # tool results can hold what only the user may read


def test_every_message_is_on_disk_at_once(tmp_path):
    t = Transcript(tmp_path / "a.jsonl")
    t.user("하나")
    assert len(t.path.read_text().splitlines()) == 1
    t.ai(AIMessage("", tool_calls=[{"name": "run_command", "args": {"command": "x"}, "id": "c"}]))
    assert json.loads(t.path.read_text().splitlines()[-1])["calls"][0]["name"] == "run_command"        # before the tool has run


def test_killed_in_the_middle_of_a_call(tmp_path):
    t = Transcript(tmp_path / "a.jsonl")
    t.user("하나")
    t.ai(AIMessage("", tool_calls=[{"name": "write_file", "args": {}, "id": "a"}, {"name": "run_command", "args": {}, "id": "b"}]))
    t.tool(ToolMessage("Created: a.py", tool_call_id="a", name="write_file"))
    with open(t.path, "a") as f:
        f.write('{"n": 3, "kind": "tool", "call": "b", "cont')           # the line that was being written
    before = t.path.read_bytes()
    back = Transcript.load(t.path)
    assert back.unfinished == 0 and t.path.read_bytes() == before           # another koda may still be at work in it
    back.mend()
    results = [m for m in back.view() if m.type == "tool"]
    assert [m.tool_call_id for m in results] == ["a", "b"] and "It is not known how far it got" in results[1].content
    assert back.unfinished < 0 and "koda was closed" in back.view()[-1].content
    back.mend()
    back.user("계속")
    again = Transcript.load(t.path)
    assert shape(again.view()) == shape(back.view()) and again.view()[-1].content.endswith("before you do the same work again.)\n\n계속")


def test_view_only_grows_at_its_end():
    t = Transcript()
    t.user("하나")
    views = []
    for i in range(4):
        step(t, i)
        views.append(shape(t.view()))
    t.ai(AIMessage("답"))
    t.user("둘")
    views.append(shape(t.view()))
    assert all(b[:len(a)] == a for a, b in zip(views, views[1:]))


def test_messages_in_the_user_s_place_are_one():
    t = Transcript()
    t.user("하나")
    t.note("stopped", "it was stopped")
    t.user("다시")
    view = t.view()
    assert [m.type for m in view] == ["human"] and view[0].content == "하나\n\nit was stopped\n\n다시" and not note_kind(view[0])
    t.ai(AIMessage("답"))
    t.note("verify", "a")
    t.note("limit", "b")
    assert note_kind(t.view()[-1]) == "limit"
    assert t.view()[-1].content == "a\n\nb" and len(t.view()) == 3


def test_cuts_change_the_view_and_not_the_log(tmp_path):
    t = Transcript(tmp_path / "a.jsonl")
    t.user("하나")
    for i in range(6):
        step(t, i, "긴 결과 " * 200)
    t.add("short", limits={1: 0, 2: 256, 4: 256, 6: 512})
    assert ["To save room" in m.content for m in t.view() if m.type == "tool"] == [True, True, True, False, False, False]
    assert shape(Transcript.load(t.path).view()) == shape(t.view())
    t.add("record", text="a summary", keep=9)
    view = t.view()
    assert view[0].content == "a summary" and len(view) == 5 and len(t.entries) == 15 and t.counted == 0


def test_damaged_line_costs_only_itself(tmp_path):
    t = Transcript(tmp_path / "a.jsonl")
    t.user("하나")
    t.ai(AIMessage("답"))
    lines = t.path.read_text().splitlines()
    t.path.write_text("\n".join([lines[0], "{broken", lines[1]]) + "\n")
    assert [m.content for m in Transcript.load(t.path).view()] == ["하나", "답"]


def test_numbers_and_legacy_escapes_match_the_original_json_reader(tmp_path):
    path = tmp_path / "s.jsonl"
    numbers = b'[1234567890123456789012345678901234567890,-0.0,1.23456789012345678901234567,1e9999,1e-9999]'
    nested = b'[' * 230 + b'1' + b']' * 230
    rows = [
        b'{"kind":"user","text":"first","at":1899361228.981,"values":' + numbers + b'}',
        b'{"kind":"future","details":' + nested + b'}',
        b'{"kind":"user","text":"caf\\udce9.txt","values":' + numbers + b'}',
    ]
    original = b"\n".join(rows) + b"\n"
    path.write_bytes(original)
    log = Transcript.load(path)
    assert log.intact and len(log.entries) == 3
    for entry, line in zip(log.entries, rows, strict=True):
        expected = json.loads(line)
        assert entry.at == expected.pop("at", 0.0) and entry.kind == expected.pop("kind")
        assert entry.data == expected
        assert json.dumps(entry.data) == json.dumps(expected)       # includes the numeric types and signed zero
    assert log.view()[-1].content.encode("utf-8") == "first\n\ncaf\ufffd.txt".encode("utf-8")
    assert log.entries[2].data["text"] == "caf\udce9.txt" and path.read_bytes() == original


def test_a_partial_value_cannot_become_a_complete_record(tmp_path):
    path = tmp_path / "s.jsonl"
    path.write_bytes(b'{"n":0,"kind":"user","text":"first"}\n{"n":1,"kind":"user","text":"partial"')
    log = Transcript.load(path)
    assert not log.intact and not log.damaged and log.asked == "first" and len(log.entries) == 1


@pytest.mark.parametrize("missing", ["", "{broken", '{"n":1,"kind":"user"}', "[]", "null"])
def test_a_gap_does_not_move_requests_or_the_limits_on_later_steps(tmp_path, missing):
    t = Transcript(tmp_path / "s.jsonl")
    t.user("first")
    t.ai(AIMessage("lost"))
    t.end()
    t.user("second")
    step(t, 1, "details" * 600)
    t.add("short", limits={4: 0, 5: 128})
    t.add("record", text="first summarized", keep=3)
    t.ai(AIMessage("last answer"))
    lines = t.path.read_text().split("\n")
    lines[1:2] = [missing] if missing else []
    t.path.write_text("\n".join(lines))
    original = t.path.read_bytes()

    back = Transcript.load(t.path)
    assert back.damaged and back.entries[1].kind == "gone"
    assert back.start == back.unfinished == 3 and back.asked == "second"
    assert back.limits == {4: 0, 5: 128}
    assert shape(back.view()) == shape(t.view())
    assert back.requests(len(back.entries)) == t.requests(len(t.entries))
    assert t.path.read_bytes() == original
    back.end()
    after = Transcript.load(t.path)
    assert after.entries[-1].n == 9 and after.unfinished == -1
    assert t.path.read_bytes().startswith(original)


def test_untrusted_numbers_do_not_allocate_space_or_replace_existing_steps(tmp_path):
    path = tmp_path / "old.jsonl"
    rows = [
        {"kind": "user", "text": "old"},
        {"n": 0, "kind": "user", "text": "conflicting"},
        {"n": -1, "kind": "user", "text": "negative"},
        {"n": 10**80, "kind": "user", "text": "far away"},
        {"n": 1, "kind": "ai", "content": "answer"},
        {"n": 2, "kind": "future", "opaque": [None, "text"]},
        {"n": 3, "kind": "end"},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    back = Transcript.load(path)
    assert back.damaged and [e.n for e in back.entries] == [0, 1, 2, 3]
    assert [m.content for m in back.view()] == ["old", "answer"]
    assert back.entries[2].data == {"opaque": [None, "text"]}
    assert back.user("again").n == 4 and Transcript.load(path).asked == "again"


@pytest.mark.parametrize("number", [3, 9])
def test_appending_does_not_make_an_earlier_outlier_valid(tmp_path, number):
    path = tmp_path / "s.jsonl"
    path.write_text('{"n":0,"kind":"user","text":"first"}\n' + json.dumps({"n": number, "kind": "user", "text": "outlier"}) + "\n")
    log = Transcript.load(path)
    assert log.damaged and log.user("second").n == 1 and log.user("third").n == 2
    assert [e.data["text"] for e in Transcript.load(path).entries] == ["first", "second", "third"]


@pytest.mark.parametrize("bad", [
    {"kind": "user"}, {"kind": "note", "text": "missing note type"}, {"kind": "ai", "content": "", "calls": [{}]},
    {"kind": "ai", "content": [{"type": "text", "text": {"value": "broken"}}]},
    {"kind": "tool", "content": "missing id"}, {"kind": "short", "limits": {"evil": 0}}, {"kind": "short", "limits": {"0": -1}},
    {"kind": "record", "text": "oops", "keep": 99}, {"kind": "snapshot"}, {"kind": "edit"}, {"kind": "agent", "call": "id"},
])
def test_bad_but_parseable_entries_do_not_poison_the_view(tmp_path, bad):
    t = Transcript(tmp_path / "s.jsonl")
    t.user("ok")
    with t.path.open("a") as stream:
        stream.write(json.dumps({"n": 1, **bad}) + "\n")
    back = Transcript.load(t.path)
    assert back.damaged and back.asked == back.view()[0].content == "ok"
    assert back.ai(AIMessage("answer")).n == 1
    assert Transcript.load(t.path).answer == "answer"


def test_a_broken_count_does_not_hide_a_valid_answer(tmp_path):
    path = tmp_path / "s.jsonl"
    rows = [
        {"kind": "user", "text": "question"},
        {"kind": "ai", "content": "answer", "meta": True, "usage": {"input_tokens": 1}},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    log = Transcript.load(path)
    assert log.damaged and log.answer == log.view()[-1].content == "answer"
    assert not log.counted and not log.view()[-1].response_metadata


@pytest.mark.parametrize("missing", ["ai", "tool"])
def test_legacy_logs_with_unpaired_calls_remain_usable(tmp_path, missing):
    path = tmp_path / "s.jsonl"
    rows = [
        {"kind": "user", "text": "question"},
        {"kind": "ai", "content": "", "calls": [{"id": "0", "name": "read_file", "args": {}}]},
        {"kind": "tool", "call": "0", "name": "read_file", "content": "output", "ok": True},
        {"kind": "end"},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows if row["kind"] != missing))
    log = Transcript.load(path)
    assert log.damaged and [m.content for m in log.view()] == ["question"]


def test_an_unnumbered_ambiguous_reply_still_ends_the_previous_one(tmp_path):
    path = tmp_path / "s.jsonl"
    call = {"id": "0", "name": "read_file", "args": {"path": "a"}}
    rows = [
        {"kind": "user", "text": "question"},
        {"kind": "ai", "content": "", "calls": [call]},
        {"kind": "ai", "content": "", "calls": [call, {**call, "args": {"path": "b"}}]},
        {"kind": "tool", "call": "0", "name": "read_file", "content": "ambiguous", "ok": True},
        {"kind": "ai", "content": "answer"},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    log = Transcript.load(path)
    assert log.damaged and not log.call_of(log.entries[3])
    assert [m.content for m in log.view()] == ["question", "answer"]


def test_a_torn_last_line_does_not_take_the_next_number(tmp_path):
    t = Transcript(tmp_path / "s.jsonl")
    t.user("ok")
    with t.path.open("ab") as stream:
        stream.write(b'{"n":1,"kind":"ai","content":"\xe2')
    before = t.path.read_bytes()
    back = Transcript.load(t.path)
    assert not back.damaged and t.path.read_bytes() == before
    assert back.ai(AIMessage("answer")).n == 1
    assert t.path.read_bytes().startswith(before + b"\n")
    assert [m.content for m in Transcript.load(t.path).view()] == ["ok", "answer"]


@pytest.mark.parametrize("missing", [1, 2])
def test_missing_call_or_result_never_crosses_into_the_next_request(tmp_path, missing):
    t = Transcript(tmp_path / "s.jsonl")
    t.user("first")
    step(t, 1, "old")
    t.end()
    t.user("second")
    step(t, 1, "current")
    lines = t.path.read_text().split("\n")
    del lines[missing]
    t.path.write_text("\n".join(lines))
    back = Transcript.load(t.path)
    assert [m.type for m in back.view()] == ["human", "ai", "tool"]
    assert back.view()[-1].content == "current"
    assert back.entries[3 - missing].kind in ("ai", "tool")
    back.mend()
    assert back.entries[-1].kind == "note" and not back.open_calls()


def test_no_late_result_is_appended_for_a_call_from_a_completed_turn(tmp_path):
    t = Transcript(tmp_path / "s.jsonl")
    t.user("first")
    step(t, 1)
    t.end()
    t.user("second")
    lines = t.path.read_text().split("\n")
    del lines[2]
    t.path.write_text("\n".join(lines))
    back = Transcript.load(t.path)
    assert not back.open_calls()
    back.mend()
    assert [e.kind for e in back.entries[4:]] == ["user", "note"]


def test_text_with_unusual_line_ends_comes_back_whole(tmp_path):
    t = Transcript(tmp_path / "a.jsonl")
    t.user("하나")
    t.ai(AIMessage("", tool_calls=[{"name": "read_file", "args": {"path": "x"}, "id": "a"}]))
    t.tool(ToolMessage("앞\u2028뒤\x85끝\x0c\x1e", tool_call_id="a", name="read_file"))
    t.ai(AIMessage("답"))
    back = Transcript.load(t.path)
    assert len(back.entries) == 4 and shape(back.view()) == shape(t.view())


def test_a_turn_is_over_when_the_log_says_so():
    t = Transcript()
    t.user("하나")
    t.ai(AIMessage("답"))
    assert t.unfinished == 0            # koda can be killed while the verifier reads this answer
    t.end()
    assert t.unfinished < 0
    t.user("둘")
    t.user("그리고 셋")                 # sent during the work
    assert t.unfinished == 3
    t.note("stopped", "it was stopped")
    assert t.unfinished < 0


def test_a_request_is_done_when_only_its_check_was_stopped():
    def broken_off(*steps):
        t = Transcript()
        t.user("전부 옮겨줘")
        step(t, 1)
        for s in steps:
            t.ai(AIMessage("옮겼습니다")) if s == "answer" else t.note(s, "words of koda")
        t.end()
        [(n, words, note), _] = t.requests(t.user("계속해줘").n + 1)
        assert (n, words) == (0, ["전부 옮겨줘"])
        return bool(note)

    assert not broken_off("answer", "stopped") and broken_off("stopped") and broken_off("answer", "verify", "stopped")
    assert broken_off("limit", "answer") and broken_off("limit", "answer", "stopped")          # out of calls, so there is work left


def test_step_that_can_not_be_written_is_not_remembered(tmp_path, monkeypatch):
    import os

    import pytest
    t = Transcript(tmp_path / "a.jsonl")
    t.user("하나")
    real = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    with pytest.raises(OSError):
        t.ai(AIMessage("답"))
    monkeypatch.setattr(os, "write", real)
    assert len(t.entries) == 1 and len(Transcript.load(t.path).entries) == 1


def test_parts_of_a_reply_stand_apart():
    from koda.transcript import part_of, text_of
    first, second = {"type": "text", "text": "먼저", "index": 0}, {"type": "text", "text": "나중", "index": 2}
    assert text_of([first, {"type": "reasoning", "index": 1}, second]) == "먼저\n\n나중" and part_of([first, second]) == 2
    assert text_of([{"type": "text", "text": "한"}, {"type": "text", "text": "글"}]) == "한글"          # pieces without a number are pieces of one text
    assert text_of([second], before="먼저", part=0) == "\n\n나중" and text_of([second], before="먼저", part=2) == "나중" and text_of([second]) == "나중"
    assert text_of([{"type": "thinking", "thinking": "고치는 중", "signature": "s", "index": 0}, second], answer=True) == "나중"
    assert text_of([{"type": "thinking", "thinking": "", "signature": "s", "index": 0}, second]) == "나중"


@pytest.mark.parametrize("broken", ["", "{torn", '{"kind":"ai","calls":[{}],"content":""}'])
def test_an_untrusted_result_cannot_answer_the_previous_call(tmp_path, broken):
    from koda.transcript import answered_calls

    path = tmp_path / "old.jsonl"
    rows = [
        '{"kind":"user","text":"question"}',
        '{"kind":"ai","content":"","calls":[{"id":"0","name":"read_file","args":{"path":"one"}}]}',
        *([broken] if broken else []),
        json.dumps({"kind": "tool", "call": "0", "name": "read_file" if broken else "edit_file", "content": "other", "ok": True}),
        '{"kind":"end"}',
    ]
    path.write_text("\n".join(rows) + "\n")
    before = path.read_bytes()
    log = Transcript.load(path)
    assert log.damaged and not log.call_of(log.last("tool")) and not list(answered_calls(log.entries))
    assert [m.content for m in log.view()] == ["question"]
    assert path.read_bytes() == before


@pytest.mark.parametrize("ratio", ["bad", -1, True, 1e-320, float("inf"), 10**500])
def test_a_bad_summary_ratio_does_not_block_the_next_request(tmp_path, ratio):
    from koda.agent.context import Context

    log = Transcript(tmp_path / "s.jsonl")
    log.user("first")
    log.add("record", text="summary", keep=1, ratio=ratio)
    before = log.path.read_bytes()
    restored = Transcript.load(log.path)
    assert restored.damaged and restored.ratio == 1.0
    assert restored.view()[0].content == "summary" and log.path.read_bytes() == before
    context = Context(restored, "system", [], 8192, 512)
    assert 0 < context.size() < context.window and context.summary_room > 0


def test_a_summary_does_not_separate_a_result_from_its_call(tmp_path):
    log = Transcript(tmp_path / "s.jsonl")
    log.user("first")
    step(log, 1)
    log.add("record", text="partial", keep=2)
    log.user("next")
    recovered = Transcript.load(log.path)
    assert recovered.damaged and recovered.start == 0
    assert [m.type for m in recovered.view()] == ["human", "ai", "tool", "human"]
    assert recovered.entries[-1].n == 4
