from __future__ import annotations

import os
import re

# (패턴, 사유). deny = 무조건 차단, confirm = 대화형 사용자 승인 필수(--yolo 자동승인 무효).
_DENY = [
    (re.compile(r"(^|[;&|]\s*)sudo\b"), "권한 상승(sudo)"),
    (re.compile(r"(^|[;&|]\s*)(env|nohup|nice|setsid|command|xargs|timeout\s+\S+)\s+sudo\b"),
     "권한 상승(래퍼 경유 sudo)"),
    (re.compile(r"\|\s*(env\s+|xargs\s+)?sudo\b"), "권한 상승(파이프 경유 sudo)"),
    (re.compile(r"(^|[;&|]\s*)su\b\s"), "권한 상승(su)"),
    (re.compile(r"\b(curl|wget)\b[^|;&]*\|\s*(env\s+)?(ba|z|da)?sh\b"), "원격 스크립트 파이프 실행"),
    (re.compile(r"\bgit\s+reset\s+--hard\b"), "비가역 git 조작(reset --hard)"),
    (re.compile(r"\bgit\s+clean\s+-\w*f"), "비가역 git 조작(clean -f)"),
    (re.compile(r"\bchmod\s+(-\w+\s+)*0?777\b"), "전체 권한 개방(chmod 777)"),
    (re.compile(r"\bmkfs\b|\bdd\s+[^|]*of=/dev/"), "디스크 파괴 명령"),
    (re.compile(r"(^|\s)(:\(\)\s*\{.*\};\s*:)"), "포크 폭탄"),
]
_CONFIRM = [
    (re.compile(r"(^|[\s;&|/])\.(ssh|aws|gnupg|kube)(/|\b)"), "자격증명 디렉터리 접근"),
    (re.compile(r"\bid_(rsa|ed25519)\b|\bcredentials\b|\.pem\b"), "개인키/자격증명 파일 접근"),
    (re.compile(r"(^|[\s;&|/])\.env(\.\w+)?\b"), "환경 비밀 파일 접근"),
    (re.compile(r"\bgit\s+push\s+.*--force\b|\bgit\s+push\s+-f\b"), "원격 히스토리 강제 덮어쓰기"),
    # Throws away every uncommitted change, the user's own included.
    (re.compile(r"\bgit\s+(checkout|restore)\s+([^;&|]*\s)?(\.|:/|\*)(\s|$)"), "커밋하지 않은 변경 전체 폐기(git)"),
]

_FIND_DELETE = re.compile(r"\bfind\b[^|;&]*?(\s-delete\b|\s-exec\s+rm\b)")
_FIND_EXEC = re.compile(r"\bfind\b[^|;&]*\s-exec\b")
_FIND_NAME = re.compile(r"\s-i?name\s+(\S+)")
# Rebuilt on demand, so deleting them by name loses nothing.
_CACHE_NAMES = {"__pycache__", "*.pyc", "*.pyo", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".DS_Store"}

_RM_SEG = re.compile(r"\brm\b([^|;&]*)")
_RM_RECURSIVE = re.compile(r"(^|\s)-\w*[rR]|\s--recursive\b")
_WRITE_SEG = re.compile(r"\b(cp|mv|tee|dd)\b([^|;&]*)")
_SHELL_ARG = re.compile(r"\b(?:(?:ba|z|da|k)?sh|eval)\b(?:\s+-\w+)*\s+(['\"])(.*?)(?<!\\)\1")
_TMP_DIRS = ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/", "$TMPDIR/", "/dev/null")
_WHOLE_TREE = {"*", "./*", ".*", "./.*", "$PWD", "$(pwd)", "`pwd`"}
_PROTECTED = {".", ".git", ".koda"}


def _bare(text: str) -> str:
    """Quotes, backslashes and ${VAR} braces removed, so "$HOME", ${HOME} and '~' read like the bare form."""
    return re.sub(r"\$\{(\w+)\}", r"$\1", re.sub(r"[\"'\\]", "", text))


def _targets(args: str) -> list[str]:
    return [t for t in _bare(args).split() if not t.startswith("-") or t == "--no-preserve-root"]


def _reach(target: str, root: str | None) -> str:
    """Where a target points: "inside" the workspace, "outside" it, or "protected" (the whole tree, .git, koda's own data)."""
    if target == "--no-preserve-root" or target in _WHOLE_TREE:
        return "protected"
    t = target.rstrip("/") or "/"
    if ".." not in t and any(t.startswith(p) and (len(t) > len(p) or p == "/dev/null") for p in _TMP_DIRS):
        return "inside"
    if t.startswith(("~", "$HOME")):
        return "outside"
    if t.startswith("/"):
        if root is None:
            return "outside"
        t = os.path.relpath(t, root)
    t = os.path.normpath(t)
    if t == ".." or t.startswith("../"):
        return "outside"
    return "protected" if t in _PROTECTED else "inside"


def _rm_hit(cmd: str, root: str | None) -> tuple[str, str] | None:
    hit = None
    for m in _RM_SEG.finditer(cmd):
        args = m.group(1)
        reach = {_reach(t, root) for t in _targets(args)}
        if _RM_RECURSIVE.search(_bare(args)) or "--no-preserve-root" in args:
            if reach & {"outside", "protected"}:
                return "deny", "워크스페이스 밖/대량 삭제(rm)"
        elif "outside" in reach:
            hit = "confirm", "워크스페이스 밖 파일 삭제(rm)"
    return hit


def _find_hit(cmd: str) -> tuple[str, str] | None:
    if m := _FIND_DELETE.search(cmd):
        names = {_bare(n) for n in _FIND_NAME.findall(m.group(0))}
        if not names or not names <= _CACHE_NAMES:
            return "deny", "find 기반 대량 삭제"
        return None
    return ("confirm", "find -exec 임의 명령 실행") if _FIND_EXEC.search(cmd) else None


def _write_hit(cmd: str, root: str | None) -> tuple[str, str] | None:
    """cp, mv, tee and dd that write outside the workspace. The first line of defence where no OS sandbox exists."""
    for m in _WRITE_SEG.finditer(cmd):
        name, args = m.group(1), _targets(m.group(2))
        if name == "cp":
            args = args[-1:]          # sources are only read
        elif name == "dd":
            args = [t[3:] for t in args if t.startswith("of=")]
        if any(t.startswith(("/", "~", "$HOME", "..")) and _reach(t, root) == "outside" for t in args):
            return "confirm", "워크스페이스 밖 경로 대상 쓰기성 명령"
    return None


def check_command(command: str, root: str | os.PathLike | None = None) -> tuple[str, str] | None:
    """셸 명령을 검사해 ("deny"|"confirm", 사유) 또는 통과 시 None 을 반환한다. root 를 주면 그 안의 절대경로는 워크스페이스 안으로 본다."""
    cmd = " ".join(command.split())  # 공백 정규화 (개행·탭 우회 방지)
    root = str(root) if root is not None else None
    hits = [check_command(m.group(2), root) for m in _SHELL_ARG.finditer(cmd)]   # bash -c '...', eval "..."
    hits += [_rm_hit(cmd, root), _find_hit(cmd), _write_hit(cmd, root)]
    hits += [("deny", why) for pat, why in _DENY if pat.search(cmd)]
    hits += [("confirm", why) for pat, why in _CONFIRM if pat.search(cmd)]
    found = [h for h in hits if h]
    return next((h for h in found if h[0] == "deny"), found[0] if found else None)
