from __future__ import annotations

import asyncio
import os
import subprocess
import time
from contextlib import suppress
from pathlib import Path

import pytest
from harness import Run, calls, says
from langchain_core.messages import AIMessage, ToolMessage

from koda.checkpoint import Checkpoints
from koda.config import store_of
from koda.session import Session, SessionBusy
from koda.session_turn import SessionTurn, Undo
from koda.tools.undo import UndoTool


def edit(old, new, path="a.py"):
    return ("edit_file", {"path": path, "old": old, "new": new})


def play(session, task, steps, **kw):
    """One turn of the session through the real graph, stored the way chat and the TUI store it."""
    turn = SessionTurn(session, task)
    run = Run(session.root, steps, task=task, transcript=session.transcript, log=turn.log, **kw)
    out = run()
    turn.finish({"task": run.agent.loop.turn.task, "final": out["answer"], "verdict": out["verdict"], "verify_detail": out["verify_detail"], "empty_final": not out["answer"].strip(), "tool_calls": len(turn.log.calls), "title": "제목"})
    return run


@pytest.fixture
def session(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    return Session(tmp_path)


def test_next_turn_sees_what_really_ran(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("고쳤고 테스트도 통과했다")])
    second = play(session, "확인해줘", [calls(("read_file", {"path": "a.py"})), says("2 다")])
    ran = [c["name"] for m in second.model.requests[0] for c in getattr(m, "tool_calls", [])]
    assert ran == ["edit_file"]                                     # the answer claimed a test run, the conversation shows none
    assert Session.load(session.root, session.id).turns[1]["record"] == "읽기·검색 1회"


def test_failed_verdict_is_told_to_the_next_turn(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("테스트도 통과했다")], verdicts=["fail"])
    second = play(session, "다음", [says("응")], work=False)
    assert "검증을 통과하지 못했다" in second.texts(0)[-1] and second.texts(0)[-1].endswith("다음")


def test_undo_goes_back_one_turn_at_a_time(session):
    a = session.root / "a.py"
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    play(session, "읽어줘", [calls(("read_file", {"path": "a.py"})), says("2")], work=False)
    play(session, "3 으로", [calls(edit("x = 2", "x = 3"), ("write_file", {"path": "b.py", "content": "y"})), says("했다")])
    loaded = Session.load(session.root, session.id)                 # survives a restart
    assert Undo(loaded).run() == (["a.py", "b.py"], []) and a.read_text() == "x = 2\n"
    assert "/undo 로 되돌린 파일: a.py, b.py" in loaded.transcript.view()[-1].text
    assert Undo(loaded).run() == (["a.py"], []) and a.read_text() == "x = 1\n"
    assert Undo(loaded).turn is None


def undoing(session, *numbers, task="방금 거 되돌려줘", then=(), **kw):
    """A turn in which the user asks for it in words: the agent looks at the list and names the requests one after the other."""
    turn = SessionTurn(session, task)
    tool = UndoTool(session, turn.log)
    run = Run(session.root, [calls(("undo", {})), *(calls(("undo", {"request": n})) for n in numbers), *then, says("되돌렸다")], task=task, transcript=session.transcript, log=turn.log, own_tools=tool.tools(), about={"undo": tool.about},
              turns=lambda: session.turns, **kw)
    out = run()
    turn.finish({"task": task, "final": out["answer"], "verdict": out["verdict"], "verify_detail": "", "empty_final": False, "tool_calls": len(turn.log.calls), "title": ""})
    return run


@pytest.fixture
def three(session):
    """x = 1, then 2, 3 and 4, the third with a file of its own."""
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    play(session, "3 으로", [calls(edit("x = 2", "x = 3"), ("write_file", {"path": "b.py", "content": "y"})), says("했다")])
    play(session, "4 로", [calls(edit("x = 3", "x = 4")), says("했다")])
    return session


def test_the_agent_takes_back_requests_by_number_in_any_order(three):
    a, b = three.root / "a.py", three.root / "b.py"
    run = undoing(three, 3)
    listed, told = run.texts(1)[-1], run.texts(2)[-1]
    assert listed.split("\n")[1:] == ['3. "4 로": a.py', '2. "3 으로": b.py. 그대로 남는 것: a.py', '1. "2 로": 이 도구로는 되돌릴 수 없다(그 뒤에 또 바뀌었거나 내용이 기록되지 않았다)']
    assert a.read_text() == "x = 3\n" and told.startswith('되돌림: 요청 3 "4 로"') and "a.py (이전 내용으로)" in told and "undone" in told
    assert "-x = 4" in run.model.judged[0] and "이 턴 말고" not in run.model.judged[0]      # it is the turn's own doing
    session = Session.load(three.root, three.id)
    one_more = undoing(session, 2, then=[calls(("run_command", {"command": "python3 -c 'import a'"}))])     # looking at the result changes nothing of what the turn was
    assert a.read_text() == "x = 2\n" and not b.exists() and "4. " in one_more.texts(1)[-1] and "(3번을 되돌린 요청이라" in one_more.texts(1)[-1]
    assert "3. \"4 로\": 이미 되돌렸다. 다시 살리려면 4번을" in one_more.texts(1)[-1]
    undoing(session, 5, 4, task="아니다, 둘 다 다시 살려줘")
    assert a.read_text() == "x = 4\n" and b.exists()
    undoing(session, 3, 2, 1, task="다 되돌려줘")
    assert a.read_text() == "x = 1\n" and not b.exists()


def test_a_number_nobody_has_been_shown_changes_nothing(three):
    turn = SessionTurn(three, "되돌려줘")
    tool, asked = UndoTool(three, turn.log), []
    run = Run(three.root, [calls(("undo", {"request": 1})), calls(("undo", {"request": 9})), calls(("undo", {"path": "a.py"})), says("못 했다")], task="되돌려줘", transcript=three.transcript, log=turn.log, own_tools=tool.tools(), about={"undo": tool.about},
              approver=lambda name, args: asked.append(name) or True)
    run()
    assert (three.root / "a.py").read_text() == "x = 4\n" and asked == [] and all("새것부터" in run.texts(i)[-1] for i in (1, 2, 3)) and "9번은 바로 되돌릴 수 없다" in run.texts(2)[-1]
    empty = Session(three.root)
    assert "되돌릴 것이 없다" in undoing(empty).texts(1)[-1]


def test_a_number_in_the_same_reply_as_the_list_is_a_guess(three):
    turn = SessionTurn(three, "되돌려줘")
    tool, asked = UndoTool(three, turn.log), []
    run = Run(three.root, [calls(("undo", {}), ("undo", {"request": 1})), says("못 했다")], task="되돌려줘", transcript=three.transcript, log=turn.log, own_tools=tool.tools(), about={"undo": tool.about}, approver=lambda name, args: asked.append(name) or True)
    run()
    assert asked == [] and (three.root / "a.py").read_text() == "x = 4\n" and "1번은 바로 되돌릴 수 없다" in run.texts(1)[-1]


def test_a_request_that_went_back_in_part_is_not_done_with(three):
    a = three.root / "a.py"
    undoing(three, 2)           # the wrong way round: a.py has changed since, so only b.py goes back
    assert a.read_text() == "x = 4\n" and not (three.root / "b.py").exists()
    run = undoing(three, 3, 2)
    assert a.read_text() == "x = 2\n" and '2. "3 으로"' in run.texts(1)[-1]


def test_work_the_agent_put_back_by_hand_can_still_be_undone(three):
    undoing(three, 3, then=[calls(edit("x = 3", "x = 4"))], task="되돌려서 돌려 보고 원래대로 해줘")
    assert three.turns[-1]["undo"] is None and Undo(three).turn["task"] == "4 로"
    undoing(three, 3)
    assert (three.root / "a.py").read_text() == "x = 3\n"


