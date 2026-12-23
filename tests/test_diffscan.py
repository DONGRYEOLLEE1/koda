from __future__ import annotations

from koda import diffscan
from koda.diffscan import diff_report, fair_share, snapshot


def test_added_modified_deleted_detected(tmp_path):
    (tmp_path / "keep.txt").write_text("same\n")
    (tmp_path / "mod.txt").write_text("old line\n")
    (tmp_path / "gone.txt").write_text("bye\n")
    before = snapshot(tmp_path)

    (tmp_path / "mod.txt").write_text("new line\n")
    (tmp_path / "gone.txt").unlink()
    (tmp_path / "new.txt").write_text("hello new\n")
    changed, diff = diff_report(before, snapshot(tmp_path))

    assert changed == ["D gone.txt", "M mod.txt", "A new.txt"]  # 경로 알파벳순 (결정론)
    assert "+hello new" in diff      # 신규(untracked) 파일도 본문이 diff 에 나온다
    assert "-bye" in diff            # 삭제 파일은 이전 원문 기준
    assert "-old line" in diff and "+new line" in diff
    assert "keep.txt" not in diff


def test_exclude_dirs_ignored(tmp_path):
    (tmp_path / ".koda" / "artifacts").mkdir(parents=True)
    (tmp_path / ".koda" / "artifacts" / "x.txt").write_text("a")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref")
    assert snapshot(tmp_path) == {}


def test_binary_file_one_line(tmp_path):
    (tmp_path / "img.bin").write_bytes(b"\x00\xff\x00")
    before = snapshot(tmp_path)
    (tmp_path / "img.bin").write_bytes(b"\x00\xff\x01")
    changed, diff = diff_report(before, snapshot(tmp_path))
    assert changed == ["M img.bin"]
    assert "binary/large changed" in diff and "+\x00" not in diff


def test_small_diffs_stay_whole_and_large_ones_share_the_rest():
    small, large, larger = "s" * 100, "L" * 5000 + "end of L", "M" * 9000 + "end of M"
    text = fair_share([large, small, larger], 4100)
    assert small in text and "end of L" in text and "end of M" in text and 1900 < text.count("L") < 2100 and 1900 < text.count("M") < 2100
    assert fair_share([large, small], 10_000) == large + small
    many = [f"diff {i}\n" + "x" * 1000 for i in range(200)]
    assert all(f"diff {i}\n" in fair_share(many, 10_000) for i in range(200))        # every file is named and shown a little


def test_large_files_are_not_read(tmp_path, monkeypatch):
    with open(tmp_path / "disk.img", "wb") as f:
        f.truncate(diffscan.KEEP_TEXT_BYTES + 1)
    (tmp_path / "node_modules/x").mkdir(parents=True)
    (tmp_path / "node_modules/x/i.js").write_text("1")
    (tmp_path / "a.txt").write_text("x")
    read, real = [], diffscan.Path.read_bytes
    monkeypatch.setattr(diffscan.Path, "read_bytes", lambda self: (read.append(self.name), real(self))[1])
    before = snapshot(tmp_path)
    assert read == ["a.txt"] and set(before) == {"a.txt", "disk.img"}
    with open(tmp_path / "disk.img", "ab") as f:
        f.write(b"more")
    assert diff_report(before, snapshot(tmp_path))[0] == ["M disk.img"]


def test_no_change_empty_report(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    s = snapshot(tmp_path)
    assert diff_report(s, snapshot(tmp_path)) == ([], "")
