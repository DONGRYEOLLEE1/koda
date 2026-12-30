"""What koda says to the person stands in one file per language. The code holds its keys."""
from __future__ import annotations

import ast
import json
import os
import re
import string
import subprocess
import sys
from pathlib import Path

import pytest
from rich.cells import cell_len

import koda
from koda import project, words
from koda.facts import again, fact, joined, said, stored
from koda.memory import Memory
from koda.notes import agent_event
from koda.prompts import _sections, load_prompt, note_text, section
from koda.says import says
from koda.tui import widgets
from koda.words import LANGUAGES, phrase, texts

SRC = Path(koda.__file__).parent
KOREAN = re.compile("[ㄱ-ㆎ가-힣]")
# Everything these say is for the person. In the others stands what the model reads as well.
FOR_THE_PERSON = [*sorted((SRC / "tui").glob("*.py")), *(SRC / f"{name}.py" for name in ("says", "cli", "mcpcli", "trust", "commands", "config"))]


def fields(text: str | list[str]) -> set[str]:
    return {name for part in ([text] if isinstance(text, str) else text) for _, name, _, _ in string.Formatter().parse(part) if name}


def calls() -> list[tuple[str, str, set[str] | None]]:
    """(where, the key or a pattern for the keys, the names of the fields) of every phrase() and known() in the code. None: they are not told by the call."""
    out = []
    for path in sorted(SRC.rglob("*.py")):
        for n in ast.walk(ast.parse(path.read_text())):
            if isinstance(n, ast.Call) and getattr(n.func, "id", "") in ("phrase", "known") and n.args:
                keys = [n.args[0].body, n.args[0].orelse] if isinstance(n.args[0], ast.IfExp) else [n.args[0]]
                for key in keys:
                    where = f"{path.relative_to(SRC)}:{n.lineno}"
                    given = None if n.func.id == "known" or any(k.arg is None for k in n.keywords) else {k.arg for k in n.keywords}
                    if isinstance(key, ast.Constant):
                        out.append((where, re.escape(key.value), given))
                    elif isinstance(key, ast.JoinedStr):
                        out.append((where, "".join(re.escape(part.value) if isinstance(part, ast.Constant) else ".+" for part in key.values), given))
    return out


def literals(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text())
    notes = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.body and isinstance(n.body[0], ast.Expr)}
    return [(n.lineno, n.value) for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in notes and KOREAN.search(n.value)]


def test_every_key_in_the_code_has_a_text_with_its_fields():
    wrong = []
    for where, pattern, given in calls():
        found = [key for key in texts("ko") if re.fullmatch(pattern, key)]
        if not found or given is not None and ".+" not in pattern and fields(texts("ko")[found[0]]) != given:
            wrong.append((where, pattern, given))
    assert not wrong


def test_every_text_is_said_somewhere():
    patterns, code = [pattern for _, pattern, _ in calls()], "".join(path.read_text() for path in SRC.rglob("*.py"))
    told = lambda key: any(re.fullmatch(pattern, key) for pattern in patterns) or key.startswith(("fact.", "gate.")) and f'"{key.partition(".")[2]}"' in code
    assert not [key for key in texts("ko") if not told(key)]


@pytest.mark.parametrize("file, part", [("facts", "fact"), ("gate", "gate")])
def test_the_model_and_the_person_hear_of_the_same_things(file, part):
    for_model = {name: fields(text) for name, text in _sections(file).items()}
    assert {key.partition(".")[2]: fields(text) for key, text in texts("ko").items() if key.startswith(f"{part}.")} == for_model


def test_a_fact_is_read_again_in_any_language():
    why = fact("no_way_back_end", why=TimeoutError(fact("git_slow", command="add", seconds=30)))
    assert again(json.loads(json.dumps(stored(why)))) == why == "턴이 끝난 뒤의 파일을 기록하지 못했다: git add 이(가) 30초 안에 끝나지 않았다"
    assert again(json.loads(json.dumps(stored(fact("no_way_back_end", why=OSError(28, "No space left on device")))))).said == "요청이 끝난 뒤의 파일을 기록하지 못했습니다: 디스크가 가득 참"
    assert again(stored("그냥 말")) == "그냥 말" and said(OSError(why)) == why.said and joined(" · ", [why, "x"]).said == f"{why.said} · x"


@pytest.mark.parametrize("path", FOR_THE_PERSON, ids=lambda p: str(p.relative_to(SRC)))
def test_no_module_of_the_screen_holds_words_of_its_own(path):
    assert literals(path) == []


