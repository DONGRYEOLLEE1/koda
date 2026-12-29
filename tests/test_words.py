"""What koda says to the person stands in one file per language. The code holds its keys."""
from __future__ import annotations

import ast
import json
import re
import string
from pathlib import Path

import pytest
import koda
from koda.facts import again, fact, joined, said, stored
from koda.notes import agent_event
from koda.prompts import _sections
from koda.says import says
from koda.words import phrase, texts

SRC = Path(koda.__file__).parent
KOREAN = re.compile("[ㄱ-ㆎ가-힣]")
# Everything these say is for the person. In the others stands what the model reads as well.
FOR_THE_PERSON = [*sorted((SRC / "tui").glob("*.py")), *(SRC / f"{name}.py" for name in ("says", "cli", "mcpcli", "trust", "commands", "config"))]


def fields(text: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(text) if name}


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
    assert again(stored("그냥 말")) == "그냥 말" and said(OSError(28, "No space left")) == "[Errno 28] No space left" and said(OSError(why)) == why.said and joined(" · ", [why, "x"]).said == f"{why.said} · x"


@pytest.mark.parametrize("path", FOR_THE_PERSON, ids=lambda p: str(p.relative_to(SRC)))
def test_no_module_of_the_screen_holds_words_of_its_own(path):
    assert literals(path) == []


def test_events_that_are_not_known_are_shown_as_they_are():
    assert says("job:x") == "x" and says(agent_event("ends", "k", "a: b", calls=3, seconds=9)) == "하위 에이전트 · a: b · 끝남 · 도구 3번 · 9초" and phrase("event.of.tool", which="{x}") == "도구 실행: {x}"
