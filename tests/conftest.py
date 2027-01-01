from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

os.environ["KODA_LANG"] = "ko"          # before any module says something: names of keys are fixed when it is loaded. test_words.py is about the others

from koda import llm, trust
from koda.workspace import Workspace

_HOME = os.environ.get("HOME")      # before any fixture redirects it

# koda 설정 계열 환경변수. 개발자 셸에 export 되어 있으면 ModelSettings 가 그 값을 읽어 테스트
# 결과가 사람마다 갈린다(koda 로 koda 를 개발하면 이 변수들이 셸에 상주한다). 값이 필요한 테스트는
# monkeypatch.setenv 로 직접 세운다.
_SETTINGS_ENV_PREFIXES = ("OPENAI_", "ANTHROPIC_", "LOCAL_", "DEEPSEEK_", "LANGFUSE_", "KODA_",
                          "REASONING_", "THINKING_", "VISION_")
_SETTINGS_ENV_NAMES = ("MODEL", "PRIMARY", "STRUCTURED_METHOD", "CONTEXT_BUDGET_TOKENS", "PROJECT_RULES_MAX_CHARS",
                       "EXTRA_BODY", "MODEL_SILENCE_S", "FALLBACK_ENABLED")


def pytest_collection_modifyitems(items):
    """The CI has a minute, so it leaves out what takes longer than 0.5 s, which `pytest --durations=0` tells."""
    slow = set((Path(__file__).parent / "slow.txt").read_text().split())
    for item in items:
        if f"{item.path.name}::{item.originalname}" in slow:
            item.add_marker("slow")


@pytest.fixture(autouse=True)
def _isolate_settings_env(monkeypatch):
    """설정 계열 환경변수를 걷어낸다. 테스트는 어떤 셸에서도 같은 결과를 내야 한다."""
    for key in list(os.environ):
        if key in _SETTINGS_ENV_NAMES or key.startswith(_SETTINGS_ENV_PREFIXES):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("KODA_LANG", "ko")


@pytest.fixture(autouse=True)
def _forget_servers(monkeypatch):
    """What koda learns about a model or a server holds for the whole process, and a test must not find what an earlier one left. Nor does one wait for
    a server that it plays itself."""
    monkeypatch.setattr(llm, "_TRY_AGAIN_S", (0, 0, 0, 0))
    yield
    for learnt in (llm._windows, llm._probed, llm._left_out, llm._unread, llm.ends_well, trust._settled):
        learnt.clear()


@pytest.fixture(autouse=True)
def home(tmp_path_factory):
    """Sessions, snapshots and what koda remembers lie in the home folder. Tests neither read nor change the developer's. A patch of its own, because a test may undo the shared one half way."""
    folder = tmp_path_factory.mktemp("home")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(folder))
        yield folder


@pytest.fixture(scope="module")
def playwright_browsers():
    """Keep the installed browsers visible after the per-test home fixture changes HOME."""
    from koda.screen import render

    with pytest.MonkeyPatch.context() as patch:
        if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
            original = Path(_HOME) if _HOME else Path.home()
            cache = original / "Library/Caches" if sys.platform == "darwin" else Path(os.environ.get("XDG_CACHE_HOME") or original / ".cache")
            patch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(cache / "ms-playwright"))
        # A WebKit test can have deliberately pointed Chromium at a missing install.
        patch.setattr(render, "_absent", Path())
        yield


@pytest.fixture
def make_workspace(tmp_path):
    """임시 파일을 깔고 Workspace 를 반환하는 팩토리."""

    def _make(files: dict | None = None) -> Workspace:
        for rel, content in (files or {}).items():
            p = tmp_path / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        return Workspace(tmp_path)

    return _make
