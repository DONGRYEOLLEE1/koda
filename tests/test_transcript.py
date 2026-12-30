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
