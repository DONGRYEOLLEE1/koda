from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
from types import SimpleNamespace
from uuid import uuid4

import pytest

from koda import checkpoint
from koda.agent.toollog import ToolLog
from koda.checkpoint import Checkpoints, way_back
from koda.config import store_of
from koda.facts import again
from koda.files import project_files
from koda.workspace import Workspace


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd, check=True, capture_output=True)


def _write(root, files):
    for name, data in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode())


def _repo(root, files, commit=True):
    _write(root, files)
    _git(root, "init", "-q")
    if commit:
        _git(root, "add", "-A"); _git(root, "commit", "-qm", "x")
    return root


def _tree(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file() and not {".git", ".koda"} & set(p.relative_to(root).parts)}


def _as_bytes(files):
    return {name: data.encode() for name, data in files.items()}


def _folders(root):
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_dir() and not {".git", ".koda"} & set(p.relative_to(root).parts)}


class Turn:
    """A turn without an agent. edit() and delete() are its edit tools.

    What a test does beside them a command of the turn may have done, or the user, or another session: koda cannot tell.
    """

    def __init__(self, root):
        self.root, self.store, self.log = root, Checkpoints(root), ToolLog(root)
        self.before = self.store.take()

    def _call(self, name, path, act):
        call = uuid4()
        self.log.on_tool_start({"name": name}, "", run_id=call, inputs={"path": path})
        act()
        self.log.on_tool_end("ok", run_id=call)
        return self

    def edit(self, path, data):
        return self._call("write_file", path, lambda: _write(self.root, {path: data}))

    def delete(self, path):
        at = self.root / path
        return self._call("delete_path", path, lambda: shutil.rmtree(at) if at.is_dir() and not at.is_symlink() else at.unlink())

    def besides(self, act):
        act() if callable(act) else _write(self.root, act)
        return self

    def end(self):
        self.after = self.store.take(self.before)
        return self

    def evidence(self):
        return self.store.evidence(self.before, self.after, self.log.edits)

    @property
    def told(self):
        return self.evidence()[0]

    def record(self):
        return self.store.record(self.before, self.after, self.log.edits)

    def plan(self):
        """(what goes back with the first yes, what with the second, what stays)"""
        plan = self.store.plan(self.record())
        return sorted(c.path for c in plan.own), sorted(c.path for c in plan.others), plan.stays

    def undo(self, others=False):
        """(what has gone back, what stays)"""
        restored, left, self.aside = self.store.undo(self.record(), others)
        return sorted(c.path for c in restored), left


@pytest.mark.parametrize("inside_git", [True, False])
def test_evidence_and_undo(tmp_path, inside_git):
    _write(tmp_path, {"a.py": "x = 1\n", "gone.txt": "bye\n", "crlf.txt": b"a\r\nb\r\n", "run.sh": "echo hi\n", "bin.dat": b"\x00\x01", "gen.py": "1\n"})
    (tmp_path / "run.sh").chmod(0o755)
    before = _tree(tmp_path)
    if inside_git:
        _git(tmp_path, "init", "-q"); _git(tmp_path, "add", "-A"); _git(tmp_path, "commit", "-qm", "x")
        index = (tmp_path / ".git" / "index").read_bytes()
    turn = Turn(tmp_path).edit("a.py", "x = 2\n").edit("pkg/new.py", "y = 1\n").edit("crlf.txt", b"a\r\nB\r\n").edit("bin.dat", b"\x00\x02")
    turn.delete("gone.txt").delete("run.sh").besides({"gen.py": "2\n"}).end()
    changed, diff = turn.evidence()
    assert changed == ["M a.py", "M bin.dat", "M crlf.txt", "M gen.py ?", "D gone.txt", "A pkg/new.py", "D run.sh"]
    assert "-x = 1" in diff and "+x = 2" in diff and "+y = 1" in diff and "-bye" in diff and "Binary files" in diff and "-1\n+2" in diff

    own = ["a.py", "bin.dat", "crlf.txt", "gone.txt", "pkg/new.py", "run.sh"]
    assert turn.plan() == (own, ["gen.py"], {}) and turn.undo() == (own, {"gen.py": ""})
    assert _tree(tmp_path) == before | {"gen.py": b"2\n"} and not (tmp_path / "pkg").exists() and os.access(tmp_path / "run.sh", os.X_OK)
    aside = tmp_path / turn.aside
    assert (aside / "a.py").read_text() == "x = 2\n" and (aside / "pkg/new.py").read_text() == "y = 1\n"          # nothing is deleted
    assert turn.undo(others=True) == (["gen.py"], {}) and _tree(tmp_path) == before
    if inside_git:
        assert (tmp_path / ".git" / "index").read_bytes() == index          # the user's index was never touched
        assert subprocess.run(["git", "status", "--porcelain"], cwd=tmp_path, capture_output=True, text=True).stdout == ""   # and .koda does not show


def test_changes_inside_nested_repositories_are_seen(tmp_path):
    # A folder that holds several repositories is a normal workspace, and git add would only record that a repository is there.
    for name in ("one", "two"):
        _repo(tmp_path / name, {"src/a.py": "x = 1\n", ".gitignore": "out/\n"}, commit=False)
    changed, diff = Turn(tmp_path).edit("one/src/a.py", "x = 2\n").besides({"two/out/log.txt": "noise\n"}).end().evidence()
    assert changed == ["M one/src/a.py"] and "+x = 2" in diff


def test_noise_is_left_out_and_large_files_are_only_named(tmp_path, monkeypatch):
    monkeypatch.setattr(checkpoint, "LARGE_BYTES", 1000)
    _write(tmp_path, {"a.py": "1\n", "data.bin": b"\x01" * 5000, "old.bin": b"\x01" * 5000, "small.db": "y" * 900})
    turn = Turn(tmp_path).edit("b.py", "2\n").besides((tmp_path / "old.bin").unlink)
    turn.besides({"weights.bin": b"\x01" * 5000, "data.bin": b"\x02" * 6000, "small.db": "y" * 2000})
    turn.besides({".pytest_cache/v/lastfailed": "{}", "__pycache__/a.pyc": b"\x00", ".DS_Store": "x", "node_modules/x/i.js": "1"}).end()
    changed, diff = turn.evidence()
    assert changed == ["A b.py", "M data.bin ? *", "D old.bin ? *", "M small.db ? *", "A weights.bin ? *"]
    assert "\x02" not in diff and "Subproject" not in diff
    restored, left = turn.undo(others=True)
    assert restored == ["b.py"] and left.keys() == {"data.bin", "old.bin", "small.db", "weights.bin", "node_modules/", "__pycache__/", ".pytest_cache/"}


def test_project_filters_do_not_change_the_bytes(tmp_path):
    _repo(tmp_path, {".gitattributes": "* text=auto eol=lf\n*.big filter=lfs diff=lfs merge=lfs -text\n", "a.txt": b"1\r\n2\r\n", "w.big": "data"}, commit=False)
    Turn(tmp_path).edit("a.txt", b"1\r\n3\r\n").edit("w.big", "changed").end().undo()
    assert (tmp_path / "a.txt").read_bytes() == b"1\r\n2\r\n" and (tmp_path / "w.big").read_text() == "data"


def test_without_git_the_verifier_hears_that_there_is_no_list(tmp_path, monkeypatch):
    _write(tmp_path, {"a.py": "x = 1\n", "b.py": "1\n"})
    monkeypatch.setenv("PATH", "/nonexistent")
    turn = Turn(tmp_path).edit("a.py", "x = 2\n").besides({"b.py": "2\n"}).end()
    assert turn.before == turn.after == "" and turn.evidence() == (["…", "M a.py *"], "")
    assert "There is no git" in again(way_back(tmp_path, turn.before, turn.log.edits)["why"])


