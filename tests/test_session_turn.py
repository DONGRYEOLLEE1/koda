from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from harness import Run, calls, says
from langchain_core.messages import AIMessage

from koda import words
from koda.approvals import SessionApprover, preview
from koda.config import store_of
from koda.facts import again, fact, names
from koda.session import Session, SessionBusy
from koda.session_turn import SessionTurn
from koda.tools.undo import Undo, UndoTool
from koda.words import phrase, said

FULL = OSError(28, "No space left on device")


def edit(old, new, path="a.py"):
    return ("edit_file", {"path": path, "old": old, "new": new})


def shell(command, **more):
    return ("run_command", {"command": command, **more})


def play(session, task, steps, undo=False, **kw):
    """One turn of the session through the real graph, stored the way chat and the TUI store it. undo: whether the agent has its undo tool."""
    turn = SessionTurn(session, task)
    if undo:
        tool = UndoTool(session, turn.log)
        kw |= {"own_tools": tool.tools(), "about": {"undo": tool.about}}
    with session.working():
        turn.begin()
        run = Run(session.root, steps, task=task, transcript=session.transcript, log=turn.log, turns=lambda: session.turns, **kw)
        out = run()
        turn.finish({
            "task": run.agent.loop.turn.words,
            "final": out["answer"],
            "verdict": out["verdict"],
            "verify_detail": out["verify_detail"],
            "empty_final": not out["answer"].strip(),
            "tool_calls": len(turn.log.calls),
            "title": "제목",
        })
    return run


@pytest.mark.parametrize("last, taken", [
    ([says("고쳤다")], 2),                                                                      # before the first change, and for the verifier
    ([says("고쳤다"), calls(edit("x = 2", "x = 3")), says("다시 고쳤다")], 3),                   # sent back, so what the verifier saw first is not the end
    ([calls(shell("sleep 30", background=True)), says("고쳤고 서버도 띄웠다")], 3),              # what still runs can change files after the verdict
])
def test_the_end_of_a_turn_is_recorded_once(tmp_path, monkeypatch, last, taken):
    # In a folder of 100,000 files a snapshot takes a second or two, and the end of every turn took two of them.
    from koda.checkpoint import Checkpoints
    times, plain = [], Checkpoints.take
    monkeypatch.setattr(Checkpoints, "take", lambda self, like=None: times.append(like) or plain(self, like))
    (tmp_path / "a.py").write_text("x = 1\n")
    session = Session(tmp_path)
    try:
        play(session, "고쳐줘", [calls(edit("x = 1", "x = 2")), *last], jobs=session.jobs, verdicts=["fail", "pass"] if len(last) == 3 else ["pass"])
        assert len(times) == taken
        (tmp_path / "mine.txt").write_text("그 뒤에 쓴 글")
        Undo(session).run()
        assert (tmp_path / "a.py").read_text() == "x = 1\n" and (tmp_path / "mine.txt").exists()
    finally:
        for job in session.jobs.all():
            asyncio.run(session.jobs.stop(job))


def stopped(session, task, steps, when, why=fact("end_stopped"), **kw):
    """A turn that is cancelled as soon as when(run) holds."""
    turn = SessionTurn(session, task)

    async def main():
        going = asyncio.create_task(run.go())
        while not when(run):
            await asyncio.sleep(0.02)
        going.cancel()
        with pytest.raises(asyncio.CancelledError):
            await going

    with session.working():
        turn.begin()
        run = Run(session.root, steps, task=task, transcript=session.transcript, log=turn.log, **kw)
        asyncio.run(asyncio.wait_for(main(), 20))
        return turn.interrupted(why)


def put(session, files):
    for name, text in files.items():
        path = session.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def tree(session) -> dict:
    return {p.relative_to(session.root).as_posix(): p.read_text() for p in sorted(session.root.rglob("*")) if p.is_file() and ".git" not in p.parts}


def back(result) -> tuple[list, dict]:
    """(paths that went back, what stays) of an undo."""
    return sorted(c.path for c in result[0]), result[1]


@pytest.fixture
def session(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    return Session(tmp_path)


def test_next_turn_sees_what_really_ran(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("고쳤고 테스트도 통과했다")])
    second = play(session, "확인해줘", [calls(("read_file", {"path": "a.py"})), says("2 다")])
    ran = [c["name"] for m in second.model.requests[0] for c in getattr(m, "tool_calls", [])]
    assert ran == ["edit_file"]                                     # the answer claimed a test run, the conversation shows none
    assert Session.load(session.root, session.id).turns[1]["record"] == "reads, searches and the like: 1"


def test_failed_verdict_is_told_to_the_next_turn(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("테스트도 통과했다")], verdicts=["fail"])
    second = play(session, "다음", [says("응")], work=False)
    assert "did not pass the verification" in second.texts(0)[-1] and second.texts(0)[-1].endswith("다음")


# --- /undo ---

def test_undo_goes_back_one_turn_at_a_time(session):
    a = session.root / "a.py"
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    play(session, "읽어줘", [calls(("read_file", {"path": "a.py"})), says("2")], work=False)
    play(session, "3 으로", [calls(edit("x = 2", "x = 3"), ("write_file", {"path": "b.py", "content": "y"})), says("했다")])
    assert session.turns[1]["undo"] is None
    loaded = Session.load(session.root, session.id)                 # survives a restart
    assert back(Undo(loaded).run()) == (["a.py", "b.py"], {}) and a.read_text() == "x = 2\n"
    assert "With /undo the user has taken back what was changed in the request \"3 으로\"" in (said := loaded.transcript.view()[-1].text) and "a.py, b.py" in said and "undone" in said
    assert back(Undo(loaded).run()) == (["a.py"], {}) and a.read_text() == "x = 1\n" and Undo(loaded).turn is None


