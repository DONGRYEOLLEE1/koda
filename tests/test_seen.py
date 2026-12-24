"""write_file takes away a whole file, so the agent has to know what is in it."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from koda.seen import Seen, _reaches_end
from koda.session import Session
from koda.tools import make_all_tools
from koda.workspace import Workspace


@pytest.fixture
def play(tmp_path):
    (tmp_path / "app.py").write_text("one\n")
    tools = {t.name: t for t in make_all_tools(Workspace(tmp_path), seen=Seen())}

    def go(name, **args):
        return tools[name].invoke(args)
    return go


def test_a_koda_that_goes_on_with_a_session_knows_the_files_it_has_written(tmp_path):
    def tool(session, name):
        return next(t for t in make_all_tools(Workspace(tmp_path), seen=session.seen) if t.name == name)

    session = Session(tmp_path)
    for name in ("page.html", "other.html"):
        tool(session, "write_file").invoke({"path": name, "content": "first"})
    session.transcript.user("만들어줘")
    session.add_turn("만들어줘", "만들었다")
    session.save()
    (tmp_path / "other.html").write_text("the user's")
    later = Session.load(tmp_path, session.id)
    assert tool(later, "write_file").invoke({"path": "page.html", "content": "second"}).startswith("덮어씀")
    assert "바뀌었다" in tool(later, "write_file").invoke({"path": "other.html", "content": "second"})
    session.transcript.path.unlink()
    assert "본 기록이 없다" in tool(Session.load(tmp_path, session.id), "write_file").invoke({"path": "page.html", "content": "third"})      # nor has the agent, without its conversation


def user(tmp_path, text="one\nthe line of the user\n"):
    (tmp_path / "app.py").write_text(text)


@pytest.mark.parametrize("command", ["python3 -m py_compile app.py", "ls app.py", "wc -l app.py", "echo app.py", "grep -c one app.py", "true",
                                     "cat app.py | wc -l", "cat app.py | grep -c one", "head -5 app.py | python3 -c 'input()'", "sed -i.bak s/one/1/ app.py", "sed -ni.bak p app.py", "sed --in-place=.bak s/one/1/ app.py"])
def test_a_command_that_only_names_a_file_shows_nothing_of_it(play, tmp_path, command):
    play("read_file", path="app.py")
    user(tmp_path)
    play("run_command", command=command)
    assert "바뀌었다" in play("write_file", path="app.py", content="new") and "the user" in (tmp_path / "app.py").read_text()


@pytest.mark.parametrize("command", ["cat app.py", "cd . && head -50 ./app.py | nl", "sed -n '1,20p' app.py", "cat app.py 2>/dev/null | head -40", "ls && cat app.py; ls | wc -l"])
def test_a_file_that_a_command_prints_is_seen(play, tmp_path, command):
    assert "본 기록이 없다" in play("write_file", path="app.py", content="new")
    play("run_command", command=command)
    assert play("write_file", path="app.py", content="new").startswith("덮어씀")


def test_what_the_agent_s_own_command_made_or_changed_is_known(play, tmp_path):
    play("read_file", path="app.py")
    play("run_command", command="python3 -c \"open('app.py', 'a').write('two')\" && mkdir -p src && cd src && echo x > made.py")
    assert play("write_file", path="app.py", content="new").startswith("덮어씀") and play("write_file", path="src/made.py", content="new").startswith("덮어씀")


def test_a_change_of_the_user_does_not_become_known_by_a_command_on_top_of_it(play, tmp_path):
    play("read_file", path="app.py")
    user(tmp_path)
    play("run_command", command="python3 -c \"open('app.py', 'a').write('two')\"")
    assert "바뀌었다" in play("write_file", path="app.py", content="new")


@pytest.mark.parametrize("command", ["python3 -m unittest slow.py", "cat app.py && python3 -m unittest slow.py app.py", "python3 -m unittest slow.py 2>&1 | tail -3; ls app.py"])
def test_what_the_user_saves_during_a_test_run_is_not_the_agent_s(play, tmp_path, command):
    (tmp_path / "slow.py").write_text("import time; time.sleep(1)\n")
    play("read_file", path="app.py")
    saved = threading.Timer(0.5, user, (tmp_path,))
    saved.start()
    play("run_command", command=command + " app.py" * ("app.py" not in command))
    saved.join()
    assert "바뀌었다" in play("write_file", path="app.py", content="new") and "the user" in (tmp_path / "app.py").read_text()


def test_a_file_of_the_same_name_in_another_folder_is_another_file(play, tmp_path):
    (tmp_path / "web").mkdir()
    (tmp_path / "web/app.py").write_text("web\n")
    play("run_command", command="cd web && cat app.py")
    assert "본 기록이 없다" in play("write_file", path="app.py", content="new") and play("write_file", path="web/app.py", content="new").startswith("덮어씀")


def test_the_first_page_of_a_long_file_is_not_the_file(play, tmp_path):
    (tmp_path / "app.py").write_text("line\n" * 900)
    for page in ({}, {"offset": 401}, {"limit": 5}, {"offset": 5000}):
        play("read_file", path="app.py", **page)
        assert "끝까지 본 기록이 없다" in play("write_file", path="app.py", content="new")
    play("read_file", path="app.py", offset=801)
    play("read_file", path="app.py", limit=5)           # a second look at a part takes nothing back
    assert play("write_file", path="app.py", content="new").startswith("덮어씀")


@pytest.mark.parametrize("known, command", [
    (False, "head -50 app.py"), (False, "sed -n '1,80p' app.py"), (False, "nl -ba app.py | sed -n '1,80p'"), (False, "cat app.py | head -40"), (False, "tail -1 app.py"),
    (True, "cat app.py"), (True, "cat -n app.py"), (True, "nl app.py"), (True, "tail -50 app.py"), (True, "sed -n '80,900p' app.py"), (True, "cat app.py; ls")])
def test_the_beginning_a_command_prints_is_not_the_file(play, tmp_path, known, command):
    (tmp_path / "app.py").write_text("".join(f"def f{i}():\n    return {i}\n\n" for i in range(150)))
    play("run_command", command=command)
    assert play("write_file", path="app.py", content="new").startswith("덮어씀") == known


def test_the_end_of_a_huge_file_is_found_without_reading_all_of_it(tmp_path, monkeypatch):
    log = tmp_path / "app.log"
    log.write_text("".join(f"{i} 줄\n" for i in range(200_000)))
    monkeypatch.setattr(Path, "read_bytes", lambda file: pytest.fail("read as a whole"))
    assert _reaches_end(log, "exit_code=0\n199997 줄\n199998 줄\n199999 줄") and not _reaches_end(log, "exit_code=0\n0 줄\n1 줄\n2 줄")


def test_a_file_that_only_has_a_mark_in_front_can_be_filled(play, tmp_path):
    (tmp_path / "app.py").write_bytes(b"\xef\xbb\xbf")          # as Visual Studio leaves an empty one
    assert "0줄" in play("read_file", path="app.py") and play("write_file", path="app.py", content="new").startswith("덮어씀")


def test_an_edit_of_a_part_does_not_make_the_rest_known(play, tmp_path):
    play("edit_file", path="app.py", old="one", new="1")
    assert "본 기록이 없다" in play("write_file", path="app.py", content="new")
    play("read_file", path="app.py")
    play("edit_file", path="app.py", old="1", new="one")
    assert play("write_file", path="app.py", content="new").startswith("덮어씀")


def test_a_link_is_the_file_it_leads_to(play, tmp_path):
    (tmp_path / "link.py").symlink_to("app.py")
    play("read_file", path="link.py")
    assert play("write_file", path="app.py", content="new").startswith("덮어씀") and play("write_file", path="link.py", content="newer").startswith("덮어씀")
