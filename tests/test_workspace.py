from __future__ import annotations

import os
import shutil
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
    assert ws.resolve("top.txt").read_text() == "hi\n"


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


@pytest.fixture(params=["rg", "git"])
def program(request, monkeypatch):
    """The search with each of the programs that can do it, as far as this machine has them."""
    if not (found := shutil.which(request.param)):
        pytest.skip(f"no {request.param} here")
    monkeypatch.setattr("koda.workspace.shutil.which", lambda name: found if name == request.param else None)


@pytest.mark.parametrize("query, lines", [("items[0]", [1]), ("arr[i+1]", [2]), ("user?.name", [3]), ("$state.count", [4]), ("Error: {e}", [5]), ("x{2}", [6]), (r"^b = \w+\[", [2]), ("open(", [7]), ("예약", [8])])
def test_a_query_is_found_as_it_stands_and_as_a_regular_expression(make_workspace, program, query, lines):
    ws = make_workspace({"a.py": 'a = items[0]\nb = arr[i+1]\nc = user?.name\nd = $state.count\nexit(f"Error: {e}")\nxx\nopen(path)\n예약 취소\n'})
    assert [int(h.split(":")[1]) for h in ws.search_text(query).hits] == lines


def test_search_looks_at_what_belongs_to_the_project(tmp_path, program):
    own = [".github/ci.yml", "app/[id]/page.tsx", "nested/n.txt", "src/a.py"]
    for name in (*own, "node_modules/x/i.js", "out/gen.py", "a.log"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("needle\n")
    (tmp_path / ".gitignore").write_text("out/\n*.log\n")
    for folder in (tmp_path, tmp_path / "nested"):
        subprocess.run(["git", "init", "-q", str(folder)], check=True)
    files = lambda *where: [h.split(":")[0] for h in Workspace(tmp_path).search_text("needle", *where).hits]
    assert files() == own and files("app/[id]", "*.tsx") == files(".", "app/**/*.tsx") == ["app/[id]/page.tsx"]
    assert files("out") == ["out/gen.py"] and files("a.log") == ["a.log"] and files("node_modules/x") == ["node_modules/x/i.js"]          # somebody has asked for these
    (tmp_path / ".gitignore").write_text("*\n")          # a home folder that is a repository
    assert [h.split(":")[0] for h in Workspace(tmp_path / "src").search_text("needle").hits] == ["a.py"]


def test_a_search_ends(make_workspace, monkeypatch, tmp_path_factory):
    ws = make_workspace({"a.txt": "x\n" * 50})
    monkeypatch.setattr("koda.workspace._MOST_HITS", 10)
    found = ws.search_text("x")
    assert len(found.hits) == 10 and not found.whole
    slow = tmp_path_factory.mktemp("bin") / "rg"
    slow.write_text("#!/bin/sh\nexec sleep 60\n")
    slow.chmod(0o755)
    monkeypatch.setattr("koda.workspace.shutil.which", lambda name: str(slow))
    monkeypatch.setattr("koda.workspace._SEARCH_S", 0.2)
    start = time.monotonic()
    assert not ws.search_text("x").whole and time.monotonic() - start < 10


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
    assert "d1/d2/c.txt" not in shallow and "d1/d2/c.txt" in ws.list_files(".")


def test_list_files_ignores_heavy_dirs(make_workspace):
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
    # As in an archive made on a Mac. Its own disks take both ways of writing it for one name, others do not.
    apart = unicodedata.normalize("NFD", "보고서.md")
    (tmp_path / apart).write_text("x")
    found = Workspace(tmp_path).resolve("보고서.md")
    assert found.read_text() == "x" and len(list(tmp_path.iterdir())) == 1
