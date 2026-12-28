"""Commands no approval lets through, and commands that always need a person. The floor under --yolo.

The gate judges what a line starts (see shellwords.py), so quotes, groups and wrappers do not hide a command and a dangerous word inside a commit message is not one.
"""
from __future__ import annotations

import itertools
import math
import os
import re

from .shellwords import SHELLS, Command, Walk, program, read_line

SET_ASIDE = "커밋하지 않은 변경을 모두 치움(git stash)"        # with the user's own work. A command line that is stopped before its pop leaves the folder without it
OWN_BROWSER = "사용자의 브라우저를 직접 실행"       # it holds the user's sign-ins, and on a Mac even a hidden one asks for the keychain
Hit = tuple[str, str]      # ("deny" | "confirm", reason). deny = 무조건 차단, confirm = 대화형 사용자 승인 필수(--yolo 자동승인 무효)

_FORK_BOMB = re.compile(r"(^|\s)(:\(\)\s*\{.*\};\s*:)")
_KEYS = re.compile(r"\bid_(rsa|ed25519)\b|\bcredentials\b|\.pem\b")
_SECRETS = [
    (re.compile(r"(^|[\s;&|/'\"=(@:])\.(ssh|aws|gnupg|kube)(/|\b)"), "자격증명 디렉터리 접근"),
    (_KEYS, "개인키/자격증명 파일 접근"),
    (re.compile(r"(^|[\s;&|/'\"=(@:])\.env(?!\.(example|sample|template|dist)\b)(\.\w+)?\b"), "환경 비밀 파일 접근"),
]

# Files that hold nothing but credentials. Not looked for in commands, where .key is often a field name.
_SECRET_FILES = re.compile(r"(^|/)(\.envrc|\.netrc|\.pypirc|\.git-credentials|\.htpasswd|[^/]+\.(key|p12|pfx|jks|keystore))$")
# Code and documents that only deal with credentials: src/credentials.py, app/credentials/page.tsx.
_ABOUT_KEYS = re.compile(r"\.(py|pyi|[cm]?[jt]sx?|vue|svelte|astro|go|rs|rb|php|java|kts?|scala|swift|cs|dart|exs?|[ch]|cc|[ch]pp|html?|s?css|less|mdx?|rst)$", re.I)
_PRINTERS = {"echo", "printf"}                          # their arguments are text
_KEEPERS = {"cat", "tee", "git", "gh"}                  # and so is the input of these
_MESSAGE = re.compile(r"-[a-z]*m|--(message|body|title|notes)")
_MESSAGE_IN_ONE = re.compile(r"-m.|--(message|body|title|notes)=")

_ELEVATE = {"sudo", "su", "doas"}
_FETCH = {"curl", "wget"}
_INTERPRETER = re.compile(r"(python|ruby|perl|node|php)[\d.]*")
_CODE_OPTION = re.compile(r"-[A-Za-z]*[cemr]")          # python -c, python -m, node -e, php -r
_SHELL_CODE_OPTION = re.compile(r"-[a-z]*c[a-z]*$")
_BROWSER = re.compile(r"(google[ .-]chrome|chromium|microsoft[ .-]edge|brave[ .-]browser|firefox|vivaldi|opera|safari)([ -](stable|beta|dev|unstable|canary|nightly|browser|esr))?", re.I)
_OF_TOOLS = re.compile(r"/(ms-playwright|puppeteer|\.cache/selenium)\b|for testing", re.I)       # browsers that tools bring along, without anybody's sign-ins
_LINUX_CHROME = re.compile(r"/opt/google/chrome[^/]*/chrome")
_ONLY_SAYS = {"--version", "--help", "-v", "-V", "-h"}
_STEERS = re.compile(r"\btell\s+app|\b(activate|quit|launch|reopen|run|(?<!\bid )(?<!\bversion )of)\s+app(lication)?\s+(id\s+)?\\?[\"$]|\bopen\s+location\b|\bApplication\s*\(", re.I)
_SETTERS = {"export", "local", "declare", "readonly", "typeset"}
_WRITERS = {"cp", "mv", "tee", "dd", "install", "ln", "rsync"}
_LAST_IS_TARGET = {"cp", "install", "ln", "rsync"}       # the other names are only read

