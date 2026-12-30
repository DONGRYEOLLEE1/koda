"""Edits planned on stale bytes and incomplete reads must never silently discard data."""
from __future__ import annotations

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import pytest
from harness import Run, calls, fails, says
from langchain_core.tools import ToolException

from koda.seen import Seen
from koda.tools import edit as editing, make_all_tools
from koda.tools.edit import Editor
from koda.workspace import Workspace


def _tools(folder):
    return {t.name: t for t in make_all_tools(Workspace(folder), seen=Seen())}


def test_two_sessions_never_lose_a_successful_edit(tmp_path, monkeypatch):
    path = tmp_path / "a.py"
    path.write_text("x = 1\ny = 1\n")
    together, make = Barrier(2, timeout=5), Editor.make

    def planned(editor, plan):
        together.wait()
        return make(editor, plan)

    def update(name):
        step = ("edit_file", {"path": "a.py", "old": f"{name} = 1", "new": f"{name} = 2"})
        run = Run(tmp_path, [calls(step), says("Done")])
        run()
        return run.log.calls[0][2]

    monkeypatch.setattr(Editor, "make", planned)
    with ThreadPoolExecutor(max_workers=2) as pool:
        x, y = pool.map(update, "xy")
    assert x or y
    assert path.read_text() == f"x = {1 + x}\ny = {1 + y}\n"


def test_version_check_and_replacement_exclude_a_second_process(tmp_path, monkeypatch):
    path = tmp_path / "a.py"
    path.write_text("x = 1\ny = 1\n")
    started, release = Event(), Event()
    write = editing.write_atomic

    def paused(p, data):
        started.set()
        assert release.wait(10)
        write(p, data)

    monkeypatch.setattr(editing, "write_atomic", paused)
    first = Editor(Workspace(tmp_path))
    second = """
from langchain_core.tools import ToolException
from koda.tools.edit import Editor
from koda.workspace import Workspace
editor = Editor(Workspace("."))
try:
    editor.make(editor.edit_file("a.py", "y = 1", "y = 2"))
except ToolException as exc:
    print(exc)
else:
    raise AssertionError("A contending writer reported success")
"""
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(first.make, first.edit_file("a.py", "x = 1", "x = 2"))
        try:
            assert started.wait(5)
            result = subprocess.run([sys.executable, "-B", "-c", second], cwd=tmp_path, timeout=8, capture_output=True, text=True,
                                    env={**os.environ, "PYTHONPATH": str(Path(editing.__file__).resolve().parents[2])})
            assert result.returncode == 0 and "another edit" in result.stdout, result.stderr
        finally:
            release.set()
        future.result()
    assert path.read_text() == "x = 2\ny = 1\n"
    assert _tools(tmp_path)["edit_file"].invoke({"path": "a.py", "old": "y = 1", "new": "y = 2"}).startswith("Edited")
    assert path.read_text() == "x = 2\ny = 2\n"


@pytest.mark.parametrize("name", ["edit_file", "write_file", "multi_edit", "patch_file", "create"])
def test_stale_plans_are_rejected_even_if_line_endings_alone_changed(tmp_path, name):
    path = tmp_path / "a.py"
    editor = Editor(Workspace(tmp_path))
    if name != "create":
        path.write_bytes(b"a\nb\n")
    plan = {
        "edit_file": lambda: editor.edit_file("a.py", "a", "x"),
        "multi_edit": lambda: editor.multi_edit("a.py", [{"old": "b", "new": "x"}]),
        "patch_file": lambda: editor.patch_file("a.py", 2, 2, "x", "b"),
        "write_file": lambda: editor.write_file("a.py", "x"),
        "create": lambda: editor.write_file("a.py", "x"),
    }[name]()
    path.write_bytes(b"a\r\nb\r\n")
    with pytest.raises(ToolException, match="changed"):
        editor.make(plan)
    assert path.read_bytes() == b"a\r\nb\r\n"


