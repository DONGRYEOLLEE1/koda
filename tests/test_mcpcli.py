from __future__ import annotations

import errno
import json
import os
import sys

import pytest

from koda.cli import main
from koda.mcpcli import spec_from_text


def test_spec_from_text_takes_what_documentation_gives():
    two = '{"mcpServers": {"exa": {"url": "https://x/mcp"}, "docs": {"command": "npx docs"}}}'
    assert spec_from_text('{"mcpServers": {"exa": {"url": "https://x/mcp"}}}') == ("exa", {"url": "https://x/mcp"})
    assert spec_from_text('{"exa": {"url": "https://x/mcp"}}', "mine") == ("mine", {"url": "https://x/mcp"})
    assert spec_from_text(two, "docs") == ("docs", {"command": "npx docs"})
    assert spec_from_text("https://mcp.exa.ai/mcp", "exa") == ("exa", {"url": "https://mcp.exa.ai/mcp"})
    assert spec_from_text("npx @playwright/mcp@latest", "pw") == ("pw", {"command": "npx @playwright/mcp@latest"})
    for text, name, why in ((two, "", "exa, docs"), (two, "other", "exa, docs"), ("{망가진", "", "line 1"), ('{"url": "https://x"}', "x", "mcpServers"),
                            ("https://x", "", "이름"), ("npx 'x", "x", "quotation")):
        with pytest.raises(ValueError, match=why):
            spec_from_text(text, name)


def _run(monkeypatch, home, argv):
    monkeypatch.setenv("HOME", str(home))
    return main(argv)


def test_add_list_remove_roundtrip(tmp_path, monkeypatch, capsys):
    home, ws = tmp_path / "home", tmp_path / "proj"
    ws.mkdir()
    assert _run(monkeypatch, home, ["mcp", "add", "exa", "--url", "https://mcp.exa.ai/mcp", "--timeout", "90",
                                    "--no-probe", "--workspace", str(ws)]) == 0
    saved = json.loads((home / ".koda" / "mcps" / "exa.json").read_text(encoding="utf-8"))
    assert saved == {"mcpServers": {"exa": {"url": "https://mcp.exa.ai/mcp", "startup_timeout": 90.0}}}

    assert _run(monkeypatch, home, ["mcp", "add", "hf", "--url", "https://huggingface.co/mcp",
                                    "--header", "Authorization: Bearer ${HF_TOKEN}",
                                    "--no-probe", "--workspace", str(ws)]) == 0
    hf = json.loads((home / ".koda" / "mcps" / "hf.json").read_text(encoding="utf-8"))
    assert hf["mcpServers"]["hf"]["headers"] == {"Authorization": "Bearer ${HF_TOKEN}"}

    assert _run(monkeypatch, home, ["mcp", "list", "--workspace", str(ws)]) == 0
    out = capsys.readouterr().out
    assert "exa" in out and "설정 오류" in out and "\n    환경변수 미설정: HF_TOKEN\n" in out

    assert _run(monkeypatch, home, ["mcp", "remove", "exa", "--workspace", str(ws)]) == 0
    assert not (home / ".koda" / "mcps" / "exa.json").exists()
    assert _run(monkeypatch, home, ["mcp", "remove", "exa", "--workspace", str(ws)]) == 1


def test_add_stdio_after_double_dash(tmp_path, monkeypatch, capsys):
    home, ws = tmp_path / "home", tmp_path / "proj"
    ws.mkdir()
    words = ["--no-probe", "--workspace", str(ws), "--", "node", "/path with blanks/dist/index.js", "--stdio"]
    assert _run(monkeypatch, home, ["mcp", "add", *words]) == 2 and "이름이 필요합니다" in capsys.readouterr().err         # a guess would put one server over another
    assert _run(monkeypatch, home, ["mcp", "add", "tickets", *words]) == 0
    saved = json.loads((home / ".koda" / "mcps" / "tickets.json").read_text(encoding="utf-8"))
    assert saved["mcpServers"]["tickets"] == {"command": "node", "args": ["/path with blanks/dist/index.js", "--stdio"]}


