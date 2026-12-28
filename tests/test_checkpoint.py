from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import unicodedata
from types import SimpleNamespace
from uuid import uuid4

import pytest

from koda import checkpoint
from koda.agent.toollog import ToolLog
from koda.checkpoint import TOO_SLOW, Checkpoints
from koda.config import store_of
from koda.files import is_test, project_files
from koda.session import Session
from koda.workspace import Workspace

NOT_KEPT = " (비밀값 파일이거나 아주 크거나 git 이 무시하는 폴더에 있어 내용은 기록하지 않음)"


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


def _folders(root):
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_dir() and not {".git", ".koda"} & set(p.relative_to(root).parts)}


class Turn:
    """A turn without an agent: run() does something while a command is at work, edit() and delete() what an edit tool does. Whatever else happens is somebody else's doing."""

    def __init__(self, root, log=None):
        self.root, self.store, self.log = root, Checkpoints(root), log or ToolLog(root)
        self.before = self.store.take()

    def _call(self, name, args, act):
        call = uuid4()
        self.log.on_tool_start({"name": name}, "", run_id=call, inputs=args)
        act()
        self.log.on_tool_end("exit_code=0\nok", run_id=call)
        return self

    def run(self, act, command="make"):
        return self._call("run_command", {"command": command}, act)

    def writes(self, files):
        return self.run(lambda: _write(self.root, files))

    def edit(self, path, data):
        return self._call("write_file", {"path": path}, lambda: _write(self.root, {path: data}))

    def delete(self, path, act):
        return self._call("delete_path", {"path": path}, act)

    def somebody(self, act):
        """At a moment when nothing of the turn is at work."""
        time.sleep(0.2)
        act()
        time.sleep(0.2)
        return self

    def end(self):
        self.after = self.store.take(self.before)
        return self

    def evidence(self):
        return self.store.evidence(self.before, self.after, self.log)

    @property
    def told(self):
        return self.evidence()[0]

    def record(self):
        return self.store.record(self.before, self.after, self.log)

    def undo(self):
        restored, left, self.aside = self.store.undo(self.record())
        return restored, left


@pytest.mark.parametrize("inside_git", [True, False])
def test_evidence_and_undo(tmp_path, inside_git):
    _write(tmp_path, {"a.py": "x = 1\n", "gone.txt": "bye\n", "crlf.txt": b"a\r\nb\r\n", "run.sh": "echo hi\n", "bin.dat": b"\x00\x01"})
    (tmp_path / "run.sh").chmod(0o755)
    if inside_git:
        _git(tmp_path, "init", "-q"); _git(tmp_path, "add", "-A"); _git(tmp_path, "commit", "-qm", "x")
        index = (tmp_path / ".git" / "index").read_bytes()
    turn = Turn(tmp_path)

    def work():
        _write(tmp_path, {"a.py": "x = 2\n", "pkg/new.py": "y = 1\n", "crlf.txt": b"a\r\nB\r\n", "run.sh": "echo bye\n", "bin.dat": b"\x00\x02"})
        (tmp_path / "gone.txt").unlink()

    changed, diff = turn.run(work).end().evidence()
    assert changed == ["M a.py", "M bin.dat", "M crlf.txt", "D gone.txt", "A pkg/new.py", "M run.sh"]
    assert "-x = 1" in diff and "+x = 2" in diff and "+y = 1" in diff and "-bye" in diff and "Binary files" in diff

    assert turn.store.plan(turn.record()) == ([("M", "a.py"), ("M", "bin.dat"), ("M", "crlf.txt"), ("A", "pkg/new.py"), ("M", "run.sh"), ("D", "gone.txt")], [])
    assert turn.undo() == (["a.py", "bin.dat", "crlf.txt", "gone.txt", "pkg/new.py", "run.sh"], [])
    assert (tmp_path / "a.py").read_text() == "x = 1\n" and (tmp_path / "gone.txt").read_text() == "bye\n"
    assert (tmp_path / "crlf.txt").read_bytes() == b"a\r\nb\r\n" and (tmp_path / "bin.dat").read_bytes() == b"\x00\x01"
    assert not (tmp_path / "pkg").exists() and os.access(tmp_path / "run.sh", os.X_OK)
    assert (tmp_path / turn.aside / "a.py").read_text() == "x = 2\n" and (tmp_path / turn.aside / "pkg/new.py").read_text() == "y = 1\n"      # nothing is deleted
    if inside_git:
        assert (tmp_path / ".git" / "index").read_bytes() == index          # the user's index was never touched
        assert subprocess.run(["git", "status", "--porcelain"], cwd=tmp_path, capture_output=True, text=True).stdout == ""   # and .koda does not show


def test_changes_inside_nested_repositories_are_seen(tmp_path):
    # A folder that holds several repositories is a normal workspace, and git add would only record that a repository is there.
    for name in ("one", "two"):
        _repo(tmp_path / name, {"src/a.py": "x = 1\n", ".gitignore": "out/\n"}, commit=False)
    changed, diff = Turn(tmp_path).writes({"one/src/a.py": "x = 2\n", "two/out/log.txt": "noise\n"}).end().evidence()
    assert changed == ["M one/src/a.py"] and "+x = 2" in diff


def test_noise_is_left_out_and_large_files_are_only_named(tmp_path, monkeypatch):
    monkeypatch.setattr(checkpoint, "LARGE_BYTES", 1000)
    _write(tmp_path, {"a.py": "1\n", "data.bin": b"\x01" * 5000, "old.bin": b"\x01" * 5000})

    def work():
        _write(tmp_path, {".pytest_cache/v/lastfailed": "{}", "__pycache__/a.pyc": b"\x00", "weights.bin": b"\x01" * 5000, "data.bin": b"\x02" * 6000, "node_modules/x/i.js": "1", "b.py": "2\n"})
        (tmp_path / "old.bin").unlink()

    turn = Turn(tmp_path).run(work).end()
    assert turn.told == ["A b.py", "A weights.bin" + NOT_KEPT, "D old.bin" + NOT_KEPT, "M data.bin" + NOT_KEPT]
    assert turn.undo() == (["b.py"], ["data.bin", "old.bin", "weights.bin"])


def test_project_filters_do_not_change_the_bytes(tmp_path):
    _repo(tmp_path, {".gitattributes": "* text=auto eol=lf\n*.big filter=lfs diff=lfs merge=lfs -text\n", "a.txt": b"1\r\n2\r\n", "w.big": "data"}, commit=False)
    Turn(tmp_path).writes({"a.txt": b"1\r\n3\r\n", "w.big": "changed"}).end().undo()
    assert (tmp_path / "a.txt").read_bytes() == b"1\r\n2\r\n" and (tmp_path / "w.big").read_text() == "data"


def test_without_git_the_verifier_still_gets_a_diff(tmp_path, monkeypatch):
    _write(tmp_path, {"a.py": "x = 1\n", "b.py": "1\n", ".env": "A=1\n"})
    monkeypatch.setenv("PATH", "/nonexistent")
    turn = Turn(tmp_path).somebody(lambda: _write(tmp_path, {"b.py": "2\n"})).edit("a.py", "x = 2\n").edit("node_modules/x.js", "1\n").end()
    assert isinstance(turn.before, dict)
    changed, diff = turn.evidence()
    assert changed == ["M a.py", "A node_modules/x.js" + NOT_KEPT] and "+x = 2" in diff and "b.py" not in diff


@pytest.mark.parametrize("path, yes", [
    ("tests/test_a.py", True), ("tests/conftest.py", True), ("test.py", True), ("a_test.go", True), ("src/x.test.ts", True), ("e2e/login.spec.js", True), ("src/FooTest.java", True), ("spec/a_spec.rb", True), ("ui/__snapshots__/a.test.js.snap", True), ("render/testdata/want.txt", True), ("conftest.py", True), ("cypress/e2e/login.cy.ts", True), ("MyApp.Tests/UnitTest1.cs", True), ("app/src/androidTest/Login.kt", True), ("tests/expected/out.json", True), ("tests/golden/a.txt", True), ("src/LoginSpec.scala", True),
    (".github/workflows/test.yml", False), ("requirements-test.txt", False), ("specs/login/spec.md", False), ("spec/openapi.yaml", False), ("koda.spec", False), ("tests/e2e/package-lock.json", False), ("latest.py", False), ("src/contest.py", False), ("Contest.java", False), ("test-results.xml", False), ("src/testing.py", False), ("src/snapshots/service.ts", False), ("data/snapshots/2026-12-01.json", False), ("oci/spec.go", False), ("src/tool_spec.py", False), ("docs/expected/a.json", False)])
def test_what_counts_as_a_test(path, yes):
    assert is_test(path) is yes


@pytest.mark.parametrize("git", [True, False])
def test_old_tests_that_were_changed(tmp_path, monkeypatch, git):
    lines = "".join(f"assert f({i}) == {i}\n" for i in range(20))
    _write(tmp_path, {f"tests/{name}.py": lines for name in ("changed", "gone", "theirs", "longer", "spaces", "same")} | {"src.py": lines, "tests/설정.py": "포트 = 80\n".encode("cp949")})
    if not git:
        monkeypatch.setattr(Checkpoints, "_ready", lambda self, first: (_ for _ in ()).throw(OSError("no git")))
    turn = Turn(tmp_path).edit("tests/changed.py", lines.replace("f(3) == 3", "f(3) == 4").replace("f(4) == 4", "f(4) == 5")).edit("tests/longer.py", lines + "assert f(20) == 20\n").edit("tests/spaces.py", "\n" + lines.replace("assert", "    assert "))
    turn.edit("tests/new.py", "x\n").edit("tests/new.py", "y\n").edit("src.py", "").edit("tests/설정.py", "포트 = 81\n".encode("cp949"))
    turn.somebody(lambda: _write(tmp_path, {"tests/theirs.py": "1\n"})).delete("tests/gone.py", (tmp_path / "tests/gone.py").unlink).end()
    assert turn.store.old_tests(turn.before, turn.after, turn.log) == {"tests/changed.py": 2, "tests/gone.py": 20, "tests/설정.py": 1}