def test_events_that_are_not_known_are_shown_as_they_are():
    assert says("job:x") == "x" and says(agent_event("ends", "k", "a: b", calls=3, seconds=9)) == "하위 에이전트 · a: b · 끝남 · 도구 3번 · 9초" and phrase("event.of.tool", which="{x}") == "도구 실행: {x}"


# --- the languages ---

def test_every_language_has_the_same_keys_with_the_same_fields():
    assert set(LANGUAGES) == {"en", "ko"}
    ours, theirs = texts("ko"), texts("en")
    assert list(ours) == list(theirs) and not [key for key in ours if fields(ours[key]) != fields(theirs[key])]
    several = {key: text for key, text in theirs.items() if isinstance(text, list)}
    assert all(len(text) == 2 and "n" in fields(text) and fields(text[0]) == fields(text[1]) for text in several.values())
    assert not [key for key, text in theirs.items() if KOREAN.search(str(text))]


def test_every_name_that_is_made_of_an_id_has_its_text():
    from koda.commands import _BEHIND
    from koda.config import _GONE
    from koda.trust import _MEANS
    assert {f"command.takes.{name[1:]}" for name, takes in _BEHIND.items() if takes} <= set(texts("en")) and {f"setting.gone.{name}" for name in _GONE} <= set(texts("en")) and {f"trust.means.{name}" for name in _MEANS} <= set(texts("en"))


def test_a_language_with_a_plural_has_a_word_for_one_and_one_for_many(monkeypatch):
    monkeypatch.setattr(words, "language", lambda: "en")
    assert [phrase("sub_agent.files", n=n) for n in (0, 1, 2)] == ["0 files changed", "1 file changed", "2 files changed"]
    monkeypatch.setattr(words, "texts", lambda name: {"en": {"a": "from English"}, "ko": {}}[name])
    monkeypatch.setattr(words, "language", lambda: "ko")
    assert phrase("a") == "from English"            # a text that a language lacks


@pytest.mark.parametrize("env, saved, asked", [
    ({"KODA_LANG": "en", "LANG": "ko_KR.UTF-8"}, "ko", "en"), ({"LANG": "en_US.UTF-8"}, "ko", "ko"), ({"LANG": "ko_KR.UTF-8"}, "", "ko"), ({"LC_ALL": "C.UTF-8", "LANG": "ko_KR.UTF-8"}, "", "en"),
    ({"LC_MESSAGES": "ko_KR@euro", "LANG": "de_DE.UTF-8"}, "", "ko"), ({"LANG": "POSIX"}, "", "en"), ({}, "", "en"), ({"KODA_LANG": "KO"}, "", "ko"), ({"KODA_LANG": "ko-KR"}, "", "ko"), ({"KODA_LANG": "fr", "LANG": "ko_KR.UTF-8"}, "ko", "en"),
    ({"KODA_LANG": " ", "LANG": "ko_KR"}, "", "ko")])
