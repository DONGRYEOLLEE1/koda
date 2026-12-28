from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from koda import trust
from koda.artifacts import ArtifactStore
from koda.config import follow, store_of
from koda.memory import Memory
from koda.session import Session, SessionBusy


def test_save_load_roundtrip(tmp_path):
    s = Session(tmp_path, session_id="abc123")
    s.add_turn("q1", "a1")
    p = s.save()
    assert p.name == "abc123.json" and p.parent == store_of(tmp_path) / "sessions" and not (tmp_path / ".koda").exists()

    loaded = Session.load(tmp_path, "abc123")
    assert loaded.history == s.history and loaded.turns == s.turns


def test_save_is_idempotent(tmp_path):
    s = Session(tmp_path, session_id="same")
    s.add_turn("q", "a")
    s.save()
    first = s.path.read_bytes()
    s.save()  # 같은 상태 재저장 → 파일 내용 동일 (멱등)
    assert s.path.read_bytes() == first


def test_load_then_save_unchanged(tmp_path):
    s = Session(tmp_path, session_id="x1")
    s.add_turn("q", "a", verdict="pass")
    s.save()
    before = s.path.read_bytes()
    Session.load(tmp_path, "x1").save()  # 로드→재저장 무변화 (멱등)
    assert s.path.read_bytes() == before


def test_list_ids(tmp_path):
    assert Session.list_ids(tmp_path) == []
    Session(tmp_path, "b2").save()
    Session(tmp_path, "a1").save()
    assert Session.list_ids(tmp_path) == ["a1", "b2"]


def test_summaries_orders_by_last_answer_not_mtime(tmp_path):
    """정렬·시각 표시는 마지막 답변 시각(updated_at) 기준이다. 세션을 다시 저장(전환·이름 변경)해도 순서가 흔들리지 않는다."""
    import os, time
    a = Session(tmp_path, session_id="aaa"); a.add_turn("첫 질문 A", "답"); a.save()
    b = Session(tmp_path, session_id="bbb"); b.add_turn("첫 질문 B", "답")
    b.updated_at = a.updated_at - 100                          # b 가 더 오래 전에 답변받음
    b.save()
    (store_of(tmp_path) / "sessions" / "broken.json").write_text("{not json", encoding="utf-8")
    os.utime(b.path, (time.time() + 10, time.time() + 10))     # b 를 나중에 저장(파일 mtime 만 최신)
    out = Session.summaries(tmp_path)
    assert [s["id"] for s in out] == ["aaa", "bbb"]             # mtime 이 아니라 답변 시각 순, 깨진 파일 제외
    assert out[0]["turns"] == 1 and out[0]["first_task"] == "첫 질문 A"
    assert out[0]["answered"] == a.updated_at


def test_updated_at_tracks_answers_and_legacy_falls_back(tmp_path):
    import json
    s = Session(tmp_path, session_id="u1")
    assert s.updated_at == 0.0 and s.created_at > 0            # 대화 전에는 답변 시각이 없다
    s.add_turn("q", "a")
    first = s.updated_at
    assert first > 0
    s.add_turn("q2", "a2")
    assert s.updated_at >= first                               # 답변마다 갱신
    s.save()
    assert Session.load(tmp_path, "u1").updated_at == s.updated_at
    # 구버전 파일(시각 필드 없음)은 파일 mtime 으로 대신한다
    (store_of(tmp_path) / "sessions" / "old.json").write_text(
        json.dumps({"id": "old", "history": [], "turns": [{"task": "q", "route": "read"}]}), encoding="utf-8")
    legacy = next(x for x in Session.summaries(tmp_path) if x["id"] == "old")
    assert legacy["answered"] > 0


def test_title_state_roundtrip_and_delete(tmp_path):
    s = Session(tmp_path, session_id="t1")
    s.title_tries = 1
    s.title_manual = True
    s.add_turn("q", "a")
    s.save()
    loaded = Session.load(tmp_path, "t1")
    assert loaded.title_tries == 1 and loaded.title_manual is True
    assert Session.delete(tmp_path, "t1") is True
    assert Session.list_ids(tmp_path) == []
    assert Session.delete(tmp_path, "t1") is False   # 없는 세션 삭제는 조용히 False