# Rebuilt on demand, so deleting them by name loses nothing.
_CACHE_NAMES = {"__pycache__", "*.pyc", "*.pyo", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".DS_Store"}
_FIND_ACTIONS = {"-delete", "-exec", "-execdir", "-ok", "-okdir"}
_TMP_DIRS = ("/tmp/", "/var/folders/")
_DEVICES = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}
_WILDCARDS = set("*?.")
_OWN_FOLDERS = {".git", ".koda"}
_WORST_FIRST = ("outside", "protected", "unknown", "inside")
_NO_ROOT = "/(workspace)"           # stands for it when nobody says where it is

_VARIABLE = re.compile(r"(\$\w+|\$\{\w+\})")
_EXPANSION = re.compile(r"\$\([^)]*\)|\$\{[^}]*\}|`[^`]*`|\$\w+|\$[@*#!$-]|\{\}")
_UNSEEN = ("$", "`", "{}")          # how a word starts whose place only the shell, xargs or find will know
_UNKNOWN = "$unknown"
_COMMAND_PLACES = re.compile(r"(?:\$\(|`)\s*(pwd|mktemp)\b[^)`]*[)`]")     # $(pwd) and $(mktemp -d) say where they point
_ALWAYS_SET = {"HOME": {"~"}, "TMPDIR": {"/tmp"}}

Place = tuple[str, ...]     # the folder, the one before it (cd -), then those that pushd has put aside


def _flags(args: list[str]) -> str:
    """The letters of all short options, so that -rf, -fr and -r -f read the same."""
    return "".join(a[1:] for a in args if re.fullmatch(r"-[A-Za-z]+", a))


def _targets(args: list[str]) -> list[str]:
    return [a for a in args if not a.startswith("-")]


def _name(words: list[str]) -> str:
    return words[0].rsplit("/", 1)[-1] if words else ""


def _full(path: str) -> str:
    """On macOS /tmp and /var are links into /private."""
    return re.sub(r"^/private(?=/)", "", "/" + os.path.normpath(path).lstrip("/"))