@pytest.mark.parametrize("before, command, there, gone", [
    ({"button.tsx": "x"}, "mv button.tsx tmp && mv tmp Button.tsx", "Button.tsx", None),
    ({"conf/a.txt": "x", "real/b.txt": "y"}, "rm conf/a.txt && rmdir conf && ln -s real conf", "conf/b.txt", "conf/a.txt"),
])
def test_bringing_back_a_change_of_names_and_kinds(session, before, command, there, gone):
    for name, text in before.items():
        (session.root / name).parent.mkdir(exist_ok=True)
        (session.root / name).write_text(text)
    names = lambda: sorted(p.relative_to(session.root).as_posix() for p in session.root.rglob("*") if ".koda" not in p.parts)
    first = names()
    play(session, "바꿔줘", [calls(("run_command", {"command": command})), says("했다")])
    then = names()
    undoing(session, 1)
    assert names() == first != then
    undoing(session, 2, task="다시 살려줘")
    assert names() == then and (session.root / there).exists() and not (gone and (session.root / gone).exists())


def test_what_koda_never_records_stays_in_the_folder_that_stays(session):
    (session.root / "conf").mkdir()
    for name in ("app.py", ".env"):
        (session.root / "conf" / name).write_text("port = 1\n")
    play(session, "settings 로 바꿔줘", [calls(("run_command", {"command": "mv conf settings"})), says("했다")])
    play(session, "포트를 2 로", [calls(edit("port = 1", "port = 2", "settings/app.py")), says("했다")])
    asked = []
    undoing(session, 1, approver=lambda name, args: asked.append(args) or True)
    assert (session.root / "settings" / ".env").exists() and (session.root / "settings" / "app.py").read_text() == "port = 2\n"


def tree(root) -> dict:
    """What lies in the workspace: files with their content and whether they can be run, links, empty folders."""
    out = {}
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        if name.split("/")[0] in (".koda", ".git"):
            continue
        if path.is_symlink():
            out[name] = f"-> {os.readlink(path)}"
        elif path.is_file():
            out[name] = path.read_text() + (" (x)" if os.access(path, os.X_OK) else "")
        elif not any(path.iterdir()):
            out[name + "/"] = "folder"
    return out


def shell(command):
    return calls(("run_command", {"command": f"sleep 0.15; {command}; sleep 0.15"}))        # as far from the call before it as with a model


def put(session, **files):
    for name, text in files.items():
        path = session.root / name.replace("__", "/").replace("_dot_", ".").replace("_env", ".env")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


@pytest.mark.parametrize("git", [False, True])
@pytest.mark.parametrize("steps", [
    [calls(edit("old", "new", "web/index.html")), shell("mv web site")],                    # the page is worked on, then its folder gets another name
    [calls(("write_file", {"path": "web/new.html", "content": "n"})), shell("mv web site")],
    [calls(("write_file", {"path": "web/new.html", "content": "n"})), shell("mv web site && ln -s site web")],
    [calls(edit("old", "new", "web/index.html")), shell("mv web/index.html web/main.html")],
    [shell("mkdir -p shared && mv web shared/web && ln -s shared/web web")],
    [shell("mv web Web")], [shell("chmod +x web/index.html")], [calls(edit("old", "new", "web/index.html")), shell("mv web tmp && mv tmp Web")],
])
def test_a_request_goes_back_whole_and_comes_again_whole(session, steps, git):
    put(session, web__index_dot_html="old", web__b_dot_css="css", web___env="KEY=1")
    if git:
        (session.root / ".gitignore").write_text(".env\n")
        os.system(f"cd '{session.root}' && git init -q . && git add -A && git -c user.name=a -c user.email=a@b.c commit -qm x")
    first = tree(session.root)
    play(session, "고쳐줘", [*steps, says("했다")])
    done = tree(session.root)
    assert done != first
    undoing(session, 1)
    assert tree(session.root) == first
    undoing(session, 2, task="다시 살려줘")
    assert tree(session.root) == done
    undoing(session, 3, task="역시 되돌려줘")
    assert tree(session.root) == first and "이미 되돌렸다. 다시 살리려면 4번" in undoing(session, task="뭐 했지?").texts(1)[-1]


def test_an_edited_page_in_a_renamed_folder_is_shown_to_the_verifier(session):
    put(session, web__index_dot_html="<p>줄</p>\n" * 40 + "old")
    run = play(session, "고치고 이름도 바꿔줘", [calls(edit("old", "new", "web/index.html")), shell("mv web site"), says("했다")])
    assert "R web/index.html → site/index.html (이름과 내용이 바뀜)" in run.model.judged[0] and "다른 곳에서도" not in run.model.judged[0]


def test_what_nobody_records_goes_back_although_another_file_stays(session):
    put(session, conf__app_dot_py="port = 1\n", conf___env="KEY=1", README_dot_md="a\n")
    play(session, "이름을 바꿔줘", [calls(edit("a", "b", "README.md")), shell("mv conf settings"), says("했다")])
    (session.root / "README.md").write_text("mine\n")
    said = undoing(session, 1).texts(2)[-1]
    assert (session.root / "conf/.env").exists() and not (session.root / "settings").exists() and "README.md" in said and "conf/.env (제자리로)" in said


def test_what_nobody_records_waits_for_the_rest_of_its_folder(session):
    put(session, conf__app_dot_py="port = 1\n", conf___env="KEY=1")
    play(session, "settings 로", [shell("mv conf settings"), says("했다")])
    play(session, "포트를 2 로", [calls(edit("port = 1", "port = 2", "settings/app.py")), says("했다")])
    said = undoing(session, 1).texts(2)[-1]
    assert (session.root / "settings/.env").exists() and "settings/.env (원래 conf/.env)" in said
    undoing(session, 2, 1)
    assert tree(session.root) == {"a.py": "x = 1\n", "conf/.env": "KEY=1", "conf/app.py": "port = 1\n"}


def test_what_nobody_records_goes_where_most_of_its_folder_goes(session):
    put(session, api__main_dot_py="import os\n", api__db_dot_py="x = 0\n", api__notes_dot_py="port = 1\n", api___env="KEY=1")
    play(session, "server 로", [shell("mv api server"), says("했다")])
    play(session, "포트를 2 로", [calls(edit("port = 1", "port = 2", "server/notes.py")), says("했다")])
    said = undoing(session, 1).texts(2)[-1]
    assert tree(session.root) == {"a.py": "x = 1\n", "api/.env": "KEY=1", "api/db.py": "x = 0\n", "api/main.py": "import os\n", "api/notes.py": "port = 1\n", "server/notes.py": "port = 2\n"} and "그대로 둠: server/notes.py." in said


def test_bringing_back_takes_what_nobody_records_along_again(session):
    put(session, conf__app_dot_py="port = 1\n", conf___env="KEY=1")
    play(session, "settings 로", [shell("mv conf settings"), says("했다")])
    put(session, settings__new_dot_py="mine")
    undoing(session, 1)
    assert (session.root / "conf/.env").exists()
    undoing(session, 2, task="다시 살려줘")
    assert tree(session.root) == {"a.py": "x = 1\n", "settings/.env": "KEY=1", "settings/app.py": "port = 1\n", "settings/new.py": "mine"}


def test_two_renames_taken_back_in_one_request_come_back_as_one(session):
    put(session, conf__app_dot_py="port = 1\n", conf___env="KEY=1")
    play(session, "settings 로", [shell("mv conf settings"), says("했다")])
    play(session, "config 로", [shell("mv settings config"), says("했다")])
    undoing(session, 2, 1)
    assert (session.root / "conf/.env").exists()
    undoing(session, 3, task="다시 살려줘")
    assert tree(session.root) == {"a.py": "x = 1\n", "config/.env": "KEY=1", "config/app.py": "port = 1\n"}


def test_an_undo_that_puts_nothing_back_moves_nothing(session):
    put(session, conf__app_dot_py="port = 1\n", conf___env="KEY=1")
    play(session, "settings 로", [shell("mv conf settings"), says("했다")])
    (session.root / "conf").mkdir()
    (session.root / "settings/app.py").rename(session.root / "conf/app.py")
    put(session, settings__main_dot_py="mine")
    assert Undo(session).run()[0] == [] and (session.root / "settings/.env").exists()


