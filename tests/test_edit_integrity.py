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
from koda.approvals import Grants
from koda.agent.calls import Gate, _company
from koda.session import Session
from koda.toolnames import DELETE_TOOLS, EDIT_TOOLS
from koda.tools import edit as editing, make_all_tools
from koda.tools.edit import Editor
from koda.workspace import Workspace


def _tools(folder):
    return {t.name: t for t in make_all_tools(Workspace(folder), seen=Seen())}


def test_each_editor_has_a_preview_a_gate_and_an_exclusive_write(tmp_path):
    ws = Workspace(tmp_path)
    previews = Editor(ws).about
    registered = {t.name for t in editing.make_editor_tools(ws)}
    grants, gate = Grants(tmp_path), Gate(lambda *_: False)
    assert previews.keys() == EDIT_TOOLS == registered - DELETE_TOOLS
    for name in registered:
        call = {"name": name, "args": {"path": "a.py"}}
        assert gate.asks(call) and gate.may_change(call) and not _company(name)
        scopes = grants.offers(name, call["args"])
        assert [scope.kind for scope in scopes] == (["edits"] if name in EDIT_TOOLS else [])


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


def test_a_credential_split_between_columns_does_not_become_visible(tmp_path):
    from koda.credentials import MASK

    line = "x" * 1995 + " " + "ghp_" + "a1" * 18 + " tail"
    (tmp_path / "a.txt").write_text(line)
    tools = _tools(tmp_path)
    first = tools["read_file"].invoke({"path": "a.txt"})
    assert "no record" in fails(tools["write_file"], path="a.txt", content="new")
    second = tools["read_file"].invoke({"path": "a.txt", "column": 2001})
    assert "ghp_" not in first and "a1" * 10 not in second and MASK[:4] in first
    assert tools["write_file"].invoke({"path": "a.txt", "content": "new"}).startswith("Overwritten")          # it has seen all that can be seen of it


@pytest.mark.parametrize("line, shown", [(b'export OPENAI_API_KEY="your-api-key"', 'export OPENAI_API_KEY="[REDACTED]-by-koda"'), (b"caf\xe9", "caf\ufffd")])
def test_a_covered_line_keeps_no_file_from_being_rewritten(tmp_path, line, shown):
    # A README with a sample key was read again and again, because the refusal asked for that, and no edit tool could take a key out of the code.
    path = tmp_path / "README.md"
    path.write_bytes("제목\n".encode() + line + "\n쓰는 법\n끝\n".encode())
    tools = _tools(tmp_path)
    tools["read_file"].invoke({"path": "README.md"})
    assert "change the parts around it with multi_edit" in fails(tools["write_file"], path="README.md", content=f"제목\n{shown}\n")
    patch = lambda first, last, head, new: dict(path="README.md", start_line=first, end_line=last, expected_head=head, replacement=new)
    assert tools["patch_file"].invoke(patch(3, 4, "쓰는 법", "끝")).startswith("Patched") and path.read_bytes() == "제목\n".encode() + line + "\n끝\n".encode()
    assert tools["patch_file"].invoke(patch(2, 2, shown, "from the environment")).startswith("Patched")
    assert tools["write_file"].invoke({"path": "README.md", "content": "new"}).startswith("Overwritten")


def test_a_key_in_a_file_that_is_never_recorded_goes_only_when_it_is_named(tmp_path):
    path, key = tmp_path / ".env", "OPENAI_API_KEY=9f8e7d6c5b4a39281706"
    path.write_text(f"PORT=1\n{key}\nDEBUG=1\n")
    tools = _tools(tmp_path)
    shown = tools["read_file"].invoke({"path": ".env"}).splitlines()[1].partition("| ")[2].replace("9f8e7d6c5b4a39281706", "[REDACTED]-by-koda")
    patch = lambda first, last, head: dict(path=".env", start_line=first, end_line=last, expected_head=head, replacement="PORT=2")
    assert ".env holds secrets that koda does not show you, in these lines: 2." in fails(tools["write_file"], path=".env", content="PORT=2\nDEBUG=1\n") == fails(tools["patch_file"], **patch(1, 3, "PORT=1"))
    assert tools["patch_file"].invoke(patch(1, 1, "PORT=1")).startswith("Patched") and key in path.read_text()
    copied = patch(1, 3, f"PORT=2\n{shown}\nDEBUG=1")           # the lines as they stand, to change those around the key
    assert "in these lines: 2." in fails(tools["patch_file"], **copied) and "patch_file" in fails(tools["multi_edit"], path=".env", edits=[{"old": shown, "new": "KEY=1"}])
    assert tools["write_file"].invoke({"path": ".env", "content": f"PORT=2\n{key}\nDEBUG=1\nNEW=1\n"}).startswith("Overwritten")          # nothing of it goes
    assert tools["patch_file"].invoke(patch(2, 2, shown)).startswith("Patched") and path.read_text() == "PORT=2\nPORT=2\nDEBUG=1\nNEW=1\n"
    assert tools["write_file"].invoke({"path": ".env", "content": "PORT=3\n"}).startswith("Overwritten")


