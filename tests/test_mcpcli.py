from __future__ import annotations

import json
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
    assert "성공 · 도구 1개" in said.out and "실패 · McpError" in said.out and "저장하지 않았습니다" in said.err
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