def test_a_server_is_tried_before_it_is_saved(tmp_path, home, capsys):
    server = "from mcp.server.fastmcp import FastMCP; app = FastMCP('t'); app.tool(name='ping')(lambda: 'pong'); app.run()"
    assert main(["mcp", "add", "good", "--workspace", str(tmp_path), "--", sys.executable, "-c", server]) == 0
    assert main(["mcp", "add", "bad", "--workspace", str(tmp_path), "--", sys.executable, "-c", "pass"]) == 1
    said = capsys.readouterr()
    assert "성공 · 도구 1개" in said.out and "실패 · 서버가 답하지 않고 끝났습니다" in said.out and "저장하지 않았습니다" in said.err
    assert [p.name for p in (home / ".koda" / "mcps").iterdir()] == ["good.json"]


def test_options_may_stand_in_front_of_mcp(tmp_path, monkeypatch):
    home = tmp_path / "home"
    assert _run(monkeypatch, home, ["--yolo", "--workspace", str(tmp_path), "mcp", "add", "fs", "--no-probe", "--", "npx", "-y", "pkg"]) == 0
    assert json.loads((home / ".koda" / "mcps" / "fs.json").read_text(encoding="utf-8"))["mcpServers"]["fs"] == {"command": "npx", "args": ["-y", "pkg"]}


def test_disable_scope_global_vs_here(tmp_path, monkeypatch):
    from koda.mcp import mcp_dirs, mcp_servers

    home = tmp_path / "home"
    ws1, ws2 = tmp_path / "p1", tmp_path / "p2"
    ws1.mkdir(); ws2.mkdir()
    _run(monkeypatch, home, ["mcp", "add", "pw", "--no-probe", "--workspace", str(ws1), "--", "npx", "pkg"])

    def enabled(ws):
        return {s.name: s.enabled for s in mcp_servers(mcp_dirs(ws))}["pw"]

    assert _run(monkeypatch, home, ["mcp", "disable", "pw", "--workspace", str(ws1)]) == 0
    assert enabled(ws1) is False and enabled(ws2) is False        # 전역 정의를 껐으니 어디서나 꺼짐

    assert _run(monkeypatch, home, ["mcp", "enable", "pw", "--workspace", str(ws1)]) == 0
    assert _run(monkeypatch, home, ["mcp", "disable", "pw", "--here", "--workspace", str(ws1)]) == 0
    assert enabled(ws1) is False and enabled(ws2) is True         # 이 워크스페이스만 꺼짐
    override = json.loads((ws1 / "mcps" / "pw.json").read_text(encoding="utf-8"))
    assert override == {"mcpServers": {"pw": {"enabled": False}}}  # 정의를 복사하지 않는다

    assert _run(monkeypatch, home, ["mcp", "disable", "없는서버", "--workspace", str(ws1)]) == 1


def test_a_server_that_is_only_off_here_is_removed_as_a_whole(tmp_path, home):
    from koda.mcp import mcp_dirs, mcp_servers
    folder, ws = home / ".koda" / "mcps", tmp_path / "ws"
    folder.mkdir(parents=True)
    ws.mkdir()
    (folder / "exa.json").write_text('{"mcpServers": {"exa": {"url": "https://exa.example"}}}')
    assert main(["mcp", "disable", "exa", "--here", "--workspace", str(ws)]) == 0 and [s.enabled for s in mcp_servers(mcp_dirs(ws))] == [False]
    assert main(["mcp", "remove", "exa", "--workspace", str(ws)]) == 0 and not mcp_servers(mcp_dirs(ws)) and not (folder / "exa.json").exists()


def test_a_file_with_a_slip_in_it_is_not_written_over(tmp_path, home, capsys):
    path = home / ".koda" / "mcps" / "exa.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"mcpServers": {"exa": {"url": "https://exa.example"},}}')
    assert main(["mcp", "add", "exa", "--url", "https://new.example", "--no-probe", "--workspace", str(tmp_path)]) == 1
    assert "line 1 column" in capsys.readouterr().err and "exa.example" in path.read_text()


@pytest.fixture
def mcp(tmp_path, home, capsys):
    """mcp("list") -> (exit code, what stands on the terminal). The workspace is tmp_path/ws."""
    (tmp_path / "ws").mkdir()

    def run(*argv):
        code = main(["mcp", *argv[:1], "--workspace", str(tmp_path / "ws"), *argv[1:]])
        said = capsys.readouterr()
        return code, said.out + said.err
    return run


def _put(path, servers, **more):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers, **more}))
    return path


