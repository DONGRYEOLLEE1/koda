from __future__ import annotations

import os
import subprocess
import time
import unicodedata
from pathlib import Path

import pytest

from koda.tools import DANGEROUS_TOOLS, SAFE_TOOLS, make_all_tools, make_editor_tools
from koda.tools.filesystem import make_filesystem_tools
from koda.tools.shell import make_shell_tools
from koda.workspace import SandboxError, Workspace


def test_tool_names_are_namespaced(make_workspace):
    names = {t.name for t in make_all_tools(make_workspace({"a.txt": "x"}))}
    assert names == {
        "read_file", "search_text", "list_files",
        "run_command", "job",
        "write_file", "edit_file", "multi_edit", "patch_file",
        "create_dir", "delete_path",
    }
    # 승인 게이트 대상: 셸 + 편집 도구
    assert DANGEROUS_TOOLS == {
        "run_command", "write_file", "edit_file", "multi_edit", "patch_file",
        "create_dir", "delete_path", "undo",
    }


def test_screen_tools_are_safe_and_not_dangerous():
    # The screen tools only read the workspace and write under .koda/renders/, so they pass the approval gate.
    assert {"parse_screen", "render_page", "screen_diff"} <= SAFE_TOOLS
    assert not {"parse_screen", "render_page", "screen_diff"} & DANGEROUS_TOOLS


def test_read_and_search_tools(make_workspace):
    tools = {t.name: t for t in make_filesystem_tools(make_workspace({"x.txt": "hello\n"}))}
    assert tools["read_file"].invoke({"path": "x.txt"}) == "1| hello"   # 줄번호 부여
    out = tools["search_text"].invoke({"query": "hello", "path": "."})
    assert "x.txt:1:hello" in out and "총 1 히트" in out


def test_search_text_caps_hits(make_workspace):
    src = "\n".join("match here" for _ in range(50)) + "\n"
    tools = {t.name: t for t in make_filesystem_tools(make_workspace({"m.txt": src}))}
    out = tools["search_text"].invoke({"query": "match", "max_hits": 10})
    assert out.count("m.txt:") == 10                  # max_hits 만큼만 표시
    assert "총 50 히트" in out and "40 히트 생략" in out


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
    assert "총 20줄 중 5–7" in out                                 # 더 있음 안내


def test_read_file_hard_cap_notes_more(make_workspace):
    src = "\n".join(f"L{i}" for i in range(1, 501)) + "\n"         # 500줄
    tools = {t.name: t for t in make_filesystem_tools(make_workspace({"huge.py": src}))}
    out = tools["read_file"].invoke({"path": "huge.py"})
    assert "1| L1" in out
    assert "401| L401" not in out                                 # 400줄 hard cap
    assert "offset=401" in out                                    # 이어 읽기 안내


def test_read_file_rejects_binary(make_workspace):
    ws = make_workspace({})
    (ws.root / "bin.dat").write_bytes(b"PK\x03\x04\x00\x00binary")
    tools = {t.name: t for t in make_filesystem_tools(ws)}
    assert "바이너리" in tools["read_file"].invoke({"path": "bin.dat"})


def test_list_files_tool_and_truncation(make_workspace):
    files = {f"f{i}.txt": "x" for i in range(5)}
    tools = {t.name: t for t in make_filesystem_tools(make_workspace(files))}
    out = tools["list_files"].invoke({"path": "."})
    assert "f0.txt" in out and "f4.txt" in out
    assert "5개 중 2개 표시" in tools["list_files"].invoke({"path": ".", "max_entries": 2})


def test_read_tool_sandbox_escape_blocked(make_workspace):
    # 샌드박스 위반은 실행되지 않고, 에이전트가 경로를 고칠 수 있게 오류 메시지로 반환된다
    tools = {t.name: t for t in make_filesystem_tools(make_workspace({"a.txt": "x"}))}
    out = tools["read_file"].invoke({"path": "../../etc/passwd"})
    assert "오류" in out and "워크스페이스 밖" in out