def test_a_key_of_several_lines_goes_by_the_line_at_which_it_is_shown(tmp_path):
    path = tmp_path / ".env"
    path.write_text("PORT=1\n-----BEGIN PRIVATE KEY-----\n" + "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIB\n" * 6 + "-----END PRIVATE KEY-----\nDEBUG=1\n")
    tools = _tools(tmp_path)
    tools["read_file"].invoke({"path": ".env"})
    assert "in these lines: 2." in fails(tools["write_file"], path=".env", content="PORT=2\n")           # and not the lines behind it, which would show the key
    assert tools["patch_file"].invoke(dict(path=".env", start_line=2, end_line=9, expected_head="-----BEGIN PRIVATE KEY-----", replacement="KEY_FILE=key.pem")).startswith("Patched")
    assert path.read_text() == "PORT=1\nKEY_FILE=key.pem\nDEBUG=1\n"


def test_a_head_that_does_not_fit_is_answered_without_the_secret(tmp_path):
    (tmp_path / ".env").write_text("PORT=1\nDB_PASSWORD=correct-horse-battery\n")
    told = fails(_tools(tmp_path)["patch_file"], path=".env", start_line=2, end_line=2, expected_head="DB_PASSWORD=x", replacement="DB_PASSWORD=y")
    assert "actual: DB_PASSWORD=" in told and "horse" not in told


def test_lines_that_stand_in_sight_as_they_are_need_no_record(tmp_path):
    # Every edit made koda forget what it had shown of a long file, and lines that a command has shown never counted.
    path = tmp_path / "long.py"
    path.write_text("".join(f"x{n} = {n}\n" for n in range(1, 901)))
    tools = _tools(tmp_path)
    tools["read_file"].invoke({"path": "long.py", "offset": 500, "limit": 60})
    for first, last in ((540, 542), (510, 512), (700, 702)):
        assert tools["patch_file"].invoke(dict(path="long.py", start_line=first, end_line=last, expected_head=f"x{first} = {first}", replacement="a\nb\nc")).startswith("Patched")


