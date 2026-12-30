from __future__ import annotations

import pytest
from langchain_core.tools import ToolException

from koda import artifacts
from koda.artifacts import ArtifactStore
from koda.config import store_of


def test_numbers_go_on_behind_a_thousand(tmp_path):
    store = ArtifactStore(tmp_path, "s")
    store._seq = 998
    ids = [store.save("run", f"출력 {i}")["id"] for i in range(3)]
    assert ArtifactStore(tmp_path, "s").save("run", "다음 턴")["id"] == "1002-run" and ids[-1] == "1001-run"


def test_save_and_read_range(tmp_path):
    store = ArtifactStore(tmp_path, "run1")
    content = "\n".join(f"line{i}" for i in range(1, 51))
    ref = store.save("run_command", content)
    assert ref["lines"] == 50 and store.dir == store_of(tmp_path) / "artifacts" / "run1" and not (tmp_path / ".koda").exists()

    out = store.read_range(ref["id"], 10, 12)
    assert "10: line10" in out and "12: line12" in out and "13:" not in out


def test_one_endless_line_can_be_read_page_by_page(tmp_path):
    store = ArtifactStore(tmp_path, "run1")
    ref = store.save("fetch", "{" + "x" * 9000 + "the end}")
    assert ref["lines"] == 5 and "the end" in store.read_range(ref["id"], 5, 5) and "the end" not in store.read_range(ref["id"], 1, 4)


def test_read_range_errors(tmp_path):
    store = ArtifactStore(tmp_path, "run1")
    store.save("t", "only\n")
    with pytest.raises(ToolException, match="There is no artifact"):
        store.read_range("999-zzz")
    with pytest.raises(ToolException, match="is beyond the end"):
        store.read_range("001-t", 99, 200)


def test_only_artifacts_of_the_session_can_be_read(tmp_path):
    # The id comes from the model and the tool runs without a question.
    store = ArtifactStore(tmp_path / "ws", "run1")
    store.save("t", "mine\n")
    ArtifactStore(tmp_path / "ws", "run2").save("t", "of another session\n")
    (tmp_path / "recovery-codes.txt").write_text("1111-2222\n")
    for name in (str(tmp_path / "recovery-codes"), "../../../../recovery-codes", "../run2/001-t", "", "."):
        with pytest.raises(ToolException, match="There is no artifact"):
            store.read_range(name)
    assert "mine" in store.read_range("001-t")


def test_tool_of_a_server_can_have_any_name(tmp_path):
    store = ArtifactStore(tmp_path, "run1")
    ref = store.save("files/../read all", "text\n")
    assert ref["id"] == "001-files_.._read_all" and "text" in store.read_range(ref["id"])


def test_redaction_applied_on_save(tmp_path):
    store = ArtifactStore(tmp_path, "run1")
    ref = store.save("t", "API_KEY=abcd1234efgh5678\nok line\n")
    saved = store.read_range(ref["id"], 1, 5)
    assert "abcd1234efgh5678" not in saved and "[REDACTED]" in saved


def test_size_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "MAX_ARTIFACT_BYTES", 100)
    store = ArtifactStore(tmp_path, "run1")
    store.save("t", "x" * 1000)
    assert [p.stat().st_size for p in store.dir.iterdir()] == [100]


def test_seq_continues_across_store_instances(tmp_path):
    # chat 은 턴마다 store 를 새로 만들되 같은 세션 디렉터리를 이어 쓴다 — id 충돌(덮어쓰기) 금지
    s1 = ArtifactStore(tmp_path, "sess1")
    s1.save("run_command", "turn1 output")
    s2 = ArtifactStore(tmp_path, "sess1")
    ref = s2.save("run_command", "turn2 output")
    assert ref["id"] == "002-run_command"
    assert "turn1" in s2.read_range("001-run_command", 1, 1)


def test_workspace_listing_hides_koda_dir(tmp_path):
    # 안전 불변식: .koda(세션·메모리·artifact)는 에이전트 파일 도구에 노출되지 않는다
    from koda.workspace import Workspace

    (tmp_path / ".koda" / "artifacts").mkdir(parents=True)
    (tmp_path / ".koda" / "artifacts" / "x.txt").write_text("secretish")
    (tmp_path / "code.py").write_text("x=1")
    assert Workspace(tmp_path).list_files(".") == ["code.py"]


def test_workspace_resolve_blocks_koda_dir(tmp_path):
    # read_file 등 resolve 경유 도구로도 .koda 원문에 접근 불가
    import pytest

    from koda.workspace import SandboxError, Workspace

    (tmp_path / ".koda").mkdir()
    (tmp_path / ".koda" / "memory.md").write_text("- rule")
    with pytest.raises(SandboxError):
        Workspace(tmp_path).resolve(".koda/memory.md")
