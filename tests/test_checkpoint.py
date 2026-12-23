from __future__ import annotations

import os
import subprocess

import pytest

from koda.checkpoint import Checkpoints
from koda.diffscan import snapshot
from koda.workspace import Workspace


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd, check=True, capture_output=True)


def _write(root, files):
    for name, data in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode())


@pytest.mark.parametrize("inside_git", [True, False])
def test_evidence_and_undo(tmp_path, inside_git):
    _write(tmp_path, {"a.py": "x = 1\n", "gone.txt": "bye\n", "crlf.txt": b"a\r\nb\r\n", "run.sh": "echo hi\n", "bin.dat": b"\x00\x01"})
    (tmp_path / "run.sh").chmod(0o755)
    if inside_git:
        _git(tmp_path, "init", "-q"); _git(tmp_path, "add", "-A"); _git(tmp_path, "commit", "-qm", "x")
        index = (tmp_path / ".git" / "index").read_bytes()
    c = Checkpoints(tmp_path)
    before = c.take()
    _write(tmp_path, {"a.py": "x = 2\n", "pkg/new.py": "y = 1\n", "crlf.txt": b"a\r\nB\r\n", "run.sh": "echo bye\n", "bin.dat": b"\x00\x02"})
    (tmp_path / "run.sh").chmod(0o755)
    (tmp_path / "gone.txt").unlink()
    after = c.take(before)
    changed, diff = c.evidence(before, after)
    assert changed == ["M a.py", "M bin.dat", "M crlf.txt", "D gone.txt", "A pkg/new.py", "M run.sh"]
    assert "-x = 1" in diff and "+x = 2" in diff and "+y = 1" in diff and "-bye" in diff and "Binary files" in diff

    assert c.undo(before, after) == (["a.py", "bin.dat", "crlf.txt", "gone.txt", "pkg/new.py", "run.sh"], [])
    assert (tmp_path / "a.py").read_text() == "x = 1\n" and (tmp_path / "gone.txt").read_text() == "bye\n"
    assert (tmp_path / "crlf.txt").read_bytes() == b"a\r\nb\r\n" and (tmp_path / "bin.dat").read_bytes() == b"\x00\x01"
    assert not (tmp_path / "pkg").exists() and os.access(tmp_path / "run.sh", os.X_OK)
    if inside_git:
        assert (tmp_path / ".git" / "index").read_bytes() == index          # the user's index was never touched
        assert subprocess.run(["git", "status", "--porcelain"], cwd=tmp_path, capture_output=True, text=True).stdout == ""   # and .koda does not show


def test_undo_leaves_files_changed_since(tmp_path):
    _write(tmp_path, {"a.py": "1\n", "b.py": "1\n"})
    c = Checkpoints(tmp_path)
    before = c.take()
    _write(tmp_path, {"a.py": "2\n", "b.py": "2\n"})
    after = c.take(before)
    _write(tmp_path, {"b.py": "the user's own edit\n"})
    assert c.undo(before, after) == (["a.py"], ["b.py"])
    assert (tmp_path / "a.py").read_text() == "1\n" and (tmp_path / "b.py").read_text() == "the user's own edit\n"


def test_changes_inside_nested_repositories_are_seen(tmp_path):
    # A folder that holds several repositories is a normal workspace, and git add would only record that a repository is there.
    for name in ("one", "two"):
        _write(tmp_path, {f"{name}/src/a.py": "x = 1\n", f"{name}/.gitignore": "out/\n"})
        _git(tmp_path / name, "init", "-q")
    c = Checkpoints(tmp_path)
    before = c.take()
    _write(tmp_path, {"one/src/a.py": "x = 2\n", "two/out/log.txt": "noise\n"})
    changed, diff = c.evidence(before, c.take(before))
    assert changed == ["M one/src/a.py"] and "+x = 2" in diff


def test_noise_and_large_files_are_left_out(tmp_path, monkeypatch):
    monkeypatch.setattr("koda.checkpoint._MAX_FILE_BYTES", 1000)
    _write(tmp_path, {"a.py": "1\n"})
    c = Checkpoints(tmp_path)
    before = c.take()
    _write(tmp_path, {".pytest_cache/v/lastfailed": "{}", "__pycache__/a.pyc": b"\x00", "weights.bin": b"\x01" * 5000, "node_modules/x/i.js": "1", "b.py": "2\n"})
    assert c.evidence(before, c.take(before))[0] == ["A b.py"]


