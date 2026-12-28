from __future__ import annotations

import pytest

from koda.config import load_model_settings
from koda.llm import build_model, match_local_server, probe


def _live_or_skip():
    settings = load_model_settings()
    if settings.primary != "local" or not probe(settings.local_base_url, settings.local_api_key, timeout=2.0).models:
        pytest.skip(f"로컬 엔드포인트 미가용: {settings.local_base_url}")
    return match_local_server(settings)[0]


def test_live_model_invoke():
    settings = _live_or_skip()
    resp = build_model(settings).invoke("한 단어로만 답해: 대한민국의 수도는?")
    assert isinstance(resp.content, str) and resp.content.strip()
    print(f"\nLLM: {resp.content}")


def test_live_branching_run_streams(tmp_path):
    settings = _live_or_skip()
    (tmp_path / "hello.txt").write_text("world\n", encoding="utf-8")

    import asyncio

    from koda.agent import run_task
    from koda.workspace import Workspace

    tokens: list[str] = []
    result = asyncio.run(run_task(
        "hello.txt 파일 내용을 확인해서 알려줘",
        Workspace(tmp_path), approver=lambda n, a: True,
        on_token=tokens.append, settings=settings, mcps_dir=None,
    ))
    assert result["final"].strip()
    assert "".join(tokens).strip()
    assert result["verdict"] is None and result["tool_calls"]       # it looked, and nothing was changed
    assert "world" in result["final"]