@pytest.mark.parametrize("name, ignored", [("app.db", True), ("app.db", False), ("cache.bin", True)])
def test_what_an_app_has_written_since_does_not_hold_its_env_back(session, name, ignored):
    put(session, api__main_dot_py="import os\n", api___env="KEY=1")
    (session.root / "api" / name).write_text("0")
    if ignored:
        (session.root / ".gitignore").write_text(f"{name}\n")
        subprocess.run(["git", "init", "-q"], cwd=session.root, check=True)
    play(session, "server 로", [shell("mv api server"), says("했다")])
    (session.root / "server" / name).write_text("1")
    undoing(session, 1)
    assert (session.root / "api/.env").exists() and (session.root / "api/main.py").exists() and (session.root / "server" / name).read_text() == "1"


def test_a_name_the_user_has_changed_since_stays_when_an_older_edit_goes_back(session):
    put(session, components__Button_dot_tsx="x = 1\n")
    if not (session.root / "Components").exists():
        pytest.skip("this file system tells upper and lower case apart")
    play(session, "2 로", [calls(edit("x = 1", "x = 2", "components/Button.tsx")), says("했다")])
    for old, new in (("components", "tmp"), ("tmp", "Components")):
        (session.root / old).rename(session.root / new)
    undoing(session, 1)
    assert "Components" in os.listdir(session.root) and (session.root / "Components/Button.tsx").read_text() == "x = 1\n"


def test_a_credential_that_was_changed_and_moved_is_said_to_keep_its_new_content(session):
    put(session, conf__app_dot_py="port = 1\n", conf___env="PORT=1")
    play(session, "2 로 바꾸고 settings 로", [calls(edit("PORT=1", "PORT=2", "conf/.env")), shell("mv conf settings"), says("했다")])
    said = undoing(session, 1).texts(2)[-1]
    assert (session.root / "conf/.env").read_text() == "PORT=2" and "그대로 둠: conf/.env" in said and "conf/.env (제자리로)" in said


def test_the_list_blames_no_request_for_what_the_user_has_changed(session):
    put(session, b_dot_py="x = 1\n", c_dot_py="x = 1\n")
    play(session, "둘 다 2 로", [calls(edit("x = 1", "x = 2"), edit("x = 1", "x = 2", "b.py")), calls(("write_file", {"path": "new.py", "content": "1"})), says("했다")])
    put(session, a_dot_py="mine")
    (session.root / "new.py").unlink()
    play(session, "c 도", [calls(edit("x = 1", "x = 2", "c.py")), says("했다")])
    undoing(session, 1)
    listed = next(line for line in undoing(session).texts(1)[-1].split("\n") if line.startswith("1."))
    assert "요청 밖에서 또 바뀌어 그대로 둔 것: a.py." in listed and "먼저 되돌려야" not in listed and "new.py" not in listed


@pytest.mark.parametrize("then", ["mv a.py app.py", "rm a.py", "mkdir src && mv a.py src/"])
def test_a_request_whose_file_a_later_one_has_moved_is_not_done_with(session, then):
    put(session, b_dot_py="x = 1\n")
    play(session, "둘 다 2 로", [calls(edit("x = 1", "x = 2"), edit("x = 1", "x = 2", "b.py")), says("했다")])
    play(session, "a 는 다른 데로", [shell(then), says("했다")])
    undoing(session, 1)
    assert "일부만 되돌렸다. 그대로 남은 것: a.py (2번을 먼저 되돌려야 한다)" in undoing(session).texts(1)[-1]
    undoing(session, 2, 1)
    assert tree(session.root) == {"a.py": "x = 1\n", "b.py": "x = 1\n"}


def test_what_went_one_step_up_comes_again_whole(session):
    put(session, front__app_dot_js="1\n", front___env="KEY=1")
    play(session, "front 폴더 없애고 다 위로", [shell("mv front/app.js front/.env . && rmdir front"), says("했다")])
    there = tree(session.root)
    undoing(session, 1)
    assert tree(session.root) == {"a.py": "x = 1\n", "front/app.js": "1\n", "front/.env": "KEY=1"}
    undoing(session, 2, task="다시 살려줘")
    assert tree(session.root) == there
    undoing(session, 3)
    assert (session.root / "front/.env").exists() and not (session.root / ".env").exists()


def test_a_window_with_an_older_view_does_not_bring_back_what_was_left(session):
    put(session, b_dot_py="x = 1\n")
    play(session, "둘 다 2 로", [calls(edit("x = 1", "x = 2"), edit("x = 1", "x = 2", "b.py")), says("했다")])
    session.turns[0]["kept"] = ["a.py", "b.py"]
    session.save()
    other = Session.load(session.root, session.id)
    other.turns[0].update(kept=[], undone_by=[99])
    other.save()
    os.utime(session.path, ns=(1, 1))
    session.save()
    assert Session.load(session.root, session.id).turns[0]["kept"] == []


def test_the_list_says_of_which_request_a_part_is_left(three):
    undoing(three, 2)           # a.py has changed since, so only b.py goes back
    listed = undoing(three, 3).texts(1)[-1]
    assert '2. "3 으로": 일부만 되돌렸다. 그대로 남은 것: a.py (3번을 먼저 되돌려야 한다). 다시 살리려면 4번' in listed
    undoing(three, 2)
    assert (three.root / "a.py").read_text() == "x = 2\n" and '2. "3 으로": 이미 되돌렸다. 다시 살리려면 6, 4번' in undoing(three).texts(1)[-1]


def test_who_really_holds_a_request_down_is_named(three):
    undoing(three, 3, then=[calls(edit("x = 3", "x = 4"))], task="되돌려서 돌려 보고 원래대로")          # request 4 has changed nothing in the end
    undoing(three, 3)
    assert '3. "4 로": 이미 되돌렸다. 다시 살리려면 5번을' in undoing(three).texts(1)[-1]


def test_nobody_is_asked_about_an_undo_that_cannot_happen(three):
    three.turns[0]["undo"], asked = {"why": "도중에 koda 가 꺼진 턴이라 되돌릴 기록이 없다"}, []
    run = undoing(three, 1, approver=lambda name, args: asked.append(name) or True)
    assert asked == [] and run.texts(2)[-1].startswith("실패")


def test_a_new_folder_that_has_got_something_in_it_stays_and_is_named(session):
    play(session, "assets 폴더 만들어줘", [calls(("create_dir", {"path": "assets"})), says("했다")])
    assert Undo(session).plan() == ([("A", "assets/")], [])
    (session.root / "assets" / "logo.png").write_text("png")
    assert Undo(session).plan() == ([], ["assets/"])


def test_a_folder_gets_the_case_of_its_name_back_whatever_lies_in_it(session):
    put(session, components__Button_dot_tsx="x")
    play(session, "Components 로", [shell("mv components tmp && mv tmp Components"), says("했다")])
    (session.root / "Components" / ".DS_Store").write_text("finder")
    undoing(session, 1)
    assert [p.name for p in session.root.iterdir() if p.is_dir() and p.name != ".koda"] == ["components"] or (session.root / "components/Button.tsx").exists()
    assert "components" in os.listdir(session.root)


def test_a_file_whose_place_is_taken_is_named_as_left(session):
    put(session, config="B=2\n")
    play(session, "config 를 폴더로 나눠줘", [shell("mkdir c && mv config c/base && echo KEY=1 > c/.env && mv c config"), says("했다")])
    said = undoing(session, 1).texts(2)[-1]
    assert (session.root / "config/.env").exists() and "config" in said and ("그대로 둠" in said or said.startswith("실패"))


def test_the_list_says_when_it_is_not_the_whole_of_it(session):
    for i in range(1, 15):
        play(session, f"{i + 1} 로", [calls(edit(f"x = {i}\n", f"x = {i + 1}\n")), says("했다")])
    assert "더 오래된 요청 2개는 뺐다: 2, 1번" in undoing(session).texts(1)[-1]


def test_what_is_done_in_the_same_breath_goes_back_with_the_undo(three):
    undoing(three, 3, then=[calls(edit("x = 3", "x = 7"))], task="그거 취소하고 7 로")
    assert (three.root / "a.py").read_text() == "x = 7\n"
    undoing(three, 4)
    assert (three.root / "a.py").read_text() == "x = 4\n"