def test_approval_does_not_hold_the_write_lock(tmp_path):
    path = tmp_path / "a.py"
    path.write_text("x = 1\ny = 1\n")
    other = _tools(tmp_path)
    writes = []

    def waiting(name, args, why=""):
        writes.append(other["edit_file"].invoke({"path": "a.py", "old": "y = 1", "new": "y = 2"}))
        return True

    run = Run(tmp_path, [calls(("edit_file", {"path": "a.py", "old": "x = 1", "new": "x = 2"})), says("Stopped")], approver=waiting)
    run()
    assert len(writes) == 1 and writes[0].startswith("Edited")
    assert "changed while the user was looking" in run.texts(1)[-1]
    assert path.read_text() == "x = 1\ny = 2\n"


def test_only_a_whole_line_counts(tmp_path):
    tools = _tools(tmp_path)
    path = tmp_path / "config"
    path.write_text("x" * 2000)
    assert tools["read_file"].invoke({"path": "config"}) == "1| " + "x" * 2000
    write = tools["write_file"]
    assert write.invoke({"path": "config", "content": "new"}).startswith("Overwritten")
    path.write_text("y" * 2000 + "z")
    tools = _tools(tmp_path)
    assert "column=2001" in tools["read_file"].invoke({"path": "config"})
    assert "no record" in fails(tools["write_file"], path="config", content="new")
    assert path.read_text().endswith("z")
    assert "z" in tools["read_file"].invoke({"path": "config", "column": 2001})
    assert tools["write_file"].invoke({"path": "config", "content": "new"}).startswith("Overwritten")


def test_column_pages_can_overlap_arrive_out_of_order_and_have_gaps(tmp_path):
    tools = _tools(tmp_path)
    path = tmp_path / "config"
    path.write_text("top\n" + "y" * 4100 + "z\nlast")
    read, write = tools["read_file"], tools["write_file"]
    read.invoke({"path": "config", "offset": 2, "column": 3999})
    read.invoke({"path": "config"})
    assert "no record" in fails(write, path="config", content="new")
    read.invoke({"path": "config", "offset": 2, "column": 2002})
    assert "no record" in fails(write, path="config", content="new")
    read.invoke({"path": "config", "offset": 2, "column": 2001})
    assert write.invoke({"path": "config", "content": "new"}).startswith("Overwritten")


def test_unseen_suffix_survives_a_targeted_edit_and_different_versions_never_add_up(tmp_path):
    tools = _tools(tmp_path)
    path = tmp_path / "config"
    path.write_text("x = 1" + "y" * 2000 + "z")
    read, write = tools["read_file"], tools["write_file"]
    read.invoke({"path": "config"})
    tools["edit_file"].invoke({"path": "config", "old": "x = 1", "new": "x = 2"})
    read.invoke({"path": "config", "column": 2001})
    assert "no record" in fails(write, path="config", content="new")
    assert path.read_text() == "x = 2" + "y" * 2000 + "z"


def test_output_budget_cannot_make_a_cut_result_count_as_read(tmp_path):
    path = tmp_path / "config"
    path.write_text("a" * 400 + "important" + "b" * 300)
    run = Run(tmp_path, [calls(("read_file", {"path": "config"})), calls(("write_file", {"path": "config", "content": "new"})), says("Stopped")],
              koda_max_tool_output=180)
    run()
    assert "important" not in run.texts(1)[-1]
    assert "no record" in run.texts(2)[-1]
    assert "important" in path.read_text()


