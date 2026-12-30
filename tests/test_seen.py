"""write_file takes away a whole file, so the agent has to know what is in it."""
from __future__ import annotations

import pytest
from harness import fails, invoke

from koda.seen import Seen
from koda.session import Session
from koda.tools import make_all_tools
from koda.workspace import Workspace


@pytest.fixture
def play(tmp_path):
    (tmp_path / "app.py").write_text("one\n")
    tools = {t.name: t for t in make_all_tools(Workspace(tmp_path), seen=Seen())}
    for t in tools.values():
        t.handle_tool_error = True          # as in agent/calls.py

    return lambda name, **args: invoke(tools[name], **args)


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
    assert tool(later, "write_file").invoke({"path": "page.html", "content": "second"}).startswith("Overwritten")
    assert "has changed since you last saw it" in fails(tool(later, "write_file"), path="other.html", content="second")
    session.transcript.path.unlink()
    later = Session.load(tmp_path, session.id)
    assert "no record that you have seen all of it" in fails(tool(later, "write_file"), path="page.html", content="third")      # nor has the agent, without its conversation


def test_only_the_file_tools_make_a_file_known(play, tmp_path):
    play("run_command", command="cat app.py")
    assert "no record that you have seen all of it" in play("write_file", path="app.py", content="new")
    play("read_file", path="app.py")
    assert play("write_file", path="app.py", content="new\n").startswith("Overwritten") and play("write_file", path="app.py", content="newer\n").startswith("Overwritten")
    play("run_command", command="echo more >> app.py")          # whoever changes it, the agent looks again
    assert "has changed since you last saw it" in play("write_file", path="app.py", content="new") and (tmp_path / "app.py").read_text() == "newer\nmore\n"


def test_a_page_of_a_long_file_is_not_the_file(play, tmp_path):
    (tmp_path / "app.py").write_text("line\n" * 900)
    for page, missing in (({"offset": 5000}, ""), ({"offset": 801}, "1-800"), ({}, "401-800"), ({"offset": 500, "limit": 5}, "401-499"), ({"offset": 401, "limit": 99}, "505-800")):
        play("read_file", path="app.py", **page)
        said = play("write_file", path="app.py", content="new")
        assert "no record that you have seen all of it" in said and (f"Lines you have not seen yet: {missing}." in said if missing else "Lines you have not seen yet" not in said)
    play("read_file", path="app.py", offset=505)
    play("read_file", path="app.py", limit=5)           # a second look at a part takes nothing back
    assert play("write_file", path="app.py", content="new").startswith("Overwritten")


def test_pages_of_two_states_of_a_file_are_no_whole(play, tmp_path):
    (tmp_path / "app.py").write_text("line\n" * 500)
    play("read_file", path="app.py")
    (tmp_path / "app.py").write_text("other\n" * 500)
    play("read_file", path="app.py", offset=401)
    assert "Lines you have not seen yet: 1-400." in play("write_file", path="app.py", content="new")


def test_a_file_that_only_has_a_mark_in_front_can_be_filled(play, tmp_path):
    (tmp_path / "app.py").write_bytes(b"\xef\xbb\xbf")          # as Visual Studio leaves an empty one
    assert "(empty file: app.py, 0 lines)" in play("read_file", path="app.py") and play("write_file", path="app.py", content="new").startswith("Overwritten")


def test_an_edit_of_a_part_does_not_make_the_rest_known(play):
    play("edit_file", path="app.py", old="one", new="1")
    assert "no record that you have seen all of it" in play("write_file", path="app.py", content="new")
    play("read_file", path="app.py")
    play("edit_file", path="app.py", old="1", new="one")
    assert play("write_file", path="app.py", content="new").startswith("Overwritten")


def test_a_link_is_the_file_it_leads_to(play, tmp_path):
    (tmp_path / "link.py").symlink_to("app.py")
    play("read_file", path="link.py")
    assert play("write_file", path="app.py", content="new").startswith("Overwritten") and play("write_file", path="link.py", content="newer").startswith("Overwritten")