def test_slash_undo_takes_back_what_the_agent_took_back(three):
    a = three.root / "a.py"
    undoing(three, 3)
    Undo(three).run()
    assert a.read_text() == "x = 4\n" and '요청 "방금 거 되돌려줘" 이전의 내용' in three.transcript.entries[-1].data["text"]
    Undo(three).run()
    assert a.read_text() == "x = 3\n" and Undo(three).turn["task"] == "3 으로"
    undoing(three, 2)
    Undo(three).skip()          # leaves it as it is, so the way goes on to the one before what it took back
    assert Undo(three).turn["task"] == "2 로" and Undo(Session.load(three.root, three.id)).turn["task"] == "2 로"


def test_the_user_is_shown_what_an_undo_would_change(three):
    from koda.approvals import SessionApprover, preview
    (three.root / "b.py").write_text("mine")
    asked = []
    undoing(three, 3, 2, approver=SessionApprover(lambda name, args, offers, stop: asked.append((preview(name, args), offers)) or True, three.root))
    assert asked == [('요청 3 "4 로" 에서 바꾼 파일 1개를 되돌립니다.\na.py (이전 내용으로)', []), ('요청 2 "3 으로" 에서 바꾼 파일 1개를 되돌립니다.\na.py (이전 내용으로)\n그대로 두는 파일: b.py', [])]
    assert (three.root / "a.py").read_text() == "x = 2\n" and (three.root / "b.py").read_text() == "mine"


def test_an_undo_of_a_file_git_ignores_is_the_turn_s_own_doing(session):
    import subprocess
    subprocess.run(["git", "init", "-q", "."], cwd=session.root, check=True)
    (session.root / ".gitignore").write_text("*.local.json\n")
    play(session, "포트 바꿔줘", [calls(("write_file", {"path": "app.local.json", "content": '{"port": 2}'})), says("했다")])
    run = undoing(session, 1)
    assert not (session.root / "app.local.json").exists() and "app.local.json" in run.model.judged[0]
    undoing(session, 2, task="다시 살려줘")
    assert (session.root / "app.local.json").read_text() == '{"port": 2}'


def test_a_turn_that_breaks_off_after_an_undo_says_so(three):
    turn = SessionTurn(three, "방금 거 되돌려줘")
    tool = UndoTool(three, turn.log)

    def gone(messages):
        raise ValueError("the model server is gone")

    run = Run(three.root, [calls(("undo", {})), calls(("undo", {"request": 3})), gone], task=turn.task, transcript=three.transcript, log=turn.log, own_tools=tool.tools(), about={"undo": tool.about})
    with pytest.raises(ValueError):
        run()
    assert '요청 3 "4 로"' in turn.interrupted("오류로 끝남")
    session = Session.load(three.root, three.id)
    assert "되돌림" in session.transcript.entries[-1].data["text"] and session.turns[2]["undone_by"] and Undo(session).turn["task"] == "방금 거 되돌려줘"
    assert "3. \"4 로\": 이미 되돌렸다" in undoing(session, 2).texts(1)[-1] and (three.root / "a.py").read_text() == "x = 2\n"


def test_the_store_does_not_start_over_in_front_of_an_undo(three, monkeypatch):
    import koda.checkpoint as K
    monkeypatch.setattr(K, "_MAX_STORE_KB", 0)
    undoing(three, 3)
    assert (three.root / "a.py").read_text() == "x = 3\n"


