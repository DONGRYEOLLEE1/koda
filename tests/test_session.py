from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from contextlib import suppress
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from koda.artifacts import ArtifactStore
from koda.config import known_as, store_of, take_store
from koda.facts import again, fact, names
from koda.memory import Memory
from koda.session import Session, SessionBusy
from koda.words import said



def test_no_two_requests_have_the_same_moment(tmp_path, monkeypatch):
    # The clock of a computer can stand still for some of them, and the moment tells them apart.
    monkeypatch.setattr("koda.session.time.time", lambda: 1_800_000_000.0)
    session = Session(tmp_path, "s")
    for n in range(40):
        session.add_turn(f"q{n}", "a")
    assert len({Session.key_of(turn) for turn in session.turns}) == 40


def test_a_request_that_was_cut_off_says_where_its_words_stand(tmp_path):
    # Its steps were not drawn when the session was opened again.
    session = Session(tmp_path, "s")
    session.begin("나눠줘")
    session.transcript.user("나눠줘")
    session.transcript.ai(AIMessage("다 했습니다."))
    turn = session.so_far()[-1]
    assert (turn["request"], turn["answer"], turn.get("verdict"), turn.get("ended")) == (0, "다 했습니다.", "unverified", None) and not session.left
    session.transcript.entries.insert(1, session.transcript.entries[0].__class__(1, "snapshot", {"checkpoint": "x"}, 0.0))
    assert session.so_far()[-1]["verdict"] == "unverified"          # nobody has checked it


def test_save_load_roundtrip(tmp_path):
    s = Session(tmp_path, session_id="abc123")
    s.add_turn("q1", "a1")
    p = s.save()
    assert p.name == "abc123.json" and p.parent == store_of(tmp_path) / "sessions" and not (tmp_path / ".koda").exists()

    loaded = Session.load(tmp_path, "abc123")
    assert loaded.so_far() == s.so_far() == s.turns == loaded.turns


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


def test_unknown_session_fields_survive_without_becoming_attributes(tmp_path):
    s = Session(tmp_path, "s")
    s.add_turn("one", "answer")
    s.save()
    data = json.loads(s.path.read_text())
    data["extension"] = {"ids": [1, 2], "details": None}
    data["turns"][0]["new_turn_field"] = "retained"
    data["working"] = "opaque"
    s.path.write_text(json.dumps(data))
    loaded = Session.load(tmp_path, "s")
    assert not hasattr(loaded, "extension") and callable(loaded.working)
    loaded.title = "updated"
    loaded.save()
    assert json.loads(s.path.read_text()) == data | {"title": "updated"}


def test_a_gap_preserves_both_kinds_of_request_reference_and_warns_on_stderr(tmp_path, capsys):
    from koda.cli import open_session
    from koda.words import phrase
    from koda.workspace import Workspace

    s = Session(tmp_path, "s")
    log = s.transcript
    log.user("first")
    log.ai(AIMessage("lost"))
    s.add_turn("first", "lost")
    log.end()
    log.user("kept")
    log.ai(AIMessage("answer"))
    s.add_turn("kept", "answer")
    log.end()
    log.add("record", text="summary", keep=3)
    log.user("cut")
    s.turns.append({"task": "cut", "answer": "interrupted", "cut_off": log.unfinished})
    s.save()
    lines = log.path.read_text().split("\n")
    lines[1] = "{broken"
    log.path.write_text("\n".join(lines))
    before = log.path.read_bytes(), s.path.read_bytes()
    reloaded = open_session(Workspace(tmp_path), "s")
    output = capsys.readouterr()
    assert not output.out and phrase("session.damaged", session="s") in output.err
    assert (log.path.read_bytes(), s.path.read_bytes()) == before
    assert [t["task"] for t in reloaded.turns] == ["first", "kept", "cut"]
    for turn in reloaded.turns:
        index = turn.get("request", turn.get("cut_off"))
        assert reloaded.transcript.entries[index].data["text"] == turn["task"]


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
    assert out[0]["updated"] == a.updated_at


def test_the_list_carries_only_the_beginning_of_a_request(tmp_path):
    # `koda run "Review this: $(git diff)" > out` has no title, and a hundred of them held up the screen for seconds.
    s = Session(tmp_path, "s1")
    s.add_turn("리뷰해줘: " + "x" * 60_000, "답")
    s.save()
    assert s.summary()["first_task"] == Session.summaries(tmp_path)[0]["first_task"] == "리뷰해줘: " + "x" * 94