def test_old_tests_of_a_request_that_was_broken_off_and_goes_on(tmp_path):
    _repo(tmp_path, {"tests/a.py": "assert x == 1\n", "tests/b.py": "assert y == 1\n"})
    first = Turn(tmp_path).edit("tests/a.py", "assert x == 2\n").edit("tests/new.py", "assert z == 1\n").end()
    record = first.record()
    then = Turn(tmp_path).edit("tests/b.py", "assert y == 2\n").edit("tests/new.py", "assert z == 2\n").end()
    assert then.store.old_tests(then.before, then.after, then.log, [record]) == {"tests/a.py": 1, "tests/b.py": 1}         # new.py is the request's own
    assert then.store.old_tests(then.before, then.after, then.log) == {"tests/b.py": 1, "tests/new.py": 1}


def test_a_blank_inside_what_a_test_expects_counts(tmp_path):
    _repo(tmp_path, {"tests/a.py": "def test_a():\n    assert won(5) == '5 원'\n    assert won(6) == '6 원'\n"})
    turn = Turn(tmp_path).edit("tests/a.py", "class TestA:\n    def test_a(self):\n        assert won(6) == '6 원'\n        assert won(5) == '5원'\n").end()
    assert turn.store.old_tests(turn.before, turn.after, turn.log) == {"tests/a.py": 2}       # and the first line, which has got a self


def test_a_test_that_only_got_another_place_was_not_changed(tmp_path):
    lines = "".join(f"assert f({i}) == {i}\n" for i in range(20))
    _repo(tmp_path, {"tests/a.py": lines, "tests/b.py": lines.replace("f", "g")})
    turn = Turn(tmp_path).run(lambda: ((tmp_path / "tests/a.py").rename(tmp_path / "tests/c.py"), (tmp_path / "tests/b.py").rename(tmp_path / "tests/d.py"))).edit("tests/d.py", lines.replace("f", "g").replace("== 7", "== 8")).end()
    assert turn.store.old_tests(turn.before, turn.after, turn.log) == {"tests/b.py": 1}


@pytest.mark.parametrize("git", [True, False])
def test_whether_the_project_used_a_word_before(tmp_path, monkeypatch, git):
    _write(tmp_path, {"cli.py": "sub.add_parser('daily_report')\nreportage = 1\ntotal = []\n", "docs/a.md": "GET /api/items\n"})
    if not git:
        monkeypatch.setattr(Checkpoints, "_ready", lambda self, first: (_ for _ in ()).throw(OSError("no git")))
    turn = Turn(tmp_path).edit("cli.py", "sub.add_parser('summary')\n").end()
    assert [turn.store.had(turn.before, word) for word in ("report", "daily", "docs", "api", "summary", "low", "repo", "total")] == [True] * 4 + [False] * 4        # total is only a variable
    assert turn.store.had(turn.after, "summary") and not turn.store.had(turn.after, "report") and turn.store.had(TOO_SLOW, "low")


@pytest.mark.parametrize("git", [True, False])
def test_diff_of_a_file_in_another_encoding_can_be_read(tmp_path, monkeypatch, git):
    _write(tmp_path, {"설정.ini": "이름 = 서버\n포트 = 80\n".encode("cp949"), "a.md": "가나다\n"})
    if not git:
        monkeypatch.setattr(Checkpoints, "_ready", lambda self, first: (_ for _ in ()).throw(OSError("no git")))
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
    assert turn.before == turn.after == TOO_SLOW and len(tried) == 1
    changed, diff = turn.evidence()             # an empty list would tell the verifier that nothing was done
    assert "변경 목록을 만들지 못했다" in changed[0] and changed[1:] == ["M a.py" + NOT_KEPT] and diff == ""
    assert Checkpoints(tmp_path).take() == TOO_SLOW and len(tried) == 1         # nor does the next turn wait for it
    monkeypatch.setattr(checkpoint, "_too_large", {})
    monkeypatch.setattr("koda.files.subprocess.run", real)
    assert isinstance(Checkpoints(tmp_path).take(), str)


def test_large_folder_is_finished_by_the_next_turns(tmp_path, monkeypatch):
    _write(tmp_path, {f"{i}.txt": f"{i}\n" for i in range(9)})
    clock = iter(range(0, 10_000, 20))
    monkeypatch.setattr(checkpoint, "_BATCH", 3)
    monkeypatch.setattr(checkpoint, "time", SimpleNamespace(monotonic=lambda: next(clock), time=time.time, strftime=time.strftime))
    store = Checkpoints(tmp_path)
    assert store.take() == TOO_SLOW                 # two parts take longer than the limit, but what was read stays read
    listed = store._git("ls-files").decode().split()
    assert listed == ["0.txt", "1.txt", "2.txt"]
    monkeypatch.undo()
    assert isinstance(Checkpoints(tmp_path).take(), str)


def test_number_of_git_processes_does_not_grow_with_the_files(tmp_path, monkeypatch):
    counts, real = [], subprocess.run
    monkeypatch.setattr("koda.checkpoint.subprocess.run", lambda argv, *a, **k: (counts.append(argv), real(argv, *a, **k))[1])

    def processes(n):
        root = _repo(tmp_path / str(n), {f"src/{i}.py": f"x = {i}\n" for i in range(n)})
        turn = Turn(root)

        def work():
            _write(root, {**{f"src/{i}.py": f"y = {i}\n" for i in range(n)}, **{f"new/{i}.py": f"z = {i}\n" for i in range(n)}})
            (root / "src/0.py").unlink()

        counts.clear()
        turn.run(work).end()
        record = turn.record()
        kept = len(counts)
        assert len(turn.store.undo(record)[0]) == 2 * n
        return kept, len(counts) - kept

    assert processes(2) == processes(30) and processes(3)[1] <= 3


# --- files git ignores, and secrets ---

def test_ignored_file_that_was_edited_is_seen_and_undone(tmp_path):
    _repo(tmp_path, {".gitignore": "*.local.json\n*.log\nout/\n", "config.local.json": '{"port": 8080}\n', "app.log": "1\n", "out/x.txt": "1\n"}, commit=False)
    turn = Turn(tmp_path).edit("./config.local.json", '{"port": 9090}\n').writes({"app.log": "1\n2\n", "out/x.txt": "2\n"}).end()
    changed, diff = turn.evidence()
    assert changed == ["M config.local.json"] and "9090" in diff       # not the log a test run writes, nor build output
    assert turn.undo() == (["config.local.json"], ["app.log", "out/x.txt"])         # but the user hears that they stay
    assert "8080" in (tmp_path / "config.local.json").read_text() and (tmp_path / "app.log").read_text() == "1\n2\n"


def test_ignored_files_come_back_with_their_folder(tmp_path):
    _repo(tmp_path, {".gitignore": "*.local.json\ndata/\n", "conf/a.json": "1\n", "conf/b.local.json": "2\n", "more/c.local.json": "3\n", "more/d.json": "4\n", "data/x.csv": "5\n"})
    old = _tree(tmp_path)

    def remove(*names):
        def act():
            for name in names:
                (tmp_path / name).unlink()
                (tmp_path / name).parent.rmdir() if not os.listdir((tmp_path / name).parent) else None
        return act

    turn = Turn(tmp_path).delete("conf", remove("conf/a.json", "conf/b.local.json")).run(remove("more/c.local.json", "more/d.json", "data/x.csv")).end()
    assert turn.told == ["D conf/a.json", "D conf/b.local.json", "D more/d.json", "D data/" + NOT_KEPT]
    assert turn.undo() == (["conf/a.json", "conf/b.local.json", "more/c.local.json", "more/d.json"], ["data/"])
    assert _tree(tmp_path) == {name: data for name, data in old.items() if name != "data/x.csv"}


def test_workspace_that_an_outer_repository_ignores(tmp_path):
    # A home folder kept in git with "*" in .gitignore, or a listed playground/
    _repo(tmp_path, {".gitignore": "*\n", "play/a.py": "x = 1\n", "play/node_modules/x.js": "1"}, commit=False)
    assert Turn(tmp_path / "play").writes({"a.py": "x = 2\n"}).end().told == ["M a.py"]
    assert Workspace(tmp_path / "play").search_text("x = 2").hits == ["a.py:1:x = 2"]


@pytest.mark.parametrize("git", [True, False])
def test_credentials_are_never_copied(tmp_path, monkeypatch, git):
    _write(tmp_path, {".env": "TOKEN=first-secret\n", "keys/server.pem": "first-secret\n", "a.py": "1\n"})
    if not git:
        monkeypatch.setattr(Checkpoints, "_ready", lambda self, first: (_ for _ in ()).throw(OSError("no git")))
    turn = Turn(tmp_path).edit(".env", "TOKEN=second-secret\n").writes({"keys/server.pem": "second-secret\n", "a.py": "2\n"}).end()
    changed, diff = turn.evidence()
    assert [line.split(" (")[0] for line in sorted(changed)] == ["M .env", "M a.py", "M keys/server.pem"] and "secret" not in diff
    if git:
        stored = subprocess.run(["git", "cat-file", "--batch-all-objects", "--batch"], cwd=tmp_path, env={**os.environ, "GIT_DIR": str(turn.store.dir)}, capture_output=True).stdout
        assert b"secret" not in stored and b"2\n" in stored


