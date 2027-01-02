from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from shlex import quote

_PROMPTS = Path(__file__).resolve().parents[1] / "src" / "koda" / "prompts"


def _all_prompt_text() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(_PROMPTS.rglob("*.md")))


def test_no_stale_argv_contract():
    assert "argv" not in _all_prompt_text()


def test_scratch_example_uses_the_private_temp_folder_and_stops_on_failure(make_workspace, tmp_path_factory, monkeypatch):
    from harness import invoke

    from koda.agent.run import system_prompt
    from koda.approvals import is_read_only
    from koda.denygate import check_command
    from koda.tools.edit import make_editor_tools
    from koda.tools.filesystem import make_filesystem_tools
    from koda.tools.shell import make_shell_tools

    ws = make_workspace()
    private = tmp_path_factory.mktemp(r"private temp\test").resolve()
    monkeypatch.setenv("TMPDIR", f"{private}/")
    monkeypatch.setattr(tempfile, "tempdir", None)       # pytest has already cached the system temp folder
    tools = {t.name: t for t in [*make_shell_tools(ws), *make_editor_tools(ws), *make_filesystem_tools(ws)]}
    run = tools["run_command"]
    command = 'mktemp -d "${TMPDIR:-/tmp}/koda.XXXXXX" || exit 1'
    for role in ("koda", "worker"):
        assert f"`{command}`" in system_prompt(role)
    assert "/tmp" not in tools["write_file"].description
    assert not is_read_only(command, ws.root)
    assert check_command(command, ws.root) is None

    def scratch():
        code, path = invoke(run, command=command).splitlines()
        folder = Path(path)
        assert code == "exit_code=0" and folder.parent == private and folder.is_dir()
        assert not folder.stat().st_mode & 0o077
        return folder

    first, second = scratch(), scratch()
    assert first != second
    script = str(first / "check.txt")
    invoke(tools["write_file"], path=script, content="one\n")
    assert invoke(run, command=f"cat {quote(script)}") == "exit_code=0\none"
    assert invoke(run, command=f"rmdir {quote(str(second))}").startswith("exit_code=0")
    assert not second.exists() and invoke(tools["read_file"], path=script) == "1| one"

    monkeypatch.setenv("TMPDIR", str(private / "missing"))
    result = invoke(run, command=command + "; echo continued")
    assert result.startswith("exit_code=1\n") and "continued" not in result.splitlines()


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
