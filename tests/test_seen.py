"""write_file takes away a whole file, so the agent has to know what is in it."""
from __future__ import annotations

import pytest

from koda.seen import Seen
from koda.tools import make_all_tools
from koda.workspace import Workspace


@pytest.fixture
def play(tmp_path):
    (tmp_path / "app.py").write_text("one\n")
    tools = {t.name: t for t in make_all_tools(Workspace(tmp_path), seen=Seen())}

    def go(name, **args):
        return tools[name].invoke(args)
    return go


def user(tmp_path, text="one\nthe line of the user\n"):
    (tmp_path / "app.py").write_text(text)


@pytest.mark.parametrize("command", ["python3 -m py_compile app.py", "ls app.py", "wc -l app.py", "echo app.py", "grep -c one app.py", "true"])
def test_a_command_that_only_names_a_file_shows_nothing_of_it(play, tmp_path, command):
    play("read_file", path="app.py")
    user(tmp_path)
    play("run_command", command=command)
    assert "바뀌었다" in play("write_file", path="app.py", content="new") and "the user" in (tmp_path / "app.py").read_text()


@pytest.mark.parametrize("command", ["cat app.py", "cd . && head -50 ./app.py | nl", "sed -n '1,20p' app.py"])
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
