from __future__ import annotations

import time

import pytest

from koda import artifacts
from koda.artifacts import MASK, ArtifactStore, excerpt, redact, redact_diff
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
    assert "없음" in store.read_range("999-zzz")
    assert "벗어남" in store.read_range("001-t", 99, 200)


def test_only_artifacts_of_the_session_can_be_read(tmp_path):
    # The id comes from the model and the tool runs without a question.
    store = ArtifactStore(tmp_path / "ws", "run1")
    store.save("t", "mine\n")
    ArtifactStore(tmp_path / "ws", "run2").save("t", "of another session\n")
    (tmp_path / "recovery-codes.txt").write_text("1111-2222\n")
    for name in (str(tmp_path / "recovery-codes"), "../../../../recovery-codes", "../run2/001-t", "", "."):
        assert "없음" in store.read_range(name) and "1111" not in store.read_range(name), name
    assert "mine" in store.read_range("001-t")


def test_tool_of_a_server_can_have_any_name(tmp_path):
    store = ArtifactStore(tmp_path, "run1")
    ref = store.save("files/../read all", "text\n")
    assert ref["id"] == "001-files_.._read_all" and "text" in store.read_range(ref["id"])


def test_redaction_applied_on_save(tmp_path):
    store = ArtifactStore(tmp_path, "run1")
    ref = store.save("t", "API_KEY=abcd1234efgh5678\nok line\n")
    assert ref["redacted"] >= 1
    saved = store.read_range(ref["id"], 1, 5)
    assert "abcd1234efgh5678" not in saved and "[REDACTED]" in saved


def test_redact_private_key_block():
    text = "-----BEGIN RSA PRIVATE KEY-----\nMIIE...\n-----END RSA PRIVATE KEY-----"
    out, n = redact(text)
    assert n == 1 and "MIIE" not in out


def test_only_real_credential_shapes_are_masked():
    from koda.artifacts import MASK
    secret = ["OPENAI_API_KEY=sk-proj-abc123DEF456ghi789JKL", "export AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
              ".env:4:STRIPE_SECRET=rk_live_abcdefghijklmnop1234", "3| DB_PASSWORD='s3cr3t-value'", "postgres://app:Zx9!kd82@db.internal/prod",
              "ghp_abcdefghijklmnopqrstuvwxyz0123456789", "Authorization: Bearer abcdef1234567890abcdef", '"client_secret": "a8f5f167f44f4964e6c998dee827110c"']
    code = ["def login(user, password: str) -> bool:", "token = tokens[0]", "api_key=os.environ['X']", "SECRET_KEY = settings.SECRET", "MAX_TOKENS=32768",
            "test_params[pk_args0-expected_pks0-True]", "Authorization: Bearer ${HF_TOKEN}", "password=password", "SSH_KEY_PATH=/home/me/.ssh/id"]
    for line in secret:
        assert MASK in redact(line)[0], line
    for line in code:
        assert redact(line) == (line, 0), line
    assert redact("DB_PASSWORD=hunter2hunter2")[0] == f"DB_PASSWORD={MASK}"        # the name stays readable


def test_size_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "MAX_ARTIFACT_BYTES", 100)
    store = ArtifactStore(tmp_path, "run1")
    ref = store.save("t", "x" * 1000)
    import pathlib
    assert pathlib.Path(ref["path"]).stat().st_size == 100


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


def test_excerpt_short_passthrough_and_long_ref():
    ref = {"id": "001-t", "lines": 200, "digest": "ab12"}
    short = "a\nb\nc"
    assert excerpt(short, ref) == short
    long = "\n".join(f"l{i}" for i in range(200))
    out = excerpt(long, ref, head=5, tail=3)
    assert "l0" in out and "l199" in out and "read_artifact('001-t'" in out
    assert len(out.splitlines()) == 5 + 3 + 1


@pytest.mark.parametrize("line", ["1| API_KEY=9f8e7d6c5b4a39281706", ".env:3:TOKEN=9f8e7d6c5b4a39281706", "+PASSWORD=Sup3rS3cret!pw", "export API_KEY=9f8e7d6c5b4a39281706", "2| SECRET_KEY=k3j4h5k3j4h5k3j4h5k3",
                                  "  password: Sup3rS3cretPw", "db_password: 'a8f5f167f44f49'", '"client_secret": "a8f5f167f44f4964e6c998dee827110c"',
                                  '      - "POSTGRES_PASSWORD=k3Vb9xQ2mZ7t"', "      POSTGRES_PASSWORD: k3Vb9xQ2mZ7t", '12|       MYSQL_ROOT_PASSWORD: "k3Vb9xQ2mZ7t"  # local', "+  API_KEY: 9f8e7d6c5b4a39281706", "  apiKey: 9f8e7d6c5b4a39281706", "  dbPassword: k3Vb9xQ2mZ7t", "  client-secret: k3Vb9xQ2mZ7t", "aws_secret_access_key: wJ4lrXUtn7FEMI/K7MDENG",
                                  "password = k3Vb9xQ2mZ7t", "app.ini:7:SECRET_KEY = k3Vb9xQ2mZ7t", "spring.datasource.password=k3Vb9xQ2mZ7t"])
def test_common_credential_lines_are_masked(line):
    assert MASK in redact(line)[0]


