from __future__ import annotations

import asyncio
import os
import subprocess
import unicodedata

import pytest
from harness import fails, invoke

from koda.agent.run import tools_of
from koda.session import Session
from koda.toolnames import OWN_TOOLS
from koda.tools import make_editor_tools
from koda.tools.filesystem import make_filesystem_tools
from koda.tools.shell import make_shell_tools
from koda.workspace import SandboxError, Workspace


def test_every_tool_is_in_the_table_of_names(make_workspace):
    # A gate that has never heard of a tool cannot tell it from one of a server.
    ws = make_workspace({"skills/x/SKILL.md": "---\nname: x\ndescription: x\n---\n"})
    assert {t.name for t in tools_of(Session(ws.root), ws)} | {"run_readonly_command"} == OWN_TOOLS       # that one belongs to the explorer


def test_read_and_search_tools(make_workspace):
    tools = {t.name: t for t in make_filesystem_tools(make_workspace({"x.txt": "hello\n"}))}
    assert tools["read_file"].invoke({"path": "x.txt"}) == "1| hello"   # 줄번호 부여
    out = tools["search_text"].invoke({"query": "hello", "path": "."})
    assert "x.txt:1:hello" in out and "[hits 1-1 of 1]" in out


def test_a_hit_beside_a_key_shows_no_piece_of_it(make_workspace):
    key = "sk-proj-" + "a1B2c3D4" * 20
    ws = make_workspace({"my app/.env": "PORT=3000\nDB_PASSWORD=correct-horse-battery\n", "one line.json": '{"a": "' + "x" * 900 + f'", "k": "{key}", "needle": 1, "b": "' + "y" * 900 + '"}'})
    search = {t.name: t for t in make_filesystem_tools(ws)}["search_text"]
    assert "horse" not in search.invoke({"query": "DB_PASSWORD"}) and "DB_PASSWORD" in search.invoke({"query": "DB_PASSWORD"})
    found = search.invoke({"query": "needle"})
    assert "needle" in found and "a1B2c3D4" not in found


def test_search_text_caps_hits(make_workspace):
    src = "\n".join("match here" for _ in range(50)) + "\n"
    tools = {t.name: t for t in make_filesystem_tools(make_workspace({"m.txt": src}))}
    out = tools["search_text"].invoke({"query": "match", "max_hits": 10})
    assert out.count("m.txt:") == 10                  # max_hits 만큼만 표시
    assert "[hits 1-10 of 50]" in out and "hits left out: 40." in out


def test_search_text_glob_filter(make_workspace):
    tools = {t.name: t for t in make_filesystem_tools(
        make_workspace({"a.py": "TARGET\n", "b.txt": "TARGET\n"}))}
    out = tools["search_text"].invoke({"query": "TARGET", "glob": "*.py"})
    assert "a.py:1:TARGET" in out and "b.txt" not in out   # glob 으로 .txt 제외


def test_read_file_offset_limit_range(make_workspace):
    src = "\n".join(f"line{i}" for i in range(1, 21)) + "\n"       # 20줄
    tools = {t.name: t for t in make_filesystem_tools(make_workspace({"big.py": src}))}
    out = tools["read_file"].invoke({"path": "big.py", "offset": 5, "limit": 3})
    assert out.startswith("5| line5\n6| line6\n7| line7")          # 지정 구간만
    assert "lines 5-7 of 20 shown" in out                          # there is more, and it says so


def test_what_the_agent_asks_for_counts(make_workspace):
    t = {t.name: t for t in make_filesystem_tools(make_workspace({"huge.py": "".join(f"L{i}\n" for i in range(1, 1501))}))}
    page = t["read_file"].invoke({"path": "huge.py"})
    assert "\n400| L400\n" in page and "401| L401" not in page and "offset=401" in page
    assert "1200| L1200" in t["read_file"].invoke({"path": "huge.py", "limit": 1200})
    assert t["search_text"].invoke({"query": "L", "max_hits": 1000}).count("huge.py:") == 1000


def test_read_file_rejects_binary(make_workspace):
    ws = make_workspace({})
    (ws.root / "bin.dat").write_bytes(b"PK\x03\x04\x00\x00binary")
    tools = {t.name: t for t in make_filesystem_tools(ws)}
    assert "looks like a binary or non-text file" in fails(tools["read_file"], path="bin.dat")