def test_undo_says_what_it_did_when_the_session_cannot_be_saved(session, monkeypatch):
    a, save = session.root / "a.py", Session.save
    for old, new in ((1, 2), (2, 3), (3, 4)):
        play(session, f"{new} 로", [calls(edit(f"x = {old}", f"x = {new}")), says("했다")])
    monkeypatch.setattr(Session, "save", lambda self: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    assert Undo(session).run() == (["a.py"], []) and a.read_text() == "x = 3\n"
    Undo(session).skip()
    assert Undo(session).turn["task"] == "2 로"
    monkeypatch.setattr(Session, "save", save)
    session.save()
    assert Undo(Session.load(session.root, session.id)).turn["task"] == "2 로"          # what could not be written goes with the next save


def test_undo_leaves_later_edits_of_the_user_alone(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    (session.root / "a.py").write_text("x = 2  # mine\n")
    assert Undo(session).run() == ([], ["a.py"]) and "mine" in (session.root / "a.py").read_text()


def test_undo_does_not_touch_what_others_changed_while_the_turn_ran(session):
    # The user keeps typing in an editor, and another session works in the same folder.
    root = session.root
    (root / "notes.md").write_text("before\n")
    (root / "shared.py").write_text("s = 1\n")

    def meanwhile(messages):
        time.sleep(0.15)
        (root / "notes.md").write_text("my own notes\n")
        (root / "new_idea.md").write_text("mine\n")
        (root / "shared.py").write_text("s = 2  # edited by the agent, then by me\n")
        time.sleep(0.15)
        return says("했다")

    run = play(session, "2 로", [calls(edit("x = 1", "x = 2"), edit("s = 1", "s = 2", "shared.py"), ("run_command", {"command": "echo made > out.txt"})), meanwhile])
    judged = run.model.judged[0]
    assert "my own notes" not in judged and "+x = 2" in judged and "M shared.py (이 턴 말고 다른 곳에서도 고쳤다)" in judged        # nor is it held against the agent
    restored, kept = Undo(session).run()
    assert restored == ["a.py", "out.txt"] and kept == ["new_idea.md", "notes.md", "shared.py"]
    assert (root / "notes.md").read_text() == "my own notes\n" and (root / "new_idea.md").exists() and "then by me" in (root / "shared.py").read_text()


@pytest.mark.parametrize("reads", [True, False])
def test_what_changes_while_a_tool_of_a_server_only_reads_is_somebody_elses_work(session, reads):
    from langchain_core.tools import tool

    @tool
    def web_search(query: str) -> str:
        """Searches, while the user saves a file."""
        time.sleep(0.2)
        (session.root / "notes.md").write_text("typed meanwhile\n")
        time.sleep(0.2)
        return "found"

    web_search.metadata = {"readOnlyHint": reads}       # what the MCP adapter makes of a server's annotation
    run = play(session, "찾아서 고쳐줘", [calls(("web_search", {"query": "x"}), edit("x = 1", "x = 2")), says("했다")], extra_tools=[web_search])
    assert ("notes.md" in run.model.judged[0]) != reads
    assert Undo(session).run() == ((["a.py"], ["notes.md"]) if reads else (["a.py", "notes.md"], []))


def test_what_a_slow_command_writes_behind_its_call_is_the_turns_work(session):
    def wait(messages):
        time.sleep(0.3)
        return calls(("job", {"action": "wait", "id": 1}))

    run = play(session, "오래 걸리는 명령", [calls(("run_command", {"command": "sleep 1.3; echo made > late.txt", "timeout": 1})), wait, says("했다")])
    assert "A late.txt" in run.model.judged[0] and Undo(session).run() == (["late.txt"], [])


def test_what_a_command_in_the_background_has_written_is_the_turns_work_too(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    run = play(session, "만들어줘", [calls(("run_command", {"command": "sleep 0.5; echo made > gen.txt", "background": True})), calls(("job", {"action": "wait", "id": 1})), says("했다")])
    assert "A gen.txt" in run.model.judged[0] and Undo(session).run() == (["gen.txt"], [])       # and not the turn before


def test_what_the_user_does_after_a_slow_command_has_ended_is_not_the_turns_work(session, tmp_path_factory):
    desk = tmp_path_factory.mktemp("desk")
    (desk / "photos").mkdir()
    (desk / "photos/a.jpg").write_text("mine")

    def later(messages):
        time.sleep(0.3)
        (desk / "photos").rename(session.root / "photos")
        time.sleep(0.3)
        return calls(edit("x = 1", "x = 2"))
    run = play(session, "갤러리", [calls(("run_command", {"command": "sleep 1.3; mkdir out; echo 1 > out/a.txt", "timeout": 1})), calls(("job", {"action": "wait", "id": 1})), later, says("했다")])
    assert "photos" not in run.model.judged[0] and "A out/a.txt" in run.model.judged[0]
    assert Undo(session).run() == (["a.py", "out/a.txt"], ["photos/a.jpg"]) and (session.root / "photos/a.jpg").exists()


def test_a_folder_that_a_job_has_moved_while_another_command_ran_goes_back(session):
    put(session, web__index_dot_html="page\n", web___env="KEY=1")
    play(session, "site 로", [calls(("run_command", {"command": "sleep 0.3; mv web site; sleep 0.7", "background": True})), shell("sleep 0.6; echo 1 > b.txt"), calls(("job", {"action": "wait", "id": 1})), says("했다")])
    assert Undo(session).run()[1] == [] and tree(session.root) == {"a.py": "x = 1\n", "web/index.html": "page\n", "web/.env": "KEY=1"}


def test_a_credential_behind_a_link_goes_back_to_its_folder(session):
    put(session, conf___env="KEY=1")
    play(session, "공유 폴더로", [shell("mv conf shared && ln -s shared conf"), says("했다")])
    assert Undo(session).run()[1] == [] and tree(session.root) == {"a.py": "x = 1\n", "conf/.env": "KEY=1"} and not (session.root / "conf").is_symlink()


def test_a_move_goes_back_and_forth(session):
    put(session, _env="KEY=1", out__a_dot_txt="mine")
    (session.root / ".gitignore").write_text("out/\n.env\n")
    subprocess.run(["git", "init", "-q"], cwd=session.root, check=True)
    first = tree(session.root)
    play(session, "옮겨줘", [shell("mkdir backend && mv .env backend/ && mv out docs"), calls(("write_file", {"path": "docs/new.txt", "content": "n"})), says("했다")])
    done = tree(session.root)
    for number, now in ((1, first), (2, done), (3, first)):
        said = undoing(session, number, task="되돌려줘")
        assert tree(session.root) == now and "실패" not in said.texts(2)[-1] and session.turns[-1].get("undo")
    assert Undo(session).run()[1] == [] and tree(session.root) == done
    assert "되돌린 파일: docs/new.txt." in session.transcript.view()[-1].text and "제자리로 옮긴 것: backend/.env, docs/. 그 내용은 되돌리지 않았다" in session.transcript.view()[-1].text


def test_what_an_undo_has_moved_and_a_command_moved_on_goes_all_the_way_back(session):
    put(session, web__index_dot_html="page\n", web__node_modules__x_dot_js="1")
    play(session, "패키지를 위로", [shell("mv web/node_modules ."), calls(edit("x = 1", "x = 2")), says("했다")])
    done = tree(session.root) | {"node_modules/x.js": "1"}
    undoing(session, 1, then=[shell("mkdir box && mv web box/web")])
    assert (session.root / "box/web/node_modules/x.js").exists()
    assert Undo(session).run()[1] == [] and tree(session.root) | {"node_modules/x.js": (session.root / "node_modules/x.js").read_text()} == done


def test_what_was_moved_by_itself_stays_with_a_file_that_is_shared_or_was_changed_since(session):
    put(session, _env="KEY=1", b_dot_py="1\n")
    play(session, "conf 로", [calls(edit("x = 1", "x = 2"), edit("1", "2", "b.py")), shell("mkdir conf && mv .env conf/"), says("했다")])
    undoing(session, 1)
    (session.root / "a.py").write_text("x = 1  # mine\n")
    undoing(session, 2, task="다시 살려줘")
    assert (session.root / ".env").exists() and (session.root / "b.py").read_text() == "2\n"


def test_a_request_that_only_moved_a_credential_is_the_one_undo_takes_back(session):
    put(session, _env="KEY=1")
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    play(session, "backend 로", [shell("mkdir backend && mv .env backend/"), says("했다")])
    undo = Undo(session)
    assert undo.turn["task"] == "backend 로" and undo.plan() == ([("R", ".env")], []) and undo.run() == ([".env"], [])
    assert tree(session.root) == {"a.py": "x = 2\n", ".env": "KEY=1"} and Undo(session).turn["task"] == "2 로"


def test_a_job_of_an_earlier_turn_does_not_stand_in_the_way_of_undo(session):
    play(session, "2 로 바꾸고 앱도 띄워줘", [calls(edit("x = 1", "x = 2"), ("run_command", {"command": "sleep 0.8; exit 1", "background": True})), says("했다")], jobs=session.jobs)
    time.sleep(1)
    play(session, "x 가 뭐야?", [says("한도다")], work=False, jobs=session.jobs)       # hears of its end, and has changed nothing
    assert "sleep 0.8" in session.turns[-1]["record"] and Undo(session).run() == (["a.py"], [])


def test_undo_says_where_the_replaced_files_are(session):
    play(session, "2 로", [calls(edit("x = 1", "x = 2"), ("write_file", {"path": "b.py", "content": "y\n"})), says("했다")])
    undo = Undo(session)
    assert undo.run() == (["a.py", "b.py"], [])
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
    with pytest.raises(OSError, match="다른 창에서"):              # not the turn the user was shown
        undo.run()
    assert (session.root / "a.py").read_text() == "x = 3\n" and Undo(other).run() == (["a.py"], [])


@pytest.mark.parametrize("touch", [True, False])
def test_edit_that_something_touches_later_can_still_be_undone(session, touch):
    # A sync client sets attributes, or a formatter in watch mode writes the same content again.
    a = session.root / "a.py"
    play(session, "b.py 를 만들어줘", [calls(("write_file", {"path": "b.py", "content": "y\n"})), says("했다")])

    def meanwhile(messages):
        time.sleep(0.2)
        os.utime(a) if touch else a.write_text(a.read_text())
        time.sleep(0.2)
        return says("했다")

    run = play(session, "2 로", [calls(edit("x = 1", "x = 2")), meanwhile])
    assert "M a.py" in run.model.judged[0] and "+x = 2" in run.model.judged[0]
    assert Undo(session).run() == (["a.py"], []) and a.read_text() == "x = 1\n" and (session.root / "b.py").exists()


@pytest.mark.parametrize("call", [("create_dir", {"path": "src/components"}), ("run_command", {"command": "mkdir -p src/components"})])
def test_turn_that_only_makes_a_folder_is_a_turn_of_its_own(session, call):
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    run = play(session, "폴더를 만들어줘", [calls(call), says("만들었다")])
    assert "A src/components/" in run.model.judged[0]            # with an empty list the verifier would send the agent back
    assert Undo(session).run() == (["src/components/"], []) and not (session.root / "src").exists() and (session.root / "a.py").read_text() == "x = 2\n"


def test_undo_stops_at_a_turn_whose_change_has_no_record(session):
    # Turn 2 deletes a file no snapshot holds. An undo that says nothing and takes back turn 1 instead would be the wrong one.
    (session.root / ".env.local").write_text("KEY=1\n")
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    turn = SessionTurn(session, ".env.local 을 지워줘")
    turn.log.checkpoint = Checkpoints(session.root).take()
    turn.log.on_tool_start({"name": "delete_path"}, "", run_id="1", inputs={"path": ".env.local"})
    (session.root / ".env.local").unlink()
    turn.log.on_tool_end("삭제함: .env.local", run_id="1")
    turn.finish({"final": "지웠다", "tool_calls": 1})
    assert Undo(session).plan() == Undo(session).run() == ([], [".env.local"]) and (session.root / "a.py").read_text() == "x = 2\n"
    Undo(session).skip()
    assert Undo(session).run() == (["a.py"], [])


@pytest.mark.parametrize("entry", [["a" * 40, "b" * 40], {"before": "a" * 40, "after": "b" * 40, "paths": ["a.py"], "unrecorded": []}, {"record": "a" * 40}])
def test_turn_stored_by_an_older_koda_or_no_longer_in_the_store_cannot_be_undone(session, entry):
    session.add_turn("2 로", "했다", "pass", undo=entry)
    session.save()
    undo = Undo(Session.load(session.root, session.id))
    for ask in (undo.plan, undo.run):
        with pytest.raises(OSError, match="기록이"):
            ask()
    undo.skip()
    assert Undo(session).turn is session.turns[0] and Undo(Session.load(session.root, session.id)).turn is None


def test_names_that_are_not_utf8_do_not_stop_a_session(session):
    name = "한글.txt".encode("cp949").decode("utf-8", "surrogateescape")
    store = Checkpoints(session.root)
    store.take()
    session.add_turn("압축을 풀어줘", "풀었다", "pass", undo={"record": store._store({"files": [], "modes": {}, "along": {}, "left": [name]})})
    session.save()
    _, left = Undo(Session.load(session.root, session.id)).plan()
    assert len(left) == 1 and left[0].endswith(".txt") and left[0].encode()


def test_stopped_turn_keeps_its_record_and_can_be_undone(session):
    turn = SessionTurn(session, "2 로")
    run = Run(session.root, [calls(edit("x = 1", "x = 2")), calls(("run_command", {"command": "sleep 30"})), says("끝")], log=turn.log)

    async def main():
        task = asyncio.create_task(run.go())
        while not turn.log.calls:
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(main(), 20))
    assert "수정한 파일: a.py" in turn.interrupted("사용자가 중단함")
    assert "중단함" in session.history[-1]["content"] and "a.py" in session.transcript.view()[-1].text
    assert Undo(session).run() == (["a.py"], []) and (session.root / "a.py").read_text() == "x = 1\n"


def test_a_request_that_goes_on_is_judged_by_all_of_its_work(session):
    (session.root / "b.py").write_text("y = 1\n")
    (session.root / ".env").write_text("KEY=1\n")
    turn = SessionTurn(session, "a 는 2 로, b 는 3 으로")
    run = Run(session.root, [calls(edit("x = 1", "x = 2"), ("write_file", {"path": "c.py", "content": "z = 1\n"})), calls(("run_command", {"command": "echo KEY=2 > .env; sleep 30"}))], transcript=session.transcript, log=turn.log, task=turn.task)

    async def main():
        task = asyncio.create_task(run.go())
        while "KEY=2" not in (session.root / ".env").read_text():
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(main(), 20))
    turn.interrupted("사용자가 중단함")
    said = play(session, "계속해", [calls(("edit_file", {"path": "b.py", "old": "y = 1", "new": "y = 3"})), says("다 했다")], turns=lambda: session.turns).model.judged[0]
    assert "M a.py (중단된 앞선 요청에서)\nA c.py (중단된 앞선 요청에서)\nM b.py\n" in said and all(line in said for line in ("+x = 2", "+z = 1", "+y = 3")) and "KEY=1" not in said
    assert "앞선 요청에서)" not in play(session, "4 로", [calls(edit("x = 2", "x = 4")), says("했다")], turns=lambda: session.turns).model.judged[0]         # that one is finished


def test_old_tests_that_were_changed_before_a_stop_are_named_at_the_end(session):
    (session.root / "tests").mkdir()
    (session.root / "tests/test_a.py").write_text("assert x == 1\n")
    turn = SessionTurn(session, "2 로")
    run = Run(session.root, [calls(edit("x == 1", "x == 2", "tests/test_a.py")), calls(("run_command", {"command": "touch here; sleep 30"}))], transcript=session.transcript, log=turn.log, task=turn.task)

    async def main():
        task = asyncio.create_task(run.go())
        while not (session.root / "here").exists():
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(main(), 20))
    turn.interrupted("사용자가 중단함")
    named = lambda task, old, new: play(session, task, [calls(edit(old, new)), says("했다")], turns=lambda: session.turns).agent.loop.turn.old_tests
    assert named("계속해", "x = 1", "x = 2") == "tests/test_a.py 1줄" and named("3 으로", "x = 2", "x = 3") == ""


