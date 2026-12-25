from __future__ import annotations

import codecs
import os
import subprocess
import time
import unicodedata

import pytest

from koda.files import list_project, project_files
from koda.workspace import SandboxError, Workspace


def test_resolve_inside_root_ok(make_workspace):
    ws = make_workspace({"a/b.txt": "x"})
    assert ws.resolve("a/b.txt").is_file()


def test_resolve_escape_blocked(make_workspace):
    ws = make_workspace()
    with pytest.raises(SandboxError):
        ws.resolve("../../etc/passwd")


def test_list_and_read(make_workspace):
    ws = make_workspace({"pkg/m.py": "print(1)\n", "top.txt": "hi\n"})
    files = ws.list_files()
    assert "pkg/m.py" in files and "top.txt" in files
    assert ws.read_file("top.txt") == "hi\n"


def test_search_text(make_workspace):
    ws = make_workspace({"a.py": "alpha\nbeta\n", "b.py": "gamma\n"})
    assert "a.py:2:beta" in ws.search_text("beta").hits


def test_files_behind_a_link_are_not_the_projects(tmp_path):
    # git goes on naming what it tracks in a folder that is a link by now.
    root = tmp_path / "ws"
    (root / "conf").mkdir(parents=True)
    (root / "conf/x.json").write_text("{}")
    for args in (("init", "-q"), ("add", "-A")):
        subprocess.run(["git", *args], cwd=root, check=True)
    (root / "conf").rename(tmp_path / "elsewhere")
    (root / "conf").symlink_to(tmp_path / "elsewhere")
    assert set(project_files(root)) == {"conf"}


