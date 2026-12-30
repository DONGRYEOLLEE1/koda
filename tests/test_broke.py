"""When something is wrong around koda, or in it, the person reads a line and no traceback."""
from __future__ import annotations

import asyncio
import errno
import os
import socket
import ssl
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.traceback import Traceback
from textual.app import App

import koda.__main__ as entry
import koda.cli as C
from koda import broke, words
from koda.words import said, unforeseen

SRC = str(Path(broke.__file__).parents[1])


def _koda(home: Path, ws: Path, *argv: str, **env) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(ws), "KODA_LANG": "ko", "PYTHONPATH": SRC, "PYTHONDONTWRITEBYTECODE": "1", **env}
    return subprocess.run([sys.executable, "-W", "ignore", "-m", "koda", *argv], cwd=ws, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)


@pytest.mark.parametrize("e, korean, english", [
    (PermissionError(errno.EACCES, "Permission denied", "/a/b"), "권한 없음 (/a/b)", "no permission (/a/b)"),
    (OSError(errno.ENOSPC, "No space left on device"), "디스크가 가득 참", "the disk is full"),
    (OSError(errno.ENAMETOOLONG, "File name too long", "/a/tmp", None, "/a/long"), "너무 긴 이름 (/a/long)", "the name is too long (/a/long)"),
    (OSError(errno.EBUSY, "Resource busy", b"/a"), "Resource busy (/a)", "Resource busy (/a)"),
    (ssl.SSLCertVerificationError(1, "certificate verify failed"), "certificate verify failed", "certificate verify failed"),         # with numbers of its own, like the next one
    (socket.gaierror(2, "Temporary failure in name resolution"), "[Errno 2] Temporary failure in name resolution", "[Errno 2] Temporary failure in name resolution"),
    (OSError("koda has said why"), "koda has said why", "koda has said why"),
    (ValueError("x"), "x", "x"),
])
def test_an_error_of_the_system_is_said_in_the_language_of_the_screen(monkeypatch, e, korean, english):
    for language, text in (("ko", korean), ("en", english)):
        monkeypatch.setattr(words, "language", lambda: language)
        assert said(e) == text and words.phrase("setting.not_saved", error=e).endswith(text)


def test_an_error_nobody_has_foreseen_is_told_with_its_kind():
    assert unforeseen(OSError(errno.EBADF, "Bad file descriptor")) == "OSError: Bad file descriptor"
    assert unforeseen(KeyError("x")) == "KeyError: 'x'" and unforeseen(TimeoutError()) == "TimeoutError" and unforeseen(PermissionError(errno.EACCES, "Permission denied", "/a")) == "권한 없음 (/a)"


def _boom(*args, **kwargs):
    key = "sk-ant-api03-" + "a1B2" * 12
    raise TypeError(f"no such thing {key}")


def test_a_fault_of_koda_is_one_line_and_its_traceback_a_file(monkeypatch, home, capsys):
    monkeypatch.setattr(C, "main", _boom)
    assert entry.main() == 2
    err, kept = capsys.readouterr().err, home / ".koda/logs/error.log"
    assert err.startswith("koda 가 오류로 멈췄습니다: TypeError: no such thing") and "Traceback" not in err and str(kept) in err and "github.com/DONGRYEOLLEE1/koda/issues" in err
    assert "in _boom" in kept.read_text() and "a1B2" not in kept.read_text() + err and kept.stat().st_mode & 0o777 == 0o600


def test_a_full_disk_needs_no_file(monkeypatch, home, capsys):
    def full():
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(C, "main", full)
    assert entry.main() == 2 and capsys.readouterr().err == "koda 가 오류로 멈췄습니다: 디스크가 가득 참\n"


def test_the_file_goes_elsewhere_when_the_home_folder_is_closed(monkeypatch, home, tmp_path):
    monkeypatch.setattr(broke.tempfile, "gettempdir", lambda: str(tmp_path))
    home.chmod(0o500)
    try:
        assert str(tmp_path / "koda-error.log") in broke.told(KeyError("x"))
    finally:
        home.chmod(0o700)