def test_an_old_test_that_was_put_back_is_not_named(session):
    (session.root / "tests").mkdir()
    (session.root / "tests/test_a.py").write_text("assert x == 1\n")
    play(session, "2 로", [calls(edit("x = 1", "x = 2"), edit("x == 1", "x == 2", "tests/test_a.py")), says("했다")])
    assert undoing(session, 1).agent.loop.turn.old_tests == "" and (session.root / "tests/test_a.py").read_text() == "assert x == 1\n"
    play(session, "2 로", [calls(edit("x = 1", "x = 2"), edit("x == 1", "x == 2", "tests/test_a.py")), says("했다")])
    assert undoing(session, 3, then=[calls(edit("x == 1", "x == 3", "tests/test_a.py"))]).agent.loop.turn.old_tests == "tests/test_a.py 1줄"         # and then it was changed


def test_the_judge_reads_the_file_a_request_points_to(session):
    root = session.root
    (root / "docs").mkdir()
    for name, text in {"BUGS.md": "- x 가 1 이다\n- y 가 없다\n", "docs/rules.md": "들여쓰기는 네 칸\n", ".env": "KEY=1\n", "b.py": "b = 1\n"}.items():
        (root / name).write_text(text)
    (root / "logo.png").write_bytes(b"\x89PNG\x00\x01")
    os.mkfifo(root / "pipe.md")         # reading it would wait for ever
    look = calls(("read_file", {"path": "docs/rules.md"}), ("read_file", {"path": "b.py"}))
    said = play(session, "BUGS.md 대로 a.py 를 고쳐줘. rules.md 를 지키고 .env 는 그대로 둬 (../secret.md, logo.png, pipe.md 말고)", [look, calls(edit("x = 1", "x = 2")), says("했다")]).model.judged[0]
    asked = said.partition("실행 에이전트의 최종 답변")[0]
    assert "--- BUGS.md\n- x 가 1 이다\n- y 가 없다\n\n--- docs/rules.md\n들여쓰기는" in asked and asked.count("\n--- ") == 2 and "KEY" not in asked and "a.py\n" not in asked and "b = 1" not in asked         # a.py stands in the diff
    assert "요청이 이름을 댄 파일" not in play(session, "3 으로", [calls(edit("x = 2", "x = 3")), says("했다")]).model.judged[0].partition("실행 에이전트")[0]


@pytest.mark.parametrize("dropped", [False, True])
def test_what_was_read_of_a_stopped_answer_is_known_to_the_next_request(session, monkeypatch, dropped):
    turn, tries = SessionTurn(session, "저장하는 방법 알려줘"), []
    run = Run(session.root, [says("x")], transcript=session.transcript, log=turn.log, work=False, task="저장하는 방법 알려줘")

    async def slow(stream, on_token, on_phase, **bounds):
        tries.append(1)
        if dropped and len(tries) == 1:
            on_token("버린 말")
            raise ConnectionError("gone")
        for piece in ("1. localStorage\n", "2. 파일로 내려받기\n", "3. 서버"):
            on_token(piece)
        reading.set()
        await asyncio.sleep(30)

    async def main():
        task = asyncio.create_task(run.go())
        await reading.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    reading = asyncio.Event()
    with monkeypatch.context() as patched:
        patched.setattr("koda.agent.loop.receive", slow)
        patched.setattr("koda.agent.loop._WAITS_S", (0,))
        asyncio.run(asyncio.wait_for(main(), 20))
    turn.interrupted("사용자가 중단함")
    told = play(session, "2번으로 해줘", [says("응")], work=False).texts(0)[-1]
    assert "2. 파일로 내려받기" in told and told.endswith("2번으로 해줘") and "버린 말" not in told
    assert "내려받기" not in play(session, "다음", [says("응")], work=False).texts(0)[-1]


def test_answer_is_kept_when_only_its_check_was_stopped(session):
    turn = SessionTurn(session, "2 로")
    run = Run(session.root, [calls(edit("x = 1", "x = 2")), says("고쳤다")], transcript=session.transcript, log=turn.log)

    async def main():
        started = asyncio.Event()

        async def for_ever(stop):
            started.set()
            await asyncio.sleep(30)

        run.agent._verified = for_ever
        task = asyncio.create_task(run.go())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(main(), 20))
    assert turn.interrupted("사용자가 중단함")
    assert (session.turns[-1]["answer"], session.turns[-1]["verdict"]) == ("고쳤다", "unverified")
    assert play(session, "다음", [says("응")], work=False).texts(0)[-1].startswith("(koda: 바로 앞 답은 나왔지만 확인하는 도중에")
    assert Undo(session).run() == (["a.py"], [])


