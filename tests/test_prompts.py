from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

_PROMPTS = Path(__file__).resolve().parents[1] / "src" / "koda" / "prompts"


def _all_prompt_text() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(_PROMPTS.rglob("*.md")))


def test_no_stale_argv_contract():
    assert "argv" not in _all_prompt_text()


def test_scratch_example_uses_the_private_temp_folder_and_stops_on_failure(tmp_path):
    from koda.agent.run import system_prompt
    from koda.approvals import is_read_only
    from koda.denygate import check_command
    from koda.tools.edit import make_editor_tools
    from koda.workspace import Workspace

    command = 'scratch=$(mktemp -d "${TMPDIR:-/tmp}/koda.XXXXXX") || exit 1; echo "$scratch"'
    for role in ("koda", "worker"):
        assert f"`{command}`" in system_prompt(role)
    write = next(t for t in make_editor_tools(Workspace(tmp_path)) if t.name == "write_file")
    assert "/tmp" not in write.description
    assert not is_read_only(command, tmp_path)
    assert check_command(command, tmp_path) is None

    private = tmp_path / "private temp"
    private.mkdir()
    env = {"PATH": os.defpath, "TMPDIR": str(private)}
    paths = [Path(subprocess.check_output(["bash", "-c", command], cwd=tmp_path, env=env, text=True).strip()) for _ in range(2)]
    assert paths[0] != paths[1]
    assert all(p.parent == private and p.is_dir() and not p.stat().st_mode & 0o077 for p in paths)
    env["TMPDIR"] = str(private / "missing")
    result = subprocess.run(["bash", "-c", command + "; echo continued"], cwd=tmp_path, env=env, capture_output=True)
    assert result.returncode == 1 and not result.stdout


def test_no_workspace_prefixed_tool_names():
    text = _all_prompt_text()
    for name in ("workspace_read_file", "workspace_run_command", "workspace_edit_file",
                 "workspace_search_text", "workspace_run_readonly_command"):
        assert name not in text


def test_what_the_model_reads_is_in_english(monkeypatch, tmp_path):
    """A small model slips into the language of what it reads."""
    from langchain_core.utils.function_calling import convert_to_openai_tool

    from koda import words
    from koda.agent.run import system_prompt, tools_of
    from koda.project import load_project
    from koda.session import Session
    from koda.workspace import Workspace
    monkeypatch.setattr(words, "language", lambda: "en")
    given = [p.read_text(encoding="utf-8") for p in _PROMPTS.rglob("*.md") if p.stem != "korean"]           # which no model is given
    given += [system_prompt("koda", project=load_project(tmp_path)), *(json.dumps(convert_to_openai_tool(t), ensure_ascii=False) for t in tools_of(Session(tmp_path), Workspace(tmp_path)))]
    assert len(given) > 50 and not [text for text in given if re.search("[ㄱ-ㆎ가-힣]", text)]


def test_every_prompt_is_used():
    source = "\n".join(p.read_text(encoding="utf-8") for p in (_PROMPTS.parent).rglob("*.py"))
    names = [str(p.relative_to(_PROMPTS).with_suffix("")) for p in _PROMPTS.rglob("*.md")]
    unused = [name for name in names if f'"{name}"' not in source and f'"{name}.' not in source]
    assert unused == []


def test_tools_named_in_the_prompt_exist():
    from koda.toolnames import OWN_TOOLS
    named = set(re.findall(r"`([a-z]+_[a-z_]+)`", (_PROMPTS / "koda.md").read_text(encoding="utf-8")))
    assert named - OWN_TOOLS <= {"replace_all", "full_page"}, named - OWN_TOOLS


def test_the_system_prompt_ends_with_what_day_it_is_for_the_user_and_in_which_language_to_answer(monkeypatch):
    import time
    from datetime import datetime

    from koda.agent.run import system_prompt
    text = system_prompt("koda")
    for zone, offset in (("Asia/Seoul", "+0900"), ("America/Sao_Paulo", "-0300")):
        monkeypatch.setenv("TZ", zone)
        time.tzset()
        assert f"Today is {datetime.now():%Y-%m-%d} ({datetime.now():%A}, UTC{offset})" in system_prompt("koda").rpartition("## Today")[2]
    monkeypatch.undo()
    time.tzset()
    assert text.index("## Language") > text.index("## Today") > text.index("## The answer") and "in the language in which they wrote the request" in text.rpartition("## ")[2]


def test_every_short_text_is_used_and_can_be_filled_in():
    from koda.prompts import _sections, note_text, section
    source = "\n".join(p.read_text(encoding="utf-8") for p in _PROMPTS.parent.rglob("*.py"))
    for file in ("notes", "gate", "command"):
        for name, text in _sections(file).items():
            assert re.search(rf"[\"']{name}[\"']", source) or f'"{name.partition("_")[0]}_{{' in source, name
            assert section(file, name, **dict.fromkeys(re.findall(r"\{(\w+)", text), 1)), name
    assert note_text("empty").startswith("(koda: ")