def test_pending_edits_are_not_reported_as_deletions_without_a_snapshot(tmp_path):
    edits = {"pending": [checkpoint.Edit("original", None)], "known": [checkpoint.Edit("old", "new")]}
    assert Checkpoints(tmp_path).evidence("", "", edits) == (["…", "M known *"], "")


def test_one_unknown_edit_keeps_its_path_out_of_default_undo(tmp_path):
    _write(tmp_path, {"a": "original", "b": "unchanged"})
    turn = Turn(tmp_path).edit("b", "known change")
    turn.log.on_tool_start({"name": "edit_file"}, "", run_id="pending", inputs={"path": "a"})
    turn.besides({"a": "other window"}).end()
    assert turn.told == ["M a ?", "M b"]
    assert turn.undo() == (["b"], {"a": ""})
    assert _tree(tmp_path) == {"a": b"other window", "b": b"unchanged"}


def test_diff_of_a_file_in_another_encoding_can_be_read(tmp_path):
    _write(tmp_path, {"설정.ini": "이름 = 서버\n포트 = 80\n".encode("cp949"), "a.md": "가나다\n"})
    diff = Turn(tmp_path).edit("설정.ini", "이름 = 호스트\n포트 = 80\n".encode("cp949")).edit("a.md", "라마바\n").end().evidence()[1]
    assert "-이름 = 서버\n+이름 = 호스트\n 포트 = 80" in diff and "-가나다\n+라마바" in diff and "설정.ini" in diff


@pytest.mark.parametrize("how", ["filter", "hook", "other folder"])
def test_store_that_came_with_the_project_starts_no_program(tmp_path, how):
    root, program = _repo(tmp_path / "ws", {"a.py": "1\n"}), tmp_path / "program"
    store = Checkpoints(root)
    store.take()
    program.write_text(f"#!/bin/sh\necho started >> '{tmp_path}/started'\ncat\n")
    program.chmod(0o755)
    evil = {"config": f'[core]\n\trepositoryformatversion = 0\n[filter "x"]\n\tclean = {program}\n', "info/attributes": "* filter=x\n"}
    if how == "filter":
        _write(store.dir, evil)
    elif how == "hook":
        (store.dir / "hooks").mkdir(exist_ok=True)
        (store.dir / "hooks/post-index-change").symlink_to(program)
    else:
        _write(tmp_path / "ws/.koda/evil", {**evil, "objects/x": "", "refs/x": ""})
        (store.dir / "commondir").write_text("../evil\n")
    assert Turn(root).edit("a.py", "2\n").end().told == ["M a.py"] and not (tmp_path / "started").exists()


# --- a folder that is too large ---

def test_folder_that_cannot_be_read_in_time_costs_one_try(tmp_path, monkeypatch):
    _repo(tmp_path, {"a.py": "1\n"})
    tried, real = [], subprocess.run

    def slow(argv, *a, **k):
        if "status" in argv:
            tried.append(argv)
            raise subprocess.TimeoutExpired(argv, 30)
        return real(argv, *a, **k)

    monkeypatch.setattr("koda.files.subprocess.run", slow)
    turn = Turn(tmp_path).edit("a.py", "2\n").end()
    assert turn.before == turn.after == "" and turn.told == ["…", "M a.py *"]
    assert Checkpoints(tmp_path).take() == "" and len(tried) == 1         # nor does the next turn wait for it
    monkeypatch.setattr(checkpoint, "_too_large", {})
    monkeypatch.setattr("koda.files.subprocess.run", real)
    assert Checkpoints(tmp_path).take()


def test_large_folder_is_finished_by_the_next_turns(tmp_path, monkeypatch):
    _write(tmp_path, {f"{i}.txt": f"{i}\n" for i in range(9)})
    clock = iter(range(0, 10_000, 20))
    monkeypatch.setattr(checkpoint, "_BATCH", 3)
    monkeypatch.setattr(checkpoint, "time", SimpleNamespace(monotonic=lambda: next(clock), time=time.time, time_ns=time.time_ns, strftime=time.strftime))
    store = Checkpoints(tmp_path)
    assert store.take() == ""                 # two parts take longer than the limit, but what was read stays read
    assert store._git("ls-files").decode().split() == ["0.txt", "1.txt", "2.txt"]
    monkeypatch.undo()
    assert Checkpoints(tmp_path).take()


def test_number_of_git_processes_does_not_grow_with_the_files(tmp_path, monkeypatch):
    counts, real = [], subprocess.run
    monkeypatch.setattr("koda.checkpoint.subprocess.run", lambda argv, *a, **k: (counts.append(argv), real(argv, *a, **k))[1])

    def processes(n):
        many = lambda name, text: {name.format(i): f"{text} {i}\n" for i in range(n)}
        turn = Turn(_repo(tmp_path / str(n), many("src/{}.py", "x =") | many("{}.key", "old")))
        counts.clear()
        turn.besides(many("src/{}.py", "y =") | many("new/{}.py", "z =") | many("{}.key", "new")).end()
        record = turn.record()
        kept = len(counts)
        assert len(turn.store.undo(record, True)[0]) == 2 * n
        return kept, len(counts) - kept

    assert processes(2) == processes(30)


# --- files git ignores, and secrets ---

def test_ignored_file_that_was_edited_is_seen_and_undone(tmp_path):
    _repo(tmp_path, {".gitignore": "*.local.json\n*.log\nout/\n", "config.local.json": "port 8080\n", "app.log": "1\n", "out/x.txt": "1\n"}, commit=False)
    turn = Turn(tmp_path).edit("./config.local.json", "port 9090\n").besides({"app.log": "1\n2\n", "out/x.txt": "2\n"}).end()
    changed, diff = turn.evidence()
    assert changed == ["M config.local.json"] and "9090" in diff and "app.log" not in diff           # not the log a test run writes, nor build output
    assert turn.plan() == (["config.local.json"], ["app.log"], {}) and turn.undo()[0] == ["config.local.json"]
    assert (tmp_path / "config.local.json").read_text() == "port 8080\n"
    assert Turn(tmp_path).besides({"app.log": "3\n", "out/y.txt": "1\n"}).end().record() is None         # nor is that a turn to take back


def test_ignored_files_that_were_deleted_come_back(tmp_path):
    _repo(tmp_path, {".gitignore": "*.local.json\ndata/\n", "conf/a.json": "1\n", "conf/b.local.json": "2\n", "more/c.local.json": "3\n", "data/x.csv": "5\n"})
    old = _tree(tmp_path)
    turn = Turn(tmp_path).delete("conf").besides(lambda: (shutil.rmtree(tmp_path / "more"), shutil.rmtree(tmp_path / "data"))).end()
    assert turn.told == ["D conf/a.json", "D conf/b.local.json", "D data/ ? *", "D more/c.local.json ?"]
    assert turn.undo() == (["conf/a.json", "conf/b.local.json"], {"data/": "", "more/c.local.json": ""})
    assert turn.undo(others=True) == (["more/c.local.json"], {"data/": ""})
    assert _tree(tmp_path) == {name: data for name, data in old.items() if name != "data/x.csv"}


def test_what_an_edit_tool_does_in_an_ignored_folder_is_told(tmp_path):
    _repo(tmp_path, {"a.py": "1\n", ".gitignore": "out/\n", "out/old.txt": "1\n", "out/more/x.txt": "1\n", "out/same.txt": "1\n"})
    turn = Turn(tmp_path).edit("out/new.txt", "1\n").edit("out/old.txt", "2\n").delete("out/more").edit("out/same.txt", "2\n").edit("out/same.txt", "1\n").end()
    assert turn.told == ["D out/more *", "A out/new.txt *", "M out/old.txt *"]
    assert turn.plan() == ([], [], {"out/more": "", "out/new.txt": "", "out/old.txt": ""})