def test_code_about_credentials_is_kept_like_other_code(tmp_path):
    _repo(tmp_path, {"app/credentials/page.tsx": "export const title = 'Keys'\n", "src/credentials.py": "def load(): ...\n"})
    turn = Turn(tmp_path).edit("app/credentials/page.tsx", "export const title = 'Tokens'\n").run((tmp_path / "src/credentials.py").unlink).end()
    changed, diff = turn.evidence()
    assert changed == ["M app/credentials/page.tsx", "D src/credentials.py"] and "+export const title = 'Tokens'" in diff
    assert turn.undo() == (["app/credentials/page.tsx", "src/credentials.py"], [])


def test_link_to_credentials_is_kept_because_it_holds_none(tmp_path):
    root = _repo(tmp_path / "ws", {"a.py": "1\n"})
    _write(tmp_path, {"shared/.env": "TOKEN=first-secret\n"})
    turn = Turn(root).run(lambda: (root / ".env").symlink_to("../shared/.env")).end()
    changed, diff = turn.evidence()
    assert changed == ["A .env"] and "+../shared/.env" in diff and "secret" not in diff
    assert turn.undo() == ([".env"], []) and not (root / ".env").is_symlink() and (tmp_path / "shared/.env").exists()


@pytest.mark.parametrize("name", [".env.local", "model.bin", "out/report.html"])
def test_deleting_what_no_snapshot_holds_is_told_and_stops_an_undo(tmp_path, name):
    _repo(tmp_path, {".gitignore": "out/\n", "a.py": "1\n", name: b"\1" * (11_000_000 if name.endswith(".bin") else 10)}, commit=False)
    turn = Turn(tmp_path).delete(name, (tmp_path / name).unlink).end()
    assert turn.told == [f"D {name}{NOT_KEPT}"] and turn.undo() == ([], [name])


# --- folders without files, and modes ---

@pytest.mark.parametrize("git", [True, False])
def test_folder_without_files_is_work_too(tmp_path, git):
    (tmp_path / "old/deep").mkdir(parents=True)
    (tmp_path / "gone").mkdir()
    _repo(tmp_path, {"a.py": "1\n"}) if git else _write(tmp_path, {"a.py": "1\n"})
    turn = Turn(tmp_path)._call("create_dir", {"path": "src/components"}, lambda: (tmp_path / "src/components").mkdir(parents=True))
    turn.run(lambda: ((tmp_path / "made").mkdir(), (tmp_path / "gone").rmdir())).delete("old", lambda: ((tmp_path / "old/deep").rmdir(), (tmp_path / "old").rmdir())).somebody((tmp_path / "mine").mkdir).end()
    assert turn.told == ["D gone/", "A made/", "D old/deep/", "A src/components/"]
    assert turn.undo() == (["gone/", "made/", "old/deep/", "src/components/"], ["mine/"]) and _folders(tmp_path) == {"old", "old/deep", "gone", "mine"}


def test_folder_that_stays_behind_is_told(tmp_path):
    _repo(tmp_path, {"a.py": "1\n", "old/x.py": "1\n"})
    turn = Turn(tmp_path).edit("scratch/t.py", "1\n").delete("scratch/t.py", lambda: (tmp_path / "scratch/t.py").unlink()).run((tmp_path / "old/x.py").unlink).end()
    assert turn.told == ["D old/x.py", "A scratch/"]            # old/ was there before
    assert turn.undo() == (["old/x.py", "scratch/"], []) and _folders(tmp_path) == {"old"}


def test_mode_of_a_file_is_told_and_goes_back(tmp_path):
    names = ("notes.txt", "was.txt", "run.sh", "server.key", "other.txt")
    _repo(tmp_path, {name: "1\n" for name in names})
    (tmp_path / "was.txt").chmod(0o600)
    (tmp_path / "run.sh").chmod(0o755)
    modes = lambda: {name: (tmp_path / name).stat().st_mode & 0o777 for name in names}
    before = modes()
    turn = Turn(tmp_path).run(lambda: [(tmp_path / name).chmod(mode) for name, mode in zip(names, (0o600, 0o644, 0o700, 0o600))]).somebody(lambda: (tmp_path / "other.txt").chmod(0o600)).end()
    assert turn.told == ["M notes.txt (권한 644 → 600)", "M run.sh (권한 755 → 700)", "M was.txt (권한 600 → 644)", "M server.key" + NOT_KEPT]
    assert turn.undo() == (["notes.txt", "run.sh", "was.txt"], ["other.txt", "server.key"])
    assert modes() == {**before, "server.key": 0o600, "other.txt": 0o600}

def test_files_that_only_come_into_view_are_not_new(tmp_path):
    _repo(tmp_path, {".gitignore": "data/\nnotes.local.md\n", "data/big.csv": "1\n", "notes.local.md": "mine\n"}, commit=False)
    turn = Turn(tmp_path).writes({".gitignore": ""}).end()
    assert turn.told == ["M .gitignore"] and turn.undo() == ([".gitignore"], [])
    assert (tmp_path / "data/big.csv").exists() and (tmp_path / "notes.local.md").exists()


def test_files_that_leave_the_view_are_not_deleted(tmp_path):
    _repo(tmp_path, {".gitignore": "", "docs/todo.md": "old\n"}, commit=False)
    turn = Turn(tmp_path).writes({".gitignore": "docs/\n"}).end()
    assert turn.told == ["M .gitignore"]
    record = turn.record()
    _write(tmp_path, {"docs/todo.md": "written since\n"})
    assert turn.store.undo(record)[:2] == ([".gitignore"], []) and (tmp_path / "docs/todo.md").read_text() == "written since\n"


def test_size_limit_and_git_init_do_not_make_or_delete_files(tmp_path, monkeypatch):
    monkeypatch.setattr(checkpoint, "LARGE_BYTES", 1000)
    _write(tmp_path, {"table.csv": "x" * 5000, "small.db": "y" * 900, "dist/app.js": "1\n", ".vscode/s.json": "{}"})
    turn = Turn(tmp_path).run(lambda: (_write(tmp_path, {"table.csv": "x" * 10, "small.db": "y" * 2000}), _git(tmp_path, "init", "-q"))).end()
    assert turn.told == ["M small.db" + NOT_KEPT, "M table.csv" + NOT_KEPT] and "small.db" not in turn.evidence()[1]
    assert turn.undo() == (["small.db"], ["table.csv"])         # of the file that became too large the old content is known
    assert (tmp_path / "table.csv").stat().st_size == 10 and (tmp_path / "small.db").stat().st_size == 900 and (tmp_path / "dist/app.js").exists()


@pytest.mark.parametrize("junk, ignore, new", [("tests/__pycache__/t.pyc", "__pycache__/\n", "tests/test_app.py"), ("docs/.DS_Store", ".DS_Store\n", "docs/guide.md"), ("logs/a.log", "*.log\n", "logs/README.md")])
def test_new_file_beside_ignored_ones_is_seen(tmp_path, junk, ignore, new):
    # git names a folder with nothing but ignored files in it as if the folder were ignored.
    _repo(tmp_path, {".gitignore": ignore, "a.py": "1\n", junk: "x"})
    turn = Turn(tmp_path).writes({new: "text\n"}).end()
    assert turn.told == [f"A {new}"] and turn.undo() == ([new], []) and not (tmp_path / new).exists() and (tmp_path / junk).exists()


@pytest.mark.parametrize("ignore, tracked", [("__pycache__/\n", True), ("__pycache__/\n", False), ("old/\n", True)])
def test_deletion_that_leaves_only_ignored_files_is_seen(tmp_path, ignore, tracked):
    _repo(tmp_path, {".gitignore": ignore, "old/legacy.py": "def f(): pass\n", "old/__pycache__/l.pyc": "x"}, commit=False)
    if tracked:
        _git(tmp_path, "add", "-f", "old/legacy.py")

    def remove():
        (tmp_path / "old/legacy.py").unlink()
        if tracked:
            _git(tmp_path, "update-index", "--force-remove", "old/legacy.py")       # as git rm does

    turn = Turn(tmp_path).run(remove).end()
    assert turn.told == ["D old/legacy.py"] and turn.undo() == (["old/legacy.py"], []) and (tmp_path / "old/legacy.py").exists()


def test_build_folder_that_the_project_tracks_is_the_projects_own(tmp_path):
    _repo(tmp_path, {"build/dev.conf.js": "module.exports = {port: 8080}\n", "build/prod.conf.js": "module.exports = {}\n"})
    turn = Turn(tmp_path).run(lambda: ((tmp_path / "build/dev.conf.js").unlink(), _write(tmp_path, {"build/local.js": "1\n"}))).end()
    assert turn.told == ["D build/dev.conf.js", "A build/local.js"] and turn.undo() == (["build/dev.conf.js", "build/local.js"], [])


def test_folder_that_could_not_be_opened_is_not_empty(tmp_path):
    for with_git in (True, False):
        root = tmp_path / str(with_git)
        _write(root, {"a.py": "1\n", "survey/answers.csv": "the only copy\n"})
        if with_git:
            _git(root, "init", "-q")
        (root / "survey").chmod(0)
        try:
            turn = Turn(root).run(lambda: ((root / "survey").chmod(0o755), _write(root, {"a.py": "2\n"}))).end()
        finally:
            (root / "survey").chmod(0o755)
        assert turn.told == ["M a.py"] and turn.undo() == (["a.py"], []) and (root / "survey/answers.csv").exists()


# --- whose work it is ---

