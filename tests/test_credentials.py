"""What is taken for a credential: files by their names, values by their shape. All values here are made up."""
from __future__ import annotations

import time

import pytest

from koda.credentials import MASK, code_names_secret, names_secret, redact

HEX = "a8f5f167f44f4964e6c998dee827110c"


# --- files ---

@pytest.mark.parametrize("path", [
    ".env", "a/.env.local", ".env.php", "내 문서/.env", ".ENV", ".envrc", "conf/server.key", "x/client.p12", "app/credentials/ca.pem", ".netrc", "home/.npmrc", ".docker/config.json",
    "id_rsa", "deploy/id_ed25519", ".aws/config", ".aws/tool.py", "a/.ssh/config", ".ssh", "credentials", "config/credentials.json", "credentials.toml",
])
def test_a_file_with_credentials_is_known_by_its_name(path):
    assert names_secret(path)


@pytest.mark.parametrize("path", [
    ".env.example", ".environment", "src/keys.py", "keyboard.md", "public.crt", "docs/token.md", "id_rsa.pub", "config.json", ".sshrc",
    "src/credentials.py", "app/credentials/page.tsx", "nodes/credentials/Github.credentials.ts", "docs/credentials.md",
])
def test_code_that_deals_with_credentials_is_no_secret(path):
    assert not names_secret(path)


def test_code_is_searched_for_the_names_that_say_it_for_sure():
    assert code_names_secret("open('.env')") and code_names_secret('File.read("conf/.env.local")') and code_names_secret("cat ~/.aws/credentials")
    assert not code_names_secret("open('.env.example')") and not code_names_secret("process.env.HOME") and not code_names_secret("data.credentials")


# --- values ---

@pytest.mark.parametrize("line", [
    "OPENAI_API_KEY=sk-proj-abc123DEF456ghi789JKL", "export AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "ghp_abcdefghijklmnopqrstuvwxyz0123456789", "Authorization: Bearer abcdef1234567890abcdef",
    "postgres://app:Zx9!kd82@db.internal/prod",
    # as files and commands print the lines of a .env
    "DB_PASSWORD=hunter2hunter2", "1| API_KEY=9f8e7d6c5b4a39281706", ".env:3:TOKEN=9f8e7d6c5b4a39281706", "+PASSWORD=Sup3rS3cret!pw", "3| DB_PASSWORD='s3cr3t-value'", '      - "POSTGRES_PASSWORD=k3Vb9xQ2mZ7t"',
    # long values, with and without quotes
    f'"client_secret": "{HEX}"', f"client_secret: {HEX}", f"client-secret={HEX}", "password = 9fK2mX7pQ1vR4tY8wZ3nB6cD", "  password: c2VjcmV0cGFzc3dvcmQxMjM0NTY3OA==", f'"SecretAccessKey": "{HEX}+/x",', f"AccountKey={HEX}==;Suffix=core",
])
def test_what_has_the_shape_of_a_credential_is_masked(line):
    assert MASK in redact(line)[0]


@pytest.mark.parametrize("line", [
    "def login(user, password: str) -> bool:", "token = tokens[0]", "api_key=os.environ['X']", "SECRET_KEY = settings.SECRET", "MAX_TOKENS=32768", "Authorization: Bearer ${HF_TOKEN}", "password=password", "SSH_KEY_PATH=/home/me/.ssh/id",
    "TOKEN_LIMIT=8192", "SECRET_BACKEND=/run/vault", "token: ${{ secrets.TOKEN }}", "max_tokens: 4096", "issueKey: PROJ-1234", "POSTGRES_PASSWORD: app1234db", "password: 비밀번호를-여기에-적으세요-1234-5678",
    "secret: Uint8Array", "PrivateKey = hpke.MLKEM768X25519PrivateKey", "secret = hmac_sha256_digest_of_the_body", "token = await self.oauth2_client.refresh_token_v2(session)",
])
def test_code_and_ordinary_settings_come_through_unchanged(line):
    assert redact(line) == (line, 0)


def test_the_name_in_front_stays_readable():
    assert redact("DB_PASSWORD=hunter2hunter2\nport: 5432\n") == (f"DB_PASSWORD={MASK}\nport: 5432\n", 1)


BODY = "\n".join("MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7VJTUt9Us8cKj"[i:] + "x" * i for i in range(20)) + "\nAb3=="
BEGIN, END = "-----BEGIN PRIVATE KEY-----\n", "\n-----END PRIVATE KEY-----"


@pytest.mark.parametrize("text, left", [
    (f"a\n-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0123ABCD\n\n{BODY}\n-----END RSA PRIVATE KEY-----\nb", f"a\n{MASK}\nb"),
    (f"a\n{BEGIN}{BODY[:-6]}", f"a\n{MASK}"),                                   # head
    ("1| " + (BEGIN + BODY + END).replace("\n", "\n2| ") + "\n4| x = 1", f"1| {MASK}\n4| x = 1"),
    ("     1\t" + (BEGIN + BODY + END).replace("\n", "\n     2\t"), f"     1\t{MASK}"),
    ("k.pem:1:" + (BEGIN + BODY + END).replace("\n", "\nk.pem:2:") + "\na.py:1:x", f"k.pem:1:{MASK}\na.py:1:x"),
    ('{"key": "' + (BEGIN + BODY + END).replace("\n", "\\n") + '\\n", "a": 1}', f'{{"key": "{MASK}\\n", "a": 1}}'),
    ("-" + (BEGIN + BODY + END).replace("\n", "\n-") + "\n x = 1", f"-{MASK}\n x = 1"),
])
def test_a_private_key_is_hidden_as_far_as_it_is_there(text, left):
    assert redact(text)[0] == left


def test_a_key_that_is_cut_off_hides_nothing_behind_it():
    diff = f" KEY = \"{BEGIN} {BODY[:300]}\n@@ -40,3 +40,3 @@ def sign(user, key):\n-def sign(user, key, ttl=3600):\n+def sign(user, key, ttl=900):\n"
    assert "+def sign(user, key, ttl=900):" in redact(diff)[0] and "MIIEvQ" not in redact(diff)[0]
    mention = 'def test_new():\n    assert new_key().startswith("-----BEGIN PRIVATE KEY-----")\n\n\ndef test_other():\n    assert "-----END PRIVATE KEY-----" in text\n'
    assert redact(mention) == (mention, 0)


def test_no_text_takes_long():
    for line in ("deadbeef" * 60000, "a" * 400000, "key " * 60000, "x:" * 100000, "http://" * 40000, "password: " * 20000, "a-" * 100000, "password: " + "aB1" * 60000, "token = " + "a_1" * 100000,
                 BEGIN, BEGIN.strip() + "+" * 100_000 + "!", BEGIN.strip() + "\n1:" * 60_000, BEGIN + BODY[:64] + "\n" + "- " * 100_000, END, BODY[:64] + "\n"):
        began = time.perf_counter()
        redact(line * max(1, 500_000 // len(line)))
        assert time.perf_counter() - began < 3, line[:40]