def test_workspace_that_an_outer_repository_ignores(tmp_path):
    # A home folder kept in git with "*" in .gitignore, or a listed playground/
    _repo(tmp_path, {".gitignore": "*\n", "play/a.py": "x = 1\n", "play/node_modules/x.js": "1"}, commit=False)
    assert Turn(tmp_path / "play").edit("a.py", "x = 2\n").end().told == ["M a.py"]
    assert Workspace(tmp_path / "play").search_text("x = 2").hits == ["a.py:1:x = 2"]


def test_credentials_are_never_copied(tmp_path):
    _write(tmp_path, {".env": "TOKEN=first-secret\n", "keys/server.pem": "first-secret\n", "a.py": "1\n"})
    turn = Turn(tmp_path).edit(".env", "TOKEN=second-secret\n").edit("a.py", "2\n").edit("web/.env", "TOKEN=third-secret\n")
    turn.besides({"keys/server.pem": "second-secret\n"}).end()
    changed, diff = turn.evidence()
    assert changed == ["M .env *", "M a.py", "M keys/server.pem ? *", "A web/.env *"] and "secret" not in diff
    assert turn.record()
    stored = turn.store._git("cat-file", "--batch-all-objects", "--batch")
    assert b"secret" not in stored and b"2\n" in stored
    assert turn.undo() == (["a.py", "web/.env"], {".env": "", "keys/server.pem": ""}) and not (tmp_path / "web").exists()          # the one the turn has made


def test_code_about_credentials_is_kept_like_other_code(tmp_path):
    _repo(tmp_path, {"app/credentials/page.tsx": "export const title = 'Keys'\n", "src/credentials.py": "def load(): ...\n"})
    turn = Turn(tmp_path).edit("app/credentials/page.tsx", "export const title = 'Tokens'\n").delete("src/credentials.py").end()
    changed, diff = turn.evidence()
    assert changed == ["M app/credentials/page.tsx", "D src/credentials.py"] and "+export const title = 'Tokens'" in diff
    assert turn.undo() == (["app/credentials/page.tsx", "src/credentials.py"], {})


def test_link_to_credentials_is_kept_because_it_holds_none(tmp_path):
    root = _repo(tmp_path / "ws", {"a.py": "1\n"})
    _write(tmp_path, {"shared/.env": "TOKEN=first-secret\n"})
    turn = Turn(root).besides(lambda: (root / ".env").symlink_to("../shared/.env")).end()
    changed, diff = turn.evidence()
    assert changed == ["A .env ?"] and "+../shared/.env" in diff and "secret" not in diff
    assert turn.undo(others=True) == ([".env"], {}) and not (root / ".env").is_symlink() and (tmp_path / "shared/.env").exists()


@pytest.mark.parametrize("name", [".env.local", "model.bin", "out/report.html"])
def test_deleting_what_no_snapshot_holds_is_told_and_stops_an_undo(tmp_path, name):
    _repo(tmp_path, {".gitignore": "out/\n", "a.py": "1\n", name: b"\1" * (11_000_000 if name.endswith(".bin") else 10)}, commit=False)
    turn = Turn(tmp_path).delete(name).end()
    assert turn.told == [f"D {name} *"] and turn.undo() == ([], {name: ""})


def test_files_that_only_come_into_view_are_not_new(tmp_path):
    _repo(tmp_path, {".gitignore": "data/\nnotes.local.md\n.env\n", "data/big.csv": "1\n", "notes.local.md": "mine\n", ".env": "KEY=1"}, commit=False)
    turn = Turn(tmp_path).edit(".gitignore", "").end()
    assert turn.told == ["M .gitignore"] and turn.undo(others=True) == ([".gitignore"], {}) and (tmp_path / "data/big.csv").exists()


def test_files_that_leave_the_view_are_not_deleted(tmp_path):
    _repo(tmp_path, {".gitignore": "", "docs/todo.md": "old\n"}, commit=False)
    turn = Turn(tmp_path).edit(".gitignore", "docs/\n").end()
    assert turn.told == ["M .gitignore"]
    record = turn.record()
    _write(tmp_path, {"docs/todo.md": "written since\n"})
    assert [c.path for c in turn.store.undo(record, True)[0]] == [".gitignore"] and (tmp_path / "docs/todo.md").read_text() == "written since\n"


@pytest.mark.parametrize("junk, ignore, new", [
    ("tests/__pycache__/t.pyc", "__pycache__/\n", "tests/test_app.py"),
    ("docs/.DS_Store", ".DS_Store\n", "docs/guide.md"),
    ("logs/a.log", "*.log\n", "logs/README.md"),
])
def test_new_file_beside_ignored_ones_is_seen(tmp_path, junk, ignore, new):
    # git names a folder with nothing but ignored files in it as if the folder were ignored.
    _repo(tmp_path, {".gitignore": ignore, "a.py": "1\n", junk: "x"})
    turn = Turn(tmp_path).edit(new, "text\n").end()
    assert turn.told == [f"A {new}"] and turn.undo() == ([new], {}) and not (tmp_path / new).exists() and (tmp_path / junk).exists()


@pytest.mark.parametrize("ignore, tracked", [("__pycache__/\n", True), ("__pycache__/\n", False), ("old/\n", True)])
def test_deletion_that_leaves_only_ignored_files_is_seen(tmp_path, ignore, tracked):
    _repo(tmp_path, {".gitignore": ignore, "old/legacy.py": "def f(): pass\n", "old/__pycache__/l.pyc": "x"}, commit=False)
    if tracked:
        _git(tmp_path, "add", "-f", "old/legacy.py")

    def remove():
        (tmp_path / "old/legacy.py").unlink()
        if tracked:
            _git(tmp_path, "update-index", "--force-remove", "old/legacy.py")       # as git rm does

    turn = Turn(tmp_path).besides(remove).end()
    assert turn.told == ["D old/legacy.py ?"] and turn.undo(others=True) == (["old/legacy.py"], {}) and (tmp_path / "old/legacy.py").exists()


@pytest.mark.parametrize("git", [True, False])
def test_folders_that_were_empty_before_are_there_again(tmp_path, git):
    _write(tmp_path, {"a.py": "1\n", "new/b.py": "1\n", "node_modules/x/index.js": "1\n"})
    for name in ("logs", "uploads/tmp", "new/cache", "node_modules/y"):
        (tmp_path / name).mkdir(parents=True)
    if git:
        _git(tmp_path, "init", "-q")
        _git(tmp_path, "add", "a.py")
    turn = Turn(tmp_path).edit("a.py", "2\n").edit("logs/a.log", "x\n").edit("out/b.txt", "x\n")
    turn.besides(lambda: [(tmp_path / name).rmdir() for name in ("uploads/tmp", "uploads", "new/cache")]).end()
    assert turn.undo()[0] == ["a.py", "logs/a.log", "out/b.txt"] and not (tmp_path / "out").exists()
    assert all((tmp_path / name).is_dir() and not os.listdir(tmp_path / name) for name in ("logs", "uploads/tmp", "new/cache"))


@pytest.mark.parametrize("git", [True, False])
def test_folder_that_could_not_be_opened_is_not_empty(tmp_path, git):
    _write(tmp_path, {"a.py": "1\n", "survey/answers.csv": "the only copy\n"})
    if git:
        _git(tmp_path, "init", "-q")
    (tmp_path / "survey").chmod(0)
    try:
        turn = Turn(tmp_path).edit("a.py", "2\n").besides(lambda: (tmp_path / "survey").chmod(0o755)).end()
    finally:
        (tmp_path / "survey").chmod(0o755)
    assert turn.undo(others=True) == (["a.py"], {"survey/answers.csv": ""}) and (tmp_path / "survey/answers.csv").exists()