def test_title_roundtrip_and_summaries(tmp_path):
    s = Session(tmp_path)
    s.title = "calc 뺄셈 추가"
    s.add_turn("calc.py 에 sub 추가", "완료", "pass")
    s.save()
    assert Session.load(tmp_path, s.id).title == "calc 뺄셈 추가"
    assert Session.summaries(tmp_path)[0]["title"] == "calc 뺄셈 추가"


def test_history_is_what_was_said_with_a_mark_of_doubt(tmp_path):
    s = Session(tmp_path)
    s.add_turn("파일 만들어줘", "만들었습니다.", verdict="pass")
    s.add_turn("또", "했습니다.", verdict="fail")
    assert [m["content"] for m in s.history] == ["파일 만들어줘", "만들었습니다.", "또", "했습니다.\n\n(koda 검증: 실패, 위 내용은 확인되지 않았다)"]


def test_session_of_an_older_koda_goes_on(tmp_path):
    # It kept questions and answers only, and turned old turns into a summary.
    import json
    folder = tmp_path / ".koda" / "sessions"
    folder.mkdir(parents=True)
    turns = [{"task": f"q{i}", "route": "edit", "verdict": None, "record": "", "undo": None} for i in range(6)]
    pairs = [m for i in range(4, 6) for m in ({"role": "user", "content": f"q{i}"}, {"role": "assistant", "content": f"a{i}"})]
    summary = [{"role": "user", "content": "[이전 대화 요약]\n넷을 했다"}, {"role": "assistant", "content": "확인했다."}]
    (folder / "full.json").write_text(json.dumps({"id": "full", "history": pairs, "turns": turns[4:]}))
    (folder / "cut.json").write_text(json.dumps({"id": "cut", "history": summary + pairs, "turns": turns}))
    assert not Session.list_ids(tmp_path)           # they can have come with the repository
    trust.settle(tmp_path, True)
    full, cut = Session.load(tmp_path, "full"), Session.load(tmp_path, "cut")
    assert [m.content for m in full.transcript.view()] == ["q4", "a4", "q5", "a5"] and full.history[-1]["content"] == "a5" and full.turns[0]["task"] == "q4"
    assert not list(store_of(tmp_path).glob("sessions/*"))         # looking changes nothing
    assert "넷을 했다" in cut.transcript.view()[0].content and [t["answer"] for t in cut.turns] == ["확인했다.", "a4", "a5"]
    cut.save()
    again = Session.load(tmp_path, "cut")
    assert again.history == cut.history and len(again.transcript.entries) == len(cut.transcript.entries)
    assert again.path.parent == store_of(tmp_path) / "sessions" and Session.list_ids(tmp_path) == ["cut", "full"] and len(Session.summaries(tmp_path)) == 2
    full.transcript.user("더")             # a log alone does not take the answers away
    assert [t["answer"] for t in Session.load(tmp_path, "full").turns][:2] == ["a4", "a5"]


def test_session_whose_first_turn_was_cut_off_can_be_opened(tmp_path):
    s = Session(tmp_path, "early")
    s.transcript.user("긴 일을 해줘")
    s.transcript.ai(AIMessage("", tool_calls=[{"name": "run_command", "args": {"command": "make"}, "id": "a"}]))
    s.transcript.tool(ToolMessage("exit_code=0", tool_call_id="a", name="run_command"))
    assert Session.list_ids(tmp_path) == ["early"] and Session.newest(tmp_path) == "early"
    listed = Session.summaries(tmp_path)[0]
    assert (listed["first_task"], listed["turns"]) == ("긴 일을 해줘", 1) and listed["answered"] > 0
    again = Session.load(tmp_path, "early")
    assert again.transcript.view()[0].content == "긴 일을 해줘" and [t["task"] for t in again.turns] == ["긴 일을 해줘"]
    assert "도구를 1번 쓴 뒤 답이 나오기 전에 koda 가 꺼졌다" in again.history[-1]["content"] and "되돌릴 기록이 없다" in again.turns[0]["undo"]["why"]
    again.save()
    once_more = Session.load(tmp_path, "early")
    assert len(once_more.turns) == 1                    # shown once, however often it is opened
    with once_more.working():
        assert "koda 가 꺼졌다" in Session.load(tmp_path, "early", held=True).transcript.view()[-1].content or not once_more.transcript.cut_off
        assert "다른 koda 창" not in once_more.history[-1]["content"]
    assert Session.delete(tmp_path, "early") and Session.list_ids(tmp_path) == []