def test_what_others_do_meanwhile_is_theirs(tmp_path):
    _repo(tmp_path, {"a.py": "1\n", "notes.md": "one\ntwo\nthree\n", "own.md": "1\n", "gone.md": "1\n"})
    turn = Turn(tmp_path).edit("a.py", "2\n")
    turn.somebody(lambda: (_write(tmp_path, {"own.md": "2\n", "idea.md": "mine\n"}), (tmp_path / "gone.md").unlink(), (tmp_path / "notes.md").rename(tmp_path / "journal.md"))).end()
    assert turn.told == ["M a.py"]          # with no command in the turn not even the deletion can be its work
    assert turn.undo() == (["a.py"], ["gone.md", "idea.md", "journal.md", "notes.md", "own.md"])


@pytest.mark.parametrize("first", [True, False])
def test_file_that_somebody_else_edits_too_is_told_and_left_alone(tmp_path, first):
    _repo(tmp_path, {"shared.py": "limit = 1\n", "b.py": "1\n"})
    turn = Turn(tmp_path).edit("b.py", "2\n")
    user = "\ndef typed_by_the_user():\n    pass\n"
    if first:
        turn.somebody(lambda: _write(tmp_path, {"shared.py": "limit = 1\n" + user})).edit("shared.py", "limit = 2\n" + user)
    else:
        turn.edit("shared.py", "limit = 2\n").somebody(lambda: _write(tmp_path, {"shared.py": "limit = 2\n" + user}))
    turn.end()
    assert turn.told == ["M b.py", "M shared.py (이 턴 말고 다른 곳에서도 고쳤다)"] and "+limit = 2" in turn.evidence()[1]
    assert turn.undo() == (["b.py"], ["shared.py"]) and user in (tmp_path / "shared.py").read_text()


def test_edit_stays_the_turns_whatever_touches_the_file(tmp_path):
    # A sync client sets an attribute, a formatter in watch mode writes the same content again, and then a command of the turn formats the file.
    _repo(tmp_path, {"a.py": "x = 1\n", "b.py": "1\n"})
    turn = Turn(tmp_path).edit("a.py", "x=2\n").somebody(lambda: os.utime(tmp_path / "a.py")).edit("a.py", "x=3\n").edit("b.py", "2\n")
    turn.somebody(lambda: (tmp_path / "b.py").write_text("2\n")).writes({"a.py": "x = 3\n"}).end()
    assert turn.told == ["M a.py", "M b.py"] and turn.undo() == (["a.py", "b.py"], [])


def test_file_that_somebody_deletes_after_the_edit_stays_deleted(tmp_path):
    _repo(tmp_path, {"a.py": "1\n", "b.py": "1\n"})
    turn = Turn(tmp_path).edit("a.py", "2\n").edit("b.py", "2\n").somebody((tmp_path / "a.py").unlink).end()
    assert turn.told == ["D a.py (이 턴 말고 다른 곳에서도 고쳤다)", "M b.py"] and turn.undo() == (["b.py"], ["a.py"])


def test_folder_deleted_and_built_again_is_the_turns_work(tmp_path):
    _repo(tmp_path, {"dist/app.js": "1\n", "dist/old.js": "1\n"})
    turn = Turn(tmp_path).delete("dist", lambda: ((tmp_path / "dist/app.js").unlink(), (tmp_path / "dist/old.js").unlink(), (tmp_path / "dist").rmdir()))
    turn.writes({"dist/app.js": "2\n"}).end()
    assert turn.told == ["M dist/app.js", "D dist/old.js"] and turn.undo() == (["dist/app.js", "dist/old.js"], [])


def test_log_that_does_not_know_the_folder_still_claims_its_edits(tmp_path):
    _repo(tmp_path, {"a.py": "1\n", "b.py": "1\n", "old/x.py": "1\n"})
    turn = Turn(tmp_path, ToolLog()).edit("a.py", "2\n").delete("old", lambda: ((tmp_path / "old/x.py").unlink(), (tmp_path / "old").rmdir()))
    turn.somebody(lambda: _write(tmp_path, {"b.py": "2\n"})).end()
    assert turn.told == ["M a.py", "D old/x.py"] and turn.undo() == (["a.py", "old/x.py"], ["b.py"])


def test_store_is_not_emptied_under_another_session(tmp_path, monkeypatch):
    _repo(tmp_path, {"a.py": "1\n"})
    one, two = Session(tmp_path, "one"), Session(tmp_path, "two")
    with one.working():
        turn = Turn(tmp_path).edit("a.py", "2\n")
        monkeypatch.setattr(checkpoint, "_MAX_STORE_KB", 0)
        with two.working():
            Checkpoints(tmp_path).take()
        assert turn.end().told == ["M a.py"] and turn.undo() == (["a.py"], [])
    with two.working():
        before = store_of(tmp_path) / "checkpoints" / "old"
        before.touch()
        Checkpoints(tmp_path).take()
        assert not before.exists()          # nobody else needs it


def test_edits_of_another_session_are_not_claimed(tmp_path):
    _repo(tmp_path, {"a.py": "1\n", "b.py": "1\n"})
    a, b = Turn(tmp_path), Turn(tmp_path)
    a.run(lambda: b.edit("b.py", "2\n").edit("new.py", "1\n"), "pytest -q")         # b works while the tests of a run
    assert a.end().told == [] and a.record() is None
    assert b.end().told == ["M b.py", "A new.py"] and b.undo() == (["b.py", "new.py"], [])


def test_edits_of_another_koda_window_are_not_claimed(tmp_path):
    _repo(tmp_path, {"a.py": "1\n", "b.py": "1\n"})
    other = """
import sys
from pathlib import Path
from uuid import uuid4
from koda.agent.toollog import ToolLog
root = Path(sys.argv[1])
log = ToolLog(root)
for name, text in (("b.py", "2\\n"), ("new.py", "1\\n")):
    call = uuid4()
    log.on_tool_start({"name": "write_file"}, "", run_id=call, inputs={"path": name})
    (root / name).write_text(text)
    log.on_tool_end("ok", run_id=call)
"""
    source = checkpoint.Path(checkpoint.__file__).resolve().parents[1]
    turn = Turn(tmp_path).edit("a.py", "2\n")
    turn.run(lambda: subprocess.run([sys.executable, "-c", other, str(tmp_path)], check=True, env={**os.environ, "PYTHONPATH": str(source)}), "pytest -q")       # the other one works while the tests of this one run
    assert turn.end().told == ["M a.py"] and turn.undo() == (["a.py"], ["b.py", "new.py"])


@pytest.mark.parametrize("ahead", [-3.0, 0.4, 3600.0])
def test_file_system_with_a_clock_of_its_own(tmp_path, monkeypatch, ahead):
    fake = SimpleNamespace(time=lambda: time.time() - ahead, monotonic=time.monotonic, strftime=time.strftime)
    monkeypatch.setattr(checkpoint, "time", fake)
    monkeypatch.setattr("koda.agent.toollog.time", fake)
    monkeypatch.setattr(checkpoint, "_on_local_disk", lambda root: False)
    _repo(tmp_path, {"a.py": "1\n", "b.py": "1\n", "c.py": "1\n"})
    turn = Turn(tmp_path).edit("a.py", "2\n").writes({"b.py": "2\n"}).somebody(lambda: _write(tmp_path, {"c.py": "2\n"})).end()
    assert turn.told == ["M a.py", "M b.py"]


def test_file_system_that_counts_in_seconds(tmp_path, monkeypatch):
    whole = lambda times: [(float(int(m)), float(int(c))) for m, c in times]
    real, stat_of = checkpoint.trail, checkpoint.Path.stat
    monkeypatch.setattr(checkpoint, "_on_local_disk", lambda root: False)
    monkeypatch.setattr(checkpoint, "trail", lambda *a: whole(real(*a)))
    monkeypatch.setattr(checkpoint.Path, "stat", lambda self, **k: SimpleNamespace(st_ctime=float(int(stat_of(self, **k).st_ctime))) if self.name.startswith(".koda-clock-") else stat_of(self, **k))
    _repo(tmp_path, {"b.py": "1\n"})
    assert Turn(tmp_path).writes({"b.py": "2\n"}).end().told == ["M b.py"]


# --- renames ---

def test_renamed_folder_is_told_as_such_and_goes_back_whole(tmp_path):
    _repo(tmp_path, {".gitignore": "__pycache__/\n.env\n*.local.json\n", "app.py": "from src.core import go\n", "src/__init__.py": "", "src/core.py": "def go():\n    return 1\n\n\ndef stop():\n    return 0\n", "src/sub/util.py": "def u():\n    return 2\n",
                     "src/.env": "KEY=1\n", "src/__pycache__/core.pyc": "x", "src/conf.local.json": "{}\n", "src/logo.bin": b"\1" * 11_000_000})
    old = _tree(tmp_path)
    turn = Turn(tmp_path).run(lambda: (tmp_path / "src").rename(tmp_path / "lib"))
    turn.edit("lib/core.py", "def go():\n    return 3\n\n\ndef stop():\n    return 0\n").edit("app.py", "from lib.core import go\n").end()
    changed, diff = turn.evidence()
    assert changed == ["R src/ → lib/ (폴더 이름이 바뀜, 파일 3개)", "M app.py", "R src/core.py → lib/core.py (이름과 내용이 바뀜)"]
    assert "rename to lib/sub/util.py" in diff and "deleted file" not in diff and "-    return 1\n+    return 3" in diff
    assert turn.undo()[1] == [] and _tree(tmp_path) == old and not (tmp_path / "lib").exists()


@pytest.fixture(params=["folders", "times"])
def seen_by(request, monkeypatch):
    """How koda tells who has moved a folder: by its number on the disk, and in a project with too many folders by its times."""
    if request.param == "times":
        monkeypatch.setattr("koda.agent.toollog.folders", lambda root: None)


