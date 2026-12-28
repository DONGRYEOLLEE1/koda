"""Files that are not UTF-8."""
from __future__ import annotations

import pytest
from harness import fails

from koda.textfile import decode, decode_lines, encode
from koda.tools import make_all_tools


@pytest.mark.parametrize("encoding, text, added", [
    ("cp949", "예약 취소가 되지 않는 문제를 고친다", "날짜도 확인한다"), ("shift_jis", "ユーザーが入力した値を確認して保存します", "在庫を修正する"), ("euc_jp", "ユーザーが入力した値を確認して保存します", "在庫を修正する"),
    ("gb18030", "检查用户输入的值并保存。日期以今年为准", "库存修正"), ("big5", "檢查使用者輸入的值並儲存。日期以今年為準", "庫存修正"), ("cp1251", "Проверяет введённое пользователем значение", "исправление"), ("cp1252", "Prüft den eingegebenen Wert. Größe über null", "für Straße"),
])
def test_an_old_file_of_any_country_is_read_and_changed_in_its_own_encoding(encoding, text, added):
    source = f"# {text}\nimport json\n\n\ndef load(path):\n    # {text}\n    return json.load(open(path))\n"
    shown, fmt = decode(source.encode(encoding))
    assert shown == source and encode(shown, fmt) == source.encode(encoding)
    assert encode(shown.replace("import json\n", f"import json  # {added}\n"), fmt).decode(encoding) == source.replace("import json\n", f"import json  # {added}\n")


@pytest.mark.parametrize("encoding, text", [
    ("cp949", "# 로그인"), ("cp949", "/*━━━━ 합계 ━━━━*/"), ("cp949", "· 漢字도 한두 자 섞인 설명"), ("cp932", "# ログイン"), ("cp1251", "# вход"), ("cp1252", "// 25°C"),
    ("cp1252", "/* 10 µs */"), ("cp1252", "# año, alterações"), ("big5", "# 登入 使用者"), ("gb18030", "# 用户登录名称")])
def test_one_short_comment_tells_an_encoding(encoding, text):
    assert decode(f"{text}\nx = 1\n".encode(encoding))[0] == f"{text}\nx = 1\n"


def test_lines_of_several_encodings_stand_side_by_side():
    data = "예약\n".encode() + "ユーザーが入力した値を確認して保存します\n在庫を修正する処理です\n".encode("shift_jis") + b"plain\n"
    assert decode_lines(data) == "예약\nユーザーが入力した値を確認して保存します\n在庫を修正する処理です\nplain\n"


def test_an_encoding_that_was_guessed_wrong_is_put_right_by_the_agent(make_workspace):
    ws = make_workspace()
    (ws.root / "a.py").write_bytes("# 登录 界面\nx = 1\n".encode("gb18030"))
    tools = {t.name: t for t in make_all_tools(ws)}
    assert "登录" not in tools["read_file"].invoke({"path": "a.py"}) and "登录 界面" in tools["read_file"].invoke({"path": "a.py", "encoding": "gb18030"})
    tools["edit_file"].invoke({"path": "a.py", "old": "x = 1", "new": "x = 2  # 库存"})
    assert (ws.root / "a.py").read_bytes() == "# 登录 界面\nx = 2  # 库存\n".encode("gb18030") and "库存" in tools["read_file"].invoke({"path": "a.py"})
    assert "nonsense" in fails(tools["read_file"], path="a.py", encoding="nonsense") and "库存" in tools["read_file"].invoke({"path": "a.py"})