def test_updated_at_tracks_answers(tmp_path):
    s = Session(tmp_path, session_id="u1")
    assert s.updated_at == 0.0 and s.created_at > 0            # 대화 전에는 답변 시각이 없다
    s.add_turn("q", "a")
    first = s.updated_at
    assert first > 0
    s.add_turn("q2", "a2")
    assert s.updated_at >= first                               # 답변마다 갱신
    s.save()
    assert Session.load(tmp_path, "u1").updated_at == s.updated_at


def test_a_title_the_user_has_given_and_delete(tmp_path):
    s = Session(tmp_path, session_id="t1")
    s.title_manual = True
    s.add_turn("q", "a")
    s.save()
    loaded = Session.load(tmp_path, "t1")
    assert loaded.title_manual is True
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


def test_a_turn_keeps_how_it_has_ended_for_whoever_opens_it_again(tmp_path):
    s = Session(tmp_path)
    s.add_turn("파일 만들어줘", "만들었습니다.", verdict="pass", why="파일이 있다")
    s.begin("또")
    s.turns[-1]["at"] -= 80
    s.add_turn("또", "", record=fact("did_ran", n=1, last="make", came="exit_code=1"), ended=fact("end_failed", error="TimeoutError"), why=fact("verdict_no_judge"))
    s.save()
    one, two = Session.load(tmp_path, s.id).turns
    assert one["why"] == "파일이 있다" and "took" not in one and "ended" not in one
    assert two["took"] == 80 and names(two["ended"]) == {"end_failed"} and said(again(two["did"])) == "실행한 명령 1개, 마지막은 `make` → exit_code=1" and said(again(two["why"])) == "검증을 실행하지 못했습니다"


def test_sessions_an_older_koda_left_in_the_workspace_move_once(tmp_path):
    # The oldest kept questions and answers only, and turned old turns into a summary.
    folder = tmp_path / ".koda" / "sessions"
    folder.mkdir(parents=True)
    pairs = [m for i in range(4, 6) for m in ({"role": "user", "content": f"q{i}"}, {"role": "assistant", "content": f"a{i}"})]
    summary = [{"role": "user", "content": "[이전 대화 요약]\n넷을 했다"}, {"role": "assistant", "content": "확인했다."}]
    turns = [{"task": f"q{i}", "route": "edit"} for i in range(6)]
    (folder / "cut.json").write_text(json.dumps({"id": "cut", "title": "옛 일", "history": summary + pairs, "turns": turns}))
    (folder / "broken.json").write_text("{")
    assert not Session.list_ids(tmp_path)           # they can have come with the repository
    Session.take_over(tmp_path)
    Session.take_over(tmp_path)
    s = Session.load(tmp_path, "cut")
    assert [t["answer"] for t in s.turns] == ["확인했다.", "a4", "a5"] and s.title == "옛 일" and not s.begun and s.reviewed == 3
    assert "넷을 했다" in s.transcript.view()[0].content and [m.content for m in s.transcript.view()[2:]] == ["q4", "a4", "q5", "a5"]
    assert Session.list_ids(tmp_path) == ["cut"] and [p.name for p in folder.iterdir()] == ["broken.json"]


@pytest.mark.parametrize("tail", ['{"kind":', '{broken\n{"n":2,"kind":"end"}\n'])
def test_migration_leaves_the_only_copy_of_a_damaged_log_in_place(tmp_path, tail):
    folder = tmp_path / ".koda/sessions"
    folder.mkdir(parents=True)
    log = folder / "earlier.jsonl"
    data = '{"n":0,"kind":"user","text":"real request"}\n' + tail
    log.write_text(data)
    assert not Session.take_over(tmp_path)
    assert log.read_text() == data and not Session.list_ids(tmp_path)


def test_migration_holds_the_source_until_the_destination_is_written(tmp_path, monkeypatch):
    folder = tmp_path / ".koda/sessions"
    folder.mkdir(parents=True)
    older = folder / "earlier.json"
    older.write_text('{"title":"first","turns":[]}')
    write = Session._write

    def check(session):
        import koda.config

        with monkeypatch.context() as patch:
            patch.setattr(koda.config, "koda_home", lambda: None)
            with pytest.raises(SessionBusy):
                Session.delete(tmp_path, "earlier")
        with pytest.raises(SessionBusy):
            Session.delete(tmp_path, "earlier")
        write(session)

    monkeypatch.setattr(Session, "_write", check)
    assert Session.take_over(tmp_path) and not older.exists()
    assert Session.load(tmp_path, "earlier").title == "first"