@pytest.mark.parametrize("line", ["TOKEN_LIMIT=8192", "SECRET_BACKEND=/run/vault", "password: string", "password: Optional[str] = None", "token: str", "secretName: app-tls-v1", "token: ${{ secrets.TOKEN }}",
                                  "max_tokens: 4096", "password: changeme", "api_key: os.environ['API_KEY']",
                                  "POSTGRES_PASSWORD: postgres", "OPENAI_API_KEY: SecretStr", "POSTGRES_PASSWORD_FILE: /run/secrets/pg2024", "secret: Uint8Array", "private_key: x25519.X25519PrivateKey", "accessToken: OAuth2Token",
                                  "token = self.oauth2Client.token", "secret = hmacSha256Digest", "PrivateKey = hpke.MLKEM768X25519PrivateKey", 'password = "testpass123"', "secret = /etc/app2/key1"])
def test_ordinary_lines_are_not_masked(line):
    assert redact(line)[0] == line


def test_value_is_judged_without_the_lines_below_it():
    text = "password: changeme\nport: 5432\ntoken = tokenizer\n# 2024-01-02\n"
    assert redact(text) == (text, 0)


def test_long_lines_do_not_take_quadratic_time():
    import time
    t0 = time.monotonic()
    for text in ("deadbeef" * 60000, "a" * 400000, "key " * 60000, "x:" * 100000, "http://" * 40000, "password: " * 20000, "-" * 200000, "a-" * 100000, "password: " + "aB1" * 60000, "password = " + "a1" * 90000):
        redact(text)
    assert time.monotonic() - t0 < 5


BODY = "\n".join("MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7VJTUt9Us8cKj"[i:] + "x" * i for i in range(20))


@pytest.mark.parametrize("text, left", [
    (f"a\n-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\n\n{BODY}\nAb3==\n-----END RSA PRIVATE KEY-----\nb", f"a\n{MASK}\nb"),
    (f"a\n-----BEGIN PRIVATE KEY-----\n{BODY}", f"a\n{MASK}"),                                   # head
    (f"{BODY}\n-----END PRIVATE KEY-----\nb", f"{MASK}\nb"),                                      # tail
    ("1| -----BEGIN PRIVATE KEY-----\n2| " + BODY.replace("\n", "\n3| ") + "\n4| x = 1", f"1| {MASK}\n4| x = 1"),
    ('{"private_key": "-----BEGIN PRIVATE KEY-----\\nMIIE\\n-----END PRIVATE KEY-----\\n", "a": 1}', f'{{"private_key": "{MASK}\\n", "a": 1}}'),
])
def test_a_private_key_is_hidden_as_far_as_it_is_there(text, left):
    assert redact(text)[0] == left


def test_what_only_speaks_of_a_key_is_shown_and_no_text_takes_long():
    test = 'def test_new():\n    assert new_key().startswith("-----BEGIN PRIVATE KEY-----")\n\n\ndef test_other():\n    assert "-----END PRIVATE KEY-----" in text\n'
    config = '{"auth": "required", "auth": "Authentication", "secret_access_key": "${AWS_SECRET_ACCESS_KEY}"}\npypi-attestation-models==0.0.22\n'
    assert redact(test + "x\n" * 300 + config) == (test + "x\n" * 300 + config, 0)
    for line in ("-----BEGIN PRIVATE KEY-----\n", "-----END PRIVATE KEY-----\n", BODY[:64] + "\n", "a" * 100_000 + "\n", "machine login "):
        began = time.perf_counter()
        redact(line * (1_000_000 // len(line)))
        assert time.perf_counter() - began < 5


def test_a_key_in_one_file_of_a_diff_hides_nothing_of_another():
    head = "diff --git a/auth.py b/auth.py\n--- a/auth.py\n+++ b/auth.py\n@@ -1,9 +1,9 @@\n KEY = \"\"\"-----BEGIN PRIVATE KEY-----\n " + BODY.replace("\n", "\n ")
    change = "\n@@ -40,3 +40,3 @@ def sign(user, key):\n-def sign(user, key, ttl=3600):\n+def sign(user, key, ttl=900):\n"
    other = f"diff --git a/test_auth.py b/test_auth.py\n--- a/test_auth.py\n+++ b/test_auth.py\n@@ -13,9 +13,9 @@ {BODY[:64]}\n " + BODY.replace("\n", "\n ") + "\n -----END PRIVATE KEY-----\n-limit = 5\n+limit = 6\n"
    shown = redact_diff(head + change + other)
    assert "+def sign(user, key, ttl=900):" in shown and "+++ b/test_auth.py" in shown and "+limit = 6" in shown
    assert MASK in shown and "MIIEvQIBADAN" not in shown and BODY[70:110] not in shown
    assert redact_diff("@@ -1,2 +1,2 @@ def before_it_was_moved():\n x\n") == "@@ -1,2 +1,2 @@\n x\n"
    gone = "diff --git a/k.lua b/k.lua\n--- a/k.lua\n+++ b/k.lua\n@@ -1,22 +1 @@\n--- -----BEGIN PRIVATE KEY-----\n--- " + BODY.replace("\n", "\n--- ") + "\n--- -----END PRIVATE KEY-----\n x = 1\n"
    assert BODY[70:110] not in redact_diff(gone) and " x = 1" in redact_diff(gone)          # a removed line of a comment looks like the head of a file
    plain = "diff --git a/a.py b/a.py\nindex 1..2 100644\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    assert redact_diff(plain) == plain and redact_diff("") == ""