def test_project_filters_do_not_change_the_bytes(tmp_path):
    _write(tmp_path, {".gitattributes": "* text=auto eol=lf\n*.big filter=lfs diff=lfs merge=lfs -text\n", "a.txt": b"1\r\n2\r\n", "w.big": "data"})
    _git(tmp_path, "init", "-q")
    c = Checkpoints(tmp_path)
    before = c.take()
    _write(tmp_path, {"a.txt": b"1\r\n3\r\n", "w.big": "changed"})
    c.undo(before, c.take(before))
    assert (tmp_path / "a.txt").read_bytes() == b"1\r\n2\r\n" and (tmp_path / "w.big").read_text() == "data"


def test_without_git_the_verifier_still_gets_a_diff(tmp_path, monkeypatch):
    _write(tmp_path, {"a.py": "x = 1\n"})
    monkeypatch.setenv("PATH", "/nonexistent")
    c = Checkpoints(tmp_path)
    before = c.take()
    _write(tmp_path, {"a.py": "x = 2\n"})
    changed, diff = c.evidence(before, c.take(before))
    assert changed == ["M a.py"] and "+x = 2" in diff
    with pytest.raises(OSError):
        c.undo(before, before)


# --- files git ignores, and secrets ---

class _Log:
    """What a turn's tool log answers: these paths were edited, and nobody else was at work."""

    def __init__(self, *edited):
        self.edited = list(edited)

    def changed_it(self, path):
        return True


def test_ignored_file_that_was_edited_is_seen_and_undone(tmp_path):
    _write(tmp_path, {".gitignore": "*.local.json\n*.log\nout/\n", "config.local.json": '{"port": 8080}\n', "app.log": "1\n", "out/x.txt": "1\n"})
    _git(tmp_path, "init", "-q")
    c = Checkpoints(tmp_path)
    before = c.take()
    _write(tmp_path, {"config.local.json": '{"port": 9090}\n', "app.log": "1\n2\n", "out/x.txt": "2\n"})
    after = c.take(before)
    log = _Log("./config.local.json")
    changed, diff = c.evidence(before, after, log)
    assert changed == ["M config.local.json"] and "9090" in diff       # not the log a test run writes, nor build output
    assert [p for _, p in c.own_changes(before, after, log)] == ["config.local.json"]
    c.undo(before, after, ["config.local.json"])
    assert "8080" in (tmp_path / "config.local.json").read_text() and (tmp_path / "app.log").read_text() == "1\n2\n"


def test_workspace_that_an_outer_repository_ignores(tmp_path):
    # A home folder kept in git with "*" in .gitignore, or a listed playground/
    _git(tmp_path, "init", "-q")
    _write(tmp_path, {".gitignore": "*\n", "play/a.py": "x = 1\n", "play/node_modules/x.js": "1"})
    c = Checkpoints(tmp_path / "play")
    before = c.take()
    _write(tmp_path, {"play/a.py": "x = 2\n"})
    assert c.evidence(before, c.take(before))[0] == ["M a.py"]
    assert Workspace(tmp_path / "play").search_text("x = 2") == ["a.py:1:x = 2"]


@pytest.mark.parametrize("git", [True, False])
def test_credentials_are_never_copied(tmp_path, monkeypatch, git):
    _write(tmp_path, {".env": "TOKEN=first-secret\n", "keys/server.pem": "first-secret\n", "a.py": "1\n"})
    if not git:
        monkeypatch.setattr(Checkpoints, "_ready", lambda self, first: (_ for _ in ()).throw(OSError("no git")))
    c = Checkpoints(tmp_path)
    before = c.take()
    _write(tmp_path, {".env": "TOKEN=second-secret\n", "keys/server.pem": "second-secret\n", "a.py": "2\n"})
    changed, diff = c.evidence(before, c.take(before), _Log(".env", "a.py"))
    assert any(".env" in line for line in changed) and "M a.py" in changed and "secret" not in diff.replace("content not shown", "")
    if git:
        stored = subprocess.run(["git", "cat-file", "--batch-all-objects", "--batch"], cwd=tmp_path, env={**os.environ, "GIT_DIR": str(c.dir)}, capture_output=True).stdout
        assert b"secret" not in stored and b"2\n" in stored