def test_turn_that_koda_did_not_survive_gets_its_end_from_whoever_goes_on(tmp_path):
    s = Session(tmp_path, "early")
    with s.working():
        s.begin("긴 일을 해줘")
        s.transcript.user("긴 일을 해줘")
        s.transcript.ai(AIMessage("", tool_calls=[{"name": "run_command", "args": {"command": "make"}, "id": "a"}]))
        s.turns[-1]["at"] -= 3600
        s.save()
    assert Session.list_ids(tmp_path) == ["early"] and Session.newest(tmp_path) == "early" and Session.unfinished(tmp_path) == "긴 일을 해줘"
    again_ = Session.load(tmp_path, "early")
    assert [(t["task"], t["answer"], names(t["ended"])) for t in again_.so_far()] == [("긴 일을 해줘", "", {"end_killed"})] and again_.left and Session.summaries(tmp_path)[0]["left"]
    with pytest.raises(ConnectionError), again_.working():
        raise ConnectionError("the server is not up yet")
    for _ in range(2):
        with Session.load(tmp_path, "early").working():
            pass
    once_more = Session.load(tmp_path, "early")
    [turn] = once_more.turns
    assert "took" not in turn           # nobody knows it, and until now is a day perhaps
    assert names(once_more.so_far()[-1]["ended"]) == {"end_killed"} and once_more.left and turn["undo"] is None and "koda was closed" in once_more.transcript.view()[-1].content
    assert Session.unfinished(tmp_path) == ""


def test_turn_that_koda_0_2_0_did_not_survive_is_shown(tmp_path):
    # It stored a turn when it had ended, so of a first one there is only the log.
    s = Session(tmp_path, "early")
    s.transcript.user("긴 일을 해줘")
    s.transcript.ai(AIMessage("반쯤 했다"))
    s.transcript.user("테스트도")
    [listed] = Session.summaries(tmp_path)
    assert (listed["first_task"], listed["turns"]) == ("긴 일을 해줘\n\n테스트도", 1)
    last = Session.load(tmp_path, "early").so_far()[-1]
    assert last["answer"] == "반쯤 했다" and names(last.get("ended")) <= {"end_killed"} and not Session.load(tmp_path, "early").left           # it has its answer
    s.add_turn("긴 일을 해줘", "했다")
    s.save()
    s.transcript.end()
    s.transcript.user("둘째")
    assert [t["task"] for t in Session.load(tmp_path, "early").turns] == ["긴 일을 해줘", "둘째"]
    data = json.loads(s.path.read_text())           # and here somebody had looked at it with 0.2.0
    data["turns"].append({"task": "둘째", "answer": "(koda 가 꺼졌다.)", "cut_off": s.transcript.unfinished, "undo": {"why": "기록이 없다"}})
    s.path.write_text(json.dumps(data))
    assert [t["task"] for t in Session.load(tmp_path, "early").turns] == ["긴 일을 해줘", "둘째"]


def test_opening_a_session_that_is_at_work_changes_nothing(tmp_path):
    one = Session(tmp_path, "s")
    with one.working():
        one.begin("긴 일을 해줘")
        one.transcript.user("긴 일을 해줘")
        two = Session.load(tmp_path, "s")
        assert two.so_far()[-1]["elsewhere"] and not two.left and not Session.summaries(tmp_path)[0]["left"] and not one.transcript.outdated and Session.unfinished(tmp_path) == ""
        one.transcript.ai(AIMessage("다 했다"))
        one.add_turn("긴 일을 해줘", "다 했다")
        one.save()
        one.transcript.end()
    with two.working():
        assert [t["answer"] for t in two.turns] == ["다 했다"] and two.transcript.view()[-1].content == "다 했다"


def test_two_windows_on_one_session(tmp_path):
    one = Session(tmp_path, "s")
    with one.working():
        one.transcript.user("하나")
        one.transcript.ai(AIMessage("답"))
        one.add_turn("하나", "답")
        one.save()
        one.transcript.end()
    two = Session.load(tmp_path, "s")
    with one.working():
        with pytest.raises(SessionBusy, match="in another koda window"):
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


