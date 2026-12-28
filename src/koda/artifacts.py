from __future__ import annotations

import hashlib
import re
from bisect import bisect_left
from pathlib import Path

from .config import store_of

_LONGEST_LINE = 2000        # a page of an output is a range of lines, so one endless line could not be read on
MAX_ARTIFACT_BYTES = 2 * 1024 * 1024  # 파일당 hard cap
MASK = "[REDACTED]-by-koda"        # nobody else writes this, so an edit that would put it into a file can be told from the user's own "[REDACTED]"

# Only shapes real credentials have. The model copies tool output back into edits, so ordinary code such as `password: str` must come through unchanged.
_TOKENS = re.compile(
    r"\bGOCSPX-[\w\-]{20,}|\bya29\.[\w\-]{20,}|\bpypi-AgE[\w\-]{16,}|\bdop_v1_[a-f0-9]{32,}|\bSG\.[\w\-]{16,}\.[\w\-]{16,}|\bxapp-[\w\-]{16,}|\bwhsec_[A-Za-z0-9]{16,}|hooks\.slack\.com/services/[\w/]{20,}|\b\d{8,10}:AA[\w\-]{30,}"
    r"|\b(?:sk|pk-lf)-(?=[\w\-]*\d)[A-Za-z0-9_\-]{16,}"
    r"|\b[rs]k_(?:live|test)_[A-Za-z0-9]{16,}"
    r"|\bgh[opsu]_[A-Za-z0-9]{16,}|\bgithub_pat_[A-Za-z0-9_]{16,}|\bglpat-[A-Za-z0-9_\-]{16,}"
    r"|\bxox[abeoprs]-[A-Za-z0-9\-]{10,}"
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_\-]{35}"
    r"|\bhf_[A-Za-z0-9]{30,}|\bnpm_[A-Za-z0-9]{36}"
    r"|\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}", re.S)

_SECRET_NAME = r"(?:API_?KEY|ACCESS_KEY|PRIVATE_KEY|SECRET_KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL)"
_NAME = r"(?:[\w.][\w.\-]*)?(?i:(?:api|access|private|secret)[_-]?key|secret|token|password|passwd)"      # also dbPassword, POSTGRES_PASSWORD and spring.datasource.password
_LINE_START = r"(?m)^((?:\S+:\d+:|[ \t]*\d+[|:])?[ \t+\-]*[\"']?"      # also behind a line number, a grep prefix, a diff mark or the quote of a YAML list
_LINE_END = r"(?=[\"']?\s*(?:#.*)?$)"
_NO_TYPE = r"(?![\w.]+(?:Array|Hash|Key|String|Token)(?:\s|$))"     # `secret: Uint8Array` is code
# In these the value is masked and group 1, the name before it, is kept.
_ASSIGNED = [
    # .netrc, .docker/config.json, .npmrc, an Azure connection string and what aws prints
    re.compile(r"((?:^|\s)machine\s+\S+\s+login\s+\S+\s+password\s+)\S+"),
    re.compile(r"(\"auth\":\s*\")(?=[A-Za-z+/=]*\d)[A-Za-z0-9+/=]{8,}(?=\")"),
    re.compile(r"(:_(?:authToken|auth|password)=)[^\s$][^\s]{7,}"),
    re.compile(r"(?i)(\bAccountKey=)[A-Za-z0-9+/=]{20,}"),
    re.compile(r"(\"(?:SecretAccessKey|SessionToken|secret_access_key)\":\s*\")[^\"\s$<{%][^\"\s]{15,}(?=\")"),
    # NAME=value without spaces, as in .env files and `env` output.
    re.compile(rf"{_LINE_START}(?:export[ \t]+)?(?:[A-Z][A-Z0-9_]*{_SECRET_NAME}[A-Z0-9_]*|{_SECRET_NAME})=[\"']?)"
               r"(?!\d+[\"']?$)[^\s\"'$<(\[{/~.][^\s\"'(\[{]{7,}" + _LINE_END),
    # password: value in YAML. Only values that look made up, because `password: string` is code.
    re.compile(rf"{_LINE_START}{_NAME}:[ \t]+[\"']?){_NO_TYPE}"
               r"(?=(?:[^\s\d]{0,40}\d){3}|(?=\S*[a-z])(?=\S*[A-Z])\S*\d)[^\s\"'$<(\[{,;]{8,}" + _LINE_END),
    # password = value in an ini or properties file. In code a name stands there, and hardly one with digits in two places.
    re.compile(rf"{_LINE_START}{_NAME}[ \t]*=[ \t]*){_NO_TYPE}"
               r"(?=[^\s\d]*\d+[^\s\d]+\d)[^\s\"'$<(\[{,;/~.][^\s\"'$<(\[{,;]{7,}" + _LINE_END),
    re.compile(r"(?i)(\bauthorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+)[A-Za-z0-9._~+/=\-]{16,}"),
    re.compile(r"(\b\w{1,20}://[^\s:/@\"']{1,200}:)(?!(?:password|passwd|secret|changeme|example|postgres)@)[^\s:/@\"'{}$<>]{6,}(?=@)"),
    # "client_secret": "a8f5f167f44f4964e6c998dee827110c": long, quoted, letters and digits mixed. It starts at the key word: a run of any length in front of it would make every long line quadratic.
    re.compile(r"(?i)((?:api[_-]?key|secret|token|password|passwd)[\"']?\s*[:=]\s*[\"'])"
               r"(?=[^\"']*[a-z])(?=(?:[^\"'\d]*\d){3})[A-Za-z0-9+/_=\-.]{24,}(?=[\"'])"),
]