# --- a path that is missing from a snapshot is not a missing file ---

def _turn(tmp_path, before_files, change, git=True):
    _write(tmp_path, before_files)
    if git:
        _git(tmp_path, "init", "-q")
    c = Checkpoints(tmp_path)
    before = c.take()
    change()
    return c, before, c.take(before)


def test_files_that_only_come_into_view_are_not_new(tmp_path):
    c, before, after = _turn(tmp_path, {".gitignore": "data/\nnotes.local.md\n", "data/big.csv": "1\n", "notes.local.md": "mine\n"}, lambda: _write(tmp_path, {".gitignore": ""}))
    assert c.changes(before, after) == [("M", ".gitignore")]
    c.undo(before, after)
    assert (tmp_path / "data/big.csv").exists() and (tmp_path / "notes.local.md").exists()


def test_files_that_leave_the_view_are_not_deleted(tmp_path):
    c, before, after = _turn(tmp_path, {".gitignore": "", "docs/todo.md": "old\n"}, lambda: _write(tmp_path, {".gitignore": "docs/\n"}))
    assert c.changes(before, after) == [("M", ".gitignore")]
    _write(tmp_path, {"docs/todo.md": "written since\n"})
    c.undo(before, after)
    assert (tmp_path / "docs/todo.md").read_text() == "written since\n"


def test_file_ignored_after_the_turn_keeps_what_was_written_since(tmp_path):
    c, before, after = _turn(tmp_path, {".gitignore": "", "docs/todo.md": "old\n"}, lambda: _write(tmp_path, {"docs/todo.md": "by the turn\n"}))
    _write(tmp_path, {".gitignore": "docs/\n", "docs/todo.md": "by the user\n"})
    assert c.undo(before, after) == ([], ["docs/todo.md"]) and (tmp_path / "docs/todo.md").read_text() == "by the user\n"


def test_size_limit_and_git_init_do_not_look_like_changes_of_files(tmp_path, monkeypatch):
    monkeypatch.setattr("koda.checkpoint._MAX_FILE_BYTES", 1000)
    c, before, after = _turn(tmp_path, {"table.csv": "x" * 5000, "small.db": "y" * 900, "dist/app.js": "1\n", ".vscode/s.json": "{}"},
                             lambda: (_write(tmp_path, {"table.csv": "x" * 10, "small.db": "y" * 2000}), _git(tmp_path, "init", "-q")), git=False)
    assert c.changes(before, after) == []
    c.undo(before, after)
    assert (tmp_path / "table.csv").stat().st_size == 10 and (tmp_path / "small.db").stat().st_size == 2000 and (tmp_path / "dist/app.js").exists()


# --- putting back, whatever happened to the path ---

def test_undo_when_names_and_kinds_changed(tmp_path):
    def change():
        (tmp_path / "src/Button.tsx").rename(tmp_path / "src/button.tsx")       # one file on a file system that ignores case
        (tmp_path / "tool").unlink()
        _write(tmp_path, {"tool/main.sh": "x\n"})
        (tmp_path / "link").unlink()
        _write(tmp_path, {"link/own.txt": "x\n"})
        (tmp_path / "locked").unlink()
        _write(tmp_path, {"locked": "2\n", ":memory:": "2\n"})
        (tmp_path / "locked").chmod(0o444)
        (tmp_path / "private").unlink()

    _write(tmp_path, {"real/a": "1\n", "private": "p\n"})
    (tmp_path / "link").symlink_to("real")
    (tmp_path / "private").chmod(0o600)
    c, before, after = _turn(tmp_path, {"src/Button.tsx": "x\n", "tool": "t\n", "locked": "1\n", ":memory:": "1\n"}, change)
    restored, skipped = c.undo(before, after)
    assert skipped == []
    assert sorted(os.listdir(tmp_path / "src")) == ["Button.tsx"] and (tmp_path / "tool").read_text() == "t\n"
    assert os.readlink(tmp_path / "link") == "real" and (tmp_path / "locked").read_text() == "1\n" and (tmp_path / ":memory:").read_text() == "1\n"
    assert (tmp_path / "private").stat().st_mode & 0o777 == 0o600


