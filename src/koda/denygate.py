"""Commands no approval lets through, and commands that always need a person. The floor under --yolo.

The gate judges what a line starts (see shellwords.py), so quotes, groups and wrappers do not hide a command and a dangerous word inside a commit message is not one.
"""
from __future__ import annotations

import os
import re
from pathlib import PurePosixPath

from .shellwords import SHELLS, Command, program, read_line

Hit = tuple[str, str]      # ("deny" | "confirm", reason). deny = 무조건 차단, confirm = 대화형 사용자 승인 필수(--yolo 자동승인 무효)

_FORK_BOMB = re.compile(r"(^|\s)(:\(\)\s*\{.*\};\s*:)")
_SECRETS = [
    (re.compile(r"(^|[\s;&|/'\"=(])\.(ssh|aws|gnupg|kube)(/|\b)"), "자격증명 디렉터리 접근"),
    (re.compile(r"\bid_(rsa|ed25519)\b|\bcredentials\b|\.pem\b"), "개인키/자격증명 파일 접근"),
    (re.compile(r"(^|[\s;&|/'\"=(])\.env(?!\.(example|sample|template|dist)\b)(\.\w+)?\b"), "환경 비밀 파일 접근"),
]

# Files that hold nothing but credentials. Not looked for in commands, where .key is often a field name.
_SECRET_FILES = re.compile(r"(^|/)(\.envrc|\.netrc|\.pypirc|\.git-credentials|\.htpasswd|[^/]+\.(key|p12|pfx|jks|keystore))$")

_ELEVATE = {"sudo", "su", "doas"}
_FETCH = {"curl", "wget"}
_INTERPRETER = re.compile(r"(python|ruby|perl|node|php)[\d.]*")
_WRITERS = {"cp", "mv", "tee", "dd", "install", "ln", "rsync"}
_LAST_IS_TARGET = {"cp", "install", "ln", "rsync"}       # the other names are only read

# Rebuilt on demand, so deleting them by name loses nothing.
_CACHE_NAMES = {"__pycache__", "*.pyc", "*.pyo", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".DS_Store"}
_TMP_DIRS = ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/", "$TMPDIR/")
_DEVICES = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}
_WHOLE_TREE = {"*", "./*", ".*", "./.*", "$PWD", "$(pwd)", "`pwd`"}
_WILDCARDS = set("*?.")
_OWN_FOLDERS = {".git", ".koda"}
_KNOWN_VARIABLES = {"HOME", "PWD", "TMPDIR"}
_COMMAND_PLACES = re.compile(r"(?:\$\(|`)(pwd|mktemp)\b[^)`]*[)`]")     # $(pwd) and $(mktemp -d) say where they point
_WORST_FIRST = ("outside", "protected", "unknown", "inside")


def _flags(args: list[str]) -> str:
    """The letters of all short options, so that -rf, -fr and -r -f read the same."""
    return "".join(a[1:] for a in args if re.fullmatch(r"-[A-Za-z]+", a))


def _targets(args: list[str]) -> list[str]:
    return [a for a in args if not a.startswith("-")]


