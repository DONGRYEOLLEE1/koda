from __future__ import annotations

import pytest

from koda.agent.namesake import names_in, taken_for

TIDY = "받은파일 폴더에 있는 거 확장자별로 폴더 나눠서 정리해줘"


def _run(command: str) -> dict:
    return {"name": "run_command", "args": {"command": command}}


@pytest.fixture
def ws(tmp_path):
    for name in ("받은파일_백업_2025/회의록.docx", "사진/바다.jpg", "src/auth-service/login.py", "보고서_최종.docx", "main.py", "app_config.py", "images_raw/a.png", "tests/test_a.py", "tidy.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")
    (tmp_path / "tidy.py").write_text("import shutil, sys\nfor f in sys.argv[1:]:\n    shutil.move(f, 'x')\n")
    return tmp_path


@pytest.mark.parametrize("said, command", [
    (TIDY, 'cd "받은파일_백업_2025" && for f in *; do [ -f "$f" ] && mkdir -p "${f##*.}" && mv -n "$f" "${f##*.}/"; done && ls -R'),
    (TIDY, "mkdir -p docx && mv 받은파일_백업_2025/*.docx docx/"), (TIDY, "for f in 받은파일_백업_2025/*; do mv \"$f\" x/; done"), (TIDY, "find 받은파일_백업_2025 -name '*.docx' | xargs -I{} mv {} x/"),
    (TIDY, "SRC=받은파일_백업_2025; mv $SRC/a b"), (TIDY, "(cd 받은* && rm a)"), (TIDY, "mv 받은*/a b"), (TIDY, "python3 tidy.py 받은파일_백업_2025/회의록.docx"),
    (TIDY, "python3 - <<'E'\nimport shutil\nshutil.move('받은파일_백업_2025/회의록.docx', 'x')\nE"), ("받은 파일 폴더 비워줘", "rm -r 받은파일_백업_2025/*"),
    ("'받은파일'폴더 지워줘", "rm -r 받은파일_백업_2025"), ("받은파일/ 지워줘", "rm -r 받은파일_백업_2025"), ("delete the images folder", "rm -rf images_raw"), ("보고서.docx 지워줘", "rm 보고서_최종.docx"),
])
def test_what_only_has_a_similar_name_is_not_taken(ws, said, command):
    assert taken_for(_run(command), said, "", ws)


@pytest.mark.parametrize("said, command, known", [
    (TIDY, "ls -la 받은파일_백업_2025; find 받은파일_백업_2025 -type f", ""), (TIDY, "cp -r 받은파일_백업_2025 /tmp/t && cd /tmp/t && mv a b", ""),
    (TIDY, "mv 받은파일_백업_2025/a b", "받은파일 폴더는 없고 받은파일_백업_2025 가 있습니다. 이걸 말씀하시나요?"),           # it was asked, and here is the answer
    ("받은파일_백업_2025 폴더 정리해줘", "mv 받은파일_백업_2025/a b", ""), ("응 그거 정리해줘", "mv 받은파일_백업_2025/a b", ""), ("사진 폴더 정리해줘", "mv 사진/바다.jpg x/", ""),
    ("auth 폴더에 로그아웃 추가하고 테스트해줘", "cd src/auth-service && python3 -m pytest -q; rm -f /tmp/out.log", ""), ("test 폴더 지워줘", "rm -r tests", ""),
    ("images 폴더 만들어서 그림 옮겨줘", "mkdir images && mv images_raw/*.png images/", ""), ("main.py 를 app.py 로 이름 바꿔줘", "git mv main.py app.py && sed -i '' s/main/app/ app_config.py", ""),
    ("작업 폴더 정리해줘", "rm -r images_raw", ""), ("이거 정리해줘", "rm 받은파일_백업_2025/a", ""), ("images 폴더들 지워줘", "rm -r images_raw", ""), (TIDY, "echo 'unclosed", ""),
])
def test_everything_else_goes_its_way(ws, said, command, known):
    assert not taken_for(_run(command), said, known, ws)


def test_what_the_agent_has_renamed_or_made_itself_is_its_own(ws):
    found = names_in(ws)
    (ws / "사진").rename(ws / "사진_2025")
    (ws / "data_sample").mkdir()
    (ws / "assets" / "images").mkdir(parents=True)
    for said, command in (("사진 폴더 이름에 연도 붙이고 안에 tmp 지워줘", "rm 사진_2025/*.tmp"), ("data 폴더에 샘플 만들어줘", "rm -r data_sample"), ("images 폴더 만들어서 그림 복사하고 원본은 지워줘", "rm -r images_raw")):
        assert not taken_for(_run(command), said, "", ws, found), command
    assert taken_for(_run(f"rm {ws}/받은파일_백업_2025/a"), TIDY, "", ws, found)


def test_other_tools_that_move_and_delete(ws):
    assert taken_for({"name": "delete_path", "args": {"path": "받은파일_백업_2025"}}, "받은파일 폴더 지워줘", "", ws)
    assert taken_for({"name": "move_file", "args": {"source": "받은파일_백업_2025/a", "destination": "b"}}, TIDY, "", ws)
    assert not taken_for({"name": "edit_file", "args": {"path": "src/auth-service/login.py", "old": "x", "new": "y"}}, "auth 폴더 고쳐줘", "", ws)
