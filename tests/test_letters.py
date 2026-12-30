"""Words in letters the user does not write, found without a list of any language's words."""
from __future__ import annotations

import pytest
from harness import Run, calls, says

from koda.letters import foreign, strange


@pytest.mark.parametrize("answer, said, words", [
    ("파일을 没有 찾았습니다", "파일을 찾아줘", ["没有"]), ("원인을 찾았습니다. Проверка 끝", "고쳐줘", ["Проверка"]),
    ("ファイルを 수정 しました", "ファイルを直してください", ["수정"]), ("修正しました。テストも通ります", "直して", []),       # Japanese is written in three scripts at once
    ("Der Test 통과 jetzt", "Bitte repariere den Test", ["통과"]), ("Ujian telah 완료", "Tolong betulkan ujian ini", ["완료"]), ("I fixed it", "Fix it", []),
    ("已修复 버그", "修复这个错误", ["버그"]), ("Исправлено", "исправь ошибку", []), ("แก้ไขแล้ว 완료", "ช่วยแก้ไข", ["완료"]),
    ("`没有` 를 지웠습니다\n```\n检查\n```", "지워줘", []), ("α 값은 3 µs, ½ 입니다 😀", "값을 알려줘", []), ("日本 과 中国", "日本 자료를 정리해줘", []),
])
def test_words_in_other_letters(answer, said, words):
    assert strange(answer, said) == words


@pytest.mark.parametrize("text, said, is_foreign", [
    ("이 저장소의 커밋은 `book: ` 로 시작한다", "commit messages start with 'book: ' from now on", True), ("Commits start with `book: `", "커밋은 book: 으로 시작해줘", True),
    ("이 저장소의 커밋은 'book: ' 로 시작한다", "以后提交信息都要以 'book: ' 开头", True), ("コミットは「book: 」で始める", "今後コミットは必ず 'book: ' で始めてください", False),
    ("The shop みどり closes on Mondays", "the green shop closes on mondays", False), ("테스트는 make x", "👍 1", False), ("테스트는 make x", "", False),
    ("Use only pnpm", "앞으로는 pnpm 만 써줘", True), ("`make x`", "테스트는 make x 로 돌려", False), ("Run the tests with uv run pytest", "Our guide says: run the tests with uv run pytest. 이거 기억해줘", False),
])
def test_text_of_another_language(text, said, is_foreign):
    assert foreign(text, said) is is_foreign


def test_it_is_told_once_and_the_agent_decides(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    edit = calls(("edit_file", {"path": "a.py", "old": "x = 1", "new": "x = 2"}))
    run = Run(tmp_path, [edit, says("x 를 2 로 改 했습니다"), says("x 를 2 로 바꿨습니다")], task="x 를 2 로 바꿔줘")
    assert run()["answer"] == "x 를 2 로 바꿨습니다" and "改" in run.texts(2)[-1]
    run = Run(tmp_path, [says("안녕은 こんにちは 입니다")], task="일본어 인사말을 알려줘", work=False)
    assert run()["answer"] == "안녕은 こんにちは 입니다" and run.agent.loop.turn.objections == ["language"]


def test_what_was_seen_is_quoted(tmp_path):
    (tmp_path / "ja.json").write_text('{"hello": "こんにちは"}\n')
    run = Run(tmp_path, [calls(("read_file", {"path": "ja.json"})), says("`hello` 는 こんにちは 로 되어 있습니다")], task="번역 파일을 보여줘", work=False)
    assert "こんにちは" in run()["answer"] and not run.agent.loop.turn.objections