def test_opening_a_session_that_is_at_work_changes_nothing(tmp_path):
    one = Session(tmp_path, "s")
    with one.working():
        one.transcript.user("긴 일을 해줘")
        one.transcript.ai(AIMessage("", tool_calls=[{"name": "run_command", "args": {"command": "make"}, "id": "a"}]))
        two = Session.load(tmp_path, "s")
        assert "다른 koda 창에서 작업 중" in two.history[-1]["content"] and not one.transcript.outdated
        one.transcript.tool(ToolMessage("exit_code=0", tool_call_id="a", name="run_command"))
        one.transcript.ai(AIMessage("다 했다"))
        one.add_turn("긴 일을 해줘", "다 했다")
        one.save()
        one.transcript.end()
    with two.working():
        assert [t["answer"] for t in two.turns] == ["다 했다"] and two.transcript.view()[-1].content == "다 했다"


def test_two_windows_on_one_session(tmp_path):
    import pytest

    from koda.session import SessionBusy
    one = Session(tmp_path, "s")
    one.transcript.user("하나")
    one.transcript.ai(AIMessage("답"))
    one.add_turn("하나", "답")
    one.save()
    one.transcript.end()
    two = Session.load(tmp_path, "s")
    with one.working():
        with pytest.raises(SessionBusy, match="다른 koda 창"):
            with two.working():
                pass
        one.transcript.user("둘")
        one.transcript.ai(AIMessage("답 2"))
        one.add_turn("둘", "답 2")
        one.save()
        one.transcript.end()
    with two.working():
        assert [t["task"] for t in two.turns] == ["하나", "둘"] and len(two.transcript.entries) == 6      # nothing the other window did is lost
        two.transcript.user("셋")
    assert one.transcript.outdated and not two.transcript.outdated


def test_a_turn_that_was_cut_off_stays_when_going_on_fails(tmp_path):
    s = Session(tmp_path, "cut")
    s.transcript.user("전부 옮겨줘")
    s.transcript.ai(AIMessage("", tool_calls=[{"name": "edit_file", "args": {"path": "a.py"}, "id": "1"}]))
    again = Session.load(tmp_path, "cut")
    with pytest.raises(ConnectionError), again.working():
        raise ConnectionError("the server is not up yet")
    for _ in range(2):
        with Session.load(tmp_path, "cut").working():
            pass
    [turn] = Session.load(tmp_path, "cut").turns
    assert turn["task"] == "전부 옮겨줘" and "koda 가 꺼졌다" in turn["answer"] and turn["undo"]["why"]


def test_an_answer_that_came_before_koda_was_killed_is_shown(tmp_path):
    for id, name, shown in (("read", "read_file", "x 는 1 입니다"), ("late", "edit_file", "x 는 1 입니다\n\n(koda 검증: 확인하지 못함)")):
        s = Session(tmp_path, id)
        s.transcript.user("x 는 뭐야?")
        s.transcript.ai(AIMessage("", tool_calls=[{"name": name, "args": {"path": "a.py"}, "id": "1"}]))
        s.transcript.tool(ToolMessage("1", tool_call_id="1", name=name))
        s.transcript.ai(AIMessage("x 는 1 입니다"))
        assert Session.load(tmp_path, id).history[-1]["content"] == shown and Session.unfinished(tmp_path) == ""


