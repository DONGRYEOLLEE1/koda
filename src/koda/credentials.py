"""What koda takes for a credential: a file by its name, and a value by its shape."""
from __future__ import annotations

import re

MASK = "[REDACTED]-by-koda"        # nobody else writes this, so an edit that would put it into a file can be told from the user's own "[REDACTED]"

# --- files ---

# The folders and files in which tools keep credentials and nothing else.
FOLDERS = (".ssh", ".aws", ".gnupg", ".kube")
FILES = (
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".pgpass",
    ".envrc",
    ".htpasswd",
    ".git-credentials",
    ".docker/config.json",
    "credentials",
    "credentials.json",
    "credentials.yml",
    "credentials.yaml",
    "credentials.toml",
    "credentials.csv",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
)
_KEY_FILES = "pem|key|p12|pfx|jks|keystore"
# Of these the name alone says it, wherever it stands: .env, .env.local and what lies in ~/.ssh, but not .env.example.
_NAMED = r"(?:\.env(?!\.(?:example|sample|template|dist)\b)(?:\.\w+)?\b|(?:" + "|".join(map(re.escape, FOLDERS)) + r")(?=/|$))"
_ALWAYS = re.compile(rf"(?:^|/){_NAMED}", re.I)
_FILE = re.compile(rf"(?:^|/)(?:{'|'.join(map(re.escape, FILES))}|[^/]+\.(?:{_KEY_FILES}))$", re.I)
_IN_CODE = re.compile(rf"(?:^|[\s;&|/'\"`=(@:]){_NAMED}", re.I)


def names_secret(path: str) -> bool:
    """Whether a path says that the file holds credentials."""
    return names_secret_for_sure(path) or bool(_FILE.search(path))


def names_secret_for_sure(path: str) -> bool:
    """The same for a path nobody can look up, such as one on another machine. A word like `credentials` or `.key` can be anything there."""
    return bool(_ALWAYS.search(path))


def code_names_secret(code: str) -> bool:
    """Whether a script speaks of such a file."""
    return bool(_IN_CODE.search(code))


# --- values ---

# Only shapes real credentials have. The model copies tool output back into edits, so ordinary code such as `password: str` must come through unchanged.
_TOKENS = re.compile("|".join((
    r"\b(?:sk|pk-lf)-(?=[\w\-]*\d)[A-Za-z0-9_\-]{16,}",     # OpenAI, Anthropic, DeepSeek, Langfuse
    r"\bAIza[0-9A-Za-z_\-]{35}",                            # Google, an API key
    r"\bya29\.[\w\-]{20,}",                                 # Google, an access token
    r"\bGOCSPX-[\w\-]{20,}",                                # Google, the secret of an app
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",                       # AWS
    r"\bdop_v1_[a-f0-9]{32,}",                              # DigitalOcean
    r"\bgh[opsu]_[A-Za-z0-9]{16,}",                         # GitHub
    r"\bgithub_pat_[A-Za-z0-9_]{16,}",                      # GitHub, a fine-grained one
    r"\bglpat-[A-Za-z0-9_\-]{16,}",                         # GitLab
    r"\bhf_[A-Za-z0-9]{30,}",                               # Hugging Face
    r"\bnpm_[A-Za-z0-9]{36}",                               # npm
    r"\bpypi-AgE[\w\-]{16,}",                               # PyPI
    r"\b[rs]k_(?:live|test)_[A-Za-z0-9]{16,}",              # Stripe
    r"\bwhsec_[A-Za-z0-9]{16,}",                            # Stripe, of a webhook
    r"\bxox[abeoprs]-[A-Za-z0-9\-]{10,}",                   # Slack
    r"\bxapp-[\w\-]{16,}",                                  # Slack, of an app
    r"hooks\.slack\.com/services/[\w/]{20,}",               # Slack, of a webhook
    r"\bSG\.[\w\-]{16,}\.[\w\-]{16,}",                      # SendGrid
    r"\b\d{8,10}:AA[\w\-]{30,}",                            # Telegram
    r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",       # a JSON web token of anybody
)))