def test_stopping_the_repair_of_an_answer_keeps_the_answer(session):
    turn, reached = SessionTurn(session, "2 로"), []

    def slow(messages):
        reached.append(1)
        time.sleep(3)
        return says("고쳤다")

    run = Run(session.root, [calls(edit("x = 1", "x = 2")), says("2 로 바꿨다"), slow], transcript=session.transcript, log=turn.log, verdicts=["fail"])

    async def main():
        task = asyncio.create_task(run.go())
        while not reached:
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(main(), 20))
    assert turn.interrupted("사용자가 중단함")
    assert (session.turns[-1]["answer"], session.turns[-1]["verdict"]) == ("2 로 바꿨다", "fail")
    assert "검증에서 걸렸고" in play(session, "다음", [says("응")], work=False).texts(0)[-1]


def test_stopping_the_repair_keeps_the_answers_to_all_that_was_asked(session):
    t, turn = session.transcript, SessionTurn(session, "2 로 바꾸고 이유도 알려줘")
    t.user("2 로 바꾸고 이유도 알려줘")
    t.ai(AIMessage("바꿨다. 이유는 이렇다"))
    t.user("배포는?")
    t.ai(AIMessage("make release"))
    t.note("verify", "테스트를 돌리지 않았다")         # the verifier has read both
    assert turn.interrupted("사용자가 중단함")
    assert (session.turns[-1]["answer"], session.turns[-1]["verdict"]) == ("바꿨다. 이유는 이렇다\n\nmake release", "fail")