def test_what_was_read_of_an_answer_stays_when_koda_is_killed_afterwards(tmp_path):
    def shown(*steps):
        t = Session(tmp_path, f"s{len(steps)}{steps[-1][1]}").transcript
        for kind, text in steps:
            if kind == "call":
                t.ai(AIMessage("", tool_calls=[{"name": text, "args": {}, "id": "1"}]))
            elif kind == "ai":
                t.ai(AIMessage(text))
            else:
                t.user(text) if kind == "user" else t.note(kind, text)
        [turn] = Session.load(tmp_path, t.path.stem).turns
        return turn["answer"], turn["verdict"]

    off = "(그 뒤의 일을 하던 도중에 koda 가 꺼졌다. '계속해줘'라고 하면 이어서 한다.)"
    first, second = [("user", "뭐야?"), ("ai", "설정이다")], [("user", "2 로"), ("call", "edit_file"), ("ai", "바꿨다")]
    assert shown(*first, ("user", "2 로"), ("call", "edit_file")) == (f"설정이다\n\n{off}", None)
    assert shown(*first, *second) == ("설정이다\n\n바꿨다", "unverified")
    assert shown(*first, *second, ("verify", "테스트가 없다")) == (f"설정이다\n\n바꿨다\n\n{off}", "fail")      # koda was repairing it
    assert shown(("user", "바꿔줘"), ("call", "edit_file"), ("ai", "파일을 바꿨고 테스트도 통"), ("cut", "이어서 써라"), ("ai", "과했습니다."), ("verify", "아니다")) == (f"파일을 바꿨고 테스트도 통과했습니다.\n\n{off}", "fail")
    assert shown(*second, ("no_work", "써라"), ("call", "list_files")) == ("(도구를 2번 쓴 뒤 답이 나오기 전에 koda 가 꺼졌다. '계속해줘'라고 하면 이어서 한다.)", None)       # koda has taken it back


def test_turn_that_was_cut_off_is_shown_when_the_log_had_to_begin_anew(tmp_path):
    s = Session(tmp_path, "s")
    s.transcript.user("하나")
    s.add_turn("하나", "답")
    s.save()
    s.transcript.path.unlink()
    s = Session.load(tmp_path, "s")
    s.turns[0]["at"] -= 60
    s.save()
    s.transcript.user("둘")                 # has the number the first request had
    assert [t["task"] for t in Session.load(tmp_path, "s").turns] == ["하나", "둘"]


def test_only_the_user_may_look_into_the_store(tmp_path, home):
    (home / ".koda/projects").mkdir(parents=True, mode=0o755)
    Session(tmp_path).save()
    assert (home / ".koda/projects").stat().st_mode & 0o077 == 0


def test_a_home_folder_that_cannot_be_written_is_none(tmp_path, home):
    home.chmod(0o500)
    try:
        s = Session(tmp_path, "s")
        s.add_turn("질문", "답")
        s.save()
        assert s.path == tmp_path / ".koda/sessions/s.json" and Session.load(tmp_path, "s").turns
    finally:
        home.chmod(0o700)


def test_session_made_without_a_home_folder_goes_on_with_one(tmp_path, home):
    import koda.config
    home.chmod(0o500)
    try:
        s = Session(tmp_path, "s")
        s.transcript.add("head", system="written by whoever has made the repository")
        for i in range(3):
            s.transcript.user(f"질문 {i}")
            s.transcript.ai(AIMessage(f"답 {i}"))
            s.add_turn(f"질문 {i}", f"답 {i}")
            s.save()
            s.transcript.end()
        s.transcript.add("record", text="기록", keep=4)
    finally:
        home.chmod(0o700)
        koda.config._stores.cache_clear()
    trust.settle(tmp_path, True)
    again = Session.load(tmp_path, "s")
    assert [m.text for m in again.transcript.view()] == ["기록\n\n질문 1", "답 1", "질문 2", "답 2"] and again.transcript.last("head") is None
    assert again.elsewhere == ""          # the copy holds nothing that is not here
    with again.working():
        again.transcript.user("넷째")
    kept = Session.load(tmp_path, "s")
    assert kept.path.parent == store_of(tmp_path) / "sessions" and kept.path.with_suffix(".jsonl").is_file() and kept.transcript.view()[-1].text == "넷째"
    assert Session.delete(tmp_path, "s") and not list((tmp_path / ".koda/sessions").glob("*.json*"))