def test_a_file_that_was_closed_to_others_is_not_made_anew_for_everybody(tmp_path):
    _repo(tmp_path, {"config/secrets.yaml": "password: x\n", "deploy.sh": "ssh\n", "open.txt": "1\n"})
    (tmp_path / "config/secrets.yaml").chmod(0o600)
    (tmp_path / "deploy.sh").chmod(0o750)
    (tmp_path / "open.txt").chmod(0o644)
    # Observe the effective creation mask without changing the permissions of the test process.
    probe = tmp_path / "new"
    probe.touch(mode=0o777)
    allowed = probe.stat().st_mode & 0o777
    probe.unlink()
    turn = Turn(tmp_path).delete("config/secrets.yaml").delete("open.txt")
    turn.besides(lambda: (tmp_path / "deploy.sh").rename(tmp_path / "ship.sh")).end().undo(others=True)
    assert [(tmp_path / name).stat().st_mode & 0o777 for name in ("config/secrets.yaml", "deploy.sh", "open.txt")] == [allowed & mode for mode in (0o600, 0o750, 0o644)]


def test_a_file_that_was_made_executable_goes_back(tmp_path):
    _repo(tmp_path, dict.fromkeys(names := ["deploy.sh", "edited.sh", "run.sh"], "echo 1\n"))
    (tmp_path / "deploy.sh").chmod(0o600)
    modes = lambda: [oct((tmp_path / name).stat().st_mode & 0o777) for name in names]
    turn = Turn(tmp_path).edit("edited.sh", "echo 2\n").besides(lambda: [(tmp_path / name).chmod(0o755) for name in names]).end()
    assert turn.told == ["M deploy.sh ?", "M edited.sh", "M run.sh ?"]
    assert turn.undo() == (["edited.sh"], {"deploy.sh": "", "run.sh": ""}) and modes() == ["0o755", "0o644", "0o755"]
    assert turn.undo(others=True) == (["deploy.sh", "run.sh"], {}) and modes() == ["0o600", "0o644", "0o644"]


# --- whose work it is ---

def test_what_no_edit_tool_has_changed_goes_back_only_with_a_yes_of_its_own(tmp_path):
    _repo(tmp_path, before := {"a.py": "1\n", "notes.md": "one\ntwo\nthree\n", "own.md": "1\n", "gone.md": "1\n"})
    turn = Turn(tmp_path).edit("a.py", "2\n").besides({"own.md": "2\n", "idea.md": "mine\n"}).besides((tmp_path / "gone.md").unlink)
    turn.besides(lambda: (tmp_path / "notes.md").rename(tmp_path / "journal.md")).end()
    assert turn.told == ["M a.py", "D gone.md ?", "A idea.md ?", "R notes.md → journal.md ?", "M own.md ?"]
    assert turn.undo() == (["a.py"], {"gone.md": "", "idea.md": "", "journal.md": "notes.md", "own.md": ""})
    assert turn.undo(others=True) == (["gone.md", "idea.md", "journal.md", "notes.md", "own.md"], {}) and _tree(tmp_path) == _as_bytes(before)
    assert (tmp_path / turn.aside / "idea.md").read_text() == "mine\n"


@pytest.mark.parametrize("when", ["before", "between", "after"])
def test_file_that_somebody_else_edits_too_needs_the_second_yes(tmp_path, when):
    _repo(tmp_path, {"shared.py": "limit = 1\n", "b.py": "1\n"})
    turn, user = Turn(tmp_path).edit("b.py", "2\n"), "\ndef typed_by_the_user():\n    pass\n"
    if when == "before":
        turn.besides({"shared.py": "limit = 1\n" + user}).edit("shared.py", "limit = 2\n" + user)
    elif when == "between":
        turn.edit("shared.py", "limit = 2\n").besides({"shared.py": "limit = 2\n" + user}).edit("shared.py", "limit = 3\n" + user)
    else:
        turn.edit("shared.py", "limit = 2\n").besides({"shared.py": "limit = 2\n" + user})
    turn.end()
    assert turn.told == ["M b.py", "M shared.py ?"] and "+def typed_by_the_user" in turn.evidence()[1]
    assert turn.undo() == (["b.py"], {"shared.py": ""}) and user in (tmp_path / "shared.py").read_text()


def test_a_file_that_somebody_else_has_edited_before_it_was_deleted_needs_the_second_yes(tmp_path):
    _repo(tmp_path, {"mine.md": "one\n", "old.md": "one\n"})
    turn = Turn(tmp_path).edit("old.md", "two\n").delete("old.md").besides({"mine.md": "one\ntyped meanwhile\n"}).delete("mine.md").end()
    assert turn.told == ["D mine.md ?", "D old.md"] and turn.undo() == (["old.md"], {"mine.md": ""})
    assert turn.undo(others=True) == (["mine.md"], {}) and (tmp_path / "mine.md").read_text() == "one\n"


def test_edit_stays_the_turns_when_something_only_touches_the_file(tmp_path):
    # A sync client sets an attribute, a formatter in watch mode writes the same content again.
    _repo(tmp_path, {"a.py": "x = 1\n"})
    turn = Turn(tmp_path).edit("a.py", "x = 2\n").besides(lambda: os.utime(tmp_path / "a.py")).edit("a.py", "x = 3\n").besides({"a.py": "x = 3\n"}).end()
    assert turn.told == ["M a.py"] and turn.undo() == (["a.py"], {})


def test_folder_deleted_and_built_again(tmp_path):
    _repo(tmp_path, {"dist/app.js": "1\n", "dist/old.js": "1\n"})
    turn = Turn(tmp_path).delete("dist").besides({"dist/app.js": "2\n"}).end()
    assert turn.told == ["M dist/app.js ?", "D dist/old.js"]
    assert turn.undo() == (["dist/old.js"], {"dist/app.js": ""}) and turn.undo(others=True) == (["dist/app.js"], {})


def test_sessions_side_by_side_know_their_own_work(tmp_path):
    _repo(tmp_path, {"a.py": "1\n", "b.py": "1\n", "both.py": "1\n"})
    a, b = Turn(tmp_path), Turn(tmp_path)
    a.edit("a.py", "2\n").edit("both.py", "2\n")
    b.edit("b.py", "2\n").edit("both.py", "3\n").edit("new.py", "1\n")
    assert a.end().plan()[:2] == (["a.py"], ["b.py", "both.py", "new.py"]) and b.end().plan()[:2] == (["b.py", "new.py"], ["a.py", "both.py"])
    a.undo()
    assert _tree(tmp_path) == _as_bytes({"a.py": "1\n", "b.py": "2\n", "both.py": "3\n", "new.py": "1\n"})


# --- what was moved ---

def test_renamed_folder_goes_back_and_what_nobody_records_is_named_with_its_old_place(tmp_path):
    _repo(tmp_path, {
        ".gitignore": "__pycache__/\n*.local.json\nsrc/uploads/\n.env\n",
        "app.py": "from src.core import go\n",
        "src/__init__.py": "",
        "src/core.py": "def go():\n    return 1\n\n\ndef stop():\n    return 0\n",
        "src/conf.local.json": "{}\n",
        "src/.env": "KEY=1\n",
        "src/uploads/photo.jpg": "photo",
        "src/__pycache__/core.pyc": "x",
        "src/server.key": "key",
        "src/logo.bin": b"\1" * 11_000_000,
    })
    old, apart = _tree(tmp_path), (".env", "__pycache__/core.pyc", "logo.bin", "server.key", "uploads/photo.jpg")
    turn = Turn(tmp_path).edit("app.py", "from lib.core import go\n").besides(lambda: (tmp_path / "src").rename(tmp_path / "lib"))
    turn.edit("lib/core.py", "def go():\n    return 3\n\n\ndef stop():\n    return 0\n").end()
    changed, diff = turn.evidence()
    moved = [".env ? *", "__init__.py ?", "__pycache__/ ? *", "conf.local.json ?", "core.py ?", "logo.bin ? *", "server.key ? *", "uploads/ ? *"]
    assert changed == ["M app.py", *(f"R src/{name.split()[0]} → lib/{name}" for name in moved)]
    assert "rename to lib/__init__.py" in diff and "-    return 1\n+    return 3" in diff and "photo" not in diff
    assert turn.undo(others=True)[1] == {f"lib/{name}": f"src/{name}" for name in (".env", "__pycache__/", "logo.bin", "server.key", "uploads/")}
    assert _tree(tmp_path) == {name: data for name, data in old.items() if not name.endswith(apart)} | {f"lib/{name}": old[f"src/{name}"] for name in apart}