def test_read_missing_file_single_candidate_returns_content(make_workspace):
    # 파일명 오질의(agent.py ↔ agents.py) + 유일 후보 → 그 파일 내용까지 한 번에 반환한다(재탐색에서 빈 응답으로 죽는 것을 막는다).
    tools = {t.name: t for t in make_filesystem_tools(make_workspace({"agents.py": "REAL_CODE"}))}
    out = tools["read_file"].invoke({"path": "agent.py"})
    assert "없다" in out and "agents.py" in out and "REAL_CODE" in out


def test_run_command_tool_executes(make_workspace):
    tools = {t.name: t for t in make_shell_tools(make_workspace())}
    out = tools["run_command"].invoke({"command": "echo hi"})
    assert "exit_code=0" in out and "hi" in out


def test_run_command_prefers_workspace_venv(make_workspace):
    # 워크스페이스에 자체 .venv 가 있으면 그 bin 이 PATH 최우선 — 부모(koda) 환경에서 테스트가 돌아 거짓 성공 증거를 만드는 것을 방지한다.
    ws = make_workspace({})
    shim = ws.root / ".venv" / "bin" / "python"
    shim.parent.mkdir(parents=True)
    shim.write_text("#!/bin/sh\necho FROM_WORKSPACE_VENV\n", encoding="utf-8")
    shim.chmod(0o755)
    tools = {t.name: t for t in make_shell_tools(ws)}
    out = tools["run_command"].invoke({"command": "python --version"})
    assert "FROM_WORKSPACE_VENV" in out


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
    out = {t.name: t for t in make_shell_tools(ws)}["run_command"].invoke({"command": "seq 1 20000"})
    assert "\n10000\n" in out
    cut = Output(ArtifactStore(ws.root, "r")).fit(ToolMessage(content=out, tool_call_id="1", name="run_command")).content
    assert cut.startswith("exit_code=0\n1\n2\n3\n") and "\n20000\n" in cut
    assert "생략" in cut and "read_artifact('001-run_command'" in cut and len(cut) < 13_000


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
    out = tools["edit_file"].invoke({"path": "a.py", "old": "v", "new": "w"})
    assert "실패" in out                                    # 2회 일치 → 거부
    assert (ws.root / "a.py").read_text(encoding="utf-8") == "v\nv\n"