def test_a_switch_leaves_the_definition_where_it_stands(mcp, tmp_path):
    file = _put(tmp_path / "ws/mcps/all.json", {"db": {"command": "db", "args": ["-v"]}, "web": {"url": "http://web"}})
    assert mcp("disable", "db", "--here")[0] == 0 and [p.name for p in file.parent.iterdir()] == ["all.json"]
    assert json.loads(file.read_text())["mcpServers"] == {"db": {"command": "db", "args": ["-v"], "enabled": False}, "web": {"url": "http://web"}}


def test_a_server_that_koda_cannot_use_can_be_switched_off(mcp, home):
    _put(home / ".koda/mcps/a.json", {"a": {"command": ["npx", "-y", "a"]}, "b": {"url": "http://b", "headers": [], "enabled": 1}})
    assert "형식 오류" in mcp("list")[1] and mcp("disable", "a")[0] == 0
    said = mcp("list")[1]
    assert "형식 오류" not in said and "꺼짐" in said.splitlines()[0] and "켜짐" in said.splitlines()[1]


@pytest.mark.parametrize("nonsense", ["5", "null", "[]", '{"mcpServers": 5}', "{"])
def test_a_file_that_holds_something_else_is_not_written_over(mcp, home, tmp_path, nonsense):
    _put(home / ".koda/mcps/a.json", {"a": {"command": "a"}})
    file = _put(tmp_path / "ws/mcps/a.json", {})
    file.write_text(nonsense)
    code, said = mcp("disable", "a", "--here")
    assert code == 1 and said.startswith("설정 파일을 읽지 못해 바꾸지 않았습니다: ") and said.endswith(f" ({file})\n") and file.read_text() == nonsense


def test_a_server_is_changed_in_the_file_that_has_it(mcp, home):
    file = _put(home / ".koda/mcps/servers.json", {"a": {"command": "old"}, "b": {"command": "b"}})
    assert mcp("add", "a", "--no-probe", "--", "new")[0] == 0 and [p.name for p in file.parent.iterdir()] == ["servers.json"]
    assert mcp("disable", "a")[0] == 0 and json.loads(file.read_text())["mcpServers"]["a"] == {"command": "new", "args": [], "enabled": False}


def test_what_else_a_file_has_stays_when_its_last_server_goes(mcp, home):
    file = _put(home / ".koda/mcps/app.json", {"a": {"command": "a"}}, level=0)
    beside = _put(home / ".koda/mcps/a.json", {"a": {"command": "older"}})          # which would count now
    assert mcp("remove", "a")[0] == 0 and json.loads(file.read_text()) == {"mcpServers": {}, "level": 0} and not beside.exists()
    assert "등록된 MCP 서버가 없습니다" in mcp("list")[1]


def test_settings_are_written_whole_or_not_at_all(mcp, home, monkeypatch):
    from koda import mcpconfig as M

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")
    file = _put(home / ".koda/mcps/servers.json", {"a": {"command": "a"}, "b": {"command": "b"}})
    before = file.read_text()
    monkeypatch.setattr(M, "write_atomic", full)
    assert mcp("disable", "a") == (1, "저장 실패: 디스크가 가득 참\n") and file.read_text() == before


def test_a_file_that_is_closed_stays_as_it_is_and_one_in_a_closed_folder_can_be_changed(mcp, home):
    file = _put(home / ".koda/mcps/servers.json", {"a": {"command": "a"}})
    file.chmod(0o400)
    assert mcp("disable", "a") == (1, f"저장 실패: 권한 없음 ({file})\n")
    file.chmod(0o600)
    file.parent.chmod(0o500)
    try:
        assert mcp("disable", "a")[0] == 0 and json.loads(file.read_text())["mcpServers"]["a"]["enabled"] is False
    finally:
        file.parent.chmod(0o700)


def test_a_path_with_a_byte_that_is_no_utf8_can_be_kept(mcp, home):
    path = os.fsdecode(b"/srv/B\xfccher/server")
    assert mcp("add", "books", "--no-probe", "--", path)[0] == 0
    assert json.loads((home / ".koda/mcps/books.json").read_text(encoding="utf-8"))["mcpServers"]["books"]["command"] == path and "books" in mcp("list")[1]


@pytest.mark.parametrize("spec, why", [
    ("npx x", "{…} 꼴"), ({"command": ["npx"]}, 'command 의 값은 "…" 꼴'), ({"command": "x", "args": "-y"}, 'args 의 값은 ["…"] 꼴'), ({"command": "x", "env": ["A=1"]}, "env 의 값"),
    ({"url": "http://x", "type": ["http"]}, "type 의 값"), ({"command": "x", "enabled": "false"}, "enabled 의 값"), ({"command": "x", "startup_timeout": "30"}, "startup_timeout 의 값은 30 꼴"),
    ({"comand": "npx"}, "시작할 명령(command)도 접속할 주소(url)도 없습니다")])