_KEY_BEGIN, _KEY_END = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
_KEY_LINE = re.compile(r"(?:\S{1,200}:\d+:|\s*\d+[|:])?[\s+\-\"']*(?:[A-Za-z0-9+/=]{16,}|(?:Proc-Type|DEK-Info): .*)[\s\"',\\n+]*")
_KEY_TEXT = re.compile(r"[A-Za-z0-9+/=]{40}|^\W*(?:\d+[|:]\s?)?M[A-Z][A-Za-z0-9+/]")          # each begins with M, or is an OpenSSH one with long lines
_LONGEST_KEY = 200          # lines


def _hide_keys(text: str) -> tuple[str, int]:
    """The same for private keys, whole or as far as `head` and `tail` show them. A line that only speaks of one, as a test does, stays."""
    lines = text.split("\n")
    ends = [i for i, line in enumerate(lines) if _KEY_END.search(line)]
    if not ends and not _KEY_BEGIN.search(text):
        return text, 0
    kept, total, i = [], 0, 0
    while i < len(lines):
        line, begin, last = lines[i], _KEY_BEGIN.search(lines[i]), i
        if begin:
            at = bisect_left(ends, i)
            if at < len(ends) and ends[at] - i <= _LONGEST_KEY and (end := list(_KEY_END.finditer(lines[ends[at]]))[-1]) and (any(map(_KEY_TEXT.search, lines[i + 1:ends[at]])) if ends[at] > i else end.start() > begin.start()):
                last, line = ends[at], line[:begin.start()] + MASK + lines[ends[at]][end.end():]
            else:
                while last + 1 < len(lines) and _KEY_LINE.fullmatch(lines[last + 1]):
                    last += 1
                if last > i:
                    line = line[:begin.start()] + MASK
        elif end := _KEY_END.search(line):
            above = len(kept)
            while above and _KEY_LINE.fullmatch(kept[above - 1]):
                above -= 1
            if above < len(kept):
                del kept[above:]
                line = MASK + line[end.end():]
        total += line != lines[i]
        kept.append(line)
        i = last + 1
    return "\n".join(kept), total


def redact(text: str) -> tuple[str, int]:
    """(text with MASK over what has the shape of a real credential, how many were masked)."""
    text, keys = _hide_keys(text)
    text, total = _TOKENS.subn(MASK, text)
    total += keys
    for pat in _ASSIGNED:
        text, n = pat.subn(lambda m: m.group(1) + MASK, text)
        total += n
    return text, total