@pytest.mark.parametrize("later", [False, True])
def test_a_folder_somebody_renames_while_the_agent_edits_in_it_stays_theirs(tmp_path, later, seen_by):
    _write(tmp_path, {"web/index.html": "<p>1</p>\n" * 30, "web/style.css": "css", "b.py": "1"})
    turn = Turn(tmp_path).edit("web/index.html", "<p>1</p>\n" * 30 + "new\n").somebody(lambda: os.rename(tmp_path / "web", tmp_path / "site"))
    if later:       # which puts the time of the edit on the folder
        turn.edit("site/index.html", "<p>1</p>\n" * 30 + "newer\n")
    restored, left = turn.edit("b.py", "2").end().undo()
    assert "b.py" in restored and "site/style.css" in left and _tree(tmp_path)["site/style.css"] == b"css"
    assert later or _tree(tmp_path)["site/index.html"].endswith(b"new\n")


def test_an_edit_and_a_move_in_one_reply_go_back_together(tmp_path, seen_by):
    _write(tmp_path, before := {"src/app/main.py": "x = 1\n" * 30, "src/app/util.py": "1", "src/app/deep/a.py": "1"})
    for _ in range(3):          # some milliseconds lie between them
        turn = Turn(tmp_path).edit("src/app/main.py", "x = 1\n" * 30 + "y\n").run(lambda: os.rename(tmp_path / "src/app", tmp_path / "app")).end()
        assert turn.undo()[1] == [] and _tree(tmp_path) == {name: data.encode() for name, data in before.items()}


def test_a_folder_a_command_has_renamed_stays_the_turns_when_the_app_writes_into_it(tmp_path):
    _write(tmp_path, {"api/main.py": "import util", "api/util.py": "x = 1", "api/app.db": "0"})
    turn = Turn(tmp_path).run(lambda: os.rename(tmp_path / "api", tmp_path / "server")).somebody(lambda: _write(tmp_path, {"server/app.db": "1", "server/new.log": "x"})).end()
    assert "R api/ → server/ (폴더 이름이 바뀜, 파일 2개)" in turn.told
    turn.undo()
    assert {"api/main.py", "api/util.py"} <= _tree(tmp_path).keys() and _tree(tmp_path)["server/app.db"] == b"1"


@pytest.fixture
def dropped(tmp_path):
    """(a project, a function that puts the user's photos to a place in it)."""
    _write(tmp_path / "desk", {"photos/a.jpg": "a", "photos/b.jpg": "b"})
    root = tmp_path / "project"
    _write(root, {"index.html": "x", "public/logo.svg": "logo"})
    return root, lambda place: lambda: os.rename(tmp_path / "desk/photos", root / place)


@pytest.mark.parametrize("first", ["a command", "an edit"])
def test_a_folder_the_user_drops_into_the_project_stays_when_a_command_writes_into_it(dropped, first):
    root, drop = dropped
    turn = Turn(root)
    turn = turn.writes({"gallery.js": "1"}) if first == "a command" else turn.edit("gallery.js", "1")
    restored, left = turn.somebody(drop("photos")).writes({"photos/list.json": "[]"}).end().undo()
    assert restored == ["gallery.js", "photos/list.json"] and _tree(root) == {"index.html": b"x", "public/logo.svg": b"logo", "photos/a.jpg": b"a", "photos/b.jpg": b"b"} and "photos/a.jpg" in left


@pytest.mark.parametrize("place, moved, now", [("public/photos", ("public", "static"), "static/photos"), ("photos", ("photos", "public/photos"), "public/photos")])
def test_a_folder_the_user_has_dropped_in_stays_theirs_wherever_the_agent_moves_it(dropped, place, moved, now):
    root, drop = dropped
    turn = Turn(root).writes({"gallery.js": "1"}).somebody(drop(place)).run(lambda: os.rename(root / moved[0], root / moved[1])).end()
    assert not any("photos" in line for line in turn.told)
    restored, left = turn.undo()
    assert left == [f"{now}/a.jpg", f"{now}/b.jpg"] and _tree(root) == {"index.html": b"x", "public/logo.svg": b"logo", f"{now}/a.jpg": b"a", f"{now}/b.jpg": b"b"}


def test_what_stays_of_a_new_app_is_named(tmp_path):
    _repo(tmp_path, {"README.md": "x", ".gitignore": "node_modules/\n"})
    turn = Turn(tmp_path).run(lambda: _repo(tmp_path / "front", {"package.json": "{}", "node_modules/x/i.js": "1"}, commit=False)).end()
    assert turn.undo() == (["front/package.json"], ["front/.git/", "front/node_modules/"])


def test_a_large_file_that_git_ignores_is_named_beside_other_work_and_is_none_by_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(checkpoint, "_MAX_IGNORED_BYTES", 10)
    _repo(tmp_path, {"a.py": "1\n", ".gitignore": "*.db\n*.log\n.env\n", "app.db": "my notes, all of them", "x.log": "a long line of a log", ".env": "K=1"})
    turn = Turn(tmp_path).run(lambda: ((tmp_path / "app.db").unlink(), _write(tmp_path, {"a.py": "2\n"}))).end()
    assert turn.told == ["M a.py"] and turn.undo() == (["a.py"], ["app.db"])
    only_run = Turn(tmp_path).writes({"app.db": "written anew by the program", "x.log": "another long line of it", ".env": "K=refreshed"}).end()
    assert only_run.record() is None and only_run.told == [f"M .env{NOT_KEPT}"]


@pytest.mark.parametrize("git", [True, False])
def test_a_credential_goes_back_with_its_folder_also_when_all_else_in_it_was_written_anew(tmp_path, git):
    (_repo if git else _write)(tmp_path, before := {".gitignore": "node_modules/\n.env\n", "conf/app.py": "1\n", "conf/.env": "K=1", "conf/node_modules/x/i.js": "1"})
    turn = Turn(tmp_path).edit("conf/app.py", "quite another text\n").run(lambda: os.rename(tmp_path / "conf", tmp_path / "settings")).end()
    assert turn.undo()[1] == [] and _tree(tmp_path) == {name: data.encode() for name, data in before.items()} and not (tmp_path / "settings").exists()
    turn = Turn(tmp_path).run(lambda: ((tmp_path / "src").mkdir(), [os.rename(tmp_path / "conf" / n, tmp_path / "src" / n) for n in ("app.py", ".env")])).end()
    assert turn.undo()[1] == [] and _tree(tmp_path) == {name: data.encode() for name, data in before.items()}


def test_a_credential_the_user_moves_is_left_where_he_has_put_it(tmp_path):
    _write(tmp_path, {"a.py": "1\n", ".env": "K=1"})
    turn = Turn(tmp_path).edit("a.py", "2\n").somebody(lambda: ((tmp_path / "conf").mkdir(), os.rename(tmp_path / ".env", tmp_path / "conf/.env"))).run(lambda: None).end()
    turn.undo()
    assert _tree(tmp_path) == {"a.py": b"1\n", "conf/.env": b"K=1"}


@pytest.mark.parametrize("git", [True, False])
def test_everything_one_step_up_and_back(tmp_path, git):
    (_repo if git else _write)(tmp_path, before := {"README.md": "x", ".gitignore": "node_modules/\n.env\n", "front/a.js": "1\n" * 9, "front/src/b.js": "2\n" * 9, "front/.env": "K=1", "front/node_modules/x/i.js": "1"})
    turn = Turn(tmp_path).run(lambda: ([os.rename(p, tmp_path / p.name) for p in (tmp_path / "front").iterdir()], os.rmdir(tmp_path / "front"))).end()
    assert turn.undo()[1] == [] and _tree(tmp_path) == {name: data.encode() for name, data in before.items()}


def test_a_folder_a_command_renames_is_the_turns_whatever_is_edited_in_it(tmp_path, seen_by):
    _write(tmp_path, before := {"web/index.html": "<p>1</p>\n" * 30, "web/style.css": "css", "web/src/app.js": "let x = 1\n" * 30, "web/src/other.js": "1"})
    turn = Turn(tmp_path).edit("web/index.html", "<p>1</p>\n" * 30 + "new\n").edit("web/src/app.js", "let x = 1\n" * 30 + "new\n").edit("web/src/more/x.js", "1").run(lambda: os.rename(tmp_path / "web", tmp_path / "site"))
    time.sleep(0.2)
    turn.edit("site/index.html", "<p>1</p>\n" * 30 + "newer\n").end().undo()
    assert _tree(tmp_path) == {name: data.encode() for name, data in before.items()} and _folders(tmp_path) == {"web", "web/src"}


@pytest.mark.parametrize("outer", [False, True])
def test_a_repository_inside_the_project_moves_with_its_history(tmp_path, outer):
    if outer:
        _repo(tmp_path, {"README.md": "x"})
    _repo(tmp_path / "frontend", {"package.json": "{}", "src/app.js": "1"})
    turn = Turn(tmp_path).run(lambda: os.rename(tmp_path / "frontend", tmp_path / "web")).end()
    turn.undo()
    assert not (tmp_path / "web").exists() and (tmp_path / "frontend/.git/HEAD").exists() and _tree(tmp_path / "frontend") == {"package.json": b"{}", "src/app.js": b"1"}
    gone = Turn(tmp_path).run(lambda: shutil.rmtree(tmp_path / "frontend/.git")).end()
    assert gone.told == ["D frontend/.git/" + NOT_KEPT]


def test_folder_moved_in_from_elsewhere_is_new(tmp_path):
    root = _repo(tmp_path / "ws", {"a.py": "1\n"})
    _write(tmp_path, {"icons/logo.svg": "<svg/>\n", "icons/more/x.svg": "<svg></svg>\n"})
    time.sleep(0.12)
    turn = Turn(root).run(lambda: (tmp_path / "icons").rename(root / "icons")).edit("icons/logo.svg", "<svg>2</svg>\n").end()
    assert turn.told == ["A icons/logo.svg", "A icons/more/x.svg"]          # the files in it keep their old time stamps