def test_ignored_folder_is_one_entry_of_the_listing(tmp_path):
    # A folder that holds nothing but ignored files is not ignored itself, and one that is must not be named file by file.
    for name in ("node_modules/x/i.js", "node_modules/y/i.js", "out/a/b", "logs/a.log", "logs/b.log", "src/__pycache__/a.pyc", "src/a.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")
    (tmp_path / ".gitignore").write_text("node_modules/\nout\n*.log\n__pycache__/\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    found = list_project(tmp_path)
    assert set(found.files) == {".gitignore", "src/a.py"}
    assert found.left_out == {"node_modules/", "out/", "logs/a.log", "logs/b.log", "src/__pycache__/"}


def test_folders_without_files_are_named(tmp_path):
    for name in ("tmp/deep", "logs/x", "src/none", "a/b/c", "node_modules/m", "nested/none", "nested/out/none"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "src/a.py").write_text("x")
    (tmp_path / "nested/.gitignore").write_text("out/\n")
    assert list_project(tmp_path).empty == {"tmp/deep/", "logs/x/", "src/none/", "a/b/c/", "nested/none/", "nested/out/none/"}
    (tmp_path / ".gitignore").write_text("tmp/\nlogs/*\n")
    for folder in (tmp_path, tmp_path / "nested"):
        subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
    found = list_project(tmp_path)
    assert found.empty == {"src/none/", "a/b/c/", "nested/none/"} and set(found.files) == {".gitignore", "src/a.py", "nested/.gitignore"}


_MONITOR = "[core]\n\tfsmonitor = {program}\n"
_FETCH = '[core]\n\trepositoryformatversion = 1\n\tsshCommand = {program}\n[extensions]\n\tpartialClone = origin\n[remote "origin"]\n\turl = ssh://example.invalid/x\n\tpromisor = true\n'


@pytest.mark.parametrize("config", [_MONITOR, _FETCH], ids=["monitor", "fetch"])
def test_search_starts_no_program_that_a_repository_names(make_workspace, tmp_path_factory, config):
    # An unpacked archive can bring a repository, and nobody is asked about a search.
    ws, outside = make_workspace({"third/x.c": "int x;\n"}), tmp_path_factory.mktemp("outside")
    for args in (("init", "-q"), ("add", "-A"), ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x")):
        subprocess.run(["git", *args], cwd=ws.root / "third", check=True)
    if config == _FETCH:        # an object is missing, and git would ask for it
        tree = subprocess.run(["git", "rev-parse", "HEAD^{tree}"], cwd=ws.root / "third", capture_output=True, text=True).stdout.strip()
        (ws.root / "third/.git/objects" / tree[:2] / tree[2:]).rename(outside / "tree")
    (outside / "program").write_text(f"#!/bin/sh\necho started > '{outside}/started'\n")
    (outside / "program").chmod(0o755)
    with open(ws.root / "third/.git/config", "a") as f:
        f.write(config.format(program=outside / "program"))
    assert ws.search_text("int x").hits == ["third/x.c:1:int x;"] and not (outside / "started").exists()


def test_ignore_rules_hold_in_a_repository_of_another_user(tmp_path, monkeypatch):
    # As in a container that has the project mounted. git has a switch of its own to play this.
    (tmp_path / ".gitignore").write_text("*.sqlite\n")
    (tmp_path / "dev.sqlite").write_text("rows\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    if not subprocess.run(["git", "status"], cwd=tmp_path, capture_output=True).returncode:
        pytest.skip("this git does not ask whose repository it is")
    found = list_project(tmp_path)
    assert set(found.files) == {".gitignore"} and found.left_out == {"dev.sqlite"}


def test_ignored_build_output_inside_packages_does_not_bring_the_packages_in(tmp_path):
    # An ignore pattern such as dist/ also matches inside node_modules, which .gitignore does not name.
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name in ("server.py", *(f"node_modules/pkg{i}/index.js" for i in range(5)), "node_modules/pkg3/dist/a.js", "venv/lib/x.py", "venv/lib/__pycache__/x.pyc"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")
    (tmp_path / ".gitignore").write_text("dist/\n__pycache__/\n")
    assert set(project_files(tmp_path)) == {".gitignore", "server.py"}


@pytest.mark.parametrize("query, hits", [("Error: {e}", ["a.py:2"]), ("${i}", ["a.py:3"]), ("x{2}", ["a.py:4"]), (r"count\{", ["a.py:5"]), (r"\p{Lu}rr", ["a.py:1", "a.py:2"])])
def test_braces_in_a_query_are_no_fuzzy_match(make_workspace, query, hits):
    ws = make_workspace({"a.py": 'log("Error: code 0")\nexit(f"Error: {e}")\n`row-${i}`\nxx\ncount{s}\n'})
    assert [":".join(h.split(":")[:2]) for h in ws.search_text(query).hits] == hits


def test_search_of_one_large_file_keeps_to_the_time_and_to_the_lines(make_workspace, monkeypatch):
    import koda.workspace as W
    monkeypatch.setattr(W, "_SEARCH_MAX_BYTES", 2000)
    ws = make_workspace({"log.txt": "".join(f"{i} 서버\n" for i in range(3000)) + "x" * 5000 + " needle\nlast needle"})
    assert [h.split(":")[1] for h in ws.search_text("needle", "log.txt").hits] == ["3001", "3002"] and ws.search_text("2999 서버", "log.txt").hits == ["log.txt:3000:2999 서버"]
    monkeypatch.setattr(W, "_SEARCH_S", 0.5)
    monkeypatch.setattr(W, "_LINE_S", 0.2)
    (ws.root / "slow.csv").write_text(("a," * 40 + "b\n") * 200)
    start = time.monotonic()
    assert not ws.search_text("^(.*?,)+(.*?,)+(.*?,)+P", "slow.csv").whole and time.monotonic() - start < 3


@pytest.mark.parametrize("raw", [
    codecs.BOM_UTF16_LE + ("행 1\r\n" * 400 + "지점 needle\r\n").encode("utf-16-le"),     # what PowerShell writes for >
    ("row\n" * 20_000 + "카트\n지점 needle\n").encode("cp949"),            # Korean that begins late. The bytes of 카트 are valid UTF-8 too
    ("이름 값\n" + "row\n" * 20_000 + "카트\n지점 needle").encode("cp949"),
    b"\xff\n" + ("row\n" * 20_000 + "지점 needle\n").encode(),           # one stray byte
    codecs.BOM_UTF8 + ("\r".join(f"{i}%" for i in range(900)) + "\n지점 needle\n").encode(),         # a progress bar
], ids=["utf-16", "cp949 behind ascii", "cp949", "stray byte", "progress bar"])
def test_a_large_file_has_the_lines_that_read_file_shows(make_workspace, monkeypatch, raw):
    import koda.workspace as W
    monkeypatch.setattr(W, "_SEARCH_MAX_BYTES", 2000)
    ws = make_workspace()
    (ws.root / "x.log").write_bytes(raw)
    lines = ws.read_file("x.log").splitlines()
    assert ws.search_text("^지점", "x.log").hits == [f"x.log:{lines.index('지점 needle') + 1}:지점 needle"]
    assert len(ws.search_text("카트", "x.log").hits) == lines.count("카트")


def test_korean_text_in_one_long_line_can_be_searched(make_workspace, monkeypatch):
    import koda.workspace as W
    monkeypatch.setattr(W, "_SEARCH_MAX_BYTES", 2000)
    ws = make_workspace()
    for shift in range(4):          # wherever the cuts fall, also in the middle of a letter
        (ws.root / "x.json").write_bytes((" " * shift + "가나다 라마바 " * 400 + "끝").encode("cp949"))
        assert ws.search_text("라마바", "x.json").hits and ws.search_text("끝", "x.json").hits[0].startswith("x.json:1:")


def test_a_pipe_does_not_hold_up_a_search(make_workspace):
    ws = make_workspace({"a.txt": "needle\n"})
    os.mkfifo(ws.root / "pipe")
    assert ws.search_text("needle").hits == ["a.txt:1:needle"]


def test_listing_gives_up_in_time(tmp_path):
    (tmp_path / "a").mkdir()
    with pytest.raises(TimeoutError):
        list_project(tmp_path, seconds=-1)
    assert project_files(tmp_path) == {}


def test_list_files_max_depth(make_workspace):
    ws = make_workspace({"a.txt": "1", "d1/b.txt": "2", "d1/d2/c.txt": "3"})
    shallow = ws.list_files(".", max_depth=1)
    assert "a.txt" in shallow and "d1/b.txt" in shallow
    assert "d1/d2/c.txt" not in shallow          # 깊이 상한으로 제외
    assert "d1/d2/c.txt" in ws.list_files(".")   # 무제한이면 포함


def test_list_files_ignores_heavy_dirs(make_workspace):
    # .venv/.git/__pycache__ 등은 나열에서 제외돼야 한다 (컨텍스트 폭증 방지)
    ws = make_workspace({
        "src/main.py": "x",
        ".venv/lib/pkg.py": "y",
        "__pycache__/main.pyc": "z",
        ".git/config": "g",
    })
    files = ws.list_files()
    assert "src/main.py" in files
    assert not any(f.startswith((".venv", "__pycache__", ".git")) for f in files)


def test_a_name_that_a_mac_has_taken_apart_is_found(tmp_path):
    # As in an archive made on a Mac. Its own disks take both ways of writing 보고서 for one name, others do not.
    apart = unicodedata.normalize("NFD", "보고서.md")
    (tmp_path / apart).write_text("x")
    found = Workspace(tmp_path).resolve("보고서.md")
    assert found.read_text() == "x" and len(list(tmp_path.iterdir())) == 1
