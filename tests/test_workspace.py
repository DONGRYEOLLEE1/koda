from __future__ import annotations

import subprocess

import pytest

from koda.files import list_project, project_files
from koda.workspace import SandboxError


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