@pytest.mark.parametrize("source, target", [("notes.local.md", "docs/notes.md"), ("out/report.html", "docs/report.html"), ("../elsewhere/survey.md", "docs/survey.md")])
def test_undo_never_deletes_the_only_copy_of_a_file(tmp_path, source, target):
    root = _repo(tmp_path / "ws", {".gitignore": "*.local.md\nout/\n", "docs/index.md": "# docs\n"})
    _write(root, {source: "three weeks of notes\n"})
    turn = Turn(root).run(lambda: (root / source).rename(root / target)).end()
    restored, left = turn.undo()
    assert not left and not (root / target).exists()
    if source.startswith(".."):         # nobody knows where it has come from
        assert restored == [target] and (root / turn.aside / target).read_text() == "three weeks of notes\n"
    else:
        assert source in restored and (root / source).read_text() == "three weeks of notes\n"


def test_a_credential_in_a_folder_whose_name_changes_its_case_is_no_loss(tmp_path):
    _write(tmp_path, {"web/a.py": "1\n", "web/.env": "K=1"})
    turn = Turn(tmp_path).run(lambda: (os.rename(tmp_path / "web", tmp_path / "x"), os.rename(tmp_path / "x", tmp_path / "Web"))).end()
    assert not [line for line in turn.told if ".env" in line] and turn.undo()[1] == [] and "web" in os.listdir(tmp_path)


def test_a_credential_that_git_ignores_is_named_when_a_command_moves_or_overwrites_it(tmp_path):
    _repo(tmp_path, before := {"a.py": "1\n", ".gitignore": ".env\n", ".env": "KEY=mine"})
    move = lambda: (os.mkdir(tmp_path / "src"), os.rename(tmp_path / ".env", tmp_path / "src/.env"))
    turn = Turn(tmp_path).run(lambda: (move(), _write(tmp_path, {"a.py": "2\n"}))).end()
    assert turn.told == ["M a.py", "R .env → src/.env (이름만 바뀜)"] and turn.undo()[1] == [] and _tree(tmp_path) == {name: data.encode() for name, data in before.items()}
    turn = Turn(tmp_path).run(lambda: _write(tmp_path, {"a.py": "2\n", ".env": "KEY=example"})).end()
    assert turn.told == ["M a.py", f"M .env{NOT_KEPT}"] and turn.undo()[1] == [".env"]
    by_itself = Turn(tmp_path).run(move).end()
    assert by_itself.told == ["R .env → src/.env (이름만 바뀜)"] and by_itself.undo() == ([".env"], []) and (tmp_path / ".env").exists()


@pytest.mark.parametrize("old, new, rule", [("dist", "docs", "dist/\n"), ("static/uploads", "public", "static/uploads/\n"), ("build", "tools", "")])
def test_an_ignored_folder_goes_back_from_a_name_that_is_not_ignored(tmp_path, old, new, rule):
    # Its files come into sight with the new name, so they look like the turn's own, and nobody has them but the disk.
    _write(tmp_path, before := {"a.py": "1\n", f"{old}/index.html": "mine", f"{old}/img/a.jpg": "mine"} | ({".gitignore": rule} if rule else {}))
    if rule:
        _git(tmp_path, "init", "-q")
    time.sleep(0.1)
    turn = Turn(tmp_path).run(lambda: os.rename(tmp_path / old, tmp_path / new)).writes({f"{new}/CNAME": "x"}).edit(f"{new}/about.html", "new").edit(f"{new}/index.html", "changed").end()
    changed, diff = turn.evidence()
    assert changed == [f"A {new}/CNAME", f"A {new}/about.html", f"R {old}/ → {new}/ (이름만 바뀜)", f"M {new}/index.html{checkpoint._ALL_OF_IT}"] and "+changed" in diff
    assert turn.store.plan(turn.record()) == ([("A", f"{new}/CNAME"), ("A", f"{new}/about.html"), ("R", f"{old}/")], [f"{old}/index.html"])
    turn.undo()
    assert _tree(tmp_path) == {name: data.encode() for name, data in (before | {f"{old}/index.html": "changed"}).items()}


@pytest.mark.parametrize("names", ["every number", "folders alone"])
def test_a_folder_too_full_to_be_listed_goes_back_as_well(tmp_path, monkeypatch, names):
    monkeypatch.setattr(checkpoint, "_MOST_INSIDE", 2 if names == "folders alone" else 2000)
    _repo(tmp_path, before := {"a.py": "1\n", ".gitignore": "out/\n", **{f"out/{i}.txt": "mine" for i in range(4)}})
    time.sleep(0.1)
    turn = Turn(tmp_path).run(lambda: os.rename(tmp_path / "out", tmp_path / "docs")).writes({"docs/new.txt": "x"}).end()
    turn.undo()
    assert _tree(tmp_path) == {name: data.encode() for name, data in before.items()} | ({"out/new.txt": b"x"} if names == "folders alone" else {})


def test_files_taken_out_of_an_ignored_folder_one_by_one_go_back(tmp_path):
    _repo(tmp_path, before := {"a.py": "1\n", ".gitignore": "uploads/\n", "uploads/a.jpg": "mine", "uploads/more/b.jpg": "mine", "public/logo.svg": "logo"})
    turn = Turn(tmp_path).run(lambda: [os.rename(p, tmp_path / "public" / p.name) for p in list((tmp_path / "uploads").iterdir())]).writes({"a.py": "2\n"}).end()
    assert turn.told == ["M a.py", "R uploads/a.jpg → public/a.jpg (이름만 바뀜)", "R uploads/more/b.jpg → public/more/b.jpg (이름만 바뀜)"]
    assert turn.undo()[1] == [] and _tree(tmp_path) == {name: data.encode() for name, data in before.items()} and not (tmp_path / "public/more").exists()


def test_the_old_place_may_be_in_use_again(tmp_path):
    # The app has made its upload folder anew while it was tried, and the data was converted beside the old one.
    _repo(tmp_path, {"app.py": "1\n", ".gitignore": "/static/uploads/\n/data/\n", "static/a.css": "css", "static/uploads/a.jpg": "mine", "data/users.json": "old"})

    def work():
        os.rename(tmp_path / "static", tmp_path / "public")
        (tmp_path / "static/uploads").mkdir(parents=True)
        os.rename(tmp_path / "data", tmp_path / "data_old")
        _write(tmp_path, {"data/users.json": "new"})
    turn = Turn(tmp_path).run(work).end()
    record = turn.record()
    assert turn.store.plan(record) == ([("A", "public/a.css"), ("D", "static/a.css"), ("R", "static/uploads/")], ["data/users.json", "data_old/ (원래 data/)"])
    turn.store.undo(record)
    assert _tree(tmp_path) == {"app.py": b"1\n", ".gitignore": b"/static/uploads/\n/data/\n", "static/a.css": b"css", "static/uploads/a.jpg": b"mine", "data/users.json": b"new", "data_old/users.json": b"old"}


@pytest.mark.parametrize("since, back", [(lambda at: None, True), (lambda at: at.mkdir(), True), (lambda at: at.write_text("mine"), False), (lambda at: _write(at, {"b.txt": "mine"}), False)])
def test_a_place_that_is_taken_since_is_nobodys_to_clear(tmp_path, since, back):
    _repo(tmp_path, {"a.py": "1\n", ".gitignore": "/out\n", "out/a.txt": "old"})
    turn = Turn(tmp_path).run(lambda: os.rename(tmp_path / "out", tmp_path / "docs")).end()
    record = turn.record()
    since(tmp_path / "out")
    assert turn.store.plan(record) == (([("R", "out/")], []) if back else ([], ["docs/ (원래 out/)"]))
    assert turn.store.undo(record)[:2] == ((["out/"], []) if back else ([], ["docs/ (원래 out/)"]))
    assert (tmp_path / ("out/a.txt" if back else "docs/a.txt")).read_text() == "old"


def test_a_number_that_is_given_out_again_is_no_move(tmp_path, monkeypatch):
    # ext4 gives the number of what is gone to the next file or folder, and Python on Linux does not say when a file was made.
    _write(tmp_path, {"shop/cart.py": "1\n", "__pycache__/a.pyc": "x", ".env": "KEY=1"})
    time.sleep(0.1)
    turn, lstat, given = Turn(tmp_path), os.lstat, {}

    def played(path, **kw):
        st = lstat(path, **kw)
        return SimpleNamespace(**{name: getattr(st, name) for name in dir(st) if name.startswith("st_") and "birth" not in name} | {"st_ino": given.get(st.st_ino, st.st_ino)})
    old = {name: lstat(tmp_path / name).st_ino for name in ("__pycache__", ".env")}

    def work():
        shutil.rmtree(tmp_path / "__pycache__")
        (tmp_path / "src").mkdir()
        os.rename(tmp_path / "shop", tmp_path / "src/shop")
        (tmp_path / ".env").unlink()
        _write(tmp_path, {"src/new.py": "x\n"})
    turn.run(work).end()
    given |= {lstat(tmp_path / "src").st_ino: old["__pycache__"], lstat(tmp_path / "src/new.py").st_ino: old[".env"]}
    monkeypatch.setattr(checkpoint.os, "lstat", played)
    assert turn.told == ["R shop/ → src/shop/ (폴더 이름이 바뀜, 파일 1개)", "A src/new.py", f"D .env{NOT_KEPT}"]


