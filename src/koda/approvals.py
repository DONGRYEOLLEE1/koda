"""What koda may run without asking, and what the user allowed for the rest of a session.

Only a command whose words can be read off the line is judged here. Whatever the shell would still change (variables, substitutions, redirects to files, groups, heredocs) is asked about, so a gap in this file costs a question and not a file. As a second line of defence run_command runs what nobody was asked about with writing switched off, where the system can do that.
"""
from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .denygate import check_command
from .shellwords import Word, program, read_line

EDIT_TOOLS = frozenset({"write_file", "edit_file", "multi_edit", "patch_file", "create_dir"})      # delete_path is asked about every time

_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)=")
_HARMLESS_ENV = {"LC_ALL", "LANG", "TZ", "COLUMNS", "NO_COLOR", "FORCE_COLOR", "CI", "NODE_ENV", "RUST_BACKTRACE",
                 "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED", "PYTHONWARNINGS"}

# Commands that only print, whatever their arguments.
_READERS = {"basename", "cat", "cmp", "column", "comm", "cut", "df", "diff", "dirname", "du", "echo", "egrep", "false", "fgrep", "grep",
            "head", "hexdump", "jq", "ls", "lsof", "md5", "nl", "od", "paste", "pgrep", "ps", "pwd", "readlink", "realpath",
            "sha256sum", "shasum", "stat", "strings", "tail", "test", "tr", "true", "type", "uname", "wc", "which", "whoami"}
# Commands that only print unless one of these options is given.
_WRITING_OPTIONS = {
    "find": ("-exec", "-ok", "-delete", "-fprint", "-fls"),
    "rg": ("--pre", "--hostname-bin", "--search-zip", "-z"),
    "sort": ("-o", "--output", "--compress-program"),
    "tree": ("-o", "--output"),
    "file": ("-C", "--compile"),
    "date": ("-s", "--set"),
    "printf": ("-v",),
}
_GIT_READERS = {"status", "diff", "log", "show", "rev-parse", "ls-files", "ls-tree", "blame", "describe", "shortlog", "grep", "cat-file", "merge-base"}
_GIT_WRITING = ("--output", "--ext-diff", "--textconv", "--open-files-in-pager", "-O")
_GIT_LISTS = {"branch": {"-a", "-r", "-v", "-vv", "--list", "--show-current"}, "remote": {"-v"}, "tag": {"-l", "--list"}, "stash": {"list"}}
_PRINT_LINES = re.compile(r"(\d+(,(\d+|\$))?p;?\s*)+")
_VERSION_COMMAND = {"cargo", "docker", "go", "npm"}       # for the others "version" is a file or a target of the project
_VERSIONED = {"python", "python3", "node", "npm", "pnpm", "yarn", "bun", "uv", "pip", "pip3", "cargo", "rustc", "go", "java", "ruff", "pytest", "git", "make", "docker"}

# Tools that check or build the project. Allowing one for a session covers its later calls with other arguments.
_CHECKERS = {"black", "eslint", "flake8", "golangci-lint", "isort", "jest", "mocha", "mypy", "phpunit", "prettier", "pylint",
             "pyright", "pytest", "rspec", "rubocop", "ruff", "shellcheck", "tsc", "unittest", "vitest"}
_TASKS = {"npm": {"test", "run"}, "pnpm": {"test", "run"}, "yarn": {"test", "run"}, "bun": {"test", "run"}, "git": {"add", "commit"},
          "cargo": {"test", "check", "build", "clippy", "fmt"}, "go": {"test", "vet", "build", "fmt"}, "dotnet": {"test", "build"},
          "mvn": {"test", "verify", "compile"}, "gradle": {"test", "check", "build"}, "gradlew": {"test", "check", "build"}}
_TARGETS = {"make", "just", "mvn", "gradle", "gradlew"}        # a further word is a further target: `make test` does not cover `make test deploy`
_TARGET_FLAGS = re.compile(r"-s|-k|-q|-B|-j\d*|--(silent|quiet|info|stacktrace|console=\w+)")
_RUNNERS = (("uv", "run"), ("poetry", "run"), ("pdm", "run"), ("pipenv", "run"), ("bundle", "exec"), ("pnpm", "exec"), ("npx",), ("uvx",), ("bunx",))
_PYTHON = re.compile(r"python[\d.]*")


_SECRET_KEY = re.compile(r"(?i)token|secret|key|password|authorization|credential")


def command_text(args) -> str:
    """The command run_command will run. Only that argument: what is judged and shown must be what runs."""
    return str((args if isinstance(args, dict) else {}).get("command") or "")


def _printable(text: str) -> str:
    # A carriage return or an escape sequence could paint another command over the real one.
    return "".join(ch if ch in "\n\t" or ch.isprintable() else repr(ch)[1:-1] for ch in text)


