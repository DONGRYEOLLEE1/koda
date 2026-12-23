from __future__ import annotations

import os
import subprocess

import pytest

from koda.checkpoint import Checkpoints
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
        monkeypatch.setattr(Checkpoints, "_ready", lambda self: (_ for _ in ()).throw(OSError("no git")))
    c = Checkpoints(tmp_path)
    before = c.take()
    _write(tmp_path, {".env": "TOKEN=second-secret\n", "keys/server.pem": "second-secret\n", "a.py": "2\n"})
    changed, diff = c.evidence(before, c.take(before), _Log(".env", "a.py"))
    assert any(".env" in line for line in changed) and "M a.py" in changed and "secret" not in diff.replace("content not shown", "")
    if git:
        stored = subprocess.run(["git", "cat-file", "--batch-all-objects", "--batch"], cwd=tmp_path, env={**os.environ, "GIT_DIR": str(c.dir)}, capture_output=True).stdout
        assert b"secret" not in stored and b"2\n" in stored