@pytest.mark.parametrize("old, new", [("static/uploads", "public/uploads"), ("data", "backend/data"), ("app.db", "backend/app.db")])
def test_what_a_rule_for_the_old_place_has_hidden_goes_back_with_the_code(tmp_path, old, new):
    _repo(tmp_path, before := {"static/a.css": "css", "main.py": "1\n", ".gitignore": f"/{old}\n", old + "/a.jpg" * (not old.endswith(".db")): "mine"})
    time.sleep(0.1)

    def move():
        for a, b in (("static", "public"),) if old.startswith("static") else ((old, new), ("main.py", "backend/main.py")):
            (tmp_path / b).parent.mkdir(exist_ok=True)
            os.rename(tmp_path / a, tmp_path / b)
    turn = Turn(tmp_path).run(move).end()
    assert not any(line.startswith(("A", "M", "D")) for line in turn.told) and turn.undo()[1] == [] and _tree(tmp_path) == {name: data.encode() for name, data in before.items()}


def test_what_was_moved_and_added_to_goes_back_to_its_place(tmp_path):
    if not hasattr(tmp_path.stat(), "st_birthtime"):
        pytest.skip("the system does not say when a file was made")
    _repo(tmp_path, {"app.py": "1\n", ".gitignore": ".env\nnode_modules/\n", ".env": "KEY=1\n", "node_modules/x/i.js": "1"})
    time.sleep(0.1)

    def move():
        (tmp_path / "web").mkdir()
        for name in (".env", "app.py", "node_modules"):
            os.rename(tmp_path / name, tmp_path / "web" / name)
        with open(tmp_path / "web/.env", "a") as f:
            f.write("PORT=1\n")
        _write(tmp_path, {"web/node_modules/z/i.js": "1"})
    turn = Turn(tmp_path).run(move).end()
    assert f"M web/.env{NOT_KEPT}" in turn.told and turn.undo()[1] == [".env"]          # its place, not its content
    assert _tree(tmp_path) == {"app.py": b"1\n", ".gitignore": b".env\nnode_modules/\n", ".env": b"KEY=1\nPORT=1\n", "node_modules/x/i.js": b"1", "node_modules/z/i.js": b"1"}


def test_what_was_moved_by_itself_stays_with_what_stays(tmp_path):
    _repo(tmp_path, {"app.py": "read('.env')\n", ".gitignore": ".env\n", ".env": "KEY=1"})
    turn = Turn(tmp_path).run(lambda: (os.mkdir(tmp_path / "conf"), os.rename(tmp_path / ".env", tmp_path / "conf/.env"))).edit("app.py", "read('conf/.env')\n").edit("README.md", "x").end()
    record = turn.record()
    _write(tmp_path, {"app.py": "read('conf/.env')  # mine\n"})
    assert turn.store.plan(record) == ([("A", "README.md")], ["app.py", "conf/.env (원래 .env)"])
    assert turn.store.undo(record)[:2] == (["README.md"], ["app.py", "conf/.env (원래 .env)"]) and (tmp_path / "conf/.env").exists()


def test_name_that_only_changes_its_case(tmp_path):
    _repo(tmp_path, {"src/Button.tsx": "export const B = 1\n", "src/app.tsx": "import './Button'\n"})
    if not (tmp_path / "SRC").exists():
        pytest.skip("the file system tells upper from lower case")
    turn = Turn(tmp_path).run(lambda: (tmp_path / "src/Button.tsx").rename(tmp_path / "src/button.tsx")).end()
    assert turn.told == ["R src/Button.tsx → src/button.tsx (이름만 바뀜)"]
    assert turn.undo() == (["src/Button.tsx", "src/button.tsx"], []) and sorted(os.listdir(tmp_path / "src")) == ["Button.tsx", "app.tsx"]


@pytest.mark.parametrize("git", [True, False])
def test_decomposed_korean_names(tmp_path, git):
    # Programs on macOS store them like this, and git there takes a composed name for another file.
    minutes, gone = (unicodedata.normalize("NFD", name) for name in ("회의록.md", "지울것.md"))
    _write(tmp_path, {minutes: "1. 안건\n", gone: "old\n"})
    if git:
        _git(tmp_path, "init", "-q")
    turn = Turn(tmp_path).edit(minutes, "1. 새 안건\n").run((tmp_path / gone).unlink).end()
    changed, diff = turn.evidence()
    assert changed == ["D 지울것.md", "M 회의록.md"] and "+1. 새 안건" in diff
    assert turn.undo() == ([gone, minutes], []) and (tmp_path / minutes).read_text() == "1. 안건\n" and (tmp_path / gone).exists()


def test_name_that_is_not_utf8_can_be_stored_and_shown(tmp_path):
    # An archive from an old Korean server. Not every file system takes such a name, so the tree after the turn is made by hand.
    _write(tmp_path, {"a.py": "1\n"})
    turn = Turn(tmp_path).writes({}).end()
    git, name = turn.store._git, "한글.txt".encode("cp949")
    blob = git("hash-object", "-w", "--stdin", stdin=b"hello\n").strip()
    files = git("mktree", "-z", stdin=git("ls-tree", "-z", f"{turn.before}:files") + b"100644 blob " + blob + b"\t" + name + b"\0").strip()
    turn.after = git("mktree", stdin=b"100644 blob " + git("rev-parse", f"{turn.before}:about").strip() + b"\tabout\n040000 tree " + files + b"\tfiles\n").decode().strip()
    turn.log.on_tool_end("", run_id="x")
    turn.store._clock = lambda log: (lambda path: True, 0.0)
    assert turn.told[0].encode()
    assert turn.store.plan(turn.record()) == ([], [name.decode("utf-8", "surrogateescape")])


# --- putting back, whatever happened to the path ---

def test_undo_leaves_files_changed_since(tmp_path):
    _write(tmp_path, {"a.py": "1\n", "b.py": "1\n", "c.py": "1\n"})
    turn = Turn(tmp_path).writes({"a.py": "2\n", "b.py": "2\n", "c.py": "2\n", "new.py": "2\n"}).end()
    _write(tmp_path, {"b.py": "the user's own edit\n", "new.py": "the user's own edit\n"})
    (tmp_path / "c.py").unlink()
    assert turn.undo() == (["a.py"], ["b.py", "c.py", "new.py"])
    assert (tmp_path / "a.py").read_text() == "1\n" and (tmp_path / "b.py").read_text() == (tmp_path / "new.py").read_text() == "the user's own edit\n"


@pytest.mark.parametrize("what", ["large", "ignored", "behind a link", "unreadable", "same as before"])
def test_undo_puts_nothing_over_what_was_made_in_the_place_since(tmp_path, what):
    # The next snapshot would not show any of these.
    root = _repo(tmp_path / "ws", {"a.py": "1\n", "notes/todo.md": "old\n"}, commit=False)

    def remove():
        (root / "notes/todo.md").unlink()
        (root / "notes").rmdir()

    turn = Turn(root).run(remove).end()
    record, mine = turn.record(), b"old\n" if what == "same as before" else b"written this week\n" * (700_000 if what == "large" else 1)
    if what == "behind a link":
        _write(tmp_path, {"elsewhere/other.md": "x\n"})
        (root / "notes").symlink_to(tmp_path / "elsewhere")
    else:
        _write(root, {"notes/todo.md": mine, **({".gitignore": "notes/\n"} if what == "ignored" else {})})
    if what == "unreadable":
        (root / "notes/todo.md").chmod(0)
    assert turn.store.undo(record)[:2] == ([], ["notes/todo.md"])
    if what == "behind a link":
        assert os.listdir(tmp_path / "elsewhere") == ["other.md"]
    else:
        (root / "notes/todo.md").chmod(0o644)
        assert (root / "notes/todo.md").read_bytes() == mine


def test_undo_when_names_and_kinds_changed(tmp_path):
    _write(tmp_path, {"src/Button.tsx": "x\n", "tool": "t\n", "locked": "1\n", ":memory:": "1\n", "real/a": "1\n", "private": "p\n", "conf/x.json": "{}\n", "keys.txt": "k\n", "flat": "f\n"})
    (tmp_path / "link").symlink_to("real")
    (tmp_path / "hollow").mkdir()
    (tmp_path / "private").chmod(0o600)
    (tmp_path / "keys.txt").chmod(0o600)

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
        (tmp_path / "keys.txt").chmod(0o644)
        _write(tmp_path, {"keys.txt": "other\n"})
        (tmp_path / "conf/x.json").unlink()
        (tmp_path / "conf").rmdir()
        (tmp_path / "conf").symlink_to("real")
        (tmp_path / "flat").unlink()
        (tmp_path / "flat").mkdir()
        (tmp_path / "hollow").rmdir()
        _write(tmp_path, {"hollow": "x\n"})

    turn = Turn(tmp_path).run(change).end()
    assert turn.undo()[1] == []
    assert sorted(os.listdir(tmp_path / "src")) == ["Button.tsx"] and (tmp_path / "tool").read_text() == "t\n"
    assert os.readlink(tmp_path / "link") == "real" and (tmp_path / "locked").read_text() == "1\n" and (tmp_path / ":memory:").read_text() == "1\n"
    assert (tmp_path / "private").stat().st_mode & 0o777 == (tmp_path / "keys.txt").stat().st_mode & 0o777 == 0o600
    assert not (tmp_path / "conf").is_symlink() and (tmp_path / "conf/x.json").read_text() == "{}\n"
    assert (tmp_path / "flat").read_text() == "f\n" and (tmp_path / "hollow").is_dir()