def test_list_files_tool_and_truncation(make_workspace):
    files = {f"f{i}.txt": "x" for i in range(5)}
    tools = {t.name: t for t in make_filesystem_tools(make_workspace(files))}
    out = tools["list_files"].invoke({"path": "."})
    assert "f0.txt" in out and "f4.txt" in out
    assert "2 of 5 shown" in tools["list_files"].invoke({"path": ".", "max_entries": 2})


def test_a_folder_that_is_closed_is_not_called_empty(make_workspace, tmp_path):
    tools = {t.name: t for t in make_filesystem_tools(make_workspace({"private/a.txt": "x"}))}
    (tmp_path / "private").chmod(0o300)
    try:
        assert "PermissionError" in fails(tools["list_files"], path="private")
    finally:
        (tmp_path / "private").chmod(0o700)


def test_read_tool_sandbox_escape_blocked(make_workspace):
    # 샌드박스 위반은 실행되지 않고, 에이전트가 경로를 고칠 수 있게 오류 메시지로 반환된다
    tools = {t.name: t for t in make_filesystem_tools(make_workspace({"a.txt": "x"}))}
    assert "outside the workspace" in fails(tools["read_file"], path="../../etc/passwd")


def test_a_missing_file_is_named_with_those_that_have_a_similar_name(make_workspace):
    read = make_filesystem_tools(make_workspace({"agents.py": "REAL_CODE"}))[0]
    assert fails(read, path="agent.py") == "No such file: agent.py. Files with a similar name: agents.py"
    assert fails(read, path="zzz") == "No such file: zzz."


def test_reader_tools_include_readonly_shell(make_workspace):
    # 분기 면역: reader 도 read-only 셸을 가져 '폴더 훑기' read 오분류 시 40콜 폭주 방지
    from koda.tools import make_readonly_tools
    names = {t.name for t in make_readonly_tools(make_workspace({}))}
    assert "run_readonly_command" in names
    assert {"read_file", "search_text", "list_files"} <= names


def test_long_command_output_keeps_both_ends(make_workspace):
    # The tool returns everything; the trim middleware is the only place that cuts, and it keeps the end where a test run reports.
    from langchain_core.messages import ToolMessage

    from koda.agent.calls import Output
    from koda.artifacts import ArtifactStore
    ws = make_workspace()
    out = invoke(make_shell_tools(ws)[0], command="seq 1 20000")
    assert "\n10000\n" in out
    cut = Output(ArtifactStore(ws.root, "r")).fit(ToolMessage(content=out, tool_call_id="1", name="run_command")).content
    assert cut.startswith("exit_code=0\n1\n2\n3\n") and "\n20000\n" in cut
    assert "…(characters left out: " in cut and "read_artifact('001-run_command'" in cut and len(cut) < 13_000


def test_editor_write_creates_file(make_workspace):
    ws = make_workspace({})
    tools = {t.name: t for t in make_editor_tools(ws)}
    tools["write_file"].invoke({"path": "sub/new.txt", "content": "hi"})
    assert (ws.root / "sub/new.txt").read_text(encoding="utf-8") == "hi"