def test_what_the_user_has_read_before_koda_was_killed_is_kept(tmp_path):
    def shown(*steps):
        s = Session(tmp_path, f"s{len(steps)}{steps[-1][1]}")
        with s.working():
            s.begin(steps[0][1])
            for kind, text in steps:
                if kind == "ai":
                    s.transcript.ai(AIMessage(text))
                elif kind == "snapshot":
                    s.transcript.add("snapshot", checkpoint="gone")
                else:
                    s.transcript.user(text) if kind == "user" else s.transcript.note(kind, text)
        with s.working():
            return s.turns[-1]["answer"], s.turns[-1]["verdict"]

    changed = [("user", "2 로"), ("snapshot", ""), ("ai", "바꿨다")]
    assert shown(("user", "뭐야?"), ("ai", "설정이다")) == ("설정이다", "unverified")
    assert shown(*changed) == shown(*changed, ("verify", "there is no test")) == ("바꿨다", "unverified")        # also when koda was repairing it
    halves = ("ai", "파일을 바꿨고 테스트도 통"), ("cut", "go on writing"), ("ai", "과했습니다.")
    assert shown(*changed[:2], *halves, ("verify", "not so")) == ("파일을 바꿨고 테스트도 통과했습니다.", "unverified")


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
    # In a container koda can write into the project and nowhere else.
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
    s.transcript.add("head", system="written by whoever has made the repository")
    for i in range(3):
        s.transcript.user(f"질문 {i}")
        s.transcript.ai(AIMessage(f"답 {i}"))
        s.add_turn(f"질문 {i}", f"답 {i}")
        inside(s.save)
        s.transcript.end()
    s.transcript.add("record", text="a summary", keep=4)
    inside(lambda: Session.take_over(tmp_path))
    with s.working():           # it is at work there
        Session.take_over(tmp_path)
    assert Session.list_ids(tmp_path) == [] and s.path.is_file()
    Session.take_over(tmp_path)
    again = Session.load(tmp_path, "s")
    assert [m.text for m in again.transcript.view()] == ["a summary\n\n질문 1", "답 1", "질문 2", "답 2"] and again.transcript.last("head") is None
    assert [t["answer"] for t in again.turns] == ["답 0", "답 1", "답 2"] and again.path.parent == store_of(tmp_path) / "sessions" and not s.path.exists()


@pytest.mark.parametrize("linked", ["artifacts", "artifacts/s"])
def test_deleting_a_session_does_not_follow_a_link_that_came_with_the_repository(tmp_path, monkeypatch, linked):
    import koda.config
    monkeypatch.setattr(koda.config, "koda_home", lambda: None)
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


def test_threads_of_one_koda_hold_a_session_together(tmp_path):
    # The TUI looks through a session in a thread of its own, and can be about to save it when the next turn begins.
    session, inside, done = Session(tmp_path, "s"), threading.Event(), threading.Event()

    def review():
        with session.working():
            inside.set()
            done.wait(5)

    thread = threading.Thread(target=review)
    thread.start()
    inside.wait(5)
    with session.working():
        session.begin("둘")
        done.set()
        thread.join()
        with session.working():         # run_task takes it again
            assert session.begun
        with pytest.raises(SessionBusy), Session.load(tmp_path, "s").working():
            pass
        session.add_turn("둘", "답")
        session.save()
    with (window := Session.load(tmp_path, "s")).working():
        assert [(t["task"], t["answer"]) for t in window.turns] == [("둘", "답")]


def test_log_that_vanishes_under_an_open_session_is_written_anew(tmp_path):
    s = Session(tmp_path, "s")
    s.transcript.user("하나")
    s.transcript.ai(AIMessage("", tool_calls=[{"name": "read_file", "args": {}, "id": "a"}]))
    s.transcript.path.unlink()
    with s.working():
        s.transcript.user("둘")
    assert [e.kind for e in Session.load(tmp_path, "s").transcript.entries] == ["user", "ai", "tool", "note", "user"]


def test_session_at_work_is_not_deleted(tmp_path):
    s = Session(tmp_path, "s")
    s.transcript.user("하나")
    with s.working(), pytest.raises(SessionBusy):
        Session.delete(tmp_path, "s")
    assert Session.delete(tmp_path, "s")