def test_the_language_is_the_first_that_somebody_has_set(monkeypatch, home, tmp_path, env, saved, asked):
    for name in ("KODA_LANG", "LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if saved:
        (home / ".koda").mkdir()
        (home / ".koda/.env").write_text(f'export KODA_LANG="{saved}"\nMODEL=x\n')
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("KODA_LANG=en\n" if asked == "ko" else "KODA_LANG=ko\n")          # a repository does not choose the language of its reader
    assert words.one_of_ours(words.asked_for()[0]) == asked


def test_the_agent_knows_in_which_language_the_screen_is(monkeypatch, tmp_path):
    """Else the names it gives to commands and sub-agents are in the language of its prompts."""
    assert "- 사용자의 화면: 한국어 로 나온다." in project.load_project(tmp_path).environment
    monkeypatch.setattr(words, "language", lambda: "en")
    assert "요청에 쓴 언어나 English 로 적는다" in project.load_project(tmp_path).environment


_RUNS = section("command", "started", job=1, pid=2, until=section("command", "until_answer"))
_ENDED = section("command", "job_result", code=1, job=1, command='"pytest"', seconds=9, output="collected 3 items\n1 failed, 2 passed")


@pytest.mark.parametrize("tool, output, ok, korean, english", [
    ("run_command", f"exit_code=0\ncollected 24 items\n24 passed in 6.1s\n{note_text('began_earlier')}", True, "24 passed in 6.1s", "24 passed in 6.1s"),
    ("run_command", section("command", "ended", code=2, output=section("command", "no_output")), True, "exit_code=2 · (출력 없음)", "exit_code=2 · (no output)"),
    ("run_command", _RUNS, True, "뒤에서 계속 실행 중", "goes on in the background"),
    ("run_command", section("command", "stopped", seconds=9, command="x", output="y"), False, "제한 시간이 지나 멈춤", "stopped, it took too long"),
    ("edit_file", section("files", "no_match", path="a.py"), False, "실패 · 바꿀 곳을 찾지 못함", "failed · the place to change was not found"),
    ("write_file", section("files", "changed_since", path="a.py"), False, "실패 · 그사이 파일이 바뀜", "failed · the file has changed since"),
    ("edit_file", "PermissionError: [Errno 13] a.py", False, "실패", "failed"),
    ("job", _ENDED, True, "exit_code=1 · 1 failed, 2 passed", "exit_code=1 · 1 failed, 2 passed"),
    ("job", section("command", "job_output", job=section("command", "job_runs", job=1, seconds=9, command="x"), output="y"), True, "뒤에서 계속 실행 중", "goes on in the background"),
    ("job", section("command", "job_stopped", job="작업 1", output="y"), True, "멈춤", "stopped"),
    ("mcp__a__b", "Error: ToolException: no ticket K-7", False, "Error: ToolException: no ticket K-7", "Error: ToolException: no ticket K-7"),
    ("mcp__a__b", "Error: ServerGone: " + load_prompt("server_gone").format(name="a", why="gone"), False, None, "failed"),
    ("write_file", "생성함: a.py", True, "됨", "done")])
def test_the_line_of_a_step_says_what_came_of_it_in_the_language_of_its_reader(monkeypatch, tool, output, ok, korean, english):
    on_the_screen = lambda: output if ok or tool.startswith("mcp__") else phrase("tool.error", text=output)         # as ToolActivityHandler and past.py give it on
    assert korean is None or widgets.came_of(tool, on_the_screen(), ok) == korean
    for module in (words, widgets):
        monkeypatch.setattr(module, "language", lambda: "en")
    assert widgets.came_of(tool, on_the_screen(), ok) == english and widgets.came_of(tool, phrase("step.cut_off"), False) == "(stopped)"
    opened = widgets._opened(tool, output, ok)          # what koda has told the agent is named as that, and the output of a program stands alone
    assert opened.startswith("What the agent was told, in Korean:\n") == (tool in ("run_command", "write_file", "edit_file") and "exit_code" not in output and output != _RUNS)


def test_what_is_remembered_is_shown_under_the_words_of_its_reader(monkeypatch, home, tmp_path):
    memory = Memory(tmp_path)
    assert memory.told() == ""
    memory.remember("we use pnpm")
    assert memory.told() == memory.read()
    monkeypatch.setattr(words, "language", lambda: "en")
    assert memory.told().startswith("### You\n(nothing)\n\n### This project\n- ") and "사용자" in memory.read()


def test_the_language_is_read_from_a_file_like_every_other_setting(monkeypatch, home):
    for name in ("KODA_LANG", "LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(name, raising=False)
    (home / ".koda").mkdir()
    env = home / ".koda/.env"
    env.write_bytes("# 내 설정\nkoda_lang=ko\n".encode("cp949"))
    assert words.asked_for() == ("ko", "~/.koda/.env")
    env.unlink()
    os.mkfifo(env)          # nobody writes into it, and it would be waited for without an end
    assert words.asked_for() == ("", "")


def test_the_first_hint_is_whole_in_a_usual_window():
    """In a terminal of 80 columns the prompt has 74 cells."""
    assert {name: cell_len(texts(name)["prompt.hint"]) <= 74 for name in LANGUAGES} == dict.fromkeys(LANGUAGES, True)


def test_koda_can_be_walked_through_in_english(tmp_path):
    """Through its windows, an approval, a command that is refused, sub-agents, /undo, a lost server, narrow windows and the command line. See in_english.py."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("KODA_")}
    walk = subprocess.run([sys.executable, "-W", "ignore", str(Path(__file__).parent / "in_english.py")], env={**env, "TMPDIR": str(tmp_path), "PYTHONPATH": os.pathsep.join([str(SRC.parent), str(Path(__file__).parent)])},
                          capture_output=True, text=True, timeout=120)
    seen = walk.stdout.replace("근거", "").replace("빠진 요구", "").splitlines()           # the scripted judge says this
    assert walk.returncode == 0, walk.stderr[-3000:]
    assert len(seen) > 3000 and not {line for line in seen if KOREAN.search(line)}