def test_one_path_that_cannot_go_back_does_not_stop_the_others(tmp_path, monkeypatch):
    c, before, after = _turn(tmp_path, {"a": "1\n", "b": "1\n", "c": "1\n"}, lambda: _write(tmp_path, {"a": "2\n", "b": "2\n", "c": "2\n"}))
    real = Checkpoints._write_back

    def one_fails(self, snap, path, target):
        if path == "b":
            raise PermissionError(path)
        real(self, snap, path, target)

    monkeypatch.setattr(Checkpoints, "_write_back", one_fails)
    assert c.undo(before, after) == (["a", "c"], ["b"])


# --- odd workspaces ---

def test_submodule_that_is_not_checked_out(tmp_path):
    lib, top = tmp_path / "lib", tmp_path / "top"
    _write(lib, {"x.py": "1\n"})
    _git(lib, "init", "-q"); _git(lib, "add", "-A"); _git(lib, "commit", "-qm", "x")
    _write(top, {"a.py": "1\n"})
    _git(top, "init", "-q"); _git(top, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "vendor/lib"); _git(top, "add", "a.py"); _git(top, "commit", "-qm", "x")
    _git(tmp_path, "clone", "-q", str(top), "clone")
    from koda.files import project_files
    assert set(project_files(tmp_path / "clone")) == {".gitmodules", "a.py"}


def test_installed_packages_do_not_flood_the_list(tmp_path):
    from koda.files import project_files
    _git(tmp_path, "init", "-q")
    _write(tmp_path, {"src/a.js": "1\n", "node_modules/x/i.js": "1\n", "web/node_modules/y/i.js": "1\n", "build/kept.txt": "tracked\n"})
    _git(tmp_path, "add", "-f", "build/kept.txt")
    assert set(project_files(tmp_path)) == {"src/a.js", "build/kept.txt"}


def test_long_list_of_changes_is_cut_for_the_verifier(tmp_path):
    c, before, after = _turn(tmp_path, {"a": "1\n"}, lambda: _write(tmp_path, {f"gen/{i:03d}.txt": "x\n" for i in range(200)}))
    changed, diff = c.evidence(before, after)
    assert len(changed) == 61 and "140개" in changed[-1]


def test_store_recovers_from_a_stale_lock_and_a_new_repository(tmp_path):
    _write(tmp_path, {"a": "1\n"})
    _git(tmp_path, "init", "-q"); _git(tmp_path, "add", "-A"); _git(tmp_path, "commit", "-qm", "x")
    c = Checkpoints(tmp_path)
    assert isinstance(c.take(), str)
    (c.dir / f"index-{os.getpid()}.lock").touch()
    assert isinstance(c.take(), str)
    import shutil
    shutil.rmtree(tmp_path / ".git")            # the user starts the repository anew: borrowed objects are gone
    _git(tmp_path, "init", "-q")
    assert isinstance(Checkpoints(tmp_path).take(), str)


def test_unreadable_files_and_sockets_do_not_stop_a_snapshot(tmp_path):
    import socket
    _write(tmp_path, {"a": "1\n", "locked": "1\n"})
    (tmp_path / "locked").chmod(0)
    os.mkfifo(tmp_path / "pipe")
    try:
        c = Checkpoints(tmp_path)
        before = c.take()
        assert isinstance(before, str)
        _write(tmp_path, {"a": "2\n"})
        assert c.changes(before, c.take(before)) == [("M", "a")]
    finally:
        (tmp_path / "locked").chmod(0o644)
    del socket


def test_secrets_in_the_diff_are_masked(tmp_path):
    c, before, after = _turn(tmp_path, {"settings.py": "x = 1\n"}, lambda: _write(tmp_path, {"settings.py": "x = 1\nAPI_KEY=9f8e7d6c5b4a39281706\n"}))
    assert "9f8e7d6c5b4a" not in c.evidence(before, after)[1]


def test_evidence_without_git_is_masked_too(tmp_path):
    (tmp_path / "a.txt").write_text("one\n")
    c = Checkpoints(tmp_path)
    before = snapshot(tmp_path)
    (tmp_path / "a.txt").write_text("one\ntoken ghp_" + "a1" * 12 + "\n")
    changed, diff = c.evidence(before, c.take(like=before))
    assert changed == ["M a.txt"] and "ghp_" not in diff and "[REDACTED]" in diff