def test_the_thread_that_reads_the_keys_forgives_a_byte_and_says_where_it_broke(tmp_path, home):
    from koda.memory import Memory
    from koda.session import Session
    from koda.tui.app import KodaTui
    from koda.tui.keys import _forgiving
    from koda.workspace import Workspace
    assert _forgiving("utf-8")().decode(b"\xb0a") == "\ufffda"

    async def go():
        app = KodaTui(Workspace(tmp_path), Session(tmp_path), Memory(tmp_path), None, auto_yes=False)
        try:
            _boom()
        except TypeError:
            app.panic(Traceback())
        return app.broke

    broke = asyncio.run(go())
    assert isinstance(broke, RuntimeError) and str(broke).startswith("TypeError: ") and "_boom" in broke.__notes__[-1]


def test_a_home_folder_that_is_closed_gives_no_traceback(tmp_path):
    home, ws = tmp_path / "home", tmp_path / "ws"
    home.mkdir(mode=0o500), ws.mkdir()
    try:
        ran = _koda(home, ws, "mcp", "add", "x", "--no-probe", "--url", "http://localhost:9/mcp")
        assert (ran.returncode, ran.stdout, ran.stderr) == (1, "", f"추가하지 못했습니다: 권한 없음 ({home}/.koda)\n")
    finally:
        home.chmod(0o700)


def test_a_screen_that_breaks_says_so_and_how_to_go_on(monkeypatch, tmp_path, home, capfd):
    """Textual would print the traceback with the values of all variables."""
    import koda.config
    import koda.tui.app as A

    def on_mount(self):
        secret = "a password in a variable"         # noqa: F841
        self.runner.session.add_turn("하나", "답")
        raise PermissionError(errno.EACCES, "Permission denied", "/a")

    monkeypatch.setattr(koda.config, "load_model_settings", _boom)
    monkeypatch.setattr(A.KodaTui, "on_mount", on_mount)
    monkeypatch.setattr(A.KodaTui, "run", lambda self: App.run(self, headless=True))
    assert A.run_tui(SimpleNamespace(workspace=str(tmp_path), resume=None, go_on=False, no_mcp=True, mcps_dir=None, yolo=False)) == 2
    out, err = capfd.readouterr()
    assert err.startswith("koda 가 오류로 멈췄습니다: 권한 없음 (/a)\n세션 저장됨") and "a password" not in out + err and "in on_mount" in (home / ".koda/logs/error.log").read_text()


def test_a_folder_that_has_gone_from_under_the_terminal(tmp_path):
    home, ws = tmp_path / "home", tmp_path / "ws"
    home.mkdir(), ws.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "KODA_LANG": "ko", "PYTHONPATH": SRC, "PYTHONDONTWRITEBYTECODE": "1"}
    ran = subprocess.run(["/bin/sh", "-c", f"cd '{ws}' && rmdir '{ws}' && '{sys.executable}' -m koda mcp list"], env=env, capture_output=True, text=True, timeout=60)
    assert ran.returncode == 2 and ran.stderr.startswith("지금 터미널이 있는 폴더를 열 수 없습니다: 없는 파일이나 폴더. ") and "Traceback" not in ran.stderr


@pytest.mark.parametrize("closed", ["2>&-", ">&-", "<&-", "<&- >&- 2>&-"])
def test_streams_that_are_closed_end_nothing(tmp_path, closed):
    home, ws = tmp_path / "home", tmp_path / "ws"
    home.mkdir(), ws.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "KODA_LANG": "ko", "PYTHONPATH": SRC, "PYTHONDONTWRITEBYTECODE": "1"}
    script = "import sys; from koda.cli import main; sys.exit(main(['mcp', 'enable', 'x']) + 10 * (None in (sys.stdin, sys.stdout, sys.stderr)))"
    assert subprocess.run(["/bin/sh", "-c", f"'{sys.executable}' -c \"$0\" {closed}", script], cwd=ws, env=env, capture_output=True, timeout=60).returncode == 1


def test_a_package_of_the_user_in_front_of_one_that_koda_needs_is_named(tmp_path):
    home, ws = tmp_path / "home", tmp_path / "ws"
    (ws / "shop/email").mkdir(parents=True), home.mkdir()
    (ws / "shop/email/__init__.py").write_text("")
    ran = _koda(home, ws, "--version", PYTHONPATH=os.pathsep.join([str(ws / "shop"), SRC]))
    assert ran.returncode == 2 and "env -u PYTHONPATH koda" in ran.stderr and "email" in ran.stderr and "Traceback" not in ran.stderr
