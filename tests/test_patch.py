from __future__ import annotations

import pytest
from harness import fails
from koda.tools.edit import _apply_patch, make_editor_tools


@pytest.mark.parametrize("text, start, end, new, after", [
    ("a\nb\nc\n", 2, 2, "B", "a\nB\nc\n"), ("a\nb\nc\n", 2, 2, "X\nY\n", "a\nX\nY\nc\n"), ("a\nb\nc\nd\n", 2, 3, "", "a\nd\n"),
    ("a\nb\n", 2, 1, "X", "a\nX\nb\n"), ("a\nb\n", 3, 2, "X", "a\nb\nX\n"), ("", 1, 0, "X", "X\n"),
    # a last line without an end
    ("a\nb", 1, 1, "A", "A\nb"), ("a\nb", 2, 2, "B", "a\nB"), ("a\nb", 3, 2, "X", "a\nb\nX"), ("a\r\nb", 2, 2, "", "a\r\n"),
    # lines that end with something else than LF. New ones end like the line they stand for, or like the one in front
    ("a\r\nb\r\nc\nd\r\n", 2, 2, "B\nB2", "a\r\nB\r\nB2\r\nc\nd\r\n"), ("a\r\nb\n", 2, 1, "X", "a\r\nX\r\nb\n"), ("a\nb\r\n", 1, 1, "X", "X\nb\r\n"),
    ("a\r\nb\nc\x0cd\re\r\n", 2, 2, "B", "a\r\nB\nc\x0cd\re\r\n"), ("a\x0cb\n", 2, 2, "B", "a\x0cB\n"), ("a\rb\r", 3, 2, "X", "a\rb\rX\n"), ("a\nb\n", 2, 2, "x\x0cy", "a\nx\x0cy\n"),
])
def test_no_line_changes_but_those_that_are_named(text, start, end, new, after):
    assert _apply_patch(text, start, end, new) == after


# --- patch_file 도구 ---

def test_patch_replace(make_workspace):
    ws = make_workspace({"a.py": "x = 1\ny = 2\nz = 3\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    out = tools["patch_file"].invoke({"path": "a.py", "start_line": 2, "end_line": 2, "replacement": "y = 20", "expected_head": "y = 2"})
    assert "Patched" in out
    assert (ws.root / "a.py").read_text(encoding="utf-8") == "x = 1\ny = 20\nz = 3\n"


def test_patch_anchor_mismatch_no_change(make_workspace):
    ws = make_workspace({"a.py": "x = 1\ny = 2\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    assert "Anchor mismatch" in fails(tools["patch_file"], path="a.py", start_line=2, end_line=2, replacement="y = 20", expected_head="WRONG")
    assert (ws.root / "a.py").read_text(encoding="utf-8") == "x = 1\ny = 2\n"   # 무변경(자기검증)


def test_patch_anchor_match_applies(make_workspace):
    ws = make_workspace({"a.py": "x = 1\ny = 2\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    tools["patch_file"].invoke({
        "path": "a.py", "start_line": 2, "end_line": 2, "replacement": "y = 20", "expected_head": "y = 2"})
    assert (ws.root / "a.py").read_text(encoding="utf-8") == "x = 1\ny = 20\n"


def test_second_patch_of_a_reply_does_not_hit_another_line(make_workspace):
    # Both have the numbers that read_file has shown, and the first takes two lines away.
    ws = make_workspace({"a.py": "".join(f"line{i}\n" for i in range(1, 11))})
    patch = {t.name: t for t in make_editor_tools(ws)}["patch_file"]
    assert patch.invoke({"path": "a.py", "start_line": 2, "end_line": 3, "replacement": "", "expected_head": "line2"}).startswith("Patched")
    out = fails(patch, path="a.py", start_line=7, end_line=7, replacement="NEW", expected_head="line7")
    assert "Anchor mismatch" in out and "actual: line9" in out and "is now at line 5." in out
    assert patch.invoke({"path": "a.py", "start_line": 5, "end_line": 5, "replacement": "NEW", "expected_head": "line7\nline8\n"}).startswith("Patched")       # models also give the first few lines
    assert (ws.root / "a.py").read_text().split() == ["line1", "line4", "line5", "line6", "NEW", "line8", "line9", "line10"]
    assert "expected_head" in patch.get_input_schema().model_json_schema()["required"]


def test_patch_out_of_range_no_change(make_workspace):
    ws = make_workspace({"a.py": "x = 1\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    assert "Wrong range start=5 end=9" in fails(tools["patch_file"], path="a.py", start_line=5, end_line=9, replacement="z", expected_head="")
    assert (ws.root / "a.py").read_text(encoding="utf-8") == "x = 1\n"


def test_patch_preserves_exec_bit(make_workspace):
    import os as _os
    ws = make_workspace({"run.sh": "#!/bin/sh\necho old\n"})
    (ws.root / "run.sh").chmod(0o755)
    tools = {t.name: t for t in make_editor_tools(ws)}
    tools["patch_file"].invoke({"path": "run.sh", "start_line": 2, "end_line": 2, "replacement": "echo new", "expected_head": "echo old"})
    assert _os.stat(ws.root / "run.sh").st_mode & 0o111
    assert (ws.root / "run.sh").read_text(encoding="utf-8") == "#!/bin/sh\necho new\n"


def test_patch_insert_then_delete(make_workspace):
    ws = make_workspace({"a.py": "a\nb\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    tools["patch_file"].invoke({"path": "a.py", "start_line": 3, "end_line": 2, "replacement": "c", "expected_head": ""})  # EOF 삽입
    assert (ws.root / "a.py").read_text(encoding="utf-8") == "a\nb\nc\n"
    tools["patch_file"].invoke({"path": "a.py", "start_line": 1, "end_line": 1, "replacement": "", "expected_head": "a"})   # 삭제
    assert (ws.root / "a.py").read_text(encoding="utf-8") == "b\nc\n"


def test_patch_tool_preserves_crlf_bytes(make_workspace):
    # 도구가 read_text 로 CRLF 를 \n 으로 번역해 손상시키지 않는다
    ws = make_workspace({})
    (ws.root / "crlf.txt").write_bytes(b"a\r\nb\r\nc\r\n")
    tools = {t.name: t for t in make_editor_tools(ws)}
    tools["patch_file"].invoke({"path": "crlf.txt", "start_line": 2, "end_line": 2, "replacement": "B", "expected_head": "b"})
    assert (ws.root / "crlf.txt").read_bytes() == b"a\r\nB\r\nc\r\n"


def test_patch_insert_anchor_catches_drift(make_workspace):
    # 삽입에서도 expected_head 로 드리프트를 잡는다
    ws = make_workspace({"a.py": "a\nDRIFT\nb\n"})
    tools = {t.name: t for t in make_editor_tools(ws)}
    assert "Anchor mismatch" in fails(tools["patch_file"], path="a.py", start_line=2, end_line=1, replacement="X", expected_head="b")
    assert (ws.root / "a.py").read_text(encoding="utf-8") == "a\nDRIFT\nb\n"   # 무변경