@pytest.mark.parametrize("old, new", [
    ("uploads", "pics"),
    ("uploads", "public/pics"),
    ("uploads/a.jpg", "public/a.jpg"),
    ("data.db", "db/data.db"),
    ("notes.local.md", "docs/notes.md"),
    ("../desk/photos", "photos"),
])
@pytest.mark.parametrize("since", [False, True])
def test_undo_never_moves_the_only_copy_of_a_file_out_of_the_project(tmp_path, old, new, since):
    """What git ignores under its old name comes into view under a new one, like something the turn has made. since: an app has gone on writing there."""
    root = _repo(tmp_path / "ws", {
        ".gitignore": "/uploads/\n/data.db\n*.local.md\n",
        "app.py": "1\n",
        "public/logo.png": "logo",
        "uploads/a.jpg": "photo a",
        "uploads/b.jpg": "photo b",
        "data.db": "x" * 1_100_000,
        "notes.local.md": "three weeks",
    }, commit=False)
    _write(tmp_path, {"desk/photos/c.jpg": "photo c"})
    time.sleep(0.02)
    (root / new).parent.mkdir(exist_ok=True)
    turn = Turn(root).edit("app.py", "2\n").besides(lambda: os.replace(root / old, root / new))
    if since and old in ("uploads", "data.db"):
        turn.besides({f"{new}/b.jpg" if old == "uploads" else new: "x" * 1_200_000})
    turn.end()
    later = _tree(root)
    restored, left = turn.undo(others=True)
    now = _tree(root)
    assert set(later.values()) - {b"2\n"} <= set(now.values()) and now["app.py"] == b"1\n"
    if old == "notes.local.md":         # small enough to be in the snapshot, so it can go back
        assert restored == ["app.py", new, old][:1] + sorted([new, old]) and now[old] == b"three weeks"
    else:
        place = new + "/" * (old == "uploads")
        assert left.get(place, "") == (old + "/" * (old == "uploads") if old in ("uploads", "data.db") else "") and any(path.startswith(new) for path in left)


def test_what_a_command_has_written_over_comes_back_however_old_the_new_file_is(tmp_path):
    # cp -p, tar and unzip keep the time of what they copy.
    _repo(tmp_path, {"app.conf": "of this week\n", "old.conf": "older\n"})
    os.utime(tmp_path / "old.conf", (1e9, 1e9))
    turn = Turn(tmp_path).besides(lambda: shutil.copy2(tmp_path / "old.conf", tmp_path / "app.conf")).end()
    assert turn.undo(others=True) == (["app.conf"], {}) and (tmp_path / "app.conf").read_text() == "of this week\n"
    assert (tmp_path / turn.aside / "app.conf").read_text() == "older\n"


def test_a_name_that_somebody_has_taken_since_is_not_written_over(tmp_path):
    _repo(tmp_path, {"app.py": "app\n" * 9, "b.py": "1\n"})
    (tmp_path / "src").mkdir()
    turn = Turn(tmp_path).besides(lambda: (tmp_path / "app.py").rename(tmp_path / "src/app.py")).edit("b.py", "2\n").end()
    record = turn.record()
    (tmp_path / "app.py").write_text("mine")
    restored, left, _ = turn.store.undo(record, True)
    assert [c.path for c in restored] == ["b.py"] and left.keys() == {"app.py", "src/app.py"}
    assert _tree(tmp_path) == _as_bytes({"app.py": "mine", "b.py": "1\n", "src/app.py": "app\n" * 9})


@pytest.mark.parametrize("git", [True, False])
def test_name_that_only_changes_its_case(tmp_path, git):
    _write(tmp_path, before := {"src/Button.tsx": "export const B = 1\n", "src/app.tsx": "import './Button'\n"})
    if not (tmp_path / "SRC").exists():
        pytest.skip("the file system tells upper from lower case")
    if git:             # its index goes on naming the file as before
        _repo(tmp_path, {})
    turn = Turn(tmp_path).besides(lambda: (tmp_path / "src/Button.tsx").rename(tmp_path / "src/button.tsx")).end()
    assert turn.told == ["R src/Button.tsx → src/button.tsx ?"]
    assert turn.undo(others=True) == (["src/Button.tsx", "src/button.tsx"], {}) and _tree(tmp_path) == _as_bytes(before)
    turn = Turn(tmp_path).delete("src/Button.tsx").edit("src/button.tsx", "export const B = 2\n").end()
    assert turn.told == ["D src/Button.tsx", "A src/button.tsx"]
    assert turn.undo() == (["src/Button.tsx", "src/button.tsx"], {}) and _tree(tmp_path) == _as_bytes(before)


@pytest.mark.parametrize("git", [True, False])
def test_decomposed_korean_names(tmp_path, git):
    # Programs on macOS store them like this, and git there takes a composed name for another file.
    minutes, gone = (unicodedata.normalize("NFD", name) for name in ("회의록.md", "지울것.md"))
    _write(tmp_path, {minutes: "1. 안건\n", gone: "old\n"})
    if git:
        _git(tmp_path, "init", "-q")
    turn = Turn(tmp_path).edit("회의록.md" if sys.platform == "darwin" else minutes, "1. 새 안건\n").delete(gone).end()
    changed, diff = turn.evidence()
    assert changed == ["D 지울것.md", "M 회의록.md"] and "+1. 새 안건" in diff
    assert len(turn.undo()[0]) == 2 and (tmp_path / minutes).read_text() == "1. 안건\n" and (tmp_path / gone).exists()


def test_name_that_is_not_utf8_can_be_stored_and_shown(tmp_path):
    # An archive from an old Korean server. Not every file system takes such a name, so the tree after the turn is made by hand.
    _write(tmp_path, {"a.py": "1\n"})
    turn = Turn(tmp_path).end()
    git, name = turn.store._git, "한글.txt".encode("cp949")
    blob = git("hash-object", "-w", "--stdin", stdin=b"hello\n").strip()
    files = git("mktree", "-z", stdin=git("ls-tree", "-z", f"{turn.before}:files") + b"100644 blob " + blob + b"\t" + name + b"\0").strip()
    about = git("rev-parse", f"{turn.before}:about").strip()
    turn.after = git("mktree", stdin=b"100644 blob " + about + b"\tabout\n040000 tree " + files + b"\tfiles\n").decode().strip()
    assert turn.told[0].encode() and turn.record()


# --- putting back, whatever happened to the path ---

def test_undo_leaves_files_changed_since(tmp_path):
    _write(tmp_path, {"a.py": "1\n", "b.py": "1\n", "c.py": "1\n"})
    turn = Turn(tmp_path).edit("a.py", "2\n").edit("b.py", "2\n").edit("c.py", "2\n").edit("new.py", "2\n").end()
    record = turn.record()
    _write(tmp_path, {"b.py": "the user's own edit\n", "new.py": "the user's own edit\n"})
    (tmp_path / "c.py").unlink()
    restored, left, _ = turn.store.undo(record)
    assert [c.path for c in restored] == ["a.py"] and left == {"b.py": "", "c.py": "", "new.py": ""}
    assert _tree(tmp_path) == _as_bytes({"a.py": "1\n", "b.py": "the user's own edit\n", "new.py": "the user's own edit\n"})