def test_undo_leaves_later_edits_of_the_user_alone(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    put(session, {"a.py": "x = 2  # mine\n"})
    assert back(Undo(session).run(others=True)) == ([], {"a.py": ""}) and "mine" in (session.root / "a.py").read_text() and not session.turns[0].get("undone")


def test_partial_undo_keeps_the_user_edit_and_the_scope_after_reload(session):
    from koda.agent.summary import compose

    put(session, {"b.py": "y = 1\n"})
    play(session, "First edit", [calls(edit("x = 1", "x = 2")), says("Done")])
    play(session, "Update both", [calls(edit("x = 2", "x = 3"), edit("y = 1", "y = 2", "b.py")), says("Done")])
    put(session, {"b.py": "y = 2\n# mine\n"})
    assert back(Undo(session).run()) == (["a.py"], {"b.py": ""})
    reopened = Session.load(session.root, session.id)
    assert tree(reopened) == {"a.py": "x = 2\n", "b.py": "y = 2\n# mine\n"}
    assert not reopened.turns[1].get("undone") and Undo(reopened).words == "First edit"
    assert reopened.turns[1]["undo_result"] == {"restored": ["a.py"], "remaining": ["b.py"]}
    note = reopened.transcript.last("note").data
    assert note["files"] == ["a.py"] and note["remaining"] == ["b.py"]
    listing = UndoTool(reopened).run("")[0]
    run = play(reopened, "Next edit", [calls(edit("x = 2", "x = 4")), says("Done")])
    summary = compose(reopened.transcript, run.agent.loop.turn.start, run.agent.loop.turn.start, run.agent._did(), "", 2000)
    for text in (note["text"], listing, summary, run.model.judged[0]):
        assert "partially undone" in text and "taken back: a.py" in text and "remaining: b.py" in text
        assert "(undone)" not in text and "(undone by the user" not in text


def test_what_others_changed_while_the_turn_ran_is_marked_and_needs_a_yes_of_its_own(session):
    put(session, {"notes.md": "before\n", "shared.py": "s = 1\n"})

    def meanwhile(messages):
        put(session, {"notes.md": "my own notes\n", "new_idea.md": "mine\n", "shared.py": "s = 2  # edited by the agent, then by me\n"})
        return says("했다")

    steps = [calls(edit("x = 1", "x = 2"), edit("s = 1", "s = 2", "shared.py"), shell("echo made > out.txt")), meanwhile]
    judged = play(session, "2 로", steps).model.judged[0]
    assert "M a.py\nA new_idea.md ?\nM notes.md ?\nA out.txt ?\nM shared.py ?" in judged and "+x = 2" in judged
    plan = Undo(session).plan()
    assert [c.path for c in plan.own] == ["a.py"] and {c.path for c in plan.others} == {"notes.md", "new_idea.md", "out.txt", "shared.py"}
    assert back(Undo(session).run())[0] == ["a.py"] and (session.root / "notes.md").read_text() == "my own notes\n"
    assert "then by me" in (session.root / "shared.py").read_text()


def test_what_a_command_writes_behind_its_call_is_seen(session):
    wait = calls(("job", {"action": "wait", "id": 1}))
    judged = play(session, "오래 걸리는 명령", [calls(shell("sleep 1.3; echo made > late.txt", timeout=1)), wait, says("했다")]).model.judged[0]
    assert "A late.txt ?" in judged and back(Undo(session).run(others=True)) == (["late.txt"], {})


def test_what_a_sub_agent_has_changed_is_the_turns_own_work(session):
    def model(messages):
        if "[Your work: " in str(messages[1].content):
            return says("고쳤다") if messages[-1].type == "tool" else calls(edit("x = 1", "x = 2"))
        return says("했다") if messages[-1].type == "tool" else calls(("delegate", {"title": "a", "task": "a.py 를 고쳐라"}))

    judged = play(session, "2 로", [model]).model.judged[0]
    assert "M a.py\n" in judged and back(Undo(session).run()) == (["a.py"], {}) and (session.root / "a.py").read_text() == "x = 1\n"


@pytest.mark.parametrize("command", ["mkdir -p src/components", "echo hi"])
def test_turn_that_changes_no_file_is_not_the_one_undo_takes_back(session, command):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    play(session, "폴더를 만들어줘", [calls(shell(command)), says("만들었다")])
    assert Undo(session).turn["task"] == "2 로"


def test_undo_says_where_the_replaced_files_are(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2"), ("write_file", {"path": "b.py", "content": "y\n"})), says("했다")])
    undo = Undo(session)
    undo.run()
    aside = Path(undo.aside)
    assert (aside / "a.py").read_text() == "x = 2\n" and (aside / "b.py").read_text() == "y\n"
    assert aside.parent == store_of(session.root) / "undone" and undo.aside in session.transcript.view()[-1].text


def test_undo_waits_for_the_koda_that_is_at_work_in_the_session(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    other = Session.load(session.root, session.id)
    undo = Undo(other)
    with session.working():
        before = session.transcript.path.read_bytes()
        with pytest.raises(SessionBusy):
            undo.run()
        assert session.transcript.path.read_bytes() == before
    play(session, "3 으로", [calls(edit("x = 2", "x = 3")), says("했다")])
    with pytest.raises(OSError, match="in another window"):              # not the turn the user was shown
        undo.run()
    assert (session.root / "a.py").read_text() == "x = 3\n" and back(Undo(other).run()) == (["a.py"], {})


def test_undo_names_its_request_when_no_turn_is_left(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    here = Undo(Session.load(session.root, session.id))
    here.plan()
    Undo(session).run()             # in another window, while the question stands here
    with pytest.raises(OSError, match="in another window"):
        here.run()
    assert here.words == "2 로"
    session.begin("이게 뭐야?")         # and koda is killed before it has changed anything
    undo = Undo(Session.load(session.root, session.id))
    with pytest.raises(OSError, match="there is no record to go back to"):
        undo.plan()
    assert undo.words == "이게 뭐야?"


def test_undo_stops_at_a_turn_whose_change_cannot_go_back(session):
    # Turn 2 deletes a file no snapshot holds. An undo that says nothing and takes back turn 1 instead would be the wrong one.
    put(session, {".env.local": "KEY=1\n"})
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    play(session, ".env.local 을 지워줘", [calls(("delete_path", {"path": ".env.local"})), says("지웠다")])
    assert Undo(session).plan()[:3] == ([], [], {".env.local": ""}) and back(Undo(session).run()) == ([], {".env.local": ""})
    assert (session.root / "a.py").read_text() == "x = 2\n"
    Undo(session).skip()
    assert back(Undo(Session.load(session.root, session.id)).run()) == (["a.py"], {})


def test_undo_stops_at_a_turn_without_a_snapshot(session, monkeypatch):
    # Going on to the turn before it would put old contents over edits that are still there.
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    monkeypatch.setattr("koda.checkpoint.Checkpoints._take", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    run = play(session, "3 으로", [calls(edit("x = 2", "x = 3")), says("했다")])
    monkeypatch.undo()
    assert "note:no_undo" in run.phases and "…\nM a.py *" in run.model.judged[0]
    session = Session.load(session.root, session.id)
    for ask in (Undo(session).plan, Undo(session).run):
        with pytest.raises(OSError, match="could not be recorded"):
            ask()
    Undo(session).skip()
    assert back(Undo(session).run()) == ([], {"a.py": ""})          # changed since, by the turn that was skipped
    assert (session.root / "a.py").read_text() == "x = 3\n"


@pytest.mark.parametrize("entry", [["a" * 40, "b" * 40], {"before": "a" * 40, "after": "b" * 40, "paths": ["a.py"], "unrecorded": []}, {"record": "a" * 40}])
def test_turn_stored_by_an_older_koda_or_no_longer_in_the_store_cannot_be_undone(session, entry):
    session.add_turn("2 로", "했다", "pass", undo=entry)
    session.save()
    undo = Undo(Session.load(session.root, session.id))
    for ask in (undo.plan, undo.run):
        with pytest.raises(OSError, match="there is no record to go back to|the record of this turn is not there any more"):
            ask()
    undo.skip()
    assert Undo(Session.load(session.root, session.id)).turn is None


def test_undo_says_what_it_did_when_the_session_cannot_be_saved(session, monkeypatch):
    for old, new in ((1, 2), (2, 3), (3, 4)):
        play(session, f"{new} 로", [calls(edit(f"x = {old}", f"x = {new}")), says("했다")])
    save = Session.save
    monkeypatch.setattr(Session, "save", lambda self: (_ for _ in ()).throw(FULL))
    assert back(Undo(session).run()) == (["a.py"], {}) and (session.root / "a.py").read_text() == "x = 3\n"
    Undo(session).skip()
    monkeypatch.setattr(Session, "save", save)
    session.save()
    assert Undo(Session.load(session.root, session.id)).turn["task"] == "2 로"          # what could not be written goes with the next save


# --- the agent's undo ---

@pytest.fixture
def three(session):
    """x = 1, then 2, 3 and 4, the second with a file of its own."""
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    play(session, "3 으로", [calls(edit("x = 2", "x = 3"), ("write_file", {"path": "b.py", "content": "y"})), says("했다")])
    play(session, "4 로", [calls(edit("x = 3", "x = 4")), says("했다")])
    return session


def undoing(session, *requests, task="방금 거 되돌려줘", then=(), more={}, **kw):
    """A turn in which the user asks for it in words: the agent looks at the list and names the requests one after the other."""
    def pick(words):
        id = lambda messages: re.findall(rf'- (\w+) "{re.escape(words)}"', "\n".join(m.text for m in messages))[-1]
        return lambda messages: calls(("undo", {"request": id(messages), **more}))
    return play(session, task, [calls(("undo", {})), *map(pick, requests), *then, says("되돌렸다")], undo=True, **kw)


def test_the_agent_takes_back_requests_in_any_order(three):
    a, b = three.root / "a.py", three.root / "b.py"
    run = undoing(three, "4 로")
    assert [re.sub(r"- \w+ ", "", line) for line in run.texts(1)[-1].split("\n")[1:]] == ['"4 로": a.py', '"3 으로": a.py, b.py', '"2 로": a.py']
    assert a.read_text() == "x = 3\n" and "a.py (back to its earlier state)" in run.texts(2)[-1] and "/undone/" in run.texts(2)[-1]
    assert "-x = 4" in run.model.judged[0] and "M a.py\n" in run.model.judged[0]      # it is the turn's own doing
    session = Session.load(three.root, three.id)
    undoing(session, "3 으로", task="그 전 것도")
    assert a.read_text() == "x = 2\n" and not b.exists() and '"4 로" (undone): a.py' in undoing(session, task="뭐 했지?").texts(1)[-1]
    undoing(session, "그 전 것도", "방금 거 되돌려줘", task="아니다, 둘 다 다시 살려줘")
    assert a.read_text() == "x = 4\n" and b.exists()


def test_an_id_nobody_has_been_shown_changes_nothing(three):
    asked, steps = [], [calls(("undo", {"request": "1"})), calls(("undo", {"path": "a.py"})), says("못 했다")]
    run = play(three, "되돌려줘", steps, undo=True, approver=lambda name, args: asked.append(name) or True)
    assert (three.root / "a.py").read_text() == "x = 4\n" and asked == [] and "the newest first" in run.texts(1)[-1] and "Arguments of undo: request" in run.texts(2)[-1]
    assert "There is nothing to undo" in undoing(Session(three.root)).texts(1)[-1]


def test_the_agent_takes_back_what_commands_have_changed_when_it_says_so(session):
    put(session, {"gen.txt": "1\n"})
    play(session, "이름 바꿔줘", [calls(edit("x = 1", "x = 2"), shell("echo 2 > b.txt; mv gen.txt out.txt")), says("했다")])
    asked, approver = [], lambda name, args: asked.append(args["about"]) or True
    run = undoing(session, "이름 바꿔줘", approver=approver)
    assert "partially undone" in run.texts(2)[-1] and "partially undone" in run.model.judged[0]
    assert not session.turns[0]["undone"]
    assert "a.py (not changed by the edit tools alone: b.txt, gen.txt, out.txt)" in run.texts(1)[-1]
    assert all(part in run.texts(2)[-1] for part in ("a.py (back to its earlier state)", "b.txt (removed)", "gen.txt (restored)", "`echo 2 > b.txt; mv gen.txt out.txt`", "everything=true"))
    assert tree(session) == {"a.py": "x = 1\n", "b.txt": "2\n", "out.txt": "1\n"}
    run = undoing(session, "이름 바꿔줘", task="명령으로 한 것도 전부", more={"everything": True}, approver=approver)
    assert tree(session) == {"a.py": "x = 1\n", "gen.txt": "1\n"} and "D b.txt\n" in run.model.judged[0]         # it is the turn's own doing
    assert "그대로 두는 파일: b.txt" in asked[0] and phrase("undo.others") in asked[1] and "b.txt (없앰)" in asked[1] and "a.py" not in asked[1]
    assert session.turns[0]["undone"]
    assert session.turns[0]["undo_result"]["restored"] == ["a.py", "b.txt", "gen.txt", "out.txt"]
    Undo(session).run()
    reopened = Session.load(session.root, session.id)
    assert not reopened.turns[0]["undone"]
    assert reopened.turns[0]["undo_result"] == {"restored": ["a.py"], "remaining": ["b.txt", "gen.txt", "out.txt"]}
    assert "partially undone" in UndoTool(reopened).run("")[0]
    Undo(reopened).run()
    assert not reopened.turns[0]["undone"] and not reopened.turns[0]["undo_result"]["restored"]
    assert tree(reopened) == {"a.py": "x = 2\n", "b.txt": "2\n", "out.txt": "1\n"}


@pytest.mark.parametrize("legacy", [False, True])
def test_undo_of_an_undo_only_reactivates_the_paths_that_actually_went_back(session, legacy):
    put(session, {"b.py": "y = 1\n"})
    play(session, "Both", [calls(edit("x = 1", "x = 2"), edit("y = 1", "y = 2", "b.py")), says("Done")])
    undoing(session, "Both", task="Put both back")
    assert session.turns[0]["undone"]
    if legacy:
        del session.turns[0]["undo_result"]
        session.turns[1]["took_back"] = list(session.turns[1]["took_back"])
        session.save()
        session = Session.load(session.root, session.id)
    put(session, {"b.py": "y = 1\n# mine\n"})
    assert back(Undo(session).run()) == (["a.py"], {"b.py": ""})
    reopened = Session.load(session.root, session.id)
    assert tree(reopened) == {"a.py": "x = 2\n", "b.py": "y = 1\n# mine\n"}
    assert not reopened.turns[0]["undone"] and not reopened.turns[1]["undone"]
    assert reopened.turns[0]["undo_result"] == {"restored": ["b.py"], "remaining": ["a.py"]}
    assert reopened.turns[1]["undo_result"] == {"restored": ["a.py"], "remaining": ["b.py"]}


def test_undo_records_its_own_write_even_if_another_edit_follows(session, monkeypatch):
    from koda.checkpoint import Checkpoints
    from koda.files import blob_id

    play(session, "Change x", [calls(edit("x = 1", "x = 2")), says("Done")])
    undo = Checkpoints.undo

    def then_write(*args):
        result = undo(*args)
        put(session, {"a.py": "x = 3\n"})
        return result

    monkeypatch.setattr(Checkpoints, "undo", then_write)
    run = undoing(session, "Change x")
    assert run.log.edits == {"a.py": [(blob_id(b"x = 2\n"), blob_id(b"x = 1\n"))]}
    assert tree(session) == {"a.py": "x = 3\n"}


def test_a_request_that_was_brought_back_is_the_next_to_go_again(session):
    put(session, {"b.py": "y = 1\n", "c.py": "z = 1\n"})
    play(session, "z", [calls(edit("z = 1", "z = 2", "c.py")), says("Done")])
    play(session, "x and y", [calls(edit("x = 1", "x = 2"), edit("y = 1", "y = 2", "b.py")), says("Done")])
    undoing(session, "x and y")
    put(session, {"b.py": "y = 1\n# mine\n"})
    assert back(Undo(session).run()) == (["a.py"], {"b.py": ""}) and tree(session)["a.py"] == "x = 2\n"           # the undo of the undo, as far as it goes
    for task, went in (("x and y", ["a.py"]), ("z", ["c.py"])):
        again = Undo(Session.load(session.root, session.id))
        assert again.words == task and back(again.run())[0] == went
    assert tree(session) == {"a.py": "x = 1\n", "b.py": "y = 1\n# mine\n", "c.py": "z = 1\n"}


def test_a_cache_folder_is_no_rest_of_a_request(session):
    put(session, {".gitignore": "__pycache__/\n"})
    play(session, "2 로", [calls(edit("x = 1", "x = 2"), shell("mkdir __pycache__ && echo 1 > __pycache__/a.pyc")), says("했다")])
    assert back(Undo(session).run()) == (["a.py"], {"__pycache__/": ""})
    turn = Session.load(session.root, session.id).turns[0]
    assert turn["undone"] and turn["undo_result"] == {"restored": ["a.py"], "remaining": []}


def test_a_folder_the_request_has_made_and_somebody_has_deleted_is_no_rest(session):
    subprocess.run(["git", "init", "-q", str(session.root)], check=True)
    put(session, {".gitignore": "coverage/\n"})
    play(session, "2 로", [calls(edit("x = 1", "x = 2"), shell("mkdir coverage && echo 1 > coverage/index.html")), says("했다")])
    shutil.rmtree(session.root / "coverage")
    assert back(Undo(session).run())[0] == ["a.py"] and Session.load(session.root, session.id).turns[0]["undone"]


def test_a_folder_that_cannot_come_back_is_a_rest_of_the_request(session):
    subprocess.run(["git", "init", "-q", str(session.root)], check=True)
    put(session, {".gitignore": "data/\n", "data/rows.csv": "1\n"})
    play(session, "2 로", [calls(edit("x = 1", "x = 2"), shell("rm -rf data")), says("했다")])
    assert back(Undo(session).run()) == (["a.py"], {"data/": ""})
    turn = Session.load(session.root, session.id).turns[0]
    assert not turn["undone"] and turn["undo_result"] == {"restored": ["a.py"], "remaining": ["data/"]}


def test_edits_and_undo_work_on_a_disk_without_locks(session, monkeypatch):
    import errno
    import fcntl

    def no_locks(*args):
        raise OSError(errno.ENOLCK, "No locks available")         # as an NFS without lockd says

    monkeypatch.setattr(fcntl, "flock", no_locks)
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    assert tree(session) == {"a.py": "x = 2\n"} and back(Undo(session).run()) == (["a.py"], {}) and tree(session) == {"a.py": "x = 1\n"}


def test_partial_undo_survives_a_crash_before_the_turn_ends(session):
    put(session, {"b.py": "y = 1\n"})
    play(session, "Both", [calls(edit("x = 1", "x = 2"), edit("y = 1", "y = 2", "b.py")), says("Done")])
    put(session, {"b.py": "y = 2\n# mine\n"})
    with session.working():
        turn = SessionTurn(session, "Undo both")
        turn.begin()
        tool = UndoTool(session, turn.log)
        steps = [calls(("undo", {"request": next(iter(tool._turns()))})), ValueError("connection lost")]
        run = Run(session.root, steps, task=turn.task, session=session, log=turn.log, own_tools=tool.tools())
        with pytest.raises(ValueError, match="connection lost"):
            run()
        # No finish() or interrupted() to save the session.
    reopened = Session.load(session.root, session.id)
    with reopened.working():
        assert reopened.turns[0]["undo_result"] == {"restored": ["a.py"], "remaining": ["b.py"]}
    assert back(Undo(reopened).run()) == (["a.py"], {})
    assert tree(reopened) == {"a.py": "x = 2\n", "b.py": "y = 2\n# mine\n"}
    assert not reopened.turns[0]["undo_result"]["restored"]


def test_a_request_that_has_only_run_commands_is_no_failure_and_no_question(session):
    play(session, "만들어줘", [calls(shell("echo 1 > b.txt")), says("했다")])
    asked = []
    run = undoing(session, "만들어줘", approver=lambda name, args: asked.append(args) or True)
    assert 'No file of the request "만들어줘" was put back' in run.texts(2)[-1] and "b.txt (removed)" in run.texts(2)[-1] and run.log.calls[-1][2] and not run.log.put_back
    assert asked == [] and Undo(session).turn["task"] == "만들어줘"


def test_what_changes_beside_a_turn_that_only_edits_is_not_its_work(session):
    def meanwhile(messages):
        put(session, {"notes.md": "mine\n"})
        return says("했다")

    judged = play(session, "2 로", [calls(edit("x = 1", "x = 2"), shell("git log -1")), meanwhile]).model.judged[0]
    assert "M a.py\n" in judged and "notes.md" not in judged and Undo(session).plan().others == []
    assert "notes.md" not in undoing(session, "2 로", more={"everything": True}).texts(2)[-1] and tree(session) == {"a.py": "x = 1\n", "notes.md": "mine\n"}


def test_what_a_command_of_an_earlier_turn_still_writes_is_told(session):
    play(session, "빌드를 감시로 켜줘", [calls(shell("while sleep 0.1; do cp a.py out.py; done", background=True)), says("켰다")], jobs=session.jobs)

    def wait_for(line):
        while line not in tree(session).get("out.py", ""):
            time.sleep(0.05)

    def built(messages):
        wait_for("x = 2")
        return says("했다")

    try:
        wait_for("x = 1")           # in a sandbox it takes its time to begin, and what comes up later would be new
        judged = play(session, "2 로", [calls(edit("x = 1", "x = 2")), built], jobs=session.jobs).model.judged[0]
        play(session, "뭐 했어?", [says("고쳤다")], jobs=session.jobs, work=False)
    finally:
        asyncio.run(session.jobs.stop(session.jobs.all()[0]))
    assert "M a.py\n" in judged and "M out.py ?" in judged and Undo(session).turn["task"] == "2 로"        # a question is no turn to take back


def test_slash_undo_takes_back_what_the_agent_took_back(three):
    a = three.root / "a.py"
    undoing(three, "4 로")
    Undo(three).run()
    assert a.read_text() == "x = 4\n" and Undo(three).turn["task"] == "4 로"           # its work stands in the files again
    Undo(three).run()
    assert a.read_text() == "x = 3\n" and Undo(three).turn["task"] == "3 으로"
    undoing(three, "3 으로")
    Undo(three).skip()          # leaves it as it is, so the way goes on to the one before what it took back
    assert Undo(Session.load(three.root, three.id)).turn["task"] == "2 로"


def test_a_turn_without_a_time_is_taken_back_like_any_other(three):
    # koda 0.2.0 stored one like this after a crash.
    del three.turns[-1]["at"]
    three.save()
    undoing(three, "4 로")
    assert (three.root / "a.py").read_text() == "x = 3\n" and three.turns[-2]["undone"]
    Undo(three).run()
    assert (three.root / "a.py").read_text() == "x = 4\n" and not three.turns[-2]["undone"]


def test_the_user_is_shown_what_an_undo_would_change(three):
    put(three, {"b.py": "mine"})
    asked = []
    undoing(three, "4 로", "3 으로", approver=SessionApprover(lambda name, args, offers, stop, why: asked.append((preview(name, args, why), offers)) or True, three.root))
    assert asked == [('요청 "4 로" 에서 바뀐 파일 1개를 되돌립니다.\na.py (이전 상태로)', []),
                     ('요청 "3 으로" 에서 바뀐 파일 1개를 되돌립니다.\na.py (이전 상태로)\n그대로 두는 파일: b.py', [])]
    assert tree(three) == {"a.py": "x = 2\n", "b.py": "mine"}


def test_an_undo_of_a_file_git_ignores_is_the_turns_own_doing(session):
    put(session, {".gitignore": "*.local.json\n"})
    subprocess.run(["git", "init", "-q", "."], cwd=session.root, check=True)
    play(session, "포트 바꿔줘", [calls(("write_file", {"path": "app.local.json", "content": "{}"})), says("했다")])
    assert "D app.local.json\n" in undoing(session, "포트 바꿔줘").model.judged[0] and "app.local.json" not in tree(session)


def test_a_turn_that_breaks_off_after_an_undo_says_so(three):
    turn = SessionTurn(three, "방금 거 되돌려줘")
    tool = UndoTool(three, turn.log)
    with three.working():
        turn.begin()
        steps = [calls(("undo", {"request": next(iter(tool._turns()))})), lambda messages: ValueError("the model server is gone")]
        run = Run(three.root, steps, task=turn.task, transcript=three.transcript, log=turn.log, own_tools=tool.tools())
        with pytest.raises(ValueError):
            run()
        assert '요청 "4 로"' in turn.interrupted(fact("end_failed", error="TimeoutError"))
    session = Session.load(three.root, three.id)
    assert 'the request "4 로"' in session.transcript.entries[-1].data["text"] and session.turns[2]["undone"] and Undo(session).turn["task"] == "방금 거 되돌려줘"


# --- turns that are stopped, or that cannot be stored ---

def test_stopped_turn_keeps_its_record_and_can_be_undone(session):
    did = stopped(session, "2 로", [calls(edit("x = 1", "x = 2")), calls(shell("sleep 30")), says("끝")], lambda run: run.log.calls)
    assert "수정한 파일: a.py" in did and names(session.turns[-1]["ended"]) == {"end_stopped"} and said(again(session.turns[-1]["did"])) == did and "a.py" in session.transcript.view()[-1].text
    assert back(Undo(session).run()) == (["a.py"], {}) and (session.root / "a.py").read_text() == "x = 1\n"


def test_the_judge_knows_what_a_request_that_was_broken_off_had_done(session):
    put(session, {"b.py": "y = 1\n", ".env": "KEY=1\n"})
    steps = [calls(edit("x = 1", "x = 2"), ("write_file", {"path": "c.py", "content": "z = 1\n"})), calls(shell("echo KEY=2 > .env; sleep 30"))]
    stopped(session, "a 는 2 로, b 는 3 으로", steps, lambda run: "KEY=2" in (session.root / ".env").read_text())
    said = play(session, "계속해", [calls(edit("y = 1", "y = 3", "b.py")), says("다 했다")]).model.judged[0]
    assert "Request 1 (stopped): a 는 2 로, b 는 3 으로" in said and "changed files: a.py, c.py" in said
    assert "+y = 3" in said and "+x = 2" not in said and "KEY=1" not in said


def test_the_judge_reads_the_file_a_request_points_to(session):
    put(session, {"docs/BUGS.md": "- x 가 1 이다\n- y 가 없다\n", "b.py": "b = 1\n"})
    look = calls(*(("read_file", {"path": path}) for path in ("docs/BUGS.md", "b.py", "a.py")))
    said = play(session, "BUGS.md 대로 a.py 를 고쳐줘", [look, calls(edit("x = 1", "x = 2")), says("했다")]).model.judged[0]
    named = said.partition("[Files that the request names]")[2].partition("\n\n[")[0]
    assert named == "\n--- docs/BUGS.md\n1| - x 가 1 이다\n2| - y 가 없다"              # a.py stands in the diff, and nobody has spoken of b.py
    assert "Files that the request names" not in play(session, "3 으로", [calls(edit("x = 2", "x = 3")), says("했다")]).model.judged[0]


@pytest.mark.parametrize("dropped", [False, True])
def test_what_was_read_of_a_stopped_answer_is_known_to_the_next_request(session, monkeypatch, dropped):
    tries, reading = [], []

    async def slow(stream, on_token, on_phase, **bounds):
        tries.append(1)
        if dropped and len(tries) == 1:
            on_token("버린 말")
            raise ConnectionError("gone")
        for piece in ("1. localStorage\n", "2. 파일로 내려받기\n", "3. 서버"):
            on_token(piece)
        reading.append(1)
        await asyncio.sleep(30)

    with monkeypatch.context() as patched:
        patched.setattr("koda.agent.loop.receive", slow)
        patched.setattr("koda.agent.loop._WAITS_S", (0,))
        stopped(session, "저장하는 방법 알려줘", [says("x")], lambda run: reading, work=False)
    told = play(session, "2번으로 해줘", [says("응")], work=False).texts(0)[-1]
    assert "2. 파일로 내려받기" in told and told.endswith("2번으로 해줘") and "버린 말" not in told
    assert "내려받기" not in play(session, "다음", [says("응")], work=False).texts(0)[-1]


def test_answer_is_kept_when_only_its_check_was_stopped(session, monkeypatch):
    checking = []

    async def for_ever(self, stop):
        checking.append(1)
        await asyncio.sleep(30)

    monkeypatch.setattr("koda.agent.run.Agent._verified", for_ever)
    assert stopped(session, "2 로", [calls(edit("x = 1", "x = 2")), says("고쳤다")], lambda run: checking)
    monkeypatch.undo()
    assert session.turns[-1]["verdict"] == "unverified" and session.turns[-1]["answer"] == "고쳤다" and names(session.turns[-1]["ended"]) == {"end_stopped"}
    assert "treat it as not confirmed" in play(session, "다음", [says("응")], work=False).texts(0)[-1] and back(Undo(session).run()) == (["a.py"], {})


def test_stopping_the_repair_of_an_answer_keeps_the_answer(session):
    t, turn = session.transcript, SessionTurn(session, "2 로")
    with session.working():
        turn.begin()
        turn.log.checkpoint = ""
        t.user("2 로")
        t.ai(AIMessage("바꿨다"))
        t.note("verify", "the tests were not run")
        assert turn.interrupted(fact("end_stopped"))
    assert session.turns[-1]["verdict"] == "unverified" and session.turns[-1]["answer"] == "바꿨다" and names(session.turns[-1]["ended"]) == {"end_stopped"}


def test_first_answer_is_kept_when_what_was_added_breaks_off(session):
    t, turn = session.transcript, SessionTurn(session, "a.py 가 뭐야?")
    with session.working():
        turn.begin()
        t.user("a.py 가 뭐야?")
        t.ai(AIMessage("설정이다"))
        t.user("README 도 고쳐줘")
        assert turn.interrupted(fact("end_failed", error="TimeoutError"))
    [stored] = Session.load(session.root, session.id).turns
    assert session.turns[-1]["answer"] == "설정이다" and names(session.turns[-1]["ended"]) == {"end_failed"} and stored["task"].endswith("README 도 고쳐줘")


def test_words_sent_during_the_work_are_part_of_the_stored_turn(session):
    waiting = ["주석도 달아줘"]
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")], inbox=lambda: [waiting.pop()] if waiting and session.transcript.last("tool") else [])
    assert session.turns[-1]["task"].startswith("2 로") and session.turns[-1]["task"].endswith("주석도 달아줘")


def test_name_given_during_a_turn_stays(session):
    turn = SessionTurn(session, "2 로")
    session.title, session.title_manual = "결제 버그", True         # /rename, while the agent answers
    turn.finish({"final": "답", "title": "모델이 지은 제목"})
    assert session.title == "결제 버그"


def test_turn_that_did_nothing_is_not_kept(session):
    with session.working():
        turn = SessionTurn(session, "질문")
        turn.begin()
        assert turn.interrupted(fact("end_failed", error="TimeoutError")) == "" and not session.transcript.entries       # the agent never had it, and a note would speak of the request before
        turn.begin()
        session.transcript.user("질문")
        assert turn.interrupted(fact("end_stopped")) == "" and "stopped before it was finished (stopped by the user)" in session.transcript.view()[-1].text
        turn.begin()
        assert not turn.finish({"final": "", "empty_final": True, "tool_calls": 0})
    assert Session.load(session.root, session.id).turns == [] and Undo(session).turn is None


def test_a_turn_without_an_answer_is_told_in_the_language_of_its_reader(session, monkeypatch):
    with session.working():
        turn = SessionTurn(session, "고쳐줘")
        turn.begin()
        turn.log.calls.append(("read_file", "a.py", True, "1| x"))
        assert turn.finish({"final": "", "empty_final": True, "tool_calls": 1})
    reopened = Session.load(session.root, session.id)
    told = lambda: [said(again(reopened.turns[0][part])) for part in ("ended", "did")]
    assert told() == ["응답 없음", "읽기·검색 등 1번"]
    monkeypatch.setattr(words, "language", lambda: "en")
    assert told() == ["no answer", "1 look at files and searches"]


def test_a_request_without_an_answer_stays_when_koda_closes(session):
    # Ctrl+Q twice while the model thinks. The prompt it would go back to closes too, and the next koda has to know of it.
    with session.working():
        turn = SessionTurn(session, "결제 모듈을 나눠줘")
        turn.begin()
        session.transcript.user("결제 모듈을 나눠줘")
        assert turn.interrupted(fact("end_stopped"), leaving=True) == ""
    assert Session.unfinished(session.root) and [t["task"] for t in Session.load(session.root, session.id).turns] == ["결제 모듈을 나눠줘"]


@pytest.mark.parametrize("reopened", [False, True])
def test_a_turn_whose_end_could_not_be_saved_is_there_once(session, monkeypatch, reopened):
    save = Session.save
    monkeypatch.setattr(Session, "save", lambda self: save(self) if self.begun else (_ for _ in ()).throw(FULL))
    with pytest.raises(OSError):
        play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    monkeypatch.setattr(Session, "save", save)
    if reopened:            # and koda could not save it when it was closed either
        session = Session.load(session.root, session.id)
        assert session.so_far()[-1]["answer"].startswith("했다")
    play(session, "다음", [says("응")], work=False)
    again = Session.load(session.root, session.id)
    assert [t["task"] for t in again.turns] == ["2 로", "다음"] and again.turns[0]["answer"].startswith("했다") and back(Undo(again).run()) == (["a.py"], {})


@pytest.mark.parametrize("fails", ["the answer", "a result"])
def test_turn_whose_end_the_log_could_not_take_is_kept(session, monkeypatch, fails):
    def fill(reply):
        monkeypatch.setattr(type(session.transcript), "keep", lambda self, *entries: (_ for _ in ()).throw(FULL) if entries else None)
        return reply

    turn, steps = SessionTurn(session, "2 로"), [calls(edit("x = 1", "x = 2")), says("했다")]
    if fails == "the answer":
        steps[1] = lambda messages: fill(says("했다"))
    else:
        turn.log.on_tool_end = lambda output, end=turn.log.on_tool_end, **kw: fill(end(output, **kw))
    with session.working():
        turn.begin()
        with pytest.raises(OSError):
            Run(session.root, steps, task="2 로", transcript=session.transcript, log=turn.log)()
        turn.interrupted("ended with an error: OSError")
    monkeypatch.undo()
    sent = play(session, "다음", [says("응")], work=False).texts(0)       # the harness checks that every call has its result
    assert "in the middle of the request above" in sent[-1] and sent[-1].endswith("다음") and [t["task"] for t in session.turns] == ["2 로", "다음"]
    assert back(Undo(session).run()) == (["a.py"], {}) and (session.root / "a.py").read_text() == "x = 1\n"


@pytest.mark.parametrize("sent_on_by", ["verifier", "job"])
def test_a_result_the_log_could_not_take_does_not_end_the_session(session, monkeypatch, sent_on_by):
    # koda falls back on the answer from before, so the turn ends well, and no server takes a call without its result.
    tool = type(session.transcript).tool
    monkeypatch.setattr(type(session.transcript), "tool", lambda self, m: tool(self, m) if "loud" not in m.content else (_ for _ in ()).throw(FULL))
    first = [edit("x = 1", "x = 2"), *([shell("sleep 1.3", timeout=1)] if sent_on_by == "job" else [])]
    play(session, "2 로", [calls(*first), says("했다"), calls(shell("echo loud")), says("끝")], verdicts=["fail"] if sent_on_by == "verifier" else ["pass"])
    assert [(t["answer"], t["verdict"]) for t in session.turns] == [("했다", "fail" if sent_on_by == "verifier" else "unverified")] and session.transcript.unfinished < 0
    play(session, "다음", [says("응")], work=False)            # the harness checks that every call has its result


# --- koda is killed ---

def killed(root, steps, task="고쳐줘"):
    """A turn whose koda is gone without a word, as after kill -9: what it had in memory is lost."""
    session = Session(root)
    turn = SessionTurn(session, task)
    with session.working():
        turn.begin()
        run = Run(root, [*steps, lambda messages: (_ for _ in ()).throw(KeyboardInterrupt)], task=task, transcript=session.transcript, log=turn.log)
        with pytest.raises(KeyboardInterrupt):
            run()
    return Session.load(root, session.id)


def test_a_turn_koda_did_not_survive_can_be_taken_back(tmp_path):
    for name, text in {"a.py": "x = 1\n", "b.py": "y = 1\n", "gone.py": "z = 1\n", "made.txt": "1\n"}.items():
        (tmp_path / name).write_text(text)
    made, deleted = ("write_file", {"path": "new/c.py", "content": "c\n"}), ("delete_path", {"path": "gone.py"})
    steps = [calls(edit("x = 1", "x = 2"), edit("y = 1", "y = 2", "b.py"), made, deleted), calls(shell("echo 2 > made.txt")), calls(edit("x = 2", "x = 3"))]
    session = killed(tmp_path, steps)
    put(session, {"b.py": "y = 2\nmine\n", "monday.md": "mine\n"})        # the user has gone on since
    undo = Undo(session)
    plan = undo.plan()
    assert {c.path for c in plan.own} == {"a.py", "new/c.py", "gone.py"} and {c.path for c in plan.others} == {"b.py", "made.txt", "monday.md"}
    undo.run()
    assert tree(session) == {"a.py": "x = 1\n", "gone.py": "z = 1\n", "b.py": "y = 2\nmine\n", "made.txt": "2\n", "monday.md": "mine\n"}


def test_going_on_after_a_crash_keeps_the_two_halves_apart(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "b.py").write_text("y = 1\n")
    session = killed(tmp_path, [calls(edit("x = 1", "x = 2"))])
    said = play(session, "계속해", [calls(edit("y = 1", "y = 2", "b.py")), says("했다")]).model.judged[0]
    assert "(stopped): " in said and "+y = 2" in said and "+x = 2" not in said
    again = Session.load(tmp_path, session.id)
    assert back(Undo(again).run()) == (["b.py"], {}) and (tmp_path / "a.py").read_text() == "x = 2\n"
    assert back(Undo(again).run()) == (["a.py"], {}) and (tmp_path / "a.py").read_text() == "x = 1\n"


def test_partial_undo_never_suggests_that_skipped_files_were_backed_up(session):
    put(session, {"b.py": "y = 1\n"})
    play(session, "Both", [calls(edit("x = 1", "x = 2"), edit("y = 1", "y = 2", "b.py")), says("Done")])
    put(session, {"b.py": "y = 2\n# user\n"})
    tool = UndoTool(session)
    id = next(iter(tool._turns()))
    result, _ = tool.run(id)
    assert "left untouched: b.py" in result
    assert "this undo: a.py. Location:" in result and "Skipped files were not copied there" in result
    assert (session.root / "b.py").read_text() == "y = 2\n# user\n"


def test_prior_file_content_is_not_presented_as_current_evidence(session):
    put(session, {"b.py": "earlier value\n"})
    play(session, "Read b.py", [calls(("read_file", {"path": "b.py"})), says("Reviewed.")], work=False)
    put(session, {"b.py": "user change\n"})
    checked = play(session, "Change x to 2, leave b.py untouched", [calls(edit("x = 1", "x = 2")), says("Done.")])
    assert "earlier value" not in checked.model.judged[0]
    assert "Files that the request names" not in checked.model.judged[0]
    assert "Files that changed again" in UndoTool(session).run("")[0]


@pytest.mark.parametrize("cancel", [True, False])
def test_only_one_outcome_can_finish_a_saved_request(session, cancel):
    turn = SessionTurn(session, "first")
    with turn.running() as given:
        assert given == {"tool_log": turn.log, "session": session}
        session.transcript.user("first")
        turn.log.calls.append(("read_file", "a.py", True, "1| original"))
        if cancel:
            assert turn.interrupted(fact("end_stopped"))
        else:
            assert turn.finish({"final": "done"})
        original = (session.path.read_bytes(), session.transcript.path.read_bytes())
        assert not turn.finish({"final": "late"})
        assert not turn.interrupted(fact("end_stopped"))
        assert original == (session.path.read_bytes(), session.transcript.path.read_bytes())
    saved = Session.load(session.root, session.id)
    assert len(saved.turns) == 1 and saved.turns[0]["answer"] == ("" if cancel else "done")


@pytest.mark.parametrize("after_replace", [False, True])
def test_failure_at_the_start_preserves_exactly_what_reached_disk(session, monkeypatch, after_replace):
    def full():
        raise OSError("full")

    if after_replace:
        monkeypatch.setattr(session.transcript, "keep", full)
    else:
        monkeypatch.setattr(session, "save", full)
    with pytest.raises(OSError, match="full"), SessionTurn(session, "not started").running():
        pytest.fail("a request that cannot be recorded must not run")
    assert bool(session.begun) is after_replace
    assert session.path.is_file() is after_replace
    if after_replace:
        assert Session.load(session.root, session.id).begun["task"] == "not started"