def test_a_failed_edit_cannot_claim_another_writers_change_for_undo(tmp_path, monkeypatch):
    from koda.session import Session
    from test_session_turn import play

    path = tmp_path / "a.py"
    path.write_text("x = 1\n")
    original = Editor.make

    def conflict(editor, plan):
        path.write_text("x = 2\n")
        return original(editor, plan)

    monkeypatch.setattr(Editor, "make", conflict)
    session = Session(tmp_path)
    run = play(session, "Update x", [calls(("edit_file", {"path": "a.py", "old": "1", "new": "3"})), says("Stopped")])
    assert not run.log.calls[0][2] and path.read_text() == "x = 2\n"
    assert run.log.edits == {} and not session.turns[-1].get("undo")


def test_only_the_bytes_committed_by_the_tool_are_its_own(tmp_path, monkeypatch):
    from koda.files import blob_id

    path = tmp_path / "a.py"
    path.write_text("x = 1\n")
    original = Editor.make

    def another_writes_after_commit(editor, plan):
        result = original(editor, plan)
        path.write_text("x = 3\n")
        return result

    monkeypatch.setattr(Editor, "make", another_writes_after_commit)
    run = Run(tmp_path, [calls(("edit_file", {"path": "a.py", "old": "1", "new": "2"})), says("Done")])
    run()
    assert path.read_text() == "x = 3\n"
    assert run.log.edits == {"a.py": [(blob_id(b"x = 1\n"), blob_id(b"x = 2\n"))]}


def test_a_delete_and_an_edit_share_the_same_file_lock(tmp_path):
    from koda.editlock import writing

    path = tmp_path / "a.py"
    path.write_text("x = 1\n")
    (tmp_path / "link.py").symlink_to(path)
    tools = _tools(tmp_path)
    with writing(tmp_path, path):
        assert "another edit" in fails(tools["delete_path"], path="a.py")
        assert "another edit" in fails(tools["edit_file"], path="link.py", old="1", new="2")
        assert tools["write_file"].invoke({"path": "b.py", "content": "independent"}).startswith("Created")
    assert path.read_text() == "x = 1\n"
    assert tools["delete_path"].invoke({"path": "a.py"}).startswith("Deleted")


def test_long_column_pages_fit_a_small_tool_budget_and_can_complete_a_read(tmp_path):
    import asyncio
    import re
    from koda.agent.calls import Calls, Gate, Limits, Output

    path = tmp_path / "a.txt"
    path.write_text("é" * 751 + "\nlast\n")
    seen = Seen()
    runner = Calls(make_all_tools(Workspace(tmp_path), seen=seen), Gate(None), Limits(100), Output(most=180))
    column = 1
    for n in range(20):
        args = {"path": path.name, "offset": 1, "column": column}
        page = asyncio.run(runner.one({"name": "read_file", "args": args, "id": str(n)})).content
        assert len(page) <= 180 and "characters left out" not in page and "offset=2" in page
        assert seen.current(path) is None
        if not (next_column := re.search(r"column=(\d+)", page)):
            break
        column = int(next_column[1])
    assert column > 1
    asyncio.run(runner.one({"name": "read_file", "args": {"path": path.name, "offset": 2}, "id": "last"}))
    assert seen.current(path)


def test_a_credential_split_between_columns_does_not_become_visible_or_count_as_seen(tmp_path):
    from koda.credentials import MASK

    line = "x" * 1995 + " " + "ghp_" + "a1" * 18 + " tail"
    (tmp_path / "a.txt").write_text(line)
    tools = _tools(tmp_path)
    first = tools["read_file"].invoke({"path": "a.txt"})
    second = tools["read_file"].invoke({"path": "a.txt", "column": 2001})
    assert "ghp_" not in first and "a1" * 10 not in second and MASK[:4] in first
    assert "no record" in fails(tools["write_file"], path="a.txt", content="new")


def test_sessions_predating_column_tracking_have_to_read_again(tmp_path):
    from koda.files import content_id

    path = tmp_path / "config"
    path.write_text("y" * 2000 + "z")
    seen = Seen({str(path): content_id(path)})
    tools = {t.name: t for t in make_all_tools(Workspace(tmp_path), seen=seen)}
    assert "no record" in fails(tools["write_file"], path="config", content="new")
    tools["read_file"].invoke({"path": "config"})
    assert Seen(seen.kept()).current(path) is None
    tools["read_file"].invoke({"path": "config", "column": 2001})
    assert Seen(seen.kept()).current(path)