def test_one_path_that_cannot_go_back_does_not_stop_the_others(tmp_path, monkeypatch):
    _write(tmp_path, {"a": "1\n", "b": "1\n", "c": "1\n"})
    turn = Turn(tmp_path).writes({"a": "2\n", "b": "2\n", "c": "2\n"}).end()
    real = checkpoint.write_atomic

    def one_fails(target, data):
        if target.name == "b":
            raise PermissionError(target)
        real(target, data)

    monkeypatch.setattr(checkpoint, "write_atomic", one_fails)
    assert turn.undo() == (["a", "c"], ["b"]) and (tmp_path / "b").read_text() == "2\n"


def test_undo_takes_away_only_folders_that_the_turn_made(tmp_path):
    _repo(tmp_path, {"a.py": "1\n", "docs/x.md": "1\n"})
    (tmp_path / "uploads/tmp").mkdir(parents=True)
    turn = Turn(tmp_path).edit("uploads/tmp/test.txt", "1\n").edit("pkg/sub/new.py", "1\n").run((tmp_path / "docs/x.md").unlink).run(lambda: (tmp_path / "later").mkdir()).end()
    _write(tmp_path, {"later/mine.txt": "written since\n"})
    assert turn.undo() == (["docs/x.md", "pkg/sub/new.py", "uploads/tmp/test.txt"], ["later/"])
    assert _folders(tmp_path) == {"docs", "uploads", "uploads/tmp", "later"}


@pytest.mark.parametrize("files, comes_back", [({"data/a.csv": "1\n"}, True), ({".gitignore": "data/\n", "data/a.csv": "1\n"}, False), ({".gitignore": "data\n", "data/a.csv": "1\n"}, False), ({"data/a.csv": "1\n", "data/huge.bin": b"\1" * 11_000_000}, False)])
def test_link_to_where_the_files_are_now_stays_when_they_cannot_come_back(tmp_path, files, comes_back):
    root = _repo(tmp_path / "ws", {"a.py": "1\n", **files}, commit=False)

    def move():
        (root / "data").rename(tmp_path / "large disk")
        (root / "data").symlink_to(tmp_path / "large disk")

    turn = Turn(root).run(move).edit("a.py", "2\n").end()
    assert any(line.startswith(("D data/", "M data/huge.bin")) for line in turn.told)
    restored, left = turn.undo()
    assert "a.py" in restored and ("data" in restored) == comes_back == (not left)
    assert (root / "data").is_symlink() != comes_back and (root / "data/a.csv").read_text() == "1\n"


def test_only_the_newest_folders_of_undone_files_are_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(checkpoint, "_KEPT_UNDONE", 2)
    undone, lately = store_of(tmp_path) / "undone", time.strftime("%Y%m%d") + "-000000-aaaa"
    _write(tmp_path, {"a.py": "0\n"})
    _write(undone, {"20200101-000000-aaaa/a.py": "oldest\n", "20210101-000000-aaaa/a.py": "older\n", f"{lately}/a.py": "of today\n", "mine/a.py": "not koda's\n"})
    turn = Turn(tmp_path).writes({"a.py": "1\n"}).end()
    turn.undo()
    assert sorted(os.listdir(undone)) == sorted([lately, turn.aside.rpartition("/")[2], "mine"])
    monkeypatch.setattr(checkpoint, "_KEPT_UNDONE", 1)
    Turn(tmp_path).writes({"a.py": "2\n"}).end().undo()
    assert lately in os.listdir(undone)                      # what was put aside may be the only copy, so it stays for two months


# --- odd workspaces ---

def test_submodule_that_is_not_checked_out(tmp_path):
    lib, top = tmp_path / "lib", tmp_path / "top"
    _repo(lib, {"x.py": "1\n"})
    _write(top, {"a.py": "1\n"})
    _git(top, "init", "-q"); _git(top, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "vendor/lib"); _git(top, "add", "a.py"); _git(top, "commit", "-qm", "x")
    _git(tmp_path, "clone", "-q", str(top), "clone")
    assert set(project_files(tmp_path / "clone")) == {".gitmodules", "a.py"}


def test_installed_packages_do_not_flood_the_list(tmp_path):
    _git(tmp_path, "init", "-q")
    _write(tmp_path, {"src/a.js": "1\n", "node_modules/x/i.js": "1\n", "web/node_modules/y/i.js": "1\n", "build/kept.txt": "tracked\n"})
    _git(tmp_path, "add", "-f", "build/kept.txt")
    assert set(project_files(tmp_path)) == {"src/a.js", "build/kept.txt"}


def test_long_list_of_changes_is_cut_for_the_verifier(tmp_path):
    _repo(tmp_path, {"a": "1\n"}, commit=False)
    changed, diff = Turn(tmp_path).writes({f"gen/{i:03d}.txt": "x\n" for i in range(200)}).end().evidence()
    assert len(changed) == 61 and "140개" in changed[-1]


def test_store_recovers_from_a_stale_lock_and_a_new_repository(tmp_path):
    _repo(tmp_path, {"a": "1\n", "lib/b": "in the commit only\n"})
    turn = Turn(tmp_path).writes({"lib/b": "2\n"})
    (turn.store.dir / f"index-{os.getpid()}.lock").touch()
    turn.end()
    assert turn.told == ["M lib/b"]             # the snapshot before the turn may lie in the project's repository, which the second try does without
    record = turn.record()
    (tmp_path / ".git").rename(tmp_path / ".old-git")       # the user starts the repository anew: borrowed objects are gone
    _git(tmp_path, "init", "-q")
    assert isinstance(Checkpoints(tmp_path).take(), str)
    assert Checkpoints(tmp_path).undo(record)[:2] == (["lib/b"], [])


def test_the_index_of_an_earlier_koda_is_used_also_when_the_store_may_not_start_over(tmp_path):
    _write(tmp_path, {"a": "1\n"})
    store = Checkpoints(tmp_path)
    store.take()
    (store.dir / f"index-{os.getpid()}").rename(store.dir / "index-999999")         # of a process that is gone
    known = (store.dir / "index-999999").stat().st_ino
    Checkpoints(tmp_path).take(may_empty=False)
    assert [p.name for p in store.dir.glob("index-*")] == [f"index-{os.getpid()}"] and known


def test_unreadable_files_and_sockets_do_not_stop_a_snapshot(tmp_path):
    _write(tmp_path, {"a": "1\n", "locked": "1\n"})
    (tmp_path / "locked").chmod(0)
    os.mkfifo(tmp_path / "pipe")
    try:
        turn = Turn(tmp_path).writes({"a": "2\n"}).end()
        assert isinstance(turn.before, str) and turn.told == ["M a"]
    finally:
        (tmp_path / "locked").chmod(0o644)


def test_secrets_in_the_diff_are_masked(tmp_path, monkeypatch):
    _write(tmp_path, {"settings.py": "x = 1\n", "a.txt": "one\n"})
    with_git = Turn(tmp_path).writes({"settings.py": "x = 1\nAPI_KEY=9f8e7d6c5b4a39281706\n"}).end()
    assert "API_KEY=" in with_git.evidence()[1] and "9f8e7d6c5b4a" not in with_git.evidence()[1]
    monkeypatch.setattr(Checkpoints, "_ready", lambda self, first: (_ for _ in ()).throw(OSError("no git")))
    changed, diff = Turn(tmp_path).writes({"a.txt": "one\ntoken ghp_" + "a1" * 12 + "\n"}).end().evidence()
    assert changed == ["M a.txt"] and "ghp_" not in diff and "[REDACTED]" in diff


@pytest.mark.skipif(sys.platform != "darwin", reason="needs an access list")
def test_a_file_that_only_seems_to_be_readable_stops_no_snapshot(tmp_path):
    _write(tmp_path, {"a.py": "1\n", "closed.py": "2\n"})
    subprocess.run(["chmod", "+a", "everyone deny read", str(tmp_path / "closed.py")], check=True)
    try:
        turn = Turn(tmp_path).edit("a.py", "3\n").end()
        assert isinstance(turn.before, str) and turn.undo() == (["a.py"], []) and (tmp_path / "a.py").read_text() == "1\n"
    finally:
        subprocess.run(["chmod", "-N", str(tmp_path / "closed.py")], check=True)


def test_the_verifier_sees_what_stands_around_a_change(tmp_path):
    between = "".join(f"    step_{i}()\n" for i in range(14)) + "    if missing:\n        raise E30\n" + "".join(f"    step_{i}()\n" for i in range(14, 28))
    _write(tmp_path, {"a.py": f"def out():\n{between}    return 1\n"})
    changed = f"def plan():\n{between}    return 2\n"
    turn = Turn(tmp_path).edit("a.py", changed).end()
    assert "raise E30" in turn.evidence()[1]
    small = turn.store.evidence(turn.before, turn.after, turn.log, 500)[1]
    assert "생략" not in small and "return 2" in small        # for a small window the plain diff, which fits
    long = "".join(f"value_{i} = {i}\n" for i in range(3000))
    _write(tmp_path, {"b.py": long})
    diff = Turn(tmp_path).edit("b.py", long.replace("0 = ", "0 =  ")).end().evidence()[1]       # every tenth line: with twenty lines around each it would be the whole file
    assert " value_5 = 5\n" not in diff and " value_9 = 9\n" in diff


def test_half_a_key_is_not_shown_for_the_sake_of_what_stands_around_a_change(tmp_path):
    body = [f"MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7VJTUt9Us8{i:02d}" for i in range(26)]
    for name, mark in (("deploy.yaml", "  # "), ("key.h", "// ")):
        _write(tmp_path, {name: "retries: 3\n" + "\n".join(mark + line for line in ("-----BEGIN PRIVATE KEY-----", *body, "-----END PRIVATE KEY-----")) + "\nlast: 1\n"})
        diff = Turn(tmp_path).edit(name, (tmp_path / name).read_text().replace("retries: 3", "retries: 5")).end().evidence()[1]
        assert "+retries: 5" in diff and sum(line in diff for line in body) <= 2