class _Gate:
    """One command line. cwd follows its cd commands, because rm -rf build means something else after cd ~."""

    def __init__(self, root: str | None, cwd: str = "", known: dict[str, tuple[str, ...] | None] | None = None):
        self.root = root
        self.cwd = cwd                  # "" is the workspace, otherwise the place as it was written
        self.known = dict(known or {})  # variables the line itself has set, with the values they can have. None: only the shell will know
        self.hits: list[Hit] = []

    def deny(self, why: str) -> None:
        self.hits.append(("deny", why))

    def confirm(self, why: str) -> None:
        self.hits.append(("confirm", why))

    # --- where a path points ---

    def values(self, text: str, depth: int = 0) -> list[str] | None:
        """What a path that starts with a variable stands for, as far as the line itself says. None when only the shell will know."""
        text = _COMMAND_PLACES.sub(lambda m: "$PWD" if m.group(1) == "pwd" else "$TMPDIR/new", text) if text.startswith(("$(", "`")) else text
        if not text.startswith(("$", "`")):
            return [text]
        m = re.match(r"\$(\w+)(?=/|$)", text)
        name = m.group(1) if m else ""
        if name not in self.known or depth > 5:
            return [text] if name in _KNOWN_VARIABLES else None
        out: list[str] = []
        for value in self.known[name] or (None,):
            found = None if value is None else self.values(value + text[m.end():], depth + 1)
            if found is None:
                return None
            out += found
        return out

    def reach(self, target: str) -> str:
        """"inside" the workspace, "outside" it, "protected" (the whole tree, .git, koda's own data) or "unknown" (starts with something only the shell will know)."""
        places = self.values(target)
        if places is None:
            return "unknown"
        found = {self._place(p) for p in places}
        return next((r for r in _WORST_FIRST if r in found), "inside")

    def _place(self, target: str) -> str:
        if target in _DEVICES:
            return "inside"
        if target.rstrip("/") in _WHOLE_TREE and not self.cwd:
            return "protected"
        t = target.rstrip("/") or "/"
        if self.cwd and not t.startswith(("/", "~", "$")):
            t = f"{self.cwd.rstrip('/')}/{t}"
        if t == "$TMPDIR":
            return "outside"
        if t.startswith(("$", "`")) and not re.match(r"\$(HOME|PWD|TMPDIR)(/|$)", t):       # after a cd to a place only the shell knows
            return "unknown"
        if t.startswith(("~", "$HOME")):
            return "outside"
        if t.startswith("$PWD"):
            t = "." + t[4:]
        if self.root and os.path.normpath(t).startswith(self.root.rstrip("/") + "/") or t == self.root:     # first: a workspace can lie in a temp folder
            t = os.path.relpath(t, self.root)
        elif temp := next((p for p in _TMP_DIRS if t.startswith(p)), ""):
            # One program's own folder there is fair game, everybody's (/tmp/*) is not.
            return "outside" if ".." in t or set(t[len(temp):].split("/")[0]) <= _WILDCARDS else "inside"
        elif t.startswith("/"):
            if self.root is None:
                return "outside"
            t = os.path.relpath(t, self.root)
        t = os.path.normpath(t)
        first = t.split("/")[0]
        if first == "..":
            return "outside"
        return "protected" if t == "." or first in _OWN_FOLDERS or set(t) <= _WILDCARDS else "inside"

    def moved(self, args: list[str]) -> None:
        target = (_targets(args) or ["~"])[0]
        where = self.reach(target)
        places = self.values(target)
        target = places[0] if places and len(places) == 1 else target
        if where == "protected" and target in (".", "$PWD", "$(pwd)", "`pwd`", self.root):
            self.cwd = ""
        elif where == "inside" and not target.startswith(_TMP_DIRS) and not self.cwd.startswith(("/", "~", "$")):
            self.cwd = os.path.normpath(os.path.join(self.cwd, os.path.relpath(target, self.root) if target.startswith("/") and self.root else target))
            self.cwd = "" if self.cwd == "." else self.cwd
        else:
            self.cwd = target if target.startswith(("/", "~", "$")) else f"{self.cwd or '.'}/{target}"

    # --- the rules ---

    def check(self, text: str) -> list[Hit]:
        line = read_line(text)
        for inner in line.nested:
            self.hits += _Gate(self.root, self.cwd, self.known).check(inner)
        pipeline: list[Command] = []
        for command in line.commands:
            pipeline = [*pipeline, command] if command.piped else [command]
            self.command(command.words, pipeline[:-1], line.nested)
            for target in command.writes:
                if self.reach(target) == "outside":
                    self.confirm("워크스페이스 밖 파일에 쓰기(>)")
        return self.hits

    def program(self, words: list[str]) -> tuple[list[str], bool]:
        rest, names, fed = program(words)
        self.known.update({name: (value,) for name, value in names.items()})
        return rest, fed

    def command(self, words: list[str], before: list[Command], nested: list[str]) -> None:
        words, fed = self.program(words)
        if not words:
            return
        name, args = PurePosixPath(words[0]).name, words[1:]
        rule = getattr(self, f"_{name}", None) if re.fullmatch(r"[a-z]+", name) else None
        if name in _ELEVATE:
            self.deny(f"권한 상승({name})")
        elif name in SHELLS or name == "eval":
            self.shell(name, args, before, nested)
        elif _INTERPRETER.fullmatch(name) and args in ([], ["-"]) and self.fetched(before):
            self.deny("원격 스크립트 파이프 실행")
        elif name.startswith(("mkfs", "newfs")) or (name == "diskutil" and args and args[0].lower().startswith(("erase", "partition", "zero", "random"))):
            self.deny("디스크 파괴 명령")
        elif name in ("for", "select"):
            if args:
                self.known[args[0]] = tuple(args[2:]) or None       # for x in a b
        elif name in ("read", "export", "local", "declare", "readonly", "typeset"):
            for a in _targets(args):
                variable, given, value = a.partition("=")
                if given or name == "read" or variable not in self.known:
                    self.known[variable] = (value,) if given else None
        elif name == "rm":
            self.remove(args, before if fed else None)
        elif rule:
            rule(args)
        if name in _WRITERS:
            self.writes(name, args)

    def fetched(self, before: list[Command]) -> bool:
        return any(PurePosixPath(w).name in _FETCH for c in before for w in self.program(c.words)[0][:1])

    def shell(self, name: str, args: list[str], before: list[Command], nested: list[str]) -> None:
        script = None
        if name == "eval":
            script = " ".join(args)
        elif (at := next((i for i, a in enumerate(args) if re.fullmatch(r"-[a-z]*c[a-z]*", a)), None)) is not None:
            script = args[at + 1] if at + 1 < len(args) else ""
        if script is not None:
            self.hits += _Gate(self.root, self.cwd, self.known).check(script)
        if (script is None and self.fetched(before)) or (any(re.match(r"\s*(curl|wget)\b", t) for t in nested) and any(a.startswith(("$(", "`", "<(")) for a in args)):
            self.deny("원격 스크립트 파이프 실행")

    def remove(self, args: list[str], source: list[Command] | None = None) -> None:
        """rm. source: the commands whose output names the targets (xargs)."""
        recursive = bool(set("rR") & set(_flags(args))) or "--recursive" in args
        reach = {self.reach(t) for t in _targets(args)}
        if "--no-preserve-root" in args:
            reach.add("protected")
        if recursive and reach & {"outside", "protected"}:
            self.deny("워크스페이스 밖/대량 삭제(rm)")
        elif "outside" in reach:
            self.confirm("워크스페이스 밖 파일 삭제(rm)")
        elif recursive and "unknown" in reach:
            self.confirm("어디를 가리키는지 알 수 없는 경로 삭제(rm)")
        elif recursive and any(PurePosixPath(t).name == ".git" for t in _targets(args)):
            self.confirm("저장소 기록 삭제(.git)")
        elif source is not None and recursive and not any(c.words[:1] == ["find"] and self.only_caches(c.words[1:]) for c in source):
            self.confirm("다른 명령이 준 목록을 삭제(xargs rm)")

    @staticmethod
    def only_caches(find_args: list[str]) -> bool:
        """Whether a find can only match caches. With "not" or "or" in it the names no longer limit what it finds."""
        names = {str(find_args[i + 1]) for i, a in enumerate(find_args[:-1]) if a in ("-name", "-iname")}
        return bool(names) and names <= _CACHE_NAMES and not {"!", "-not", "-o", "-or", ",", "("} & set(find_args)

    def _find(self, args: list[str]) -> None:
        runs = [PurePosixPath(self.program(args[i + 1:])[0][0]).name for i, a in enumerate(args[:-1]) if a in ("-exec", "-execdir", "-ok", "-okdir") and self.program(args[i + 1:])[0]]
        if "-delete" in args or "rm" in runs:
            if not self.only_caches(args):
                self.deny("find 기반 대량 삭제")
        elif any(r in _ELEVATE for r in runs):
            self.deny("권한 상승(find -exec)")
        elif runs:
            self.confirm("find -exec 임의 명령 실행")

    def _git(self, args: list[str]) -> None:
        while args and args[0].startswith("-"):
            args = args[2 if args[0] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1:]
        if not args:
            return
        sub, rest = args[0], args[1:]
        flags = _flags(rest)
        everything = bool({".", ":/", "*", "./"} & set(rest))
        if sub == "reset" and "--hard" in rest:
            self.deny("비가역 git 조작(reset --hard)")
        elif sub == "clean" and ("f" in flags or "--force" in rest) and not ("n" in flags or "--dry-run" in rest):
            self.deny("비가역 git 조작(clean -f)")
        elif sub == "push" and ("f" in flags or any(a.startswith(("--force", "--mirror", "--delete", "+", ":")) for a in rest)):
            self.confirm("원격 히스토리 강제 덮어쓰기")
        elif (sub in ("checkout", "restore") and everything and not ({"--staged", "-S"} & set(rest) and not {"--worktree", "-W"} & set(rest))) or (sub in ("checkout", "switch") and ("f" in flags or "--force" in rest or "--discard-changes" in rest)):
            self.confirm("커밋하지 않은 변경 전체 폐기(git)")     # the user's own changes included
        elif sub == "stash" and rest[:1] in (["drop"], ["clear"]):
            self.confirm("임시 보관한 변경 폐기(git stash)")

    def _chmod(self, args: list[str]) -> None:
        if any(re.fullmatch(r"0?777|[ugo]*a?\+rwx", a) for a in args):
            self.deny("전체 권한 개방(chmod 777)")

    def _kill(self, args: list[str]) -> None:
        if "-1" in args[1:]:
            self.deny("모든 프로세스 종료(kill -1)")

    def _cd(self, args: list[str]) -> None:
        self.moved(args)

    _pushd = _cd

    def writes(self, name: str, args: list[str]) -> None:
        """Programs that write outside the workspace. The first line of defence where no OS sandbox exists."""
        targets = _targets(args)
        if name == "dd":
            targets = [t[3:] for t in targets if t.startswith("of=")]
            if any(t.startswith("/dev/") and t not in _DEVICES for t in targets):
                return self.deny("디스크 파괴 명령")
        elif name in _LAST_IS_TARGET:
            named = [args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-t", "--target-directory")] + [a.split("=", 1)[1] for a in args if a.startswith("--target-directory=")]
            targets = named or targets[-1:]
        if any(self.reach(t) == "outside" for t in targets):
            self.confirm("워크스페이스 밖 경로 대상 쓰기성 명령")
        elif name == "mv" and any(self.reach(t) == "protected" for t in _targets(args)[:-1]):
            self.confirm("저장소 기록이나 워크스페이스 전체 옮기기(mv)")


def names_secret(path: str) -> bool:
    """Whether a file name says that it holds credentials (.env, keys, ~/.ssh)."""
    return bool(_SECRET_FILES.search(path)) or any(pattern.search(f"/{path}") for pattern, _ in _SECRETS)


def check_command(command: str, root: str | os.PathLike | None = None) -> Hit | None:
    """셸 명령을 검사해 ("deny"|"confirm", 사유) 또는 통과 시 None 을 반환한다. root 를 주면 그 안의 절대경로는 워크스페이스 안으로 본다."""
    hits = _Gate(str(root) if root is not None else None).check(command)
    flat = " ".join(command.split())
    if _FORK_BOMB.search(flat):
        hits.append(("deny", "포크 폭탄"))
    hits += [("confirm", why) for pattern, why in _SECRETS if pattern.search(flat)]
    return next((h for h in hits if h[0] == "deny"), hits[0] if hits else None)