_ENV_NAME = r"(?:API_?KEY|ACCESS_KEY|PRIVATE_KEY|SECRET_KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL)"
_NAME = r"(?:(?:api|access|account|private|secret)[_-]?key|secret|token|password|passwd)"
# In these the value is masked and group 1, what stands in front of it, is kept.
_ASSIGNED = (
    # NAME=value without spaces, as in .env files, also behind a line number, the prefix of grep, a mark of diff or the quote of a YAML list.
    re.compile(r"(?m)^((?:\S+:\d+:|[ \t]*\d+[|:])?[ \t+\-]*[\"']?"
               rf"(?:export[ \t]+)?(?:[A-Z][A-Z0-9_]*{_ENV_NAME}[A-Z0-9_]*|{_ENV_NAME})=[\"']?)"
               r"(?!\d+[\"']?$)[^\s\"'$<(\[{/~.][^\s\"'(\[{]{7,}(?=[\"']?\s*(?:#.*)?$)"),
    # A long value of letters and digits behind such a name, in JSON, YAML or an ini file. It begins at the key word, or a long line takes for ever.
    re.compile(rf"(?i)({_NAME}[\"']?\s*[:=]\s*[\"']?)"
               r"(?=[^\s\"']*[a-z])(?=(?:[^\s\"'\d]*\d){3})(?=[^\s\"'\d]*\d+[^\s\"'\d]+\d)"       # digits in more than one place: hmac_sha256_digest is a name
               r"(?:(?<=[\"'])[A-Za-z0-9+/_=.\-]{24,}(?=[\"'])|[A-Za-z0-9+/_=\-]{24,}(?=[\s,;]|$))"),       # with a dot in it and no quotes it is code
    re.compile(r"(?i)(\bauthorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+)[A-Za-z0-9._~+/=\-]{16,}"),
    # The password in an address.
    re.compile(r"(\b\w{1,20}://[^\s:/@\"']{1,200}:)(?!(?:password|passwd|secret|changeme|example|postgres)@)[^\s:/@\"'{}$<>]{6,}(?=@)"),
)

# A private key as far as it is there: `head` leaves out its end. What only speaks of one, as a test does, has no long line behind it.
# Ends of lines, their numbers, quotes and the marks of a diff. It gives nothing back, or a long run of them would take for ever.
_BETWEEN = r"(?:\\[nr]|[\s\"',+>|#*/]|-(?!-{4}[A-Z])|(?:[^\s:]{1,200}:)?\d+[:|\t])*+"
_PRIVATE_KEY = re.compile(
    rf"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:{_BETWEEN}(?:(?:Proc-Type|DEK-Info): .*|[A-Za-z0-9+/=]{{16,}}))+"
    rf"(?:{_BETWEEN}[A-Za-z0-9+/=]*{_BETWEEN}-----END [A-Z ]*PRIVATE KEY-----)?")
# The end of one alone, as a diff or a page of a file can begin with. It is looked for backwards, or each line of any long text would be tried as a beginning.
_KEY_END = re.compile(r"-----YEK ETAVIRP[ A-Z]* DNE-----(?:[nr]?[\s\"',+>|#*/:\d\\\-]*+[A-Za-z0-9+/=]{16,})+")


def redact(text: str) -> tuple[str, int]:
    """(text with MASK over what has the shape of a real credential, how many were masked)."""
    text, keys = _PRIVATE_KEY.subn(MASK, text)
    text, ends = _KEY_END.subn(MASK[::-1], text[::-1])
    text, tokens = _TOKENS.subn(MASK, text[::-1])
    total = keys + ends + tokens
    for pattern in _ASSIGNED:
        text, n = pattern.subn(lambda m: m[1] + MASK, text)
        total += n
    return text, total


_BREAK = re.compile(r"[\s\"',;]")
_LONGEST = 50_000       # characters in which the end of a value is looked for. Tokens of some services have several thousand


def redact_start(line: str, most: int) -> str:
    """redact() for a line of which only the first `most` characters are wanted: lines of a data file can have many megabytes, and to search them all takes
    minutes. The end comes back unsearched."""
    near = most
    while True:
        stop = _BREAK.search(line, near, near + _LONGEST)        # a value that is cut in two is no longer known for what it is
        end = stop.end() if stop else min(len(line), near + _LONGEST)
        start, _ = redact(line[:end])
        if len(start) >= most or end == len(line):
            return start + line[end:]
        near = 2 * end          # a mask is shorter than what it covers