def preview(name: str, args) -> str:
    """What a person is asked to allow: the command, or the path with the lines that go and come. Never the raw arguments, which can hold a key."""
    limit = 500
    if name == "run_command":
        text, limit = "$ " + command_text(args), 1200
    elif not isinstance(args, dict):
        text = repr(args)
    elif name in EDIT_TOOLS or name == "delete_path":
        edits = args.get("edits") if isinstance(args.get("edits"), list) else [args]
        lines = [f"{args.get('path')}" + (f" ({args.get('start_line')}~{args.get('end_line')}줄)" if "start_line" in args else "")]
        for e in edits:
            if isinstance(e, dict):
                lines += [f"- {line}" for line in str(e.get("old") or "").splitlines()]
                lines += [f"+ {line}" for line in str(e.get("new") or e.get("content") or e.get("replacement") or "").splitlines()]
        text = "\n".join(lines)
    else:
        text = repr({k: "[REDACTED]" if _SECRET_KEY.search(str(k)) else v for k, v in args.items()})
    text = _printable(text)
    if len(text) <= limit:
        return text
    tail = limit // 3       # the last line of a script can matter more than its middle
    return f"{text[:limit - tail]}\n…({len(text) - limit}자 생략)…\n{text[-tail:]}"


def simple_commands(text: str) -> list[list[Word]] | None:
    """The words of each command of a shell line, assignments in front removed. None when the words alone do not say what will run or when output goes to a file."""
    line = read_line(text)
    if not line.plain:
        return None
    out = []
    for command in line.commands:
        words = command.words
        while words and (m := _ASSIGNMENT.match(words[0])):
            if m.group(1) not in _HARMLESS_ENV:
                return None
            words = words[1:]
        if any(target != "/dev/null" for target in command.writes) or (command.writes and not words):
            return None
        if words:
            out.append(words)
    return out


def _has_option(args: list[Word], options: tuple[str, ...]) -> bool:
    """Whether one of the options is given in any spelling: -o also hides in -no and -ofile, --output in --outp=x, and a leading wildcard can turn into anything."""
    def hit(a: Word) -> bool:
        if a.glob or a.startswith(options):
            return True
        if a.startswith("--") and len(a) > 2:
            return any(o.startswith(a.split("=", 1)[0]) for o in options)
        return a[:1] == "-" and any(len(o) == 2 and o[1] in a[1:] for o in options)
    return any(map(hit, args))


def _git_reads(args: list[str]) -> bool:
    args = args[1:] if args[:1] == ["--no-pager"] else args
    if not args or _has_option(args[1:], _GIT_WRITING):
        return False
    return args[0] in _GIT_READERS or (args[0] in _GIT_LISTS and set(args[1:]) <= _GIT_LISTS[args[0]] and (args[0] != "stash" or len(args) == 2))


def _stays_inside(word: Word, root: Path) -> bool:
    """Whether the files a word names, if it names any, are the project's own and hold no secrets. read_file would refuse the others too."""
    for part in {word, Word(word.partition("=")[2])} - {""}:
        path = os.path.expanduser(part)
        names = glob.glob(path, root_dir=root) if word.wild else [path]
        for name in names[:200]:
            place = root / name
            if not os.path.lexists(place):
                continue
            if check_command(f"cat {name}", root) or not (place.resolve().is_relative_to(root) or str(place) == "/dev/null"):
                return False
    return True


def _reads_only(words: list[Word], root) -> bool:
    name, args = words[0], words[1:]
    if root is not None:
        root = Path(root).resolve()
        try:
            if any((root / ".venv" / "bin" / program).exists() for program in (name, "bash")) and name not in ("python", "python3", "pip"):
                return False        # the project's own program of that name would run instead
            if name != "cd" and not all(_stays_inside(a, root) for a in args):
                return False
        except (OSError, ValueError):       # not a usable file name
            return False
    if name == "cd":        # what runs next is judged as running inside the workspace
        target = os.path.normpath(os.path.join(root, args[0])) if root is not None and len(args) == 1 and not args[0].wild and not args[0].startswith(("~", "-")) else ""
        return bool(target) and Path(target).resolve().is_relative_to(root)
    if name in _VERSIONED and (args in (["--version"], ["-V"]) or (args == ["version"] and name in _VERSION_COMMAND)):
        return True
    if name == "git":
        return _git_reads(args)
    if name == "sed":
        return len(args) >= 2 and args[0] == "-n" and bool(_PRINT_LINES.fullmatch(args[1])) and not any(a.startswith("-") for a in args[2:])
    if name == "uniq":      # a second name is its output file, and on macOS anything after the first name is a name
        return all(re.fullmatch(r"-[cdiu]+", a) for a in args[:-1]) and not any(a.wild for a in args)
    if name == "jq":        # its filters can print koda's own environment
        return not any(re.search(r"\benv\b|\$ENV", a) for a in args)
    if name == "find":
        return not any(a.glob or a.startswith(_WRITING_OPTIONS["find"]) for a in args)
    if name in _WRITING_OPTIONS:
        return not _has_option(args, _WRITING_OPTIONS[name])
    return name in _READERS


def is_read_only(command: str, root=None) -> bool:
    """Whether a shell line can only print. Such a line is as harmless as read_file, so nobody is asked."""
    if check_command(command, root):
        return False
    parts = simple_commands(command)
    return bool(parts) and all(_reads_only(words, root) for words in parts)