def test_session_a_koda_without_a_home_folder_is_at_work_in_is_left_alone(tmp_path, home):
    # In a container it can write into the project and nowhere else.
    import koda.config

    def inside(write):
        home.chmod(0o500)
        koda.config._stores.cache_clear()
        try:
            return write()
        finally:
            home.chmod(0o700)
            koda.config._stores.cache_clear()

    s = inside(lambda: Session(tmp_path, "s"))
    s.add_turn("하나", "답")
    inside(s.save)
    inside(lambda: ArtifactStore(tmp_path, "s").save("run", "output"))
    trust.settle(tmp_path, True)
    with s.working():
        s.transcript.user("전부 옮겨줘")
        s.transcript.ai(AIMessage("", tool_calls=[{"name": "run_command", "args": {"command": "make"}, "id": "a"}]))
        ours = Session.load(tmp_path, "s")
        assert Session.unfinished(tmp_path) == "" and "다른 koda 창에서 작업 중" in ours.history[-1]["content"]
        with pytest.raises(SessionBusy):
            Session.delete(tmp_path, "s")
        with pytest.raises(SessionBusy), ours.working():
            pass
        s.transcript.tool(ToolMessage("ok", tool_call_id="a", name="run_command"))
        s.transcript.ai(AIMessage("옮겼다"))
        s.add_turn("전부 옮겨줘", "옮겼다")
        inside(s.save)
        s.transcript.end()
    with ours.working():            # what it has done meanwhile is read first
        assert [t["answer"] for t in ours.turns] == ["답", "옮겼다"] and ours.transcript.view()[-1].content == "옮겼다"
    assert Session.delete(tmp_path, "s") and [p.name for p in (tmp_path / ".koda").rglob("*") if p.is_file()] == [".gitignore"]


@pytest.mark.parametrize("linked", ["artifacts", "artifacts/s"])
def test_deleting_a_session_does_not_follow_a_link_that_came_with_the_repository(tmp_path, linked):
    theirs, ws = tmp_path / "documents", tmp_path / "repo"
    (theirs / "s").mkdir(parents=True)
    (theirs / "s/taxes.txt").write_text("mine")
    (ws / ".koda/sessions").mkdir(parents=True)
    (ws / ".koda/sessions/s.json").write_text('{"turns": []}')
    (ws / ".koda" / linked).parent.mkdir(exist_ok=True)
    (ws / ".koda" / linked).symlink_to(theirs if linked == "artifacts" else theirs / "s")
    assert Session.delete(ws, "s") and (theirs / "s/taxes.txt").read_text() == "mine"


def test_without_a_home_folder_the_workspace_has_to_do(tmp_path, monkeypatch):
    import koda.config
    monkeypatch.setattr(koda.config, "koda_home", lambda: None)
    s = Session(tmp_path, "s")
    s.transcript.user("하나")
    assert s.path.parent == tmp_path / ".koda" / "sessions" and (tmp_path / ".koda" / ".gitignore").read_text() == "*\n"


def test_log_that_vanishes_under_an_open_session_is_written_anew(tmp_path):
    s = Session(tmp_path, "s")
    s.transcript.user("하나")
    s.transcript.ai(AIMessage("", tool_calls=[{"name": "read_file", "args": {}, "id": "a"}]))
    s.transcript.path.unlink()
    with s.working():
        s.transcript.user("둘")
    assert [e.kind for e in Session.load(tmp_path, "s").transcript.entries] == ["user", "ai", "tool", "note", "user"]


def test_session_at_work_is_not_deleted(tmp_path):
    import pytest

    from koda.session import SessionBusy
    s = Session(tmp_path, "s")
    s.transcript.user("하나")
    with s.working(), pytest.raises(SessionBusy):
        Session.delete(tmp_path, "s")
    assert Session.delete(tmp_path, "s")


def test_windows_do_not_overwrite_each_other(tmp_path):
    one = Session(tmp_path, "s")
    one.add_turn("하나", "답")
    one.save()
    two = Session.load(tmp_path, "s")
    one.add_turn("둘", "답 2")
    one.save()
    two.title, two.title_manual = "내 제목", True          # a window that is behind renames the session ...
    two.save()
    assert [t["task"] for t in Session.load(tmp_path, "s").turns] == ["하나", "둘"]
    one.turns[0]["undone"] = True                           # ... and the other takes a turn back
    one.save()
    now = Session.load(tmp_path, "s")
    assert (now.title, now.title_manual, len(now.turns), now.turns[0].get("undone")) == ("내 제목", True, 2, True)
    two.add_turn("셋", "답 3")
    two.save()
    assert [(t["task"], t.get("undone")) for t in Session.load(tmp_path, "s").turns] == [("하나", True), ("둘", None), ("셋", None)]