def test_editor_delete_and_sandbox(make_workspace):
    ws = make_workspace({"gone.txt": "x"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    tools["delete_path"].invoke({"path": "gone.txt"})
    assert not (ws.root / "gone.txt").exists()
    with pytest.raises(SandboxError):
        tools["write_file"].invoke({"path": "../evil.txt", "content": "x"})


@pytest.fixture
def temp(tmp_path_factory, monkeypatch):
    """/tmp as the commands of a sandbox see it, which koda itself finds elsewhere."""
    folder = tmp_path_factory.mktemp("temp")
    monkeypatch.setattr("koda.tools.sandbox._temp_folders", lambda: [("/tmp", str(folder))])
    return folder


def test_helper_scripts_may_lie_in_the_temp_folder(make_workspace, temp):
    # Commands can write there anyway. Refused, a model writes the whole script a second time, as a command.
    ws = make_workspace({"check.py": "in the project"})
    t = {x.name: x for x in [*make_filesystem_tools(ws), *make_editor_tools(ws)]}
    assert t["write_file"].invoke({"path": "/tmp/new/check.py", "content": "one\n"}).startswith("생성함: /tmp/new/check.py")
    assert t["edit_file"].invoke({"path": "/tmp/new/check.py", "old": "one", "new": "two"}).startswith("수정함")
    assert "two" in t["read_file"].invoke({"path": "/tmp/new/check.py"}) and (temp / "new/check.py").read_text() == "two\n"
    assert t["read_file"].invoke({"path": "/tmp/check.py"}) == "오류: 파일이 없음: /tmp/check.py"       # and not a word of the one in the project


@pytest.mark.parametrize("path", ["/tmp", "/tmp/", "/tmp/../etc/passwd", "/tmp/link/x", "/etc/passwd", "/tmpfile", "../x", "/tmp/project/.koda/sessions/a.json", "/tmp/clone/.git/config"])
def test_the_way_out_of_the_temp_folder_is_closed(temp, tmp_path, path):
    (temp / "project").mkdir()
    (temp / "link").symlink_to(tmp_path)
    with pytest.raises((SandboxError, PermissionError)):
        _editors(Workspace(temp / "project"))["write_file"].invoke({"path": path, "content": "x"})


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
    assert "replace_all 3회" in out


def test_edit_no_match_suggests_line(make_workspace):
    ws = make_workspace({"a.py": "def hello():\n    return 1\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    out = tools["edit_file"].invoke({"path": "a.py", "old": "def helo():", "new": "x"})
    assert "실패" in out and "비슷한 줄" in out                  # 근접 후보 안내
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
    out = tools["multi_edit"].invoke({"path": "a.py", "edits": [
        {"old": "x = 1", "new": "x = 10"}, {"old": "NOPE", "new": "z"}]})
    assert "실패" in out and "롤백" in out
    assert (ws.root / "a.py").read_text(encoding="utf-8") == "x = 1\ny = 2\n"  # 전부 롤백


def _diff_body(out: str) -> str:
    return out.split("\n", 1)[1] if "\n" in out else ""


def test_edit_success_emits_mixed_hunk(make_workspace):
    # 교체 → unified 훅에 -/+ 둘 다, 요약에 +1/-1
    ws = make_workspace({"a.py": "x = 1\ny = 2\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    out = tools["edit_file"].invoke({"path": "a.py", "old": "x = 1", "new": "x = 10"})
    assert out.startswith("수정함: a.py") and "+1/-1" in out
    body = _diff_body(out)
    assert body.startswith("@@") and "-x = 1" in body and "+x = 10" in body


def test_patch_insert_is_add_only(make_workspace):
    # 삽입 → +줄만, -줄 없음(순수 추가)
    ws = make_workspace({"a.py": "a\nb\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    out = tools["patch_file"].invoke({"path": "a.py", "start_line": 2, "end_line": 1, "replacement": "NEW", "expected_head": "b"})
    assert "+1/-0" in out
    body = _diff_body(out)
    assert "+NEW" in body and not any(ln.startswith("-") for ln in body.splitlines())


def test_patch_delete_is_remove_only(make_workspace):
    # 삭제 → -줄만, +줄 없음(순수 삭제)
    ws = make_workspace({"a.py": "a\nb\nc\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    out = tools["patch_file"].invoke({"path": "a.py", "start_line": 2, "end_line": 2, "replacement": "", "expected_head": "b"})
    assert "+0/-1" in out
    body = _diff_body(out)
    assert "-b" in body and not any(ln.startswith("+") for ln in body.splitlines())


def test_multi_edit_emits_hunk(make_workspace):
    ws = make_workspace({"a.py": "x = 1\ny = 2\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    out = tools["multi_edit"].invoke({"path": "a.py", "edits": [{"old": "x = 1", "new": "x = 10"}]})
    assert _diff_body(out).startswith("@@") and "+x = 10" in out


def test_large_edit_counts_accurate_despite_truncation(make_workspace):
    # 40줄 초과 대형 편집: diff 본문은 절단돼도 요약 +N/-M 은 절단 전 전체 기준이라 정확해야 한다.
    before = "\n".join(f"old{i}" for i in range(100)) + "\n"
    after = "\n".join(f"new{i}" for i in range(100)) + "\n"
    ws = make_workspace({"big.py": before})
    tools = {t.name: t for t in make_editor_tools(ws)}
    out = tools["edit_file"].invoke({"path": "big.py", "old": before, "new": after})
    assert "+100/-100" in out          # 절단돼도 수치는 정확(방향 뒤집힘·과소집계 없음)
    assert "줄 더" in out               # 본문은 실제로 절단됨


@pytest.mark.parametrize("platform, tools, warned, guard", [
    ("linux", {}, True, "없음"), ("linux", {"bwrap"}, False, "bubblewrap"), ("darwin", {"sandbox-exec"}, False, "sandbox-exec"),
])
def test_a_missing_sandbox_is_a_warning_only_where_one_can_be_installed(monkeypatch, tmp_path, capsys, platform, tools, warned, guard):
    from koda.tools import sandbox
    monkeypatch.setattr(sandbox, "_no_sandbox_warned", False)
    monkeypatch.setattr(sandbox.sys, "platform", platform)
    monkeypatch.setattr(sandbox, "_has_bwrap", lambda: "bwrap" in tools)
    monkeypatch.setattr(sandbox, "_has_seatbelt", lambda: "sandbox-exec" in tools)
    for _ in range(2):
        sandbox._bwrap_prefix(Workspace(tmp_path))
    assert capsys.readouterr().err.count("bubblewrap") == int(warned) and guard in sandbox.guard()


def test_bwrap_prefix_disabled_paths(monkeypatch, tmp_path):
    # 미설치/BH_SANDBOX=off 면 빈 접두 — 기존 실행 경로와 동일(비활성 smoke)
    import shutil as _shutil

    from koda.tools import shell
    from koda.workspace import Workspace

    ws = Workspace(tmp_path)
    monkeypatch.setattr(_shutil, "which", lambda name: None)
    assert shell._bwrap_prefix(ws) == []

    monkeypatch.setattr(_shutil, "which", lambda name: "/usr/bin/bwrap")
    monkeypatch.setenv("BH_SANDBOX", "off")
    assert shell._bwrap_prefix(ws) == []


def test_bwrap_prefix_shape_when_available(monkeypatch, tmp_path):
    import shutil as _shutil

    from koda.tools import shell
    from koda.workspace import Workspace

    ws = Workspace(tmp_path)
    monkeypatch.delenv("BH_SANDBOX", raising=False)
    monkeypatch.setattr(_shutil, "which", lambda name: "/usr/bin/bwrap")
    monkeypatch.setattr("koda.tools.sandbox._bwrap_refuses", lambda *apart: "")
    prefix = shell._bwrap_prefix(ws)
    assert prefix[0] == "bwrap" and prefix[-1] == "--"
    assert "--ro-bind" in prefix                       # 루트 read-only
    ws_idx = prefix.index("--bind")
    assert prefix[ws_idx + 1] == str(tmp_path)          # 워크스페이스만 쓰기 바인드


def test_workspace_below_tmp_has_its_place_in_the_tmp_of_the_sandbox(tmp_path, monkeypatch):
    # bwrap would have to make the folder itself, and cannot where that /tmp is read-only.
    from types import SimpleNamespace

    from koda.tools import sandbox
    monkeypatch.setattr(sandbox, "_has_bwrap", lambda: True)
    monkeypatch.setattr(sandbox, "_shared_tmp", lambda: str(tmp_path))
    prefix = sandbox._bwrap_prefix(SimpleNamespace(root=Path("/tmp/clone/koda")), writable=False)
    assert (tmp_path / "clone/koda").is_dir() and prefix.index("/tmp") < prefix.index("/tmp/clone/koda", prefix.index("/tmp"))


def test_run_command_reports_failure_through_pipe(make_workspace):
    # `pytest … | tail` 꼴에서 exit_code 가 tail 의 0 으로 덮이면 실패가 성공으로 보고된다 (pipefail).
    from koda.tools.shell import make_shell_tools
    run = make_shell_tools(make_workspace())[0]
    out = run.invoke({"command": "sh -c 'exit 3' | tail -1"})
    assert out.startswith("exit_code=3")
    assert run.invoke({"command": "true | tail -1"}).startswith("exit_code=0")


def test_head_does_not_end_a_line_that_reads(make_workspace):
    ws = make_workspace({"long.log": "x\n" * 200_000})
    run = make_shell_tools(ws)[0]
    out = run.invoke({"command": "cat long.log | head -1 && echo next"})
    assert out.startswith("exit_code=0") and "next" in out
    out = run.invoke({"command": "yes | head -1 && echo next"})
    assert out.startswith("exit_code=141") and "next" not in out and "실행되지 않았다" in out


def test_readonly_command_reports_failure_through_pipe(make_workspace):
    from koda.tools.readonly_shell import make_readonly_shell_tools
    run = make_readonly_shell_tools(make_workspace())[0]
    assert run.invoke({"command": "sh -c 'exit 3' | cat"}).startswith("exit_code=3")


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
    out = _editors(ws)["edit_file"].invoke({"path": "kr.ini", "old": "서버", "new": "서버 🚀"})
    assert out.startswith("실패") and "cp949" in out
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
        assert t[name].invoke({"path": "env.sample", **args}).startswith("실패"), name
    assert "가린 표시" in t["edit_file"].invoke({"path": "env.sample", "old": key, "new": "KEY=1"})         # copied exactly, and still not in the file
    # Moving such a line into a new file would lose the value for good.
    for line in (key, client):
        assert "셸 명령으로" in t["write_file"].invoke({"path": "new.conf", "content": line})
    assert (ws.root / "env.sample").read_text() == secret and not (ws.root / "new.conf").exists()
    assert t["patch_file"].invoke({"path": "env.sample", "start_line": 3, "end_line": 3, "replacement": "", "expected_head": client}).startswith("패치함")      # taking the line out needs no value
    # The plain word is the user's own, also next to a secret: a log filter may print it.
    for path, old in (("log.py", "x = 1"), ("env.sample", "port = 1")):
        assert t["edit_file"].invoke({"path": path, "old": old, "new": 'print({"password": "[REDACTED]"})'}).startswith("수정함")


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
            assert "표시이지 파일의 실제 내용이 아니다" in t[tool].invoke({"path": name, **args}), (name, tool)
        assert "표시라" in t["edit_file"].invoke({"path": name, "old": second, "new": "x"}) and (ws.root / name).read_bytes() == before
        assert t["write_file"].invoke({"path": "moved.txt", "content": second}).startswith("실패")
        assert t["patch_file"].invoke({"path": name, "start_line": 2, "end_line": 2, "replacement": "new", "expected_head": second}).startswith("패치함")
    ws.root.joinpath("doc.md").write_text("a \ufffd b\n")
    assert t["edit_file"].invoke({"path": "doc.md", "old": "a \ufffd", "new": "c \ufffd"}).startswith("수정함")       # it is really in this file


def test_git_directory_and_root_cannot_be_changed(make_workspace):
    ws = make_workspace({".git/config": "[core]\n", "a.txt": "x"})
    t = _editors(ws)
    for name, args in (("delete_path", {"path": ".git"}), ("delete_path", {"path": "."}), ("write_file", {"path": ".git/config", "content": ""})):
        with pytest.raises(PermissionError):
            t[name].invoke(args)
    assert (ws.root / ".git/config").read_text() == "[core]\n" and (ws.root / "a.txt").exists()


@pytest.mark.parametrize("path", [".koda", ".KODA/", "sub/../.koda", "here/.koda", ".koda/sessions"])
def test_kodas_own_folder_cannot_be_deleted(make_workspace, monkeypatch, path):
    # It holds the sessions and everything /undo needs.
    ws = make_workspace({".koda/sessions/a.json": "{}", "sub/a.txt": "x"})
    (ws.root / "here").symlink_to(".")
    monkeypatch.setattr("koda.tools.edit.shutil.rmtree", lambda p: pytest.fail(f"would delete {p}"))
    with pytest.raises((PermissionError, SandboxError)):
        _editors(ws)["delete_path"].invoke({"path": path})


def test_degenerate_edits_are_explained(make_workspace):
    ws = make_workspace({"a.py": "def total(items):\n    return sum(items)\n"})
    t = _editors(ws)
    assert "비어 있다" in t["edit_file"].invoke({"path": "a.py", "old": "", "new": "x"})
    assert "같다" in t["edit_file"].invoke({"path": "a.py", "old": "sum", "new": "sum"})
    assert "이미" in t["edit_file"].invoke({"path": "a.py", "old": "return add(items)", "new": "    return sum(items)"})


# --- search and paging ---

def test_search_takes_a_file_and_a_regex(make_workspace):
    ws = make_workspace({"src/a.py": "def load_config(path):\n    return Path(path)\n", "src/b.py": "LOAD = 1\n"})
    search = {t.name: t for t in make_filesystem_tools(ws)}["search_text"]
    assert "src/a.py:1:def load_config(path):" in search.invoke({"query": "load_config", "path": "src/a.py"})
    assert "src/a.py:1:" in search.invoke({"query": r"def \w+\(path", "path": "src"})
    assert "src/a.py:2:" in search.invoke({"query": "Path(path)"})              # also a valid regex, still found as plain text
    assert "총 2 히트" in search.invoke({"query": "load"})                        # lower case ignores case
    assert "총 1 히트" in search.invoke({"query": "LOAD"})
    assert search.invoke({"query": "x", "path": "nope"}).startswith("오류")


def test_search_follows_gitignore(make_workspace):
    import subprocess
    ws = make_workspace({".gitignore": "out/\n", "out/gen.py": "needle\n", "src/a.py": "needle\n", "new.py": "needle\n"})
    subprocess.run(["git", "init", "-q"], cwd=ws.root, check=True)
    assert [h.split(":")[0] for h in ws.search_text("needle").hits] == ["new.py", "src/a.py"]


def test_long_read_ends_with_the_real_length_and_next_offset(make_workspace):
    from langchain_core.messages import ToolMessage

    from koda.agent.calls import Output
    ws = make_workspace({"big.py": "\n".join(f"value_{i} = {i}  # {'x' * 60}" for i in range(1, 1501)) + "\n"})
    read = {t.name: t for t in make_filesystem_tools(ws)}["read_file"]
    output, seen, offset = Output(), [], 1
    for _ in range(12):
        out = output.fit(ToolMessage(content=read.invoke({"path": "big.py", "offset": offset}), tool_call_id="1", name="read_file")).content
        seen += [int(n) for n in __import__("re").findall(r"^\s*(\d+)\| ", out, __import__("re").M)]
        if "더 보려면" not in out:
            break
        assert "총 1500줄" in out
        offset = int(out.rsplit("offset=", 1)[1].split(")")[0].split()[0])
    assert seen == list(range(1, 1501))                    # nothing skipped, nothing read twice


# --- links, repositories inside the workspace, long lines ---

def test_deleting_a_link_leaves_what_it_points_to(make_workspace):
    ws = make_workspace({"releases/42/app.py": "x", "real.txt": "x"})
    (ws.root / "current").symlink_to("releases/42")
    (ws.root / "alias.txt").symlink_to("real.txt")
    t = _editors(ws)
    for name in ("current", "alias.txt"):
        assert "링크" in t["delete_path"].invoke({"path": name})
        assert not (ws.root / name).is_symlink()
    assert (ws.root / "releases/42/app.py").exists() and (ws.root / "real.txt").exists()
    assert t["delete_path"].invoke({"path": "releases/42/app.py"}).startswith("삭제함")


@pytest.mark.parametrize("path", ["sub/.git/config", ".GIT/config", "sub/.git"])
def test_no_repository_can_be_changed(make_workspace, path):
    ws = make_workspace({"sub/.git/config": "[core]\n", ".git/config": "[core]\n"})
    t = _editors(ws)
    for name, args in (("write_file", {"content": "x"}), ("delete_path", {})):
        with pytest.raises(PermissionError):
            t[name].invoke({"path": path, **args})


@pytest.mark.parametrize("glob, found", [
    ("*.ts", ["src/a.ts"]), ("*.{ts,tsx}", ["src/a.ts", "src/deep/b.tsx"]), ("*.ts, *.tsx", ["src/a.ts", "src/deep/b.tsx"]), ("**/*.py", ["src/deep/c.py", "top.py"]),
    ("src/**/*.ts*", ["src/a.ts", "src/deep/b.tsx"]), ("src/*.py", ["src/deep/c.py"]), ("src/", ["src/a.ts", "src/deep/b.tsx", "src/deep/c.py"]), ("/src/a.ts", ["src/a.ts"]), ("*.rs", []), ("./top.py", ["top.py"]), ("보고서.*", ["보고서.md"]), (".github/*", [".github/w.yml"]),
])
def test_search_takes_globs_as_models_write_them(make_workspace, glob, found):
    names = ["src/a.ts", "src/deep/b.tsx", "src/deep/c.py", "top.py", ".github/w.yml", unicodedata.normalize("NFD", "보고서.md")]
    ws = make_workspace(dict.fromkeys(names, "needle\n"))
    assert [unicodedata.normalize("NFC", h.split(":")[0]) for h in ws.search_text("needle", glob=glob).hits] == found


def test_search_says_what_it_did_not_look_at(make_workspace, monkeypatch):
    monkeypatch.setattr("koda.workspace._SEARCH_MAX_BYTES", 100)
    search = {t.name: t for t in make_filesystem_tools(make_workspace({"a.py": "x\n", "big.json": "needle" * 100}))}["search_text"]
    assert "찾아볼 파일이 하나도 없었다" in search.invoke({"query": "x", "glob": "*.rs"})
    assert "찾아보지 않은 파일 1개: big.json" in search.invoke({"query": "needle"}) and "찾아보지" not in search.invoke({"query": "x", "glob": "*.py"})
    assert "[1-1/총 1 히트]" in search.invoke({"query": "needle", "path": "big.json"})        # asked for by name
    assert "a.py:1:x" in search.invoke({"query": "nothing\\|x"})        # as grep writes it


def test_listing_shows_the_project_and_not_what_it_builds(make_workspace):
    ws = make_workspace({"package.json": "{}", "src/a.ts": "", "src/deep/er/b.ts": "", ".gitignore": ".next/\n", ".next/cache/1.js": "", "node_modules/x/i.js": ""})
    subprocess.run(["git", "init", "-q", str(ws.root)], check=True)
    look = {t.name: t for t in make_filesystem_tools(ws)}["list_files"]
    assert look.invoke({}).splitlines() == [".gitignore", "package.json", "src/a.ts", "src/deep/er/b.ts"]
    assert look.invoke({"max_depth": 1}).splitlines() == [".gitignore", "package.json", "src/a.ts"]
    assert look.invoke({"path": ".next"}) == ".next/cache/1.js" and look.invoke({"path": "src/deep", "max_depth": 1}) == "src/deep/er/b.ts"


def test_search_ends(make_workspace, monkeypatch):
    ws = make_workspace({"one.json": ",".join('{"user":"u%d"}' % i for i in range(60_000)), "evil.txt": "a" * 5000 + "!\n", "z.py": "needle a!\n"})
    start = time.monotonic()
    assert ws.search_text("user.*login")[1:3] == (3, True) and time.monotonic() - start < 3       # the time for this grows with the square of the length
    assert ws.search_text("(a|aa)+$|needle") [0] == ["z.py:1:needle a!"] and not ws.search_text("(a|aa)+$").whole
    assert time.monotonic() - start < 8


def test_paths_as_people_and_models_write_them(tmp_path, monkeypatch, home):
    root = home / unicodedata.normalize("NFD", "작업")
    (root / "src").mkdir(parents=True)
    (root / "src/a.py").write_text("x = 1\n")
    ws = Workspace(root)
    composed = str(home / unicodedata.normalize("NFC", "작업") / "src/a.py")
    if os.path.exists(composed):        # a file system that does not tell the two apart
        assert ws.read_file(composed) == "x = 1\n"
    assert ws.read_file(f"~/{root.name}/src/a.py") == ws.read_file(str(root / "src/a.py")) == ws.read_file("src/a.py") == "x = 1\n"
    with pytest.raises(SandboxError):
        ws.resolve("~/elsewhere.py")
    read = {t.name: t for t in make_filesystem_tools(ws)}["read_file"]
    assert "폴더다" in read.invoke({"path": "src"})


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
    assert "cut -c" in read and "자다" in read


def test_list_says_when_files_lie_deeper(make_workspace):
    ws = make_workspace({"src/a/b/c/d/x.py": "1"})
    assert "더 아래에 1개" in make_filesystem_tools(ws)[2].invoke({"path": "src"})


# --- text that is nearly UTF-8, UTF-16, odd line ends ---

def test_one_stray_byte_does_not_change_the_encoding(make_workspace):
    raw = "# 저작권 ".encode() + b"\xa9" + " 우리 회사\ndef 로그인():\n    return 1\n".encode()
    ws = make_workspace({})
    (ws.root / "auth.py").write_bytes(raw)
    assert ws.search_text("로그인").hits == ["auth.py:2:def 로그인():"]
    out = _editors(ws)["edit_file"].invoke({"path": "auth.py", "old": "return 1", "new": "return 2  # 고침"})
    assert out.startswith("수정함") and (ws.root / "auth.py").read_bytes() == raw.replace(b"return 1", "return 2  # 고침".encode())
    for other in ("안녕하세요 반갑습니다\n".encode("cp949"), "caf\xe9 25\xb0C\n".encode("latin-1")):
        (ws.root / "o.txt").write_bytes(other)
        _editors(ws)["patch_file"].invoke({"path": "o.txt", "start_line": 2, "end_line": 1, "replacement": "x", "expected_head": ""})
        assert (ws.root / "o.txt").read_bytes() == other + b"x\n"


def test_model_hears_that_an_unusual_format_is_kept(make_workspace):
    # Told nothing, a model looked at the bytes of such a file nine times and patched it with a script of its own.
    ws = make_workspace({"plain.py": "x = 1\n"})
    (ws.root / "win.py").write_bytes("# 환불\r\nx = 1\r\ny = 1\r\n".encode("cp949"))
    t = {x.name: x for x in [*make_filesystem_tools(ws), *make_editor_tools(ws)]}
    told, first, *_ = t["read_file"].invoke({"path": "win.py"}).splitlines()
    assert "CP949·CRLF" in told and first == "1| # 환불"
    for name, args in (("edit_file", {"old": "x = 1", "new": "x = 2"}), ("multi_edit", {"edits": [{"old": "x = 2", "new": "x = 3"}]}),
                       ("patch_file", {"start_line": 2, "end_line": 2, "replacement": "x = 4", "expected_head": "x = 3"}), ("write_file", {"content": "# 환불\nx = 5\n"})):
        assert t[name].invoke({"path": "win.py", **args}).splitlines()[0].endswith("형식 유지(CP949·CRLF)")
    assert (ws.root / "win.py").read_bytes() == "# 환불\r\nx = 5\r\n".encode("cp949")
    assert "koda:" not in t["read_file"].invoke({"path": "plain.py"}) and "형식" not in t["edit_file"].invoke({"path": "plain.py", "old": "1", "new": "2"})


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
    assert _editors(ws)["edit_file"].invoke({"path": "m.txt", "old": "one\ntwo", "new": "1\n2"}).startswith("수정함")
    assert (ws.root / "m.txt").read_bytes() == b"1\r\n2\r\nthree\nfour\r\n"