def test_an_edit_and_an_undo_cannot_both_replace_the_same_version(tmp_path, monkeypatch):
    from langchain_core.tools import ToolException
    from koda.tools.edit import Editor

    _write(tmp_path, {"a.py": "1\n"})
    turn = Turn(tmp_path).edit("a.py", "2\n").end()
    editor = Editor(Workspace(tmp_path))
    plan = editor.edit_file("a.py", "2", "3")
    write = checkpoint.write_atomic

    def race(target, data, mode):
        with pytest.raises(ToolException, match="another edit"):
            editor.make(plan)
        write(target, data, mode)

    monkeypatch.setattr(checkpoint, "write_atomic", race)
    assert turn.undo() == (["a.py"], {})
    assert (tmp_path / "a.py").read_text() == "1\n"
    editor.make(editor.edit_file("a.py", "1", "3"))
    assert (tmp_path / "a.py").read_text() == "3\n"


def test_undo_leaves_the_file_being_edited_and_restores_the_others(tmp_path):
    from koda.editlock import writing

    _write(tmp_path, {"a.py": "1\n", "b.py": "1\n"})
    turn = Turn(tmp_path).edit("a.py", "2\n").edit("b.py", "2\n").end()
    record = turn.record()
    with writing(tmp_path, tmp_path / "a.py"):
        restored, left, _ = turn.store.undo(record)
        assert [c.path for c in restored] == ["b.py"] and left == {"a.py": ""}
        assert _tree(tmp_path) == {"a.py": b"2\n", "b.py": b"1\n"}
    assert [c.path for c in turn.store.undo(record)[0]] == ["a.py"]


def test_undo_says_why_when_nothing_can_go_back(tmp_path):
    _write(tmp_path, {"src/a.py": "1\n"})
    turn = Turn(tmp_path).edit("src/a.py", "2\n").end()
    record = turn.record()
    (tmp_path / "src").chmod(0o500)
    try:
        with pytest.raises(PermissionError):
            turn.store.undo(record)
    finally:
        (tmp_path / "src").chmod(0o700)
    assert (tmp_path / "src/a.py").read_text() == "2\n" and [c.path for c in turn.store.undo(record)[0]] == ["src/a.py"]


@pytest.mark.parametrize("what", ["large", "ignored", "behind a link", "unreadable", "same as before"])
def test_undo_puts_nothing_over_what_was_made_in_the_place_since(tmp_path, what):
    # The next snapshot would not show any of these.
    root = _repo(tmp_path / "ws", {"a.py": "1\n", "notes/todo.md": "old\n"}, commit=False)
    turn = Turn(root).delete("notes").end()
    record, mine = turn.record(), b"old\n" if what == "same as before" else b"written this week\n" * (700_000 if what == "large" else 1)
    if what == "behind a link":
        _write(tmp_path, {"elsewhere/other.md": "x\n"})
        (root / "notes").symlink_to(tmp_path / "elsewhere")
    else:
        _write(root, {"notes/todo.md": mine, **({".gitignore": "notes/\n"} if what == "ignored" else {})})
    if what == "unreadable":
        (root / "notes/todo.md").chmod(0)
    restored, left, _ = turn.store.undo(record)
    assert not restored and left == ({} if what == "same as before" else {"notes/todo.md": ""})
    if what == "behind a link":
        assert os.listdir(tmp_path / "elsewhere") == ["other.md"]
    else:
        (root / "notes/todo.md").chmod(0o644)
        assert (root / "notes/todo.md").read_bytes() == mine


def test_undo_when_names_and_kinds_changed(tmp_path):
    before = {"tool": "t\n", "locked": "1\n", ":memory:": "1\n", "real/a": "1\n", "conf/x.json": "{}\n"}
    _write(tmp_path, before)
    (tmp_path / "link").symlink_to("real")

    def change():
        (tmp_path / "tool").unlink()
        (tmp_path / "link").unlink()
        (tmp_path / "locked").unlink()
        _write(tmp_path, {"tool/main.sh": "x\n", "link/own.txt": "x\n", "locked": "2\n", ":memory:": "2\n"})
        (tmp_path / "locked").chmod(0o444)
        shutil.rmtree(tmp_path / "conf")
        (tmp_path / "conf").symlink_to("real")

    turn = Turn(tmp_path).besides(change).end()
    assert turn.undo(others=True)[1] == {}
    assert os.readlink(tmp_path / "link") == "real" and not (tmp_path / "conf").is_symlink()
    (tmp_path / "link").unlink()
    assert _tree(tmp_path) == _as_bytes(before)


def test_one_path_that_cannot_go_back_does_not_stop_the_others(tmp_path, monkeypatch):
    _write(tmp_path, {"a": "1\n", "b": "1\n", "c": "1\n"})
    turn = Turn(tmp_path).edit("a", "2\n").edit("b", "2\n").edit("c", "2\n").end()
    record, real = turn.record(), checkpoint.write_atomic

    def one_fails(target, *args):
        if target.name == "b":
            raise PermissionError(target)
        real(target, *args)

    monkeypatch.setattr(checkpoint, "write_atomic", one_fails)
    restored, left, _ = turn.store.undo(record)
    assert [c.path for c in restored] == ["a", "c"] and left == {"b": ""} and (tmp_path / "b").read_text() == "2\n"


def test_undo_takes_away_a_folder_only_when_nothing_is_in_it(tmp_path):
    _repo(tmp_path, {"a.py": "1\n", ".gitignore": "node_modules/\n"})
    turn = Turn(tmp_path).edit("pkg/sub/new.py", "1\n").edit("app/index.js", "1\n").besides({"app/node_modules/x/i.js": "1"}).end()
    record = turn.record()
    _write(tmp_path, {"pkg/mine.txt": "written since\n"})
    assert turn.store.undo(record)[1] == {"app/node_modules/": ""} and _folders(tmp_path) == {"pkg", "app", "app/node_modules", "app/node_modules/x"}


def test_what_an_undo_has_put_aside_stays_for_two_months(tmp_path):
    _write(tmp_path, {"a.py": "0\n"})
    day = lambda ago: time.strftime("%Y%m%d", time.localtime(time.time() - ago * 86400))
    undone = store_of(tmp_path) / "undone"
    _write(undone, {f"{day(ago)}-120000-aaaa/a.py": "old\n" for ago in (400, 62, 58, 10)})
    Turn(tmp_path).edit("a.py", "1\n").end().undo()
    assert sorted(name[:8] for name in os.listdir(undone)) == [day(58), day(10), day(0)]
    shutil.rmtree(undone)
    _write(tmp_path, {"photos/20200101-120000-trip/1.jpg": "photo"})
    undone.symlink_to(tmp_path / "photos")          # as a repository can bring it, where the store is in the workspace
    Turn(tmp_path).edit("a.py", "2\n").end().undo()
    assert (tmp_path / "photos/20200101-120000-trip/1.jpg").exists()


# --- the store ---