_CHANGE, _BESIDE = re.compile(r"(?m)^(?=diff --git |--- .*\n\+\+\+ |@@ -)"), re.compile(r"(?m)^(@@ -\S+ \+\S+ @@).+")


def redact_diff(diff: str) -> str:
    """The same for a diff, each change by itself: a key that is cut off in one place would hide all that comes before the end of a key in another. What git repeats behind the place of a change goes: it can be a line out of the middle of a key, and it is the function that stood there before, which made the verifier read moved code as another function."""
    return "".join(redact(part)[0] for part in _CHANGE.split(_BESIDE.sub(r"\1", diff)))


class ArtifactStore:
    """세션(또는 run) 단위 artifact 저장소. 저장 전 redaction·size cap 을 집행한다."""

    def __init__(self, ws_root: Path, run_id: str):
        self.dir = store_of(ws_root) / "artifacts" / run_id
        # 같은 세션의 다음 턴이 같은 디렉터리를 이어 쓴다 — 기존 최대 번호+1 로 이어 충돌 방지.
        nums = [int(n) for p in self.dir.glob("*.txt") if (n := p.name.partition("-")[0]).isdecimal()] \
            if self.dir.is_dir() else []
        self._seq = max(nums, default=0)
        self._saved: dict[tuple[str, str], dict] = {}

    def save(self, tool_name: str, content: str) -> dict:
        """원문 저장 후 참조 메타데이터를 반환: {id, path, sha256, lines, redacted}. The same output again is the same artifact, so a repeated call can be recognised by its result."""
        content, redacted = redact(content)
        content = "\n".join(line[i:i + _LONGEST_LINE] for line in content.split("\n") for i in range(0, max(1, len(line)), _LONGEST_LINE))
        data = content.encode("utf-8")[:MAX_ARTIFACT_BYTES]
        key = tool_name, hashlib.sha256(data).hexdigest()
        if key in self._saved:
            return self._saved[key]
        self._seq += 1
        aid = f"{self._seq:03d}-{re.sub(r'[^\w.-]', '_', tool_name)}"      # a tool of a server can have any name
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / f"{aid}.txt"
        path.write_bytes(data)
        self._saved[key] = {
            "id": aid,
            "path": str(path),
            "digest": key[1][:16],  # sha256 앞 16 hex
            "lines": len(data.decode("utf-8", errors="replace").splitlines()),  # read_range 와 동일 기준
            "redacted": redacted,
        }
        return self._saved[key]

    def read_range(self, artifact_id: str, start: int = 1, end: int = 200) -> str:
        """Lines start to end of an artifact, counted from 1, or an error text. The id comes from the model and nobody is asked, so it is looked up and never becomes part of a path."""
        have = {p.stem: p for p in sorted(self.dir.glob("*.txt"))}
        if artifact_id not in have:
            return f"오류: artifact '{artifact_id}' 없음. 사용 가능: {', '.join(have) or '(없음)'}"
        lines = have[artifact_id].read_text(encoding="utf-8", errors="replace").splitlines()
        start, end = max(1, start), min(len(lines), end)
        if start > len(lines):
            return f"오류: 시작 줄 {start} 이 총 {len(lines)}줄을 벗어남"
        body = "\n".join(f"{i}: {line}" for i, line in enumerate(lines[start - 1:end], start))
        return f"[{artifact_id} {start}-{end}/{len(lines)}줄]\n{body}"


def excerpt(content: str, ref: dict, head: int = 40, tail: int = 20) -> str:
    """프롬프트용 발췌: head/tail + artifact 참조 안내."""
    lines = content.splitlines()
    if len(lines) <= head + tail:
        return content
    kept = lines[:head] + [
        f"... ({len(lines) - head - tail}줄 생략 — 전체는 read_artifact('{ref['id']}', start, end) 로 조회, "
        f"총 {ref['lines']}줄, digest {ref['digest']})"
    ] + lines[-tail:]
    return "\n".join(kept)