def test_a_definition_that_cannot_work_is_named_and_can_go(mcp, home, spec, why):
    _put(home / ".koda/mcps/servers.json", {"bad": spec, "good": {"command": "echo", "env": None}})
    code, said = mcp("list")
    assert code == 0 and why in said and "good" in said and said.count("설정 오류") == 1
    assert mcp("remove", "bad")[0] == 0 and "설정 오류" not in mcp("list")[1]


@pytest.mark.parametrize("seconds", ["0", "-2", "inf", "nan"])
def test_an_invalid_timeout_is_not_saved_even_when_the_probe_is_skipped(mcp, home, seconds):
    code, text = mcp("add", "x", "--timeout", seconds, "--no-probe", "--", "echo")
    assert code == 2 and "startup_timeout" in text and not (home / ".koda/mcps/x.json").exists()


def test_a_snippet_of_the_wrong_shape_is_not_saved(mcp, home):
    assert mcp("add", "--json", '{"x": {"command": "a", "args": 5}}', "--no-probe") == (2, '추가하지 않았습니다: args 의 값은 ["…"] 꼴이어야 합니다\n')
    assert mcp("add", "x", "--no-probe", "--env", "TOKEN", "--", "a")[0] == 2 and mcp("add", "x", "--json", "{")[1].startswith("추가하지 않았습니다: JSON 이 아닙니다")
    assert mcp("add", "--json", '{"x": {"command": "a", "env": null}}', "--no-probe", "--env", "A=1")[0] == 0 and not (home / ".koda/mcps/x.json").read_text().count("null")


def test_who_looks_for_a_server_hears_of_the_files_that_cannot_be_read(mcp, home):
    _put(home / ".koda/mcps/a.json", {}).write_text('{"mcpServers": {"a": {"command": "a"},}}')
    code, said = mcp("remove", "a")
    assert code == 1 and said.startswith("등록되지 않은 서버입니다: a\n  a.json: 형식 오류: ")


def test_a_program_that_ends_at_once_is_quoted(mcp, home):
    code, said = mcp("add", "x", "--", sys.executable, "-c", "import sys; sys.exit('TOKEN is not set')")
    assert code == 1 and "실패 · 서버가 답하지 않고 끝났습니다\n" in said and "mcp-add.log):\n  TOKEN is not set\n" in said


def test_what_a_program_has_said_is_quoted_without_keys_and_cut(monkeypatch, tmp_path):
    from koda.mcp import last_words
    monkeypatch.setenv("SHOP_KEY", "Zm9vYmFy-c2VjcmV0")
    (tmp_path / "log").write_text("x" * 99_000 + "\n\nconnecting to https://a.example/s/Zm9vYmFy-c2VjcmV0/mcp with Zm9vYmFy-c2VjcmV0\n")
    first, second = last_words({"args": ["https://a.example/s/${SHOP_KEY}/mcp"]}, tmp_path / "log")
    assert len(first) == 301 and second == "connecting to https://a.example/… with ${SHOP_KEY}"


def test_an_address_without_its_beginning_is_named(mcp):
    code, said = mcp("add", "web", "--url", "example.com/mcp")
    assert code == 2 and said == '추가하지 않았습니다: url 의 값은 "https://…" 꼴이어야 합니다\n'


def test_a_server_is_tried_although_the_folder_of_koda_is_closed(mcp, home):
    (home / ".koda").mkdir()
    (home / ".koda").chmod(0)
    try:
        code, said = mcp("add", "x", "--scope", "project", "--", sys.executable, "-c", "")
    finally:
        (home / ".koda").chmod(0o700)
    assert code == 1 and "실패 · 서버가 답하지 않고 끝났습니다\n" in said


def test_a_program_with_a_blank_in_its_path_is_one_program(tmp_path):
    from koda.mcp import filled
    program = tmp_path / "My Tools" / "server"
    program.parent.mkdir()
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    assert filled({"command": str(program)}, {})["command"] == str(program) and filled({"command": "npx -y pkg"}, {})["args"] == ["-y", "pkg"]
    assert filled({"command": "sh"}, {}).keys() == filled({"command": "not-installed"}, {}).keys()          # or the consent to it would end with another PATH