def test_records_and_snapshots_of_koda_0_2_0_can_be_used(tmp_path):
    _write(tmp_path, before := {"a.py": "1\n", "old.py": "o\n" * 9, "both.py": "1\n", "run.sh": "1\n"})
    turn = Turn(tmp_path)
    git, blob = turn.store._git, lambda text: turn.store._git("hash-object", "-w", "--stdin", stdin=text.encode()).decode().strip()
    _write(tmp_path, {"a.py": "2\n", "both.py": "2\n", "lib/new.py": "o\n" * 9, "lib/.env": "KEY=1"})
    (tmp_path / "old.py").unlink()
    record = turn.store._store({
        "files": [
            ["a.py", blob("1\n"), blob("2\n"), "100644", "100644"],
            ["old.py", blob("o\n" * 9), "", "100600", "000000"],
            ["lib/new.py", "", blob("o\n" * 9), "000000", "100644"],
            ["empty/", "", "folder", "", ""],
            ["run.sh", blob("1\n"), blob("1\n"), "100644", "100644"],
        ],
        "renamed": {"lib/new.py": "old.py"},
        "modes": {"old.py": 0o600},
        "made": ["lib/"],
        "quiet": [],
        "shared": ["both.py"],
        "moves": [["lib/.env", ".env", "", 0, 7]],
        "over": {},
        "came": {},
        "left": ["both.py"],
    })
    plan = turn.store.plan(record)
    assert sorted(c.path for c in plan.own) == ["a.py", "lib/new.py", "old.py"] and plan.others == [] and plan.stays == {"both.py": "", "lib/.env": ".env"}
    turn.store.undo(record)
    assert _tree(tmp_path) == _as_bytes(before | {"both.py": "2\n", "lib/.env": "KEY=1"}) and (tmp_path / "old.py").stat().st_mode & 0o777 == 0o600
    about = blob(json.dumps({
        "numbers": {"lib/.env": [(tmp_path / "lib/.env").stat().st_ino, 2]},
        "inside": {},
        "left_out": ["lib/.env"],
        "ignored": [],
        "empty": [],
        "unheld": {},
        "beside": [],
        "modes": {"a.py": 0o600},
    }))
    tree = git("rev-parse", f"{turn.before}:files").decode().strip()
    turn.before = git("mktree", stdin=f"100644 blob {about}\tabout\n040000 tree {tree}\tfiles\n".encode()).decode().strip()
    turn.edit("a.py", "3\n").besides({"came.py": "new\n"}).besides(lambda: (tmp_path / "lib/.env").rename(tmp_path / ".env")).end()
    restored, left = turn.undo(others=True)
    assert restored == ["a.py", "both.py", "came.py"] and left == {".env": "lib/.env"} and _tree(tmp_path) == _as_bytes(before | {".env": "KEY=1"})