@pytest.mark.parametrize("first", ["writer", "delete"])
def test_delete_and_write_hold_the_same_lock_across_processes(tmp_path, monkeypatch, first):
    s = Session(tmp_path, "s")
    s.transcript.user("work")
    s.save()
    ArtifactStore(tmp_path, "s").save("run", "mine")
    present = {p: p.read_bytes() for p in store_of(tmp_path).rglob("*") if p.is_file() and p.name != "folder.json"}
    child = """
import sys
from koda.session import Session, SessionBusy
root, first = sys.argv[1:]
Session(root, "other").save()
try:
    if first == "writer":
        Session.delete(root, "s")
    else:
        Session.load(root, "s").save()
except SessionBusy:
    pass
else:
    raise AssertionError("Both windows entered the same session")
"""

    def contend():
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        subprocess.run([sys.executable, "-c", child, str(tmp_path), first], env=env, check=True, timeout=20)
        assert {p: p.read_bytes() for p in present} == present

    if first == "writer":
        with s.working():
            contend()
    else:
        unlink = Path.unlink

        def before_unlink(path, **kwargs):
            if path == s.path:
                contend()
            unlink(path, **kwargs)

        monkeypatch.setattr(Path, "unlink", before_unlink)
        assert Session.delete(tmp_path, "s")
        assert not any(p.exists() for p in present)
    assert Session.load(tmp_path, "other").id == "other"


def test_a_stale_window_cannot_revive_a_deleted_session(tmp_path):
    s = Session(tmp_path, "s")
    s.save()
    stale = Session.load(tmp_path, "s")
    assert Session.delete(tmp_path, "s")
    for window in s, stale:
        with pytest.raises(SessionBusy):
            window.save()
    assert not s.path.exists() and not s._lock.exists()
    replacement = Session(tmp_path, "s")
    replacement.title = "new"
    replacement.save()
    with pytest.raises(SessionBusy):
        stale.save()
    assert Session.load(tmp_path, "s").title == "new"


def test_a_waiter_cannot_enter_through_a_replaced_lock(tmp_path, monkeypatch):
    import koda.session

    s = Session(tmp_path, "s")
    s.save()
    acquire = koda.session.locked

    def race(stream, seconds, **kwargs):
        # The opener owns this descriptor but another window got the lock first.
        monkeypatch.setattr(koda.session, "locked", acquire)
        assert Session.delete(tmp_path, "s")
        Session(tmp_path, "s").save()
        return acquire(stream, seconds, **kwargs)

    monkeypatch.setattr(koda.session, "locked", race)
    with pytest.raises(SessionBusy), s.working():
        pytest.fail("The old lock no longer protects this session")


def test_delete_requires_a_lock_and_io_errors_propagate(tmp_path, monkeypatch):
    import errno
    import fcntl

    s = Session(tmp_path, "s")
    s.save()
    before = s.path.read_bytes()

    def failed(*args):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(fcntl, "flock", failed)
    for code in errno.ENOLCK, errno.EIO:
        with pytest.raises(OSError) as caught:
            Session.delete(tmp_path, "s")
        assert caught.value.errno == code and s.path.read_bytes() == before
    with pytest.raises(OSError):
        s.save()


def test_windows_do_not_overwrite_each_other(tmp_path):
    one = Session(tmp_path, "s")
    one.add_turn("하나", "답")
    one.save()
    two = Session.load(tmp_path, "s")
    one.add_turn("둘", "답 2")
    one.save()
    with two.working():             # a window that is behind renames the session
        two.title, two.title_manual = "내 제목", True
        two.save()
    with one.working():             # and the other takes a turn back
        one.turns[0]["undone"] = True
        one.save()
    now = Session.load(tmp_path, "s")
    assert (now.title, now.title_manual, [t.get("undone") for t in now.turns]) == ("내 제목", True, [True, None])
    with one.working(), pytest.raises(SessionBusy):
        two.save()


def test_unfinished_session_is_named(tmp_path):
    assert Session.unfinished(tmp_path) == ""
    s = Session(tmp_path, "a")
    with s.working():
        s.begin("전부 옮겨줘")
        s.transcript.user("전부 옮겨줘")
        assert Session.unfinished(tmp_path) == ""           # it is at work
    assert Session.unfinished(tmp_path) == "전부 옮겨줘"
    s.transcript.ai(AIMessage("다 했다"))
    assert Session.unfinished(tmp_path) == ""               # only its check was missing