class _Gate:
    """One command line. It follows the cd commands and the variables of the line, because rm -rf build means something else after cd ~."""

    def __init__(self, root: str, here: set[Place] | None = None, known: dict[str, set[str]] | None = None, names: bool = False, tested: bool = False):
        """names: the text may be a list of names and no commands, see Command.lists. tested: see Command.tests."""
        self.root, self.names, self.tested = root, names, tested
        self.walk = Walk(here or {(root, "$OLDPWD")})
        self.known = dict(known or _ALWAYS_SET)     # variables with the values they can have. What is not in it only the shell will know
        self.made: set[str] = set()                 # folders the line itself has made
        self.hits: list[Hit] = []

    def deny(self, why: str) -> None:
        self.hits.append(("deny", why))

    def confirm(self, why: str) -> None:
        self.hits.append(("confirm", why))

    # --- where a path points ---

    def filled(self, word: str, place: Place) -> set[str]:
        """What a word can stand for, as far as the line itself says. Variables that only the shell will know stay in it."""
        word = _COMMAND_PLACES.sub(lambda m: "$PWD" if m.group(1) == "pwd" else "$TMPDIR/new", word)
        known = {**self.known, "PWD": {place[0]}, "OLDPWD": {place[1]}}
        parts = [known.get(p.strip("${}"), {p}) if i % 2 else {p} for i, p in enumerate(_VARIABLE.split(word))]
        return set(map("".join, itertools.product(*parts))) if math.prod(map(len, parts)) <= 1000 else {_UNKNOWN}

    def values(self, word: str) -> set[str]:
        return {text for place in self.walk.here for text in self.filled(word, place)}

    def assigned(self, names: dict[str, str]) -> dict[str, set[str]]:
        return {name: self.values(value) for name, value in names.items()}

    def paths(self, word: str, place: Place) -> set[str]:
        """The full paths a word can mean. It starts with "$" when only the shell will know, and with "~" when it lies in the home folder and the workspace does not."""
        home, out = _full(os.path.realpath(os.path.expanduser("~"))), set()
        for text in self.filled(word, place):
            if re.match(r"~(/|$)", text) and self.root.startswith(home + "/"):
                text = home + text[1:]
            if not text.startswith(("/", "~", *_UNSEEN)):
                text = f"{place[0]}/{text}"
            out.add(_full(text) if text.startswith("/") else text)
        return out

    def judge(self, path: str) -> str:
        if path.startswith(_UNSEEN):
            return "unknown"
        if path in _DEVICES:
            return "inside"
        if _EXPANSION.search(path):     # it can be empty: build/$X stays inside, $PWD/$X/* can be everything
            seen = {self.judge(_full(_EXPANSION.sub(value, path))) for value in ("", "x")}
            return seen.pop() if len(seen) == 1 else "unknown"
        if path == self.root or path.startswith(self.root + "/"):       # first: a workspace can lie in a temp folder
            rest = path[len(self.root) + 1:]
            return "protected" if set(rest) <= _WILDCARDS or rest.split("/")[0] in _OWN_FOLDERS else "inside"
        # One program's own folder in a temp folder is fair game, everybody's (/tmp/*) is not.
        own = next((path[len(t):].split("/")[0] for t in _TMP_DIRS if path.startswith(t)), "")
        return "outside" if set(own) <= _WILDCARDS else "inside"

    def reach(self, *words: str) -> set[str]:
        """"inside" the workspace, "outside" it, "protected" (the whole tree, .git, koda's own data) or "unknown" (starts with something only the shell will know): the worst that each word can mean."""
        found = ({self.judge(p) for place in self.walk.here for p in self.paths(w, place)} for w in words)
        return {next(r for r in _WORST_FIRST if r in f) for f in found}

    def there(self, folder: str) -> bool:
        return folder == self.root or os.path.isdir(folder) or any(f"{m}/".startswith(f"{folder}/") for m in self.made)

    def moved(self, words: list[str]) -> tuple[set[Place], set[Place]]:
        """The places after a command that went well, and after one that did not. A cd into a folder that is there does not fail."""
        name, done, failed = _name(words), set(), set()
        if name not in ("cd", "pushd", "popd", "exit"):
            return self.walk.here, self.walk.here
        for place in self.walk.here if name != "exit" else ():
            folder, before, *aside = place
            if name == "popd":
                folders, aside = set(aside[:1]), aside[1:]
            else:
                target = next((a for a in words[1:] if a == "-" or not a.startswith("-")), "~")
                folders = {before} if target == "-" else self.paths(target, place)
                aside = [folder, *aside] if name == "pushd" else aside
            done |= {(f, folder, *aside) for f in folders}
            if not folders or not all(map(self.there, folders)):
                failed.add(place)
        return done, failed

    # --- the rules ---

    def check(self, text: str, before: list[Command] = (), read_on: bool = False) -> "_Gate":
        """before: the commands whose output the text reads. read_on: whether another program reads what it prints."""
        commands, pipeline = read_line(text).commands, []
        for i, command in enumerate(commands):
            self.walk.enter(command)
            pipeline = [*pipeline, command] if command.piped else [*before, command]
            goes_on = read_on or any(c.piped for c in commands[i + 1:i + 2])
            said = self.only_text(command, goes_on)
            # A group prints for itself, and what $(...) prints becomes a word of the command.
            own = [self.inner(inner, [*pipeline[:-1], Command(given=command.given)], not any(inner in t for t in said) if command.words else goes_on, listed=inner in command.lists, tested=inner in command.tests) for inner in command.nested]
            self.command(command, pipeline[:-1], goes_on)
            if not (self.tested or command.pattern):        # .env) in a case, or ^(\.env|\.git)$ in a test, keeps away from the file
                self.files(command, set(map(id, said)))
            words = program(command.words)[0]
            if command.braces and words[:1] == ["function"]:        # it runs later, if ever
                self.walk.leave(command, self.walk.here | own[0].walk.done | own[0].walk.failed, set())
            elif command.braces:
                self.known = self.known if command.in_pipe else own[0].known
                self.walk.leave(command, own[0].walk.done, own[0].walk.failed)
            else:
                self.walk.leave(command, *self.moved(words))
        return self

    def inner(self, text: str, before: list[Command] = (), read_on: bool = False, names: dict[str, str] | None = None, listed: bool = False, tested: bool = False) -> "_Gate":
        """Text that a shell of its own runs from here. names: variables set for it alone."""
        gate = _Gate(self.root, self.walk.here, {**self.known, **self.assigned(names or {})}, listed, tested).check(text, before, read_on)
        self.hits += gate.hits
        return gate

    def files(self, command: Command, only_said: set[int]) -> None:
        """The files a command names."""
        named = [t for t in [*command.words, *command.given, *command.writes, *command.reads] if id(t) not in only_said]
        self.hits += [("confirm", why) for pattern, why in _SECRETS if any(pattern.search(t) and not (pattern is _KEYS and _ABOUT_KEYS.search(t)) for t in named)]
        if "outside" in self.reach(*command.writes):
            self.confirm("워크스페이스 밖 파일에 쓰기(>)")

    @staticmethod
    def only_text(command: Command, read_on: bool) -> list[str]:
        """What echo prints, what cat writes into a file and what a commit says names no file, unless another program reads on."""
        words = command.words
        name = _name(program(words)[0])
        if name in ("git", "gh"):
            said = [w for option, w in zip(["", *words], words) if _MESSAGE.fullmatch(option) or _MESSAGE_IN_ONE.match(w)]
        else:
            said = [*words] if name in _PRINTERS and not read_on else []
        return said if read_on or name not in _KEEPERS else [*said, *command.given]

    def command(self, command: Command, before: list[Command], read_on: bool) -> None:
        words, names, fed = program(command.words)
        may_not_run = command.after in ("&&", "||") or bool(self.walk.blocks)
        if words and words[0] in _SETTERS:
            words, names = [], dict(a.split("=", 1) for a in _targets(words[1:]) if "=" in a)
        if not words:       # X=1 pytest sets X for pytest alone
            for variable, values in self.assigned({} if command.in_pipe else names).items():
                self.known[variable] = values | self.known.get(variable, set()) if may_not_run else values
            return
        name, args = _name(words), words[1:]
        rule = getattr(self, f"_{name}", None) if re.fullmatch(r"[a-z]+", name) else None
        if name in _ELEVATE:
            self.deny(f"권한 상승({name})")
        elif name in SHELLS or name in ("source", ".") or _INTERPRETER.fullmatch(name):
            self.runs_code(name, args, command, before, read_on)
        elif name == "eval":
            self.runs_code("sh", ["-c", " ".join(args)], command, before, read_on)
        elif name.startswith(("mkfs", "newfs")) or (name == "diskutil" and args and args[0].lower().startswith(("erase", "partition", "zero", "random"))):
            self.deny("디스크 파괴 명령")
        elif not (self.names or command.pattern or _ONLY_SAYS & set(args)) and any(map(self.is_browser, self.values(words[0]))):      # the names of browsers often stand in a list, for a test run
            self.confirm(OWN_BROWSER)
        elif name == "osascript":
            if any(map(_STEERS.search, [*args, *self.input(command, before)])):
                self.confirm("다른 앱을 조종(osascript)")
        elif name in ("for", "select"):
            if args:
                self.known[args[0]] = set().union(*map(self.values, args[2:])) or {_UNKNOWN}       # for x in a b
        elif name in ("read", "unset"):
            for a in _targets(args):
                self.known.pop(a, None)
        elif name == "mkdir" and not may_not_run:
            self.made |= {p for t in _targets(args) for place in self.walk.here for p in self.paths(t, place)}
        elif name == "rm":
            self.remove(args, before if fed else None)
        elif rule:
            rule(args)
        if name in _WRITERS:
            self.writes(name, args)
        if any(_name([w]) in SHELLS for w in words):        # also ssh host bash, docker exec -i app sh
            for text in self.input(command, before):
                self.inner(text, read_on=read_on)

    @staticmethod
    def is_browser(program: str) -> bool:
        """Of the user. program: a word that starts one, also one that only the shell will fill in: $(which chromium), ${CHROME:-google-chrome}, but not $ROOT/firefox/build.sh."""
        if _OF_TOOLS.search(program):
            return False
        if program.startswith(_UNSEEN) and "/" not in re.sub(r"^(.*[)}`]|\$\w+)", "", program, flags=re.S):
            return bool(re.search(f"(?<![A-Za-z])(?:{_BROWSER.pattern})(?![A-Za-z])", program, re.I))
        return bool(_BROWSER.fullmatch(_name([program])) or _LINUX_CHROME.fullmatch(program))

    @staticmethod
    def input(command: Command, before: list[Command]) -> list[str]:
        """The text a command reads, as far as the line shows it."""
        texts = list(command.given)
        for c in before:
            words = program(c.words)[0]
            if _name(words) in _PRINTERS:
                said = itertools.dropwhile(lambda a: a.startswith("-"), words[1:])
                texts.append((" " if _name(words) == "echo" else "\n").join(said).replace("\\n", "\n"))
            else:
                texts += c.given
        return texts

    def fetches(self, commands: list[Command]) -> bool:
        return any(_name(program(c.words)[0]) in _FETCH or any(self.fetches(read_line(text).commands) for text in c.nested) for c in commands)

    def runs_code(self, name: str, args: list[str], command: Command, before: list[Command], read_on: bool) -> None:
        """A program that runs the text it is given: as an argument, as a file or as its input."""
        shell = not _INTERPRETER.fullmatch(name)
        at = next((i for i, a in enumerate(args) if (_SHELL_CODE_OPTION if shell else _CODE_OPTION).match(a)), None)
        if at is None:
            code = next((a for a in args if a == "-" or not a.startswith("-")), "-")
        else:
            code = "".join(args[at + 1:at + 2])
            if shell:
                self.inner(code, before, read_on, program(command.words)[1])
        from_input = at is None and (shell or code in ("-", "/dev/stdin"))
        if (from_input and self.fetches(before)) or (code.startswith(("$(", "`", "<(")) and self.fetches([Command(nested=command.nested)])):
            self.deny("원격 스크립트 파이프 실행")

    def remove(self, args: list[str], source: list[Command] | None = None) -> None:
        """rm. source: the commands whose output names the targets (xargs)."""
        recursive = bool(set("rR") & set(_flags(args))) or "--recursive" in args
        caches = source is not None and any(_name(c.words) == "find" and self.only_caches(c.words[1:]) for c in source)
        targets = [t for t in _targets(args) if not (caches and t == "{}")]
        reach = self.reach(*targets)
        if "--no-preserve-root" in args:
            reach.add("protected")
        if recursive and reach & {"outside", "protected"}:
            fine = any(place[1] != "$OLDPWD" and {self.judge(p) for t in targets for p in self.paths(t, place)} == {"inside"} for place in self.walk.here)
            self.deny("워크스페이스 밖/대량 삭제(rm)" + (". 앞의 cd 가 실패하면 다른 폴더가 지워진다. cd 와 rm 을 && 로 이어라" if fine else ""))
        elif "outside" in reach:
            self.confirm("워크스페이스 밖 파일 삭제(rm)")
        elif recursive and "unknown" in reach:
            self.confirm("어디를 가리키는지 알 수 없는 경로 삭제(rm)")
        elif recursive and any(_name([t.rstrip("/")]) == ".git" for t in targets):
            self.confirm("저장소 기록 삭제(.git)")
        elif source is not None and not caches:
            self.confirm("다른 명령이 준 목록을 삭제(xargs rm)")

    @staticmethod
    def only_caches(find_args: list[str]) -> bool:
        """Whether a find can only match caches: each branch between its "or"s has to name one, or to leave a folder out (-prune)."""
        branches: list[list[str]] = [[]]
        for before, a in zip(["", *find_args], find_args):
            if a == "(" and before in ("!", "-not"):
                return False
            if a in ("-o", "-or", ","):
                branches.append([])
            elif a not in ("(", ")"):
                branches[-1].append(a)

        def limited(b: list[str]) -> bool:
            named = {str(b[i + 1]) for i, a in enumerate(b[:-1]) if a in ("-name", "-iname") and b[i - 1:i] not in (["!"], ["-not"])}
            # Without an action find also prints the folder it leaves out.
            return bool(named & _CACHE_NAMES) or ("-prune" in b and not _FIND_ACTIONS & set(b) and bool({*_FIND_ACTIONS, "-print", "-print0"} & set(find_args)))
        return all(map(limited, branches))

    def _find(self, args: list[str]) -> None:
        runs = [name for i, a in enumerate(args[:-1]) if a in _FIND_ACTIONS and a != "-delete" and (name := _name(program(args[i + 1:])[0]))]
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
        elif sub == "stash" and (not rest or rest[0] in ("push", "save") or rest[0].startswith("-")):
            self.confirm(SET_ASIDE)

    def _chmod(self, args: list[str]) -> None:
        if any(re.fullmatch(r"0?777|(.*,)?[ug]*[oa][ugoa]*[+=]rwx(,.*)?", a) for a in args):
            self.deny("전체 권한 개방(chmod 777)")

    def _kill(self, args: list[str]) -> None:
        if "-1" in args[1:]:
            self.deny("모든 프로세스 종료(kill -1)")

    def _open(self, args: list[str]) -> None:
        """open page.html shows the user something. With options of the browser it is another way to run it."""
        apps = [a.removesuffix("/").removesuffix(".app") for a in args[:args.index("--args")]] if "--args" in args else []
        if any(_BROWSER.fullmatch(_name([a])) or a.startswith(("com.", "org.")) and _BROWSER.search(a) for a in apps):
            self.confirm(OWN_BROWSER)

    def _trap(self, args: list[str]) -> None:
        for text in _targets(args)[:1]:
            self.inner(text)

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
        if "outside" in self.reach(*targets):
            self.confirm("워크스페이스 밖 경로 대상 쓰기성 명령")
        elif name == "mv" and "protected" in self.reach(*_targets(args)[:-1]):
            self.confirm("저장소 기록이나 워크스페이스 전체 옮기기(mv)")


def names_secret(path: str) -> bool:
    """Whether a file name says that it holds credentials (.env, keys, ~/.ssh)."""
    return bool(_SECRET_FILES.search(path)) or any(pattern.search(f"/{path}") for pattern, _ in _SECRETS if pattern is not _KEYS or not _ABOUT_KEYS.search(path))


def check_command(command: str, root: str | os.PathLike | None = None) -> Hit | None:
    """셸 명령을 검사해 ("deny"|"confirm", 사유) 또는 통과 시 None 을 반환한다. root 를 주면 그 안의 절대경로는 워크스페이스 안으로 본다."""
    try:
        hits = _Gate(_NO_ROOT if root is None else _full(str(root)).rstrip("/")).check(command).hits
    except (RecursionError, OverflowError):
        hits = [("confirm", "다 읽을 수 없을 만큼 얽힌 명령")]
    if _FORK_BOMB.search(" ".join(command.split())):
        hits.append(("deny", "포크 폭탄"))
    return next((h for h in hits if h[0] == "deny"), hits[0] if hits else None)