def test_two_kodas_take_their_pictures_one_after_the_other(tmp_path):
    _write(tmp_path, {f"{i}.txt": f"{i}\n" for i in range(50)})
    ids, threads = [], [threading.Thread(target=lambda: ids.append(Checkpoints(tmp_path).take())) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(ids) and len({Checkpoints(tmp_path)._git("rev-parse", f"{id}:files") for id in ids}) == 1


def test_snapshots_go_after_a_week_and_newer_ones_stay_whole(tmp_path):
    _repo(tmp_path, {"a.py": "1\n", "lib/b.py": "1\n"})
    old = Turn(tmp_path).edit("a.py", "2\n").end()
    record = old.record()
    long_ago = time.time() - 8 * 86400
    for path in old.store.dir.rglob("*"):
        os.utime(path, (long_ago, long_ago))
    new = Turn(tmp_path).edit("lib/b.py", "2\n").end()
    with pytest.raises(OSError, match="is not there any more"):
        new.store.plan(record)
    assert new.undo() == (["lib/b.py"], {}) and _tree(tmp_path) == {"a.py": b"2\n", "lib/b.py": b"1\n"}


def test_store_recovers_from_a_stale_lock_and_a_new_repository(tmp_path):
    _repo(tmp_path, {"a": "1\n", "lib/b": "in the commit only\n"})
    turn = Turn(tmp_path).edit("lib/b", "2\n")
    (turn.store.dir / "index.lock").touch()
    assert turn.end().told == ["M lib/b"]
    record = turn.record()
    shutil.rmtree(tmp_path / ".git")       # the user starts the repository anew: borrowed objects are gone
    _git(tmp_path, "init", "-q")
    assert Checkpoints(tmp_path).take()
    assert [c.path for c in Checkpoints(tmp_path).undo(record)[0]] == ["lib/b"]


# --- odd workspaces ---

def test_submodule_that_is_not_checked_out(tmp_path):
    lib, top = tmp_path / "lib", tmp_path / "top"
    _repo(lib, {"x.py": "1\n"})
    _write(top, {"a.py": "1\n"})
    _git(top, "init", "-q"); _git(top, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "vendor/lib"); _git(top, "add", "a.py"); _git(top, "commit", "-qm", "x")
    _git(tmp_path, "clone", "-q", str(top), "clone")
    assert set(project_files(tmp_path / "clone")) == {".gitmodules", "a.py"}
    shutil.copytree(top / "vendor/lib", tmp_path / "copy")         # its .git is a file that leads nowhere
    assert Turn(tmp_path / "copy").edit("x.py", "2\n").end().told == ["M x.py"]


def test_installed_packages_do_not_flood_the_list_and_builds_are_what_gitignore_says(tmp_path):
    _write(tmp_path, {"node_modules/x/i.js": "1\n", "web/node_modules/y/i.js": "1\n", "out/x.js": "1\n", ".gitignore": "out/\n", ".DS_Store": "x"})
    _repo(tmp_path, {"src/a.js": "1\n", "build/webpack.config.js": "1\n", ".vscode/launch.json": "{}"}, commit=False)
    assert set(project_files(tmp_path)) == {".gitignore", "src/a.js", "build/webpack.config.js", ".vscode/launch.json"}


def test_long_list_of_changes_is_cut_for_the_verifier(tmp_path):
    _repo(tmp_path, {"a": "1\n"}, commit=False)
    changed, diff = Turn(tmp_path).besides({f"gen/{i:03d}.txt": f"line of {i:03d}\n" for i in range(300)}).end().evidence()
    assert len(changed) == 61 and changed[-1] == "… +240" and "+line of 299" in diff


def test_a_long_path_list_does_not_shorten_a_diff_that_fits(tmp_path):
    turn = Turn(tmp_path).edit("main.txt", "changed\n").besides({f"generated/{i}": f"row-{i}-end\n" for i in range(61)}).end()
    changed, diff = turn.evidence()
    assert len(changed) == 61 and changed[-1] == "… +2"
    assert "+changed" in diff and all(f"+row-{i}-end" in diff for i in range(61))


@pytest.mark.parametrize("n", [300, 900])
def test_command_outputs_cannot_displace_edits_or_changes_to_existing_files(tmp_path, monkeypatch, n):
    store = Checkpoints(tmp_path)
    new = [checkpoint.Change(f"out/{i:04d}", "", "1") for i in range(n)]
    source = [checkpoint.Change("src/a", "", "1", own=True), checkpoint.Change("src/b", "1", "2"), checkpoint.Change("src/c", "", "2")]
    body = "+" + "a" * 2600 + "\n+middle of the change\n+" + "b" * 2600 + "\n"
    chunks = [f"diff --git a/{c.path} b/{c.path}\n" + (body if c in source else "Binary files differ\n" * 8) for c in [*new, *source]]
    monkeypatch.setattr(store, "_work", lambda *args: checkpoint.Work([*new, *source], [], {}))
    monkeypatch.setattr(store, "_git", lambda *args, stdout: stdout.write("".join(chunks).encode()))
    changed, diff = store.evidence("old", "new", {"src/c": [checkpoint.Edit("", "1")]})
    assert changed[:3] == ["A src/a", "A src/c ?", "M src/b ?"] and changed[-1] == f"… +{n + 3 - 60}"        # first what an edit tool was at
    assert diff.count(body) == 3 and len(diff) <= checkpoint.MAX_TOTAL_CHARS
    assert "out/0000" in diff and f"out/{n - 1:04d}" in diff and f"diffs of files left out: {n - diff.count('b/out/')}" in diff


def test_an_earlier_generated_file_filling_the_git_buffer_keeps_the_actual_edit(tmp_path, monkeypatch):
    monkeypatch.setattr(checkpoint, "_MAX_DIFF_BYTES", 1024)
    turn = Turn(tmp_path).edit("z[1]", "updated\nAPI_KEY=9f8e7d6c5b4a39281706\n").besides({"a": "x" * 4096}).end()
    changed, diff = turn.evidence()
    assert changed == ["A a ?", "A z[1]"]
    assert "+updated" in diff and "9f8e7d6c5b4a" not in diff and diff.index("b/z[1]") < diff.index("b/a\n")


@pytest.mark.parametrize("beside", [{"README.md": "# shop\n\nSee billing/\n"}, {"package-lock.json": "".join(f'  "integrity": "sha512-{i:064x}",\n' for i in range(900))}])
def test_what_a_command_has_made_is_not_cut_for_one_change_elsewhere(tmp_path, beside):
    # `git apply` and a line in the README: of 2,712 new lines the verifier saw 189.
    _write(tmp_path, {name: "old\n" for name in beside})
    made = {f"billing/{name}.py": "".join(f"def {name}_{i}(rows): return sum(rows) * {i}\n" for i in range(60)) for name in "abcdefghijkl"}
    _, diff = Turn(tmp_path).besides(made).besides(beside).end().evidence()
    assert all(f"+def {name}_{i}(" in diff for name in "abcdefghijkl" for i in range(60))


def test_very_many_changed_files_are_looked_at_and_the_rest_is_counted(tmp_path):
    # Of 830 files that a command had changed the verifier saw none, and nothing said so.
    parts = [f"diff --git a/f{i} b/f{i}\n" + "-old line\n+new line\n" * 10 for i in range(830)]
    diff = checkpoint._review_diff(parts, set(), {part.partition("\n")[0] for part in parts}, 0)
    seen = diff.count("diff --git ")
    assert seen > 70 and f"diffs of files left out: {830 - seen}" in diff and "b/f0\n" in diff and "b/f829\n" in diff and len(diff) <= checkpoint.MAX_TOTAL_CHARS


@pytest.mark.parametrize("others", ["gone", "changed"])
def test_the_edit_of_the_agent_comes_before_what_a_command_has_done_to_others(tmp_path, others):
    old = {f"legacy/{i:03d}.py": "".join(f"x{n} = {n}\n" for n in range(60)) for i in range(100)}
    _write(tmp_path, old | {"src/index.py": "a = 1\n"})
    turn = Turn(tmp_path).edit("src/index.py", "".join(f"new_{i} = {i}\n" for i in range(41)))
    turn.besides((lambda: shutil.rmtree(tmp_path / "legacy")) if others == "gone" else {name: text.replace(" = ", "=") for name, text in old.items()})
    changed, diff = turn.end().evidence()
    assert changed[0] == "M src/index.py" and all(f"+new_{i} = {i}\n" in diff for i in range(41)) and "legacy/000.py" in diff


def test_an_edit_and_a_small_file_are_seen_beside_a_large_data_set(tmp_path, monkeypatch):
    monkeypatch.setattr(checkpoint, "_MAX_DIFF_BYTES", 4096)
    turn = Turn(tmp_path).edit("z.py", "updated = 1\n").besides({"app.py": "app = 1\n"} | {f"data/{i}": f"{i}" * 4096 for i in range(5)}).end()
    _, diff = turn.evidence()
    assert "+updated = 1" in diff and "+app = 1" in diff and "diffs of files left out: " in diff


def test_a_renamed_file_is_named_before_what_a_command_has_made(tmp_path):
    _write(tmp_path, {"old.py": "".join(f"line {i}\n" for i in range(60))})
    turn = Turn(tmp_path).besides(lambda: (tmp_path / "old.py").rename(tmp_path / "z_new.py")).besides({f"dist/{i}": f"{i}\n" for i in range(61)}).end()
    assert turn.told[0] == "R old.py → z_new.py ?"


def test_unreadable_files_and_sockets_do_not_stop_a_snapshot(tmp_path):
    _write(tmp_path, {"a": "1\n", "locked": "1\n"})
    (tmp_path / "locked").chmod(0)
    os.mkfifo(tmp_path / "pipe")
    try:
        turn = Turn(tmp_path).edit("a", "2\n").end()
        assert turn.told == ["M a"] and turn.undo() == (["a"], {})
    finally:
        (tmp_path / "locked").chmod(0o644)


@pytest.mark.skipif(sys.platform != "darwin", reason="needs an access list")
def test_a_file_that_only_seems_to_be_readable_stops_no_snapshot(tmp_path):
    _write(tmp_path, {"a.py": "1\n", "closed.py": "2\n"})
    subprocess.run(["chmod", "+a", "everyone deny read", str(tmp_path / "closed.py")], check=True)
    try:
        assert Turn(tmp_path).edit("a.py", "3\n").end().undo() == (["a.py"], {}) and (tmp_path / "a.py").read_text() == "1\n"
    finally:
        subprocess.run(["chmod", "-N", str(tmp_path / "closed.py")], check=True)


# --- the diff ---

def test_git_quoted_paths_keep_both_sides_of_a_caller_change(tmp_path):
    from koda.agent.verify import _cross_file

    api, old, client = 'lib "public"/api.py', r"tools\old.py", r"tools\새 이름.py"
    caller = "from api import run\n\ndef main():\n    return run(path='x')\n"
    _write(tmp_path, {api: "def run(path):\n    return path\n", old: caller})
    turn = Turn(tmp_path).edit(api, "def run(name):\n    return name\n")
    turn.besides(lambda: (tmp_path / old).rename(tmp_path / client))
    changed, diff = turn.edit(client, caller.replace("path=", "name=")).end().evidence()
    assert changed == [f"M {api}", f"R {old} → {client} ?"]
    assert "-def run(path):\n" in diff and "-    return run(path='x')\n" in diff
    assert _cross_file(diff)


def test_the_verifier_sees_what_stands_around_a_change(tmp_path):
    lines = [f"step_{i}()\n" for i in range(40)]
    _write(tmp_path, {"a.py": "".join(lines)})
    lines[20] = "changed()\n"
    diff = Turn(tmp_path).edit("a.py", "".join(lines)).end().evidence()[1]
    assert " step_10()\n" in diff and " step_30()\n" in diff and "step_9()" not in diff


def test_no_change_is_shown_under_the_name_of_the_function_above_it(tmp_path):
    before = "def first():\n    return 1\n" + "\n" * 12 + "def second():\n    return 2\n"
    _write(tmp_path, {"a.py": before})
    diff = Turn(tmp_path).edit("a.py", before.replace("return 2", "return 3")).end().evidence()[1]
    assert "\n@@ -6,11 +6,11 @@\n" in diff and "+    return 3" in diff and "first" not in diff


def test_secrets_in_the_diff_are_masked(tmp_path):
    _write(tmp_path, {"settings.py": "x = 1\n"})
    diff = Turn(tmp_path).edit("settings.py", "x = 1\nAPI_KEY=9f8e7d6c5b4a39281706\n").end().evidence()[1]
    assert "API_KEY=" in diff and "9f8e7d6c5b4a" not in diff


def test_half_a_key_beside_a_change_is_not_shown(tmp_path):
    body = [f"MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7VJTUt9Us8{i:02d}" for i in range(26)]
    for name, mark in (("deploy.yaml", "  # "), ("key.h", "// "), ("conf.yaml", "    ")):
        _write(tmp_path, {name: "retries: 3\n" + "\n".join(mark + line for line in ("-----BEGIN PRIVATE KEY-----", *body, "-----END PRIVATE KEY-----")) + "\nlast: 1\n"})
        for old, new in (("retries: 3", "retries: 5"), ("last: 1", "last: 2")):
            diff = Turn(tmp_path).edit(name, (tmp_path / name).read_text().replace(old, new)).end().evidence()[1]
            assert f"+{new}" in diff and not [line for line in body if line in diff], name