def test_half_a_character_can_be_saved(tmp_path):
    s = Session(tmp_path, "a")
    s.add_turn("caf\udce9.txt 를 고쳐줘", "고쳤다")
    s.save()
    assert Session.load(tmp_path, "a").turns[0]["task"] == "caf\udce9.txt 를 고쳐줘" and Session.summaries(tmp_path)[0]["turns"] == 1


def test_deleted_session_leaves_no_outputs_behind(tmp_path):
    s = Session(tmp_path, "s")
    s.add_turn("질문", "답")
    s.save()
    ArtifactStore(tmp_path, "s").save("run", "secret output")
    assert Session.delete(tmp_path, "s") and [p.name for p in store_of(tmp_path).rglob("*") if p.is_file()] == ["folder.json"]


def test_a_renamed_folder_can_be_given_what_koda_knows_of_it(tmp_path):
    old, new, other = tmp_path / "my-app", tmp_path / "shop", tmp_path / "other"
    old.mkdir()
    other.mkdir()
    s = Session(old, "s")
    s.add_turn("질문", "답")
    s.save()
    Memory(old).remember("포트는 5000 이다")
    old.rename(new)
    assert known_as(new) == str(old) and known_as(other) == ""
    (store_of(new) / "logs").mkdir(parents=True)           # koda mcp add was here first
    take_store(str(old), new)
    assert Session.newest(new) == "s" and Memory(new).items("project") == ["포트는 5000 이다"] and not store_of(old).exists()
    assert known_as(new) == ""


@pytest.mark.parametrize("damage", [{"updated_at": None, "created_at": None}, {"turns": None}, {"turns": [None, {"task": "b", "answer": "c"}]}, {"turns": [{"task": "a"}, {"task": "b", "answer": "c"}]}], ids=["no times", "no turns", "no turn", "no answer"])
def test_a_damaged_session_keeps_no_other_from_the_list(tmp_path, damage):
    for id in ("good", "bad"):
        s = Session(tmp_path, id)
        s.add_turn("질문", "답")
        s.save()
    s.path.write_text(json.dumps(json.loads(s.path.read_text()) | damage))
    assert "good" in [row["id"] for row in Session.summaries(tmp_path)]
    with suppress(AttributeError):          # as every caller does with an error of a damaged one
        assert all("answer" in turn for turn in Session.load(tmp_path, "bad").turns)


def test_a_folder_that_has_left_a_link_behind_is_known_too(tmp_path):
    old, new = tmp_path / "app", tmp_path / "shop"
    old.mkdir()
    s = Session(old, "s")
    s.add_turn("질문", "답")
    s.save()
    old.rename(new)
    old.symlink_to(new)
    assert known_as(new) == str(old)
    take_store(str(old), new)
    assert Session.newest(new) == "s"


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


def test_invalid_session_ids_never_select_a_store_directory(tmp_path):
    s = Session(tmp_path, "keep")
    s.save()
    root = store_of(tmp_path)
    files = [root / kind / s.id / "data" for kind in ("agents", "artifacts")]
    for path in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("keep")
    for name in ("", ".", "..", "./keep", "other/../keep", str(root / "artifacts" / s.id)):
        assert not Session.delete(tmp_path, name)
        assert s.path.exists() and all(p.read_text() == "keep" for p in files)
    with pytest.raises(FileNotFoundError):
        Session.load(tmp_path, "./keep")


def test_a_failed_migration_write_leaves_the_original_available_for_retry(tmp_path, monkeypatch):
    from koda.transcript import Transcript

    folder = tmp_path / ".koda/sessions"
    folder.mkdir(parents=True)
    log = folder / "s.jsonl"
    original = b'{"kind":"user","text":"one"}\n'
    log.write_bytes(original)

    def full(transcript):
        transcript.path.write_bytes(b'{"kind":')
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(Transcript, "keep", full)
        assert not Session.take_over(tmp_path)
    assert log.read_bytes() == original and not Session.list_ids(tmp_path)
    assert Session.take_over(tmp_path)
    assert Session.load(tmp_path, "s").transcript.asked == "one"