def test_a_read_and_an_edit_in_one_reply_leave_the_file_known(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\ny = 1\n")
    run = Run(tmp_path, [calls(("read_file", {"path": "a.py"}), ("edit_file", {"path": "a.py", "old": "x = 1", "new": "x = 2"})),
                         calls(("write_file", {"path": "a.py", "content": "z = 1\n"})), says("Done.")])
    run()
    assert run.texts(2)[-1].startswith("Overwritten")


def test_an_edit_that_is_taken_back_leads_nowhere(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    there, back = ("edit_file", {"path": "a.py", "old": "x = 1", "new": "x = 2"}), ("edit_file", {"path": "a.py", "old": "x = 2", "new": "x = 1"})
    run = Run(tmp_path, [calls(there, back, ("read_file", {"path": "a.py"})), calls(("write_file", {"path": "a.py", "content": "z = 1\n"})), says("Done.")])
    run()         # the record of edits went in a circle
    assert run.texts(2)[-1].startswith("Overwritten")


def test_a_read_behind_which_the_turn_was_stopped_counts_once_the_model_has_answered(tmp_path):
    path = tmp_path / "a.py"
    path.write_text("x = 1\n")
    session = Session(tmp_path)
    with session.working(), pytest.raises(ValueError):
        Run(tmp_path, [calls(("read_file", {"path": "a.py"})), ValueError("connection lost")], session=session)()
    run = Run(tmp_path, [says("It is 1."), says("Yes.")], session=session, task="What is x?", work=False)
    run()
    run = Run(tmp_path, [calls(("write_file", {"path": "a.py", "content": "x = 2\n"})), says("Done.")], session=session, task="Make it 2")
    run()
    assert path.read_text() == "x = 2\n"


def test_a_lock_folder_nobody_can_use_stops_no_edit(tmp_path, home):
    folder = home / ".koda" / "projects" / "edit-locks"
    folder.parent.mkdir(parents=True)
    folder.write_text("in the way")
    (tmp_path / "a.py").write_text("x = 1\n")
    assert _tools(tmp_path)["edit_file"].invoke({"path": "a.py", "old": "x = 1", "new": "x = 2"}).startswith("Edited")


def test_a_page_of_very_long_lines_is_cut_before_it_is_searched_for_secrets(tmp_path, monkeypatch):
    import koda.credentials as C
    import koda.tools.filesystem as F

    (tmp_path / "data.jsonl").write_text(("x" * 100_000 + "\n") * 400)
    searched, plain = [], C.redact
    monkeypatch.setattr(C, "redact", lambda text: searched.append(len(text)) or plain(text))
    with monkeypatch.context() as patch:
        patch.setattr(F, "ROOM", type("Room", (), {"get": staticmethod(lambda: 12_000)}))
        assert "column=2001" in _tools(tmp_path)["read_file"].invoke({"path": "data.jsonl"})
    assert len(searched) < 10 and max(searched) < 60_000


def test_pages_of_a_long_line_lose_nothing_and_show_no_piece_of_a_key(tmp_path):
    # Masks are shorter than what they cover, so the pages of such a line lie elsewhere than in the file.
    words = [f"w{n}" if n % 3 else "Bearer " + f"ghp_{n:04}" + "a1B2" * 9 for n in range(600)]
    words[301:301] = ['"token":', '"' + "a1B2a1B2." * 1500 + '"']          # only its closing quote tells that this is one
    (tmp_path / "log.json").write_text(" ".join(words))
    read, column, seen = _tools(tmp_path)["read_file"], 1, ""
    while column:
        page = read.invoke({"path": "log.json", "column": column})
        text, _, more = page.partition("| ")[2].partition("…(long line cut")
        seen, column = seen + text, int(more.partition("column=")[2].split()[0]) if more else 0
    assert "a1B2a1B2" not in seen and [w for w in seen.split() if w.startswith("w")] == [w for w in words if w.startswith("w")] and seen.count("Bearer [REDACTED]-by-koda") == 200


def test_an_edit_that_changes_nothing_leads_nowhere(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    same = ("patch_file", {"path": "a.py", "start_line": 1, "end_line": 1, "expected_head": "x = 1", "replacement": "x = 1"})
    run = Run(tmp_path, [calls(("read_file", {"path": "a.py"}), same), calls(("write_file", {"path": "a.py", "content": "y = 1\n"})), says("Done.")])
    run()          # koda never came back from the record of this edit
    assert run.texts(2)[-1].startswith("Overwritten")


def test_a_file_that_has_its_old_content_back_can_be_written(tmp_path):
    path = tmp_path / "a.py"
    path.write_text("x = 1\n")
    tools = _tools(tmp_path)
    tools["edit_file"].invoke({"path": "a.py", "old": "x = 1", "new": "x = 2"})
    path.write_text("x = 1\n")           # by /undo or a command
    tools["read_file"].invoke({"path": "a.py"})
    assert tools["write_file"].invoke({"path": "a.py", "content": "y = 1\n"}).startswith("Overwritten")


def test_a_shortened_read_does_not_pass_for_an_older_one_with_the_same_id(tmp_path):
    # Some servers number the calls of every reply from 0.
    (tmp_path / "small.txt").write_text("line\n" * 3)
    (tmp_path / "big.txt").write_text("line\n" * 300)
    step = lambda name, **args: calls((name, args)).model_copy(update={"tool_calls": [{"name": name, "args": args, "id": "call_0", "type": "tool_call"}]})
    run = Run(tmp_path, [step("read_file", path="small.txt"), step("read_file", path="big.txt"), step("write_file", path="big.txt", content="new"), says("Done.")])
    log, plain = run.transcript, run.agent.loop.reply

    async def reply(**options):
        new = log.unread()
        if new and log.call_of(new[0])["args"] == {"path": "big.txt"}:        # as when much has come at once
            log.add("short", limits={new[0].n: 20})
        return await plain(**options)

    run.agent.loop.reply = reply
    run()
    assert "no record" in run.texts(3)[-1] and (tmp_path / "big.txt").read_text().startswith("line")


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