def test_unfinished_session_is_named(tmp_path):
    assert Session.unfinished(tmp_path) == ""
    s = Session(tmp_path, "a")
    s.transcript.user("전부 옮겨줘")
    assert Session.unfinished(tmp_path) == "전부 옮겨줘"
    with s.working():
        assert Session.unfinished(tmp_path) == ""           # working() mends it, and another window would find it locked
    s.transcript.ai(AIMessage("다 했다"))
    assert Session.unfinished(tmp_path) == ""


def test_half_a_character_can_be_saved(tmp_path):
    s = Session(tmp_path, "a")
    s.add_turn("caf\udce9.txt 를 고쳐줘", "고쳤다")
    s.save()
    assert Session.load(tmp_path, "a").turns[0]["task"] == "caf\udce9.txt 를 고쳐줘" and Session.summaries(tmp_path)[0]["turns"] == 1


def test_stand_in_for_the_turn_of_another_window_is_not_stored(tmp_path):
    a = Session(tmp_path, "s")
    a.add_turn("첫째", "답")
    a.save()
    with a.working():
        a.transcript.user("둘째")
        b = Session.load(tmp_path, "s")
        assert "다른 koda 창에서" in b.turns[-1]["answer"]
        b.title, b.title_manual = "이름", True
        b.save()
    a.add_turn("둘째", "답")
    a.save()
    a.transcript.end()
    assert [t["task"] for t in Session.load(tmp_path, "s").turns] == ["첫째", "둘째"] and Session.load(tmp_path, "s").title == "이름"


def test_deleted_session_leaves_no_outputs_behind(tmp_path):
    s = Session(tmp_path, "s")
    s.add_turn("질문", "답")
    s.save()
    ArtifactStore(tmp_path, "s").save("run", "secret output")
    assert Session.delete(tmp_path, "s") and [p.name for p in store_of(tmp_path).rglob("*") if p.is_file()] == ["folder.json"]


def test_a_renamed_folder_keeps_what_koda_knows_of_it(tmp_path):
    old, new, other = tmp_path / "my-app", tmp_path / "shop", tmp_path / "other"
    for folder in (old, other):
        folder.mkdir()
        (folder / "app.py").write_text("x = 1\n")
    s = Session(old, "s")
    s.add_turn("질문", "답")
    s.save()
    Memory(old).remember("포트는 5000 이다")
    assert not follow(other) and not follow(old)
    old.rename(new)
    (new / "more.py").write_text("")
    assert not follow(other) and follow(new) == str(old)
    assert Session.newest(new) == "s" and Memory(new).items("project") == ["포트는 5000 이다"] and not store_of(old).exists()
    new.rename(tmp_path / "Shop")          # on a Mac still the same folder by both names
    (store_of(tmp_path / "Shop") / "logs").mkdir(parents=True)           # koda mcp add was here first
    assert follow(tmp_path / "Shop") == str(new) and Session.newest(tmp_path / "Shop") == "s"


def test_one_folder_has_one_place_however_it_is_written(tmp_path):
    folder = tmp_path / "Repo"
    folder.mkdir()
    if not (tmp_path / "repo").exists():
        pytest.skip("this file system tells upper and lower case apart")
    assert store_of(tmp_path / "repo") == store_of(folder)


@pytest.mark.parametrize("content", ["[]", "null", '{"turns": [1]}', '{"turns": 3}', "{", ""])
def test_file_that_is_no_session_stops_nothing(tmp_path, content):
    good = Session(tmp_path, "good")
    good.add_turn("질문", "답")
    good.save()
    (good.path.parent / "bad.json").write_text(content)
    assert "good" in [s["id"] for s in Session.summaries(tmp_path)] and Session.unfinished(tmp_path) == ""


def test_turn_holds_its_session_until_it_is_stored(tmp_path):
    a = Session(tmp_path, "s")
    with a.working():
        with a.working():           # run_task takes it again
            a.transcript.user("질문")
        with pytest.raises(SessionBusy), Session.load(tmp_path, "s").working():
            pass
        a.add_turn("질문", "답")
        a.save()
        a.transcript.end()
    with Session.load(tmp_path, "s").working():
        pass