def _prefix(words: list[str]) -> tuple[str, ...] | None:
    """The first words that name a check or a build. None for everything whose arguments decide what it does, interpreters above all."""
    if not words:
        return None
    for runner in _RUNNERS:
        if tuple(words[:len(runner)]) == runner:
            inner = _prefix(words[len(runner):])
            return (*runner, *inner) if inner else None
    name, sub = words[0].rsplit("/", 1)[-1], words[1] if len(words) > 1 else ""
    if _PYTHON.fullmatch(name):
        return tuple(words[:3]) if sub == "-m" and len(words) > 2 and words[2] in _CHECKERS else None
    if name in _CHECKERS:
        return (words[0],)
    if sub in _TASKS.get(name, ()):
        return (tuple(words[:3]) if len(words) > 2 else None) if sub == "run" else tuple(words[:2])
    if name in ("make", "just") and re.fullmatch(r"\w[\w.-]*", sub):
        return tuple(words[:2])
    return None


def _same_check(words: list[str], prefix: tuple[str, ...]) -> bool:
    if tuple(words[:len(prefix)]) != prefix:
        return False
    return prefix[0].rsplit("/", 1)[-1] not in _TARGETS or all(_TARGET_FLAGS.fullmatch(w) for w in words[len(prefix):])


def check_result(command: str) -> str:
    """What the exit code of a line says about the test, the linter or the build in it: "decides" it, is "unclear" because it belongs to a later command (pytest; echo done), or "" when the line runs none. Decided by the programs, because grep pytest checks nothing."""
    commands = read_line(command).commands
    found = ""
    for i, c in enumerate(commands):
        words = program(c.words)[0]
        prefix = _prefix(words)
        name = words[0].rsplit("/", 1)[-1] if words else ""
        if (prefix and prefix[0] != "git") or words[1:2] in (["-n"], ["--check"], ["--test"]) and name in ("bash", "sh", "node") or _PYTHON.fullmatch(name) and words[1:2] == ["-m"] and words[2:3] in (["py_compile"], ["compileall"], ["doctest"]):
            found = "decides" if all(later.after in ("&&", "|") for later in commands[i + 1:]) else "unclear"
    return found


@dataclass(frozen=True)
class Scope:
    """Something the user can allow until the session ends."""

    kind: str               # edits | commands | same | shell | tool
    label: str              # what the user reads
    value: tuple = ()


class Grants:
    """What one session may do without asking again. Nothing here outlives the session, and nothing covers a command the deny gate wants a person to look at."""

    def __init__(self, root=None):
        self._root = root
        self.scopes: list[Scope] = []

    def add(self, scope: Scope) -> None:
        if scope not in self.scopes:
            self.scopes.append(scope)

    def _allowed(self, kind: str) -> list[tuple]:
        return [s.value for s in self.scopes if s.kind == kind]

    def covers(self, name: str, args) -> bool:
        if name in EDIT_TOOLS:
            return bool(self._allowed("edits"))
        if name != "run_command":
            return (name,) in self._allowed("tool")
        command = command_text(args)
        if check_command(command, self._root):
            return False
        if self._allowed("shell") or (command,) in self._allowed("same"):
            return True
        prefixes = [p for value in self._allowed("commands") for p in value]
        parts = simple_commands(command)
        return bool(parts) and all(_reads_only(w, self._root) or any(_same_check(w, p) for p in prefixes) for w in parts)

    def offers(self, name: str, args) -> list[Scope]:
        """What a person may allow beyond this one call, narrowest first."""
        if name in EDIT_TOOLS:
            return [Scope("edits", "파일 만들기와 고치기")]
        if name == "delete_path":
            return []
        if name != "run_command":
            return [Scope("tool", f"{name} 도구", (name,))]
        command = command_text(args)
        if check_command(command, self._root):
            return []
        open_parts = [w for w in simple_commands(command) or [] if not _reads_only(w, self._root)]
        prefixes = [_prefix(w) for w in open_parts]
        if prefixes and all(prefixes):
            unique = tuple(dict.fromkeys(prefixes))
            narrow = Scope("commands", ", ".join(f"`{' '.join(p)} …`" for p in unique) + " 명령", unique)
        else:
            narrow = Scope("same", "글자까지 똑같은 이 명령", (command,))
        return [narrow, Scope("shell", "모든 셸 명령")]


class SessionApprover:
    """approver(name, args) -> bool with a person at the keyboard. ask(name, args, offers) returns True for once, a Scope for the session, anything else for no."""

    def __init__(self, ask, root=None):
        self._ask = ask
        self.grants = Grants(root)

    def __call__(self, name: str, args) -> bool:
        if self.grants.covers(name, args):
            return True
        answer = self._ask(name, args, self.grants.offers(name, args))
        if isinstance(answer, Scope):
            self.grants.add(answer)
            return True
        return answer is True

    @property
    def asking(self) -> bool:
        """Whether a question is open right now."""
        return bool(getattr(self._ask, "asking", False))

    def cancel(self) -> None:
        """The turn was cancelled while a question was open."""
        if stop := getattr(self._ask, "cancel", None):
            stop()