def test_editor_edit_unique_match(make_workspace):
    ws = make_workspace({"a.py": "x = 1\ny = 2\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    tools["edit_file"].invoke({"path": "a.py", "old": "x = 1", "new": "x = 42"})
    assert "x = 42" in (ws.root / "a.py").read_text(encoding="utf-8")


def test_editor_edit_rejects_nonunique(make_workspace):
    ws = make_workspace({"a.py": "v\nv\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    assert "matches 2 times" in fails(tools["edit_file"], path="a.py", old="v", new="w")
    assert (ws.root / "a.py").read_text(encoding="utf-8") == "v\nv\n"


def test_editor_delete_and_sandbox(make_workspace):
    ws = make_workspace({"gone.txt": "x"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    tools["delete_path"].invoke({"path": "gone.txt"})
    assert not (ws.root / "gone.txt").exists()
    assert "outside the workspace" in fails(tools["write_file"], path="../evil.txt", content="x")


@pytest.fixture
def temp(tmp_path_factory, monkeypatch):
    """The temp folder of the system."""
    folder = tmp_path_factory.mktemp("temp").resolve()
    monkeypatch.setattr("koda.tools.sandbox._temp_folders", lambda: [folder])
    return folder


def test_helper_scripts_may_lie_in_the_temp_folder(make_workspace, temp):
    # Commands can write there anyway. Refused, a model writes the whole script a second time, as a command.
    ws = make_workspace({})
    t = {x.name: x for x in [*make_filesystem_tools(ws), *make_editor_tools(ws)]}
    script = f"{temp}/new/check.py"
    assert t["write_file"].invoke({"path": script, "content": "one\n"}).startswith(f"Created: {script}")
    assert t["edit_file"].invoke({"path": script, "old": "one", "new": "two"}).startswith("Edited")
    assert "two" in t["read_file"].invoke({"path": script}) and (temp / "new/check.py").read_text() == "two\n"


@pytest.mark.parametrize("path", ["{temp}", "{temp}/", "{temp}/../passwd", "{temp}/link/x", "/etc/passwd", "{temp}file", "../x", "{temp}/project/.koda/sessions/a.json", "{temp}/clone/.git/config"])
def test_the_way_out_of_the_temp_folder_is_closed(temp, tmp_path, path):
    (temp / "project").mkdir()
    (temp / "link").symlink_to(tmp_path)
    assert fails(_editors(Workspace(temp / "project"))["write_file"], path=path.format(temp=temp), content="x")


def test_atomic_write_preserves_exec_bit(make_workspace):
    # _atomic_write + copymode: 편집 후에도 실행 비트(chmod +x)가 보존돼야 한다
    import os as _os
    ws = make_workspace({"run.sh": "#!/bin/sh\necho old\n"})
    (ws.root / "run.sh").chmod(0o755)
    tools = {t.name: t for t in make_editor_tools(ws)}
    tools["edit_file"].invoke({"path": "run.sh", "old": "old", "new": "new"})
    assert _os.stat(ws.root / "run.sh").st_mode & 0o111        # 실행 비트 보존
    assert "new" in (ws.root / "run.sh").read_text(encoding="utf-8")


def test_a_file_keeps_its_mode_also_where_it_cannot_keep_its_owner(make_workspace, monkeypatch):
    ws = make_workspace({"run.sh": "old\n"})
    script = ws.root / "run.sh"
    script.chmod(0o750)
    other = next((g for g in os.getgroups() if g != script.stat().st_gid), None)
    if other is None:
        pytest.skip("this user is in one group only")
    os.chown(script, -1, other)

    def refused(*args, **kwargs):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(os, "chown", refused)
    {t.name: t for t in make_editor_tools(ws)}["edit_file"].invoke({"path": "run.sh", "old": "old", "new": "new"})
    assert script.stat().st_mode & 0o777 == 0o750 and script.read_text() == "new\n"


def test_edit_replace_all(make_workspace):
    ws = make_workspace({"a.py": "v\nv\nv\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    out = tools["edit_file"].invoke({"path": "a.py", "old": "v", "new": "w", "replace_all": True})
    assert (ws.root / "a.py").read_text(encoding="utf-8") == "w\nw\nw\n"
    assert out.startswith("Edited: a.py, 3 places")


def test_edit_no_match_suggests_line(make_workspace):
    ws = make_workspace({"a.py": "def hello():\n    return 1\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    assert "Most similar lines:" in fails(tools["edit_file"], path="a.py", old="def helo():", new="x")                  # names what comes close
    assert (ws.root / "a.py").read_text(encoding="utf-8") == "def hello():\n    return 1\n"  # 무변경


def test_multi_edit_applies_all(make_workspace):
    ws = make_workspace({"a.py": "x = 1\ny = 2\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    tools["multi_edit"].invoke({"path": "a.py", "edits": [
        {"old": "x = 1", "new": "x = 10"}, {"old": "y = 2", "new": "y = 20"}]})
    assert (ws.root / "a.py").read_text(encoding="utf-8") == "x = 10\ny = 20\n"


def test_multi_edit_rolls_back_on_failure(make_workspace):
    ws = make_workspace({"a.py": "x = 1\ny = 2\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    assert "rolled back" in fails(tools["multi_edit"], path="a.py", edits=[{"old": "x = 1", "new": "x = 10"}, {"old": "NOPE", "new": "z"}])
    assert (ws.root / "a.py").read_text(encoding="utf-8") == "x = 1\ny = 2\n"  # 전부 롤백


def test_an_edit_tells_the_agent_one_line_and_the_screen_the_whole_diff(make_workspace):
    from koda.tui.tool_handler import ToolActivityHandler
    lines = [f"line {i}" for i in range(200)]
    ws, shown = make_workspace({"a.py": "\n".join(lines) + "\n"}), []
    t, screen = _editors(ws), ToolActivityHandler(shown.append)

    def play(name, **args):
        result = t[name].invoke({"name": name, "args": {"path": "a.py", **args}, "id": "1", "type": "tool_call"})
        screen._names["1"] = name
        screen.on_tool_end(result, run_id="1")
        assert shown[-1].output == result.content
        return result.content, shown[-1].diff.splitlines()

    said, seen = play("edit_file", old="line 3\n", new="line 3\nmore\n")
    assert said == "Edited: a.py:4 (+1/-0)" and seen == ["@@ -2,6 +2,7 @@", " line 1", " line 2", " line 3", "+more", " line 4", " line 5", " line 6"]           # where it is, and not only the words the agent has given
    said, seen = play("multi_edit", edits=[{"old": "more\n", "new": ""}, {"old": "line 9\n", "new": "nine\n"}])
    assert said == "Edited: a.py, edits: 2 (+1/-2)" and {"-more", "-line 9", "+nine"} <= set(seen)
    said, seen = play("patch_file", start_line=1, end_line=200, replacement="\n".join(f"new {i}" for i in range(200)), expected_head="line 0")
    assert said == "Patched: a.py, lines 1-200 (+200/-200)" and "+new 199" in seen
    said, seen = play("write_file", content="".join(f"new {i}\n" for i in range(199)))           # a file that is written anew shows what is another one
    assert said.startswith("Overwritten: a.py (") and seen == ["@@ -197,4 +197,3 @@", " new 196", " new 197", " new 198", "-new 199"]


# --- the format of a file survives an edit ---

def _editors(ws):
    return {t.name: t for t in make_editor_tools(ws)}


def test_edits_keep_crlf_encoding_and_bom(make_workspace):
    ws = make_workspace()
    cases = {"crlf.txt": "a = 1\r\nb = 2\r\n".encode(), "kr.ini": "; 설정\r\nport = 1\r\n이름 = 서버\r\n".encode("cp949"),
             "bom.txt": b"\xef\xbb\xbfport = 1\n", "mixed.txt": b"x = 1\r\ny = 2\nport = 1\r\n"}
    for name, data in cases.items():
        (ws.root / name).write_bytes(data)
    t = _editors(ws)
    t["edit_file"].invoke({"path": "crlf.txt", "old": "a = 1\nb = 2", "new": "a = 1\nnew = 0\nb = 2"})
    assert (ws.root / "crlf.txt").read_bytes() == b"a = 1\r\nnew = 0\r\nb = 2\r\n"
    t["patch_file"].invoke({"path": "kr.ini", "start_line": 2, "end_line": 2, "replacement": "port = 9", "expected_head": "port = 1"})
    assert (ws.root / "kr.ini").read_bytes().decode("cp949") == "; 설정\r\nport = 9\r\n이름 = 서버\r\n"
    t["multi_edit"].invoke({"path": "bom.txt", "edits": [{"old": "port = 1", "new": "port = 9"}]})
    assert (ws.root / "bom.txt").read_bytes() == b"\xef\xbb\xbfport = 9\n"
    t["edit_file"].invoke({"path": "mixed.txt", "old": "y = 2", "new": "y = 3"})
    assert (ws.root / "mixed.txt").read_bytes() == b"x = 1\r\ny = 3\nport = 1\r\n"


def test_character_the_encoding_cannot_hold_changes_nothing(make_workspace):
    ws = make_workspace()
    data = "이름 = 서버\n".encode("cp949")
    (ws.root / "kr.ini").write_bytes(data)
    assert "cp949" in fails(_editors(ws)["edit_file"], path="kr.ini", old="서버", new="서버 🚀")
    assert (ws.root / "kr.ini").read_bytes() == data


def test_new_file_gets_the_usual_mode(make_workspace):
    import os
    ws = make_workspace()
    old = os.umask(0o022)
    try:
        _editors(ws)["write_file"].invoke({"path": "a/new.py", "content": "x"})
    finally:
        os.umask(old)
    assert (ws.root / "a/new.py").stat().st_mode & 0o777 == 0o644


def test_mask_is_never_written_into_a_file(make_workspace):
    from langchain_core.messages import ToolMessage

    from koda.agent.calls import Output
    secret = "API_KEY=9f8e7d6c5b4a39281706\nport = 1\nclient = OpenAI('sk-proj-abc123DEF456ghi789JKL')\n"
    ws = make_workspace({"env.sample": secret, "log.py": "x = 1\n"})
    t = _editors(ws)
    shown = Output().fit(ToolMessage((ws.root / "env.sample").read_text(), tool_call_id="1", name="read_file")).content
    key, port, client = shown.splitlines()      # all the model ever sees of these lines
    assert "9f8e" not in key and "sk-proj" not in client
    for name, args in (("edit_file", {"old": "port = 1", "new": key}), ("write_file", {"content": shown}), ("patch_file", {"start_line": 1, "end_line": 1, "replacement": key, "expected_head": key}),
                       ("multi_edit", {"edits": [{"old": "port = 1", "new": client}]})):
        assert "is not part of the file but koda's mark for a secret that it has masked" in fails(t[name], path="env.sample", **args), name
    assert "mark for a secret that it has masked" in fails(t["edit_file"], path="env.sample", old=key, new="KEY=1")         # copied exactly, and still not in the file
    for line in (key, client):          # in a new file the value would be lost for good
        assert "mark for a secret that it has masked" in fails(t["write_file"], path="new.conf", content=line)
    assert (ws.root / "env.sample").read_text() == secret and not (ws.root / "new.conf").exists()
    assert t["patch_file"].invoke({"path": "env.sample", "start_line": 3, "end_line": 3, "replacement": "", "expected_head": client}).startswith("Patched")      # taking the line out needs no value
    # The plain word is the user's own, also next to a secret: a log filter may print it.
    for path, old in (("log.py", "x = 1"), ("env.sample", "port = 1")):
        assert t["edit_file"].invoke({"path": path, "old": old, "new": 'print({"password": "[REDACTED]"})'}).startswith("Edited")


def test_other_marks_of_koda_are_never_written_into_a_file(make_workspace):
    from langchain_core.messages import ToolMessage

    from koda.agent.calls import Output
    stray = "# 로그인 처리 모듈입니다. 세션을 확인합니다.\n".encode() + b"# " + "담당".encode("cp949") + b": kim\nx = 1\n"
    css = ".a{color:red}\n.b{background:url(data:image/png;base64," + "QUJD" * 1500 + ")}\n.c{color:red}\n"
    ws = make_workspace({"style.css": css})
    (ws.root / "auth.py").write_bytes(stray)
    t = {t.name: t for t in [*make_editor_tools(ws), *make_filesystem_tools(ws)]}
    for name in ("auth.py", "style.css"):
        before = (ws.root / name).read_bytes()
        page = Output().fit(ToolMessage(t["read_file"].invoke({"path": name}), tool_call_id="1", name="read_file")).content
        first, second, third = (line.split("| ", 1)[1] for line in page.splitlines())
        for tool, args in (("write_file", {"content": f"{first}\n{second}\nnew\n"}), ("patch_file", {"start_line": 2, "end_line": 3, "replacement": f"{second}\nnew", "expected_head": second}), ("edit_file", {"old": third, "new": second})):
            assert "is not part of the file but koda's mark for" in fails(t[tool], path=name, **args), (name, tool)
        assert "koda's mark for" in fails(t["edit_file"], path=name, old=second, new="x") and (ws.root / name).read_bytes() == before
        assert fails(t["write_file"], path="moved.txt", content=second)
        assert t["patch_file"].invoke({"path": name, "start_line": 2, "end_line": 2, "replacement": "new", "expected_head": second}).startswith("Patched")
    ws.root.joinpath("doc.md").write_text("a \ufffd b\n")
    assert t["edit_file"].invoke({"path": "doc.md", "old": "a \ufffd", "new": "c \ufffd"}).startswith("Edited")       # it is really in this file


def test_the_mark_of_koda_0_5_for_a_long_line_is_never_written_into_a_file(make_workspace):
    # A session from then that goes on still shows it, and copied into the file it would take the place of the end of the line.
    line = ".b{background:url(data:image/png;base64," + "QUJD" * 1500 + ")}"
    ws = make_workspace({"style.css": f".a{{color:red}}\n{line}\n"})
    t, shown = _editors(ws), f"{line[:2000]}…(긴 줄 생략: 이 줄은 {len(line)}자다. 셸의 `cut -c2001-` 나 search_text 로 나머지를 볼 수 있다)"
    for name, args in (("write_file", {"content": f".a{{color:blue}}\n{shown}\n"}), ("edit_file", {"old": ".a{color:red}", "new": shown}), ("edit_file", {"old": shown, "new": "x"})):
        assert "is not part of the file but koda's mark for the end of a long line that it has cut off" in fails(t[name], path="style.css", **args), name
    assert (ws.root / "style.css").read_text() == f".a{{color:red}}\n{line}\n"


def test_git_directory_and_root_cannot_be_changed(make_workspace):
    ws = make_workspace({".git/config": "[core]\n", "a.txt": "x"})
    t = _editors(ws)
    for name, args in (("delete_path", {"path": ".git"}), ("delete_path", {"path": "."}), ("write_file", {"path": ".git/config", "content": ""})):
        assert fails(t[name], **args)
    assert (ws.root / ".git/config").read_text() == "[core]\n" and (ws.root / "a.txt").exists()


@pytest.mark.parametrize("path", [".koda", ".KODA/", "sub/../.koda", "here/.koda", ".koda/sessions"])
def test_kodas_own_folder_cannot_be_deleted(make_workspace, monkeypatch, path):
    # It holds the sessions and everything /undo needs.
    ws = make_workspace({".koda/sessions/a.json": "{}", "sub/a.txt": "x"})
    (ws.root / "here").symlink_to(".")
    monkeypatch.setattr("koda.tools.edit.shutil.rmtree", lambda p: pytest.fail(f"would delete {p}"))
    assert fails(_editors(ws)["delete_path"], path=path)


def test_degenerate_edits_are_explained(make_workspace):
    ws = make_workspace({"a.py": "def total(items):\n    return sum(items)\n"})
    t = _editors(ws)
    assert "old is empty" in fails(t["edit_file"], path="a.py", old="", new="x")
    assert "old and new are the same" in fails(t["edit_file"], path="a.py", old="sum", new="sum")
    assert "2|     return sum(items)" in fails(t["edit_file"], path="a.py", old="return add(items)", new="    return sum(items)")       # made before: its own line is the nearest


# --- search and paging ---

def test_search_takes_a_file_and_a_regex(make_workspace):
    ws = make_workspace({"src/a.py": "def load_config(path):\n    return Path(path)\n", "src/b.py": "LOAD = 1\n"})
    search = {t.name: t for t in make_filesystem_tools(ws)}["search_text"]
    assert "src/a.py:1:def load_config(path):" in search.invoke({"query": "load_config", "path": "src/a.py"})
    assert "src/a.py:1:" in search.invoke({"query": r"def \w+\(path", "path": "src"})
    assert "src/a.py:2:" in search.invoke({"query": "Path(path)"})              # also a valid regex, still found as plain text
    assert "[hits 1-2 of 2]" in search.invoke({"query": "load"})                        # lower case ignores case
    assert "[hits 1-1 of 1]" in search.invoke({"query": "LOAD"})
    assert "nope" in fails(search, query="x", path="nope")


def test_search_follows_gitignore(make_workspace):
    import subprocess
    ws = make_workspace({".gitignore": "out/\n", "out/gen.py": "needle\n", "src/a.py": "needle\n", "new.py": "needle\n"})
    subprocess.run(["git", "init", "-q"], cwd=ws.root, check=True)
    assert [h.split(":")[0] for h in ws.search_text("needle").hits] == ["new.py", "src/a.py"]


def test_long_read_ends_with_the_real_length_and_next_offset(make_workspace):
    from koda.agent.calls import Calls, Gate, Limits, Output
    ws = make_workspace({"big.py": "\n".join(f"value_{i} = {i}  # {'x' * 60}" for i in range(1, 1501)) + "\n"})
    calls, seen, offset = Calls(make_filesystem_tools(ws), Gate(None), Limits(99), Output()), [], 1
    for _ in range(12):
        out = asyncio.run(calls.one({"name": "read_file", "args": {"path": "big.py", "offset": offset}, "id": "1"})).content
        seen += [int(n) for n in __import__("re").findall(r"^\s*(\d+)\| ", out, __import__("re").M)]
        if "To see more" not in out:
            break
        assert "of 1500 shown" in out
        offset = int(out.rsplit("offset=", 1)[1].split(")")[0].split()[0])
    assert seen == list(range(1, 1501))                    # nothing skipped, nothing read twice


# --- links, repositories inside the workspace, long lines ---

def test_deleting_a_link_leaves_what_it_points_to(make_workspace):
    ws = make_workspace({"releases/42/app.py": "x", "real.txt": "x"})
    (ws.root / "current").symlink_to("releases/42")
    (ws.root / "alias.txt").symlink_to("real.txt")
    t = _editors(ws)
    for name in ("current", "alias.txt"):
        assert "Deleted the link" in t["delete_path"].invoke({"path": name})
        assert not (ws.root / name).is_symlink()
    assert (ws.root / "releases/42/app.py").exists() and (ws.root / "real.txt").exists()
    assert t["delete_path"].invoke({"path": "releases/42/app.py"}).startswith("Deleted: ")


@pytest.mark.parametrize("path", ["sub/.git/config", ".GIT/config", "sub/.git"])
def test_no_repository_can_be_changed(make_workspace, path):
    ws = make_workspace({"sub/.git/config": "[core]\n", ".git/config": "[core]\n"})
    t = _editors(ws)
    for name, args in (("write_file", {"content": "x"}), ("delete_path", {})):
        assert "internals of the git repository" in fails(t[name], path=path, **args)


@pytest.mark.parametrize("glob, found", [
    ("*.ts", ["src/a.ts"]), ("*.{ts,tsx}", ["src/a.ts", "src/deep/b.tsx"]), ("*.ts, *.tsx", ["src/a.ts", "src/deep/b.tsx"]), ("**/*.py", ["src/deep/c.py", "top.py"]),
    ("src/**/*.ts*", ["src/a.ts", "src/deep/b.tsx"]), ("src/*.ts", ["src/a.ts"]), ("src/", ["src/a.ts", "src/deep/b.tsx", "src/deep/c.py"]), ("/src/a.ts", ["src/a.ts"]), ("*.rs", []), ("./top.py", ["top.py"]), ("보고서.*", ["보고서.md"]), (".github/*", [".github/w.yml"]),
])
def test_search_takes_globs_as_models_write_them(make_workspace, glob, found):
    names = ["src/a.ts", "src/deep/b.tsx", "src/deep/c.py", "top.py", ".github/w.yml", unicodedata.normalize("NFD", "보고서.md")]
    ws = make_workspace(dict.fromkeys(names, "needle\n"))
    assert [unicodedata.normalize("NFC", h.split(":")[0]) for h in ws.search_text("needle", glob=glob).hits] == found


def test_search_says_what_it_could_not_do(make_workspace):
    search = {t.name: t for t in make_filesystem_tools(make_workspace({"a.py": "x\n"}))}["search_text"]
    assert "In files that are not UTF-8" in search.invoke({"query": "예약"}) and "UTF-8" not in search.invoke({"query": "x"})
    assert "[0 hits]" in (out := search.invoke({"query": "foo(|bar("})) and ("parenthes" in out or "regex" in out)       # in the words of the program
    said = search.invoke({"query": "nothing\\|x", "glob": "*.py"})        # as grep writes it
    assert said.startswith("[0 hits]") and "'or' is written as |" in said and "'or'" not in search.invoke({"query": "nothing"})


def test_listing_shows_the_project_and_not_what_it_builds(make_workspace):
    ws = make_workspace({"package.json": "{}", "src/a.ts": "", "src/deep/er/b.ts": "", ".gitignore": ".next/\n", ".next/cache/1.js": "", "node_modules/x/i.js": ""})
    subprocess.run(["git", "init", "-q", str(ws.root)], check=True)
    look = {t.name: t for t in make_filesystem_tools(ws)}["list_files"]
    assert look.invoke({}).splitlines() == [".gitignore", "package.json", "src/a.ts", "src/deep/er/b.ts"]
    assert look.invoke({"max_depth": 1}).splitlines() == [".gitignore", "package.json", "src/a.ts"]
    assert look.invoke({"path": ".next"}) == ".next/cache/1.js" and look.invoke({"path": "src/deep", "max_depth": 1}) == "src/deep/er/b.ts"


def test_paths_as_people_and_models_write_them(tmp_path, monkeypatch, home):
    root = home / unicodedata.normalize("NFD", "작업")
    (root / "src").mkdir(parents=True)
    (root / "src/a.py").write_text("x = 1\n")
    ws = Workspace(root)
    composed = str(home / unicodedata.normalize("NFC", "작업") / "src/a.py")
    if os.path.exists(composed):        # a file system that does not tell the two apart
        assert ws.resolve(composed).read_text() == "x = 1\n"
    assert all(ws.resolve(path).read_text() == "x = 1\n" for path in (f"~/{root.name}/src/a.py", str(root / "src/a.py"), "src/a.py"))
    with pytest.raises(SandboxError):
        ws.resolve("~/elsewhere.py")
    read = {t.name: t for t in make_filesystem_tools(ws)}["read_file"]
    assert "is a folder" in fails(read, path="src")


def test_search_does_not_follow_a_link_out_of_the_workspace(tmp_path):
    from koda.workspace import Workspace
    (tmp_path / "outside.txt").write_text("needle\n")
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws/notes.txt").symlink_to("../outside.txt")
    (tmp_path / "ws/a.txt").write_text("needle\n")
    assert Workspace(tmp_path / "ws").search_text("needle").hits == ["a.txt:1:needle"]


def test_match_in_a_very_long_line_is_shown(make_workspace):
    ws = make_workspace({"c.json": "{" + '"k": 1, ' * 900 + '"session_timeout": 37}' + " " * 400})
    hit = ws.search_text("session_timeout").hits[0]
    assert '"session_timeout": 37' in hit and len(hit) < 340
    read = make_filesystem_tools(ws)[0].invoke({"path": "c.json"})
    assert "cut -c" in read and "7623 characters in all" in read


def test_list_says_when_files_lie_deeper(make_workspace):
    ws = make_workspace({"src/a/b/c/d/x.py": "1"})
    assert "Files further down: 1." in make_filesystem_tools(ws)[2].invoke({"path": "src"})


# --- text that is nearly UTF-8, UTF-16, odd line ends ---

def test_one_stray_byte_does_not_change_the_encoding(make_workspace):
    raw = "# 저작권 ".encode() + b"\xa9" + " 우리 회사\ndef 로그인():\n    return 1\n".encode()
    ws = make_workspace({})
    (ws.root / "auth.py").write_bytes(raw)
    assert ws.search_text("로그인").hits == ["auth.py:2:def 로그인():"]
    out = _editors(ws)["edit_file"].invoke({"path": "auth.py", "old": "return 1", "new": "return 2  # 고침"})
    assert out.startswith("Edited") and (ws.root / "auth.py").read_bytes() == raw.replace(b"return 1", "return 2  # 고침".encode())
    for other in ("안녕하세요 반갑습니다\n".encode("cp949"), "caf\xe9 25\xb0C\n".encode("latin-1")):
        (ws.root / "o.txt").write_bytes(other)
        _editors(ws)["patch_file"].invoke({"path": "o.txt", "start_line": 2, "end_line": 1, "replacement": "x", "expected_head": ""})
        assert (ws.root / "o.txt").read_bytes() == other + b"x\n"


def test_read_file_names_the_format_it_does_not_show(make_workspace):
    # The first column of such a CSV has a BOM in its name, and the page looks right.
    ws = make_workspace({"plain.csv": "id,name\n"})
    (ws.root / "excel.csv").write_bytes(b"\xef\xbb\xbfid,name\r\n")
    read = {t.name: t for t in make_filesystem_tools(ws)}["read_file"]
    assert read.invoke({"path": "excel.csv"}) == "(format: UTF-8(BOM)·CRLF)\n1| id,name" and read.invoke({"path": "plain.csv"}) == "1| id,name"


def test_stray_bytes_never_reach_a_request():
    from langchain_core.messages import ToolMessage

    from koda.agent.calls import Output
    out = Output().fit(ToolMessage("a\udca9b", tool_call_id="1", name="read_file"))
    assert out.content == "a\ufffdb" and out.content.encode()


@pytest.mark.parametrize("raw", ["﻿시간 = 1\r\n둘\r\n".encode("utf-16-le"), b"a,1\r\r\nb,2\r\r\n", b"one\r\ntwo\nthree\r\n"])
def test_unusual_files_keep_their_bytes(make_workspace, raw):
    ws = make_workspace({})
    (ws.root / "f.csv").write_bytes(raw)
    from koda.textfile import decode, encode
    text, fmt = decode(raw)
    assert encode(text, fmt) == raw
    _editors(ws)["patch_file"].invoke({"path": "f.csv", "start_line": len(text.splitlines()) + 1, "end_line": len(text.splitlines()), "replacement": "끝", "expected_head": ""})
    assert (ws.root / "f.csv").read_bytes().startswith(raw)


def test_edit_across_mixed_line_ends(make_workspace):
    ws = make_workspace({})
    (ws.root / "m.txt").write_bytes(b"one\r\ntwo\r\nthree\nfour\r\n")
    assert _editors(ws)["edit_file"].invoke({"path": "m.txt", "old": "one\ntwo", "new": "1\n2"}).startswith("Edited")
    assert (ws.root / "m.txt").read_bytes() == b"1\r\n2\r\nthree\nfour\r\n"


def test_listing_counts_deeper_files_in_one_scan(make_workspace, monkeypatch):
    from koda import workspace

    ws = make_workspace({"src/inner/x": "a"})
    visits = []

    def listing(base, timeout):
        visits.append(base)
        return [f"inner/{i}.txt" for i in range(10)]

    monkeypatch.setattr(workspace, "project_files", listing)
    look = make_filesystem_tools(ws)[2]
    out = look.invoke({"path": "src", "max_depth": 0})
    assert "Files further down: 10." in out and "src/inner/4.txt" in out and "5.txt" not in out
    assert visits == [ws.root / "src"]