@pytest.mark.parametrize("then", ["go on", "undo", "restart"])
def test_turn_that_could_not_be_saved_at_once_stays_one_turn(session, monkeypatch, then):
    save = Session.save
    monkeypatch.setattr(Session, "save", lambda self: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    with pytest.raises(OSError):
        play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")], verdicts=["fail"])
    monkeypatch.setattr(Session, "save", save)
    if then == "restart":           # koda saves once more when it is closed
        session.save()
        assert Session.unfinished(session.root) == ""
        session = Session.load(session.root, session.id)
    if then != "undo":
        with session.working():
            run = play(session, "다음", [says("응")], work=False)
        assert "검증을 통과하지 못했다" in run.texts(0)[-1] and "koda 가 꺼졌다" not in run.texts(0)[-1]
    assert [t["task"] for t in session.turns] == ["2 로", "다음"][:1 + (then != "undo")]
    assert Undo(session).run() == (["a.py"], []) and (session.root / "a.py").read_text() == "x = 1\n"


def test_words_sent_during_the_work_are_part_of_the_stored_turn(session):
    waiting = ["주석도 달아줘"]
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")], inbox=lambda: [waiting.pop()] if waiting and session.transcript.last("tool") else [])
    assert session.turns[-1]["task"].startswith("2 로") and session.turns[-1]["task"].endswith("주석도 달아줘")
    session.transcript.user("셋째")
    session.transcript.user("덧붙임")
    cut_off = Session.load(session.root, session.id)            # koda was killed in the next one
    assert cut_off.turns[-1]["task"].startswith("셋째") and cut_off.turns[-1]["task"].endswith("덧붙임")


@pytest.mark.parametrize("whole", [True, False])
def test_first_answer_is_kept_when_what_was_added_breaks_off(session, whole):
    t, turn = session.transcript, SessionTurn(session, "a.py 가 뭐야?")
    t.user("a.py 가 뭐야?")
    t.ai(AIMessage("설정이다"))
    if not whole:       # its first half, and the user has not waited for the second
        t.note("cut", "이어서 써라")
    t.user("README 도 고쳐줘")
    assert turn.interrupted("오류로 끝남")
    stored = Session.load(session.root, session.id).turns[-1]
    assert stored["answer"].startswith("설정이다") and "덧붙인 요청의 답은 없다" in stored["answer"] and stored["task"].endswith("README 도 고쳐줘")


def test_first_answer_is_kept_when_the_work_on_the_second_is_stopped(session):
    def stopped(kind, **more):
        t, turn = session.transcript, SessionTurn(session, "a.py 가 뭐야?")
        for asked, said in (("a.py 가 뭐야?", "설정이다"), ("테스트도 돌려줘", "돌려 두었다")):
            t.user(asked)
            t.ai(AIMessage(said))
        t.note(kind, "결과나 의견", **more)
        assert turn.interrupted("사용자가 중단함")
        return session.turns[-1]["answer"], session.turns[-1]["verdict"]

    assert stopped("job", stands=True) == ("설정이다\n\n(사용자가 중단함. 덧붙인 요청의 답은 없다.)", None)
    assert stopped("verify") == ("설정이다\n\n돌려 두었다", "fail")          # the objection is to both, and both stand on the screen


def test_name_given_during_a_turn_stays(session):
    turn = SessionTurn(session, "2 로")
    session.title, session.title_manual = "결제 버그", True         # /rename, while the agent answers
    turn.finish({"final": "답", "title": "모델이 지은 제목"})
    assert session.title == "결제 버그"


def test_undo_stops_at_a_turn_without_a_way_back(session, monkeypatch):
    # Going on to the turn before it would put old contents over edits that are still there.
    a = session.root / "a.py"
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    monkeypatch.setattr("koda.checkpoint.Checkpoints._take", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    play(session, "3 으로", [calls(edit("x = 2", "x = 3")), says("했다")])
    monkeypatch.undo()
    session = Session.load(session.root, session.id)
    for ask in (Undo(session).plan, Undo(session).run):
        with pytest.raises(OSError):
            ask()
    assert a.read_text() == "x = 3\n" and not session.turns[-1].get("undone")
    Undo(session).skip()
    older = Undo(Session.load(session.root, session.id))            # stays skipped after a restart
    assert older.turn["task"] == "2 로"
    assert older.run() == ([], ["a.py"]) and a.read_text() == "x = 3\n"       # changed since, by the turn that was skipped


@pytest.mark.parametrize("reopened", [False, True])
def test_a_turn_that_could_not_be_saved_at_once_is_there_once(session, monkeypatch, reopened):
    save = Session.save
    monkeypatch.setattr(Session, "save", lambda self: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    with pytest.raises(OSError):
        play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    monkeypatch.setattr(Session, "save", save)
    if reopened:
        session.save()          # as koda does once more when it is closed
        session = Session.load(session.root, session.id)
    with session.working():
        run = play(session, "다음", [says("응")], work=False)
    assert "koda 가 꺼졌다" not in run.texts(0)[-1]
    again = Session.load(session.root, session.id)
    assert [(t["task"], t["answer"]) for t in again.turns] == [("2 로", "했다"), ("다음", "응")] and Undo(again).run() == (["a.py"], [])
    again.transcript.path.unlink()                                  # somebody has cleaned up: a turn that is cut off now has the number of an older one
    again = Session.load(session.root, session.id)
    again.transcript.user("셋째")
    assert [t["task"] for t in Session.load(session.root, session.id).turns] == ["2 로", "다음", "셋째"]


@pytest.mark.parametrize("fails", ["the answer", "a result"])
@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("then", ["go on", "undo", "restart"])
def test_turn_whose_end_the_log_could_not_take_is_kept(session, monkeypatch, fails, saved, then):
    (session.root / "b.py").write_text("y = 1\n")
    play(session, "y 를 2 로", [calls(edit("y = 1", "y = 2", "b.py")), says("했다")])

    def full(self, *entries):
        if entries or not saved:
            raise OSError(28, "No space left on device")

    def fill(reply):
        monkeypatch.setattr(type(session.transcript), "keep", full)
        if not saved:
            monkeypatch.setattr(Session, "save", full)
        return reply

    turn, steps = SessionTurn(session, "2 로"), [calls(edit("x = 1", "x = 2")), says("했다")]
    if fails == "the answer":
        steps[1] = lambda messages: fill(says("했다"))
    else:
        turn.log.on_tool_end = lambda output, end=turn.log.on_tool_end, **kw: fill(end(output, **kw))
    with session.working():
        with pytest.raises(OSError):
            Run(session.root, steps, task="2 로", transcript=session.transcript, log=turn.log)()
        with suppress(OSError):
            turn.interrupted("오류로 끝남: OSError")
    monkeypatch.undo()
    if then == "restart":
        session.save()              # as koda does once more when it is closed
        assert Session.unfinished(session.root) == ""
        session = Session.load(session.root, session.id)
    if then == "go on":
        with session.working():
            sent = play(session, "다음", [says("응")], work=False).texts(0)       # the harness checks that every call has its result
        assert "앞 요청을 하는 도중에" in sent[-1] and sent[-1].endswith("다음")
    assert [t["task"] for t in session.turns] == ["y 를 2 로", "2 로", "다음"][:2 + (then == "go on")] and "답은 없다" in session.turns[1]["answer"]
    assert Undo(session).run() == (["a.py"], []) and (session.root / "a.py").read_text() == "x = 1\n" and (session.root / "b.py").read_text() == "y = 2\n"


@pytest.mark.parametrize("came", ["nothing", "an answer", "an objection"])
def test_a_stopped_turn_that_could_not_be_stored_is_there_after_a_restart(session, monkeypatch, came):
    # A disk without room for the session file can still take a line of the log, and `koda run` saves only once.
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")])
    log, turn, reply = session.transcript, SessionTurn(session, "3 으로"), calls(edit("x = 2", "x = 3"))
    log.user("3 으로")
    log.ai(reply)
    log.tool(ToolMessage("수정함: a.py", tool_call_id=reply.tool_calls[0]["id"], name="edit_file"))
    turn.log.calls.append(("edit_file", "a.py", True, "수정함"))
    if came != "nothing":
        log.ai(AIMessage("했다"))
    if came == "an objection":
        log.note("verify", "테스트를 돌리지 않았다")
    with monkeypatch.context() as full, pytest.raises(OSError):
        full.setattr(Session, "save", lambda self: (_ for _ in ()).throw(OSError(28, "No space left on device")))
        turn.interrupted("사용자가 중단함")
    again = Session.load(session.root, session.id)
    assert [t["task"] for t in again.turns] == ["2 로", "3 으로"] and Undo(again).turn["task"] == "3 으로"         # /undo would take back the turn before


def test_turn_that_is_stored_without_a_step_in_the_log_is_not_taken_for_an_answered_one(session):
    play(session, "하나", [says("답")], work=False)
    turn = SessionTurn(session, "둘")
    session.transcript.user("둘")
    turn.log.calls.append(("run_command", "make", True, "exit_code=0"))         # it ran in the background and ended before this request
    session.transcript.keep = lambda *entries: (_ for _ in ()).throw(OSError(28, "No space left on device")) if entries else None
    turn.interrupted("오류로 끝남: OSError")
    del session.transcript.keep
    with session.working():
        assert "앞 요청을 하는 도중에" in session.transcript.view()[-1].text and [t["task"] for t in session.turns] == ["하나", "둘"]


def test_a_refuted_answer_whose_note_the_log_could_not_take_is_kept(session, monkeypatch):
    note = type(session.transcript).note
    monkeypatch.setattr(type(session.transcript), "note", lambda self, kind, text, **kw: note(self, kind, text, **kw) if kind != "doubt" else (_ for _ in ()).throw(OSError(28, "No space left on device")))
    play(session, "2 로", [calls(edit("x = 1", "x = 2")), says("했다")], verdicts=["fail"])
    assert [(t["answer"], t["verdict"]) for t in Session.load(session.root, session.id).turns] == [("했다", "fail")] and Undo(session).run() == (["a.py"], [])


@pytest.mark.parametrize("sent_on_by", ["verifier", "job"])
def test_a_result_the_log_could_not_take_does_not_end_the_session(session, monkeypatch, sent_on_by):
    # koda falls back on the answer from before, so the turn ends well, and no server takes a call without its result.
    tool = type(session.transcript).tool
    monkeypatch.setattr(type(session.transcript), "tool", lambda self, m: tool(self, m) if "loud" not in m.content else (_ for _ in ()).throw(OSError(28, "No space left on device")))
    first = [edit("x = 1", "x = 2"), *([("run_command", {"command": "sleep 1.3", "timeout": 1})] if sent_on_by == "job" else [])]
    play(session, "2 로", [calls(*first), says("했다"), calls(("run_command", {"command": "echo loud"})), says("끝")], verdicts=["fail"] if sent_on_by == "verifier" else ["pass"])
    assert [(t["answer"], t["verdict"]) for t in session.turns] == [("했다", "fail" if sent_on_by == "verifier" else "unverified")] and session.transcript.unfinished < 0
    play(session, "다음", [says("응")], work=False)            # the harness checks that every call has its result


def test_turn_that_did_nothing_is_not_kept(session):
    turn = SessionTurn(session, "질문")
    assert turn.interrupted("오류로 끝남") == "" and not session.transcript.entries       # the agent never had it, and a note would speak of the request before
    session.transcript.user("질문")
    assert turn.interrupted("사용자가 중단함") == "" and "실행된 것은 없다" in session.transcript.view()[-1].text
    assert not turn.finish({"final": "", "empty_final": True, "tool_calls": 0})
    assert session.history == [] and session.turns == [] and Undo(session).turn is None


def test_read_turn_has_nothing_to_undo(session):
    play(session, "읽어줘", [calls(("read_file", {"path": "a.py"})), says("1")], work=False)
    assert session.turns[0]["undo"] is None


def killed(root, steps, task="고쳐줘"):
    """A turn whose koda is gone without a word, as after kill -9: what it had in memory is lost."""
    session = Session(root)
    turn = SessionTurn(session, task)
    run = Run(root, [*steps, lambda messages: (_ for _ in ()).throw(KeyboardInterrupt)], task=task, transcript=session.transcript, log=turn.log)
    with pytest.raises(KeyboardInterrupt):
        run()
    return Session.load(root, session.id)


def test_a_turn_koda_did_not_survive_can_be_taken_back(tmp_path):
    for name, text in {"a.py": "x = 1\n", "b.py": "y = 1\n", "gone.py": "z = 1\n", "made.txt": "1\n"}.items():
        (tmp_path / name).write_text(text)
    session = killed(tmp_path, [calls(edit("x = 1", "x = 2"), ("edit_file", {"path": "b.py", "old": "y = 1", "new": "y = 2"}), ("write_file", {"path": "new/c.py", "content": "c\n"}), ("delete_path", {"path": "gone.py"})),
                                calls(("run_command", {"command": "echo 2 > made.txt"})), calls(edit("x = 2", "x = 3"))])
    (tmp_path / "b.py").write_text("y = 2\nmine\n")        # the user has gone on in it since
    undo = Undo(session)
    promised, left = undo.plan()
    assert {path for _, path in promised} == {"a.py", "new/c.py", "gone.py"} and {"b.py", "made.txt"} <= set(left)
    assert set(undo.run()[0]) == {"a.py", "new/c.py", "gone.py"}
    assert (tmp_path / "a.py").read_text() == "x = 1\n" and (tmp_path / "gone.py").read_text() == "z = 1\n" and not (tmp_path / "new").exists()
    assert (tmp_path / "b.py").read_text() == "y = 2\nmine\n" and (tmp_path / "made.txt").read_text() == "2\n"


def test_going_on_after_a_crash_keeps_the_two_halves_apart(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "b.py").write_text("y = 1\n")
    session = killed(tmp_path, [calls(edit("x = 1", "x = 2"))])
    with session.working():
        said = play(session, "계속해", [calls(("edit_file", {"path": "b.py", "old": "y = 1", "new": "y = 2"})), says("했다")], turns=lambda: session.turns).model.judged[0]
    assert "M a.py (중단된 앞선 요청에서)\nM b.py\n" in said and "+x = 2" in said           # the judge sees both
    again = Session.load(tmp_path, session.id)
    assert Undo(again).run()[0] == ["b.py"] and (tmp_path / "a.py").read_text() == "x = 2\n"
    assert Undo(again).run()[0] == ["a.py"] and (tmp_path / "a.py").read_text() == "x = 1\n"
