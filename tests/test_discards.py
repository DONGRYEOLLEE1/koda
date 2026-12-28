from __future__ import annotations

import subprocess

import pytest

from koda.agent.discards import discards

FILE = "data/bookings.json"
COMMITTED, OF_THE_USER, WITH_TESTS = b"[1]\n", b"[1, 2]\n", b"[1, 2, 99]\n"


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=a", "-c", "user.email=a@a", *args], check=True, capture_output=True)


def _lost(root, command, then=OF_THE_USER):
    return discards({"name": "run_command", "args": {"command": command}}, root, then and (lambda path: then if path == FILE else b"x = 1\n"))


@pytest.fixture
def repo(tmp_path):
    """The user has added a booking since the last commit, and the agent another one while it was trying things out."""
    (tmp_path / "data").mkdir()
    (tmp_path / FILE).write_bytes(COMMITTED)
    (tmp_path / "a.py").write_bytes(b"x = 1\n")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "first")
    (tmp_path / FILE).write_bytes(WITH_TESTS)
    (tmp_path / "a.py").write_bytes(b"x = 2\n")
    return tmp_path


@pytest.mark.parametrize("command", [
    f"git checkout {FILE}", "git checkout -- data", f"git restore {FILE} a.py", f"git checkout HEAD -- {FILE}", f"git restore --source=HEAD {FILE}", "cd data && git checkout bookings.json", "git -C data checkout bookings.json",
    "git status --short; git checkout data/*.json && echo done", f"(git checkout {FILE})", f"git --no-pager checkout {FILE}",
])
def test_what_the_user_had_not_committed_is_not_taken_away_with_the_agent_s_own_changes(repo, command):
    assert _lost(repo, command) == [FILE]
    assert sorted(_lost(repo, command, then=None)) == (["a.py", FILE] if "a.py" in command else [FILE])         # nothing is the agent's yet


@pytest.mark.parametrize("command, then", [
    (f"git checkout {FILE}", COMMITTED), ("git checkout a.py", OF_THE_USER), ("git checkout main", OF_THE_USER), ("git checkout -b fix", OF_THE_USER), (f"git restore --staged {FILE}", OF_THE_USER),
    ("git stash", COMMITTED), ("git stash pop", OF_THE_USER), ("git stash list", OF_THE_USER), (f"git diff {FILE}", OF_THE_USER), (f"git checkout {FILE}", COMMITTED.replace(b"\n", b"\r\n")),
    ("git checkout nowhere.txt", OF_THE_USER), ("echo git checkout", OF_THE_USER),
])
def test_nothing_is_lost(repo, command, then):
    assert _lost(repo, command, then) == []


@pytest.mark.parametrize("command", ["git stash", "git stash -q && pytest -q; git stash pop", "cd data && git stash push -m x", "git stash save x"])
def test_what_a_stash_puts_away_is_named(repo, command):
    assert _lost(repo, command) == [FILE]


def test_what_is_staged_comes_back(repo):
    (repo / FILE).write_bytes(OF_THE_USER)
    _git(repo, "add", FILE)
    (repo / FILE).write_bytes(WITH_TESTS)
    assert _lost(repo, f"git checkout {FILE}") == [] and _lost(repo, f"git checkout HEAD -- {FILE}") == [FILE]


def test_no_program_of_the_repository_is_started(repo):
    (repo / ".gitattributes").write_text("*.json filter=x\n")
    with open(repo / ".git/config", "a") as f:
        f.write(f'[filter "x"]\n\tclean = touch {repo}/started\n\tsmudge = touch {repo}/started\n')
    assert _lost(repo, f"git checkout {FILE}") == [FILE] and not (repo / "started").exists()


def test_without_a_repository_there_is_nothing_to_say(tmp_path):
    assert _lost(tmp_path, f"git checkout {FILE}") == []