def test_column_numbers_in_two_encodings_cannot_be_combined(tmp_path):
    path = tmp_path / "config"
    path.write_bytes(("é" * 2001).encode("utf-8"))
    tools = _tools(tmp_path)
    read = tools["read_file"]
    read.invoke({"path": "config", "encoding": "latin-1"})
    read.invoke({"path": "config", "encoding": "utf-8", "column": 2001})
    assert "no record" in fails(tools["write_file"], path="config", content="new")
    read.invoke({"path": "config"})
    assert tools["write_file"].invoke({"path": "config", "content": "new"}).startswith("Overwritten")


def test_a_read_in_the_same_reply_cannot_authorize_an_overwrite(tmp_path):
    target = tmp_path / "config"
    target.write_text("old data")
    read = ("read_file", {"path": "config"})
    write = ("write_file", {"path": "config", "content": "new"})

    def after(messages):
        assert target.read_text() == "old data"
        assert "no record" in messages[-1].text
        return calls(write)

    run = Run(tmp_path, [calls(read, write), after, says("Done")])
    run()
    assert target.read_text() == "new"


def test_a_read_whose_delivery_failed_does_not_survive_as_a_whole_read(tmp_path):
    target = tmp_path / "config"
    target.write_text("old data")
    seen = Seen()
    with pytest.raises(ValueError, match="offline"):
        Run(tmp_path, [calls(("read_file", {"path": "config"})), ValueError("offline")], seen=seen)()
    assert seen.current(target) is None and str(target) not in seen.kept()


@pytest.mark.parametrize("prefix", ["", "title\n"])
def test_a_patch_cannot_remove_a_truncated_line_until_the_rest_is_shown(tmp_path, prefix):
    target = tmp_path / "config"
    target.write_text(prefix + "a" * 2100 + "last")
    tools = _tools(tmp_path)
    read, patch = tools["read_file"], tools["patch_file"]
    read.invoke({"path": "config"})
    args = dict(path="config", start_line=1, end_line=1 + bool(prefix), expected_head=prefix.strip() or "a" * 20, replacement="new")
    assert "no record" in fails(patch, **args)
    assert target.read_text().endswith("last")
    read.invoke({"path": "config", "offset": 1 + bool(prefix), "column": 2001})
    assert patch.invoke(args).startswith("Patched")
    assert target.read_text() == "new"


def test_a_patch_of_fully_shown_lines_leaves_a_partly_read_line_alone(tmp_path):
    target = tmp_path / "config"
    target.write_text("title\n" + "a" * 2100 + "last")
    tools = _tools(tmp_path)
    tools["read_file"].invoke({"path": "config"})
    tools["patch_file"].invoke(dict(path="config", start_line=1, end_line=1, expected_head="title", replacement="new"))
    assert target.read_text() == "new\n" + "a" * 2100 + "last"


def test_a_repeat_read_does_not_replace_a_later_write_in_the_same_reply(tmp_path):
    target = tmp_path / "config"
    target.write_text("v1")
    read = ("read_file", {"path": "config"})

    def write(value):
        return "write_file", {"path": "config", "content": value}

    run = Run(tmp_path, [calls(read), calls(read, write("v2")), calls(write("v3")), says("Done")])
    run()
    assert target.read_text() == "v3"


def test_a_filtered_request_does_not_acknowledge_the_pending_read(tmp_path):
    target = tmp_path / "config"
    target.write_text("v1")
    seen = Seen()
    run = Run(tmp_path, [calls(("read_file", {"path": "config"})), says("", finish="content_filter")], seen=seen)
    run()
    assert seen.current(target) is None
