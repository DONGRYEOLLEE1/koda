from __future__ import annotations

from pathlib import Path

_PROMPTS = Path(__file__).resolve().parents[1] / "src" / "koda" / "prompts"


def _all_prompt_text() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(_PROMPTS.glob("*.md")))


def test_no_stale_argv_contract():
    assert "argv" not in _all_prompt_text()


def test_no_workspace_prefixed_tool_names():
    text = _all_prompt_text()
    for name in ("workspace_read_file", "workspace_run_command", "workspace_edit_file",
                 "workspace_search_text", "workspace_run_readonly_command"):
        assert name not in text


def test_agent_and_verifier_know_the_screen_tools():
    for name in ("koda", "verifier"):
        text = (_PROMPTS / f"{name}.md").read_text(encoding="utf-8")
        for tool in ("parse_screen", "render_page", "screen_diff"):
            assert tool in text, (name, tool)
    koda = (_PROMPTS / "koda.md").read_text(encoding="utf-8")
    assert "## 화면 증거 작업" in koda and 'name="before"' in koda
    verifier = (_PROMPTS / "verifier.md").read_text(encoding="utf-8")
    assert "## 화면 증거" in verifier and "소스 동일" in verifier and ".koda/" in verifier


def test_every_prompt_is_used():
    source = "\n".join(p.read_text(encoding="utf-8") for p in (_PROMPTS.parent).rglob("*.py"))
    unused = [p.stem for p in _PROMPTS.glob("*.md") if f'"{p.stem}"' not in source]
    assert unused == []


def test_tools_named_in_the_prompt_exist():
    import re

    from koda.tools import OWN_TOOLS
    named = set(re.findall(r"`([a-z]+_[a-z_]+)`", (_PROMPTS / "koda.md").read_text(encoding="utf-8")))
    assert named - OWN_TOOLS <= {"replace_all", "full_page"}, named - OWN_TOOLS


def test_system_prompt_ends_with_today_kst_date():
    # 날짜가 없으면 웹검색 결과의 '최근'을 학습 시점 기준으로 해석한다. 분 단위 시각은 캐시 prefix 를 깨므로 넣지 않는다.
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from koda.agent.run import system_prompt
    text = system_prompt("koda", memory_text="- 기억")
    today = datetime.now(ZoneInfo("Asia/Seoul"))
    assert f"오늘은 {today:%Y-%m-%d}" in text and "KST" in text
    assert text.rstrip().endswith("판단한다.")
    assert f"{today:%H:%M}" not in text
