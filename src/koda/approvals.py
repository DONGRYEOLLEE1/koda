"""What koda may run without asking, and what the user allowed for the rest of a session.

Only a command whose words can be read off the line is judged here. Whatever the shell would still change (variables, substitutions, redirects to files, groups, heredocs) is asked about, so a gap in this file costs a question and not a file.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from .denygate import check_command

EDIT_TOOLS = frozenset({"write_file", "edit_file", "multi_edit", "patch_file", "create_dir"})      # delete_path is asked about every time

_QUIET = re.compile(r"(?:[12]?>&[12]|(?:[12]|&)?>[ \t]*/dev/null)(?=[ \t\n;|&]|$)")      # 2>&1, 2>/dev/null, &>/dev/null
_ODD_SPACE = re.compile(r"[^\S \t\n]|[\x00-\x08\x0e-\x1f\x7f]")      # white space to Python, part of a word to the shell
_GLOB = "\0"        # marks a word that starts with an unquoted wildcard: it can expand to an option
_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)=")
_HARMLESS_ENV = {"LC_ALL", "LANG", "TZ", "COLUMNS", "NO_COLOR", "FORCE_COLOR", "CI", "NODE_ENV", "RUST_BACKTRACE",
                 "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED", "PYTHONWARNINGS"}

# Commands that only print, whatever their arguments.
_READERS = {"basename", "cat", "cmp", "column", "comm", "cut", "df", "diff", "dirname", "du", "echo", "egrep", "false", "fgrep", "grep",
            "head", "hexdump", "jq", "ls", "lsof", "md5", "nl", "od", "paste", "pgrep", "printf", "ps", "pwd", "readlink", "realpath",
            "sha256sum", "shasum", "stat", "strings", "tail", "test", "tr", "true", "type", "uname", "wc", "which", "whoami"}
# Commands that only print unless one of these options is given.
_WRITING_OPTIONS = {
    "find": ("-exec", "-ok", "-delete", "-fprint", "-fls"),
    "rg": ("--pre", "--hostname-bin", "--search-zip", "-z"),
    "sort": ("-o", "--output", "--compress-program"),
    "tree": ("-o", "--output"),
    "file": ("-C", "--compile"),
    "date": ("-s", "--set"),
}
_GIT_READERS = {"status", "diff", "log", "show", "rev-parse", "ls-files", "ls-tree", "blame", "describe", "shortlog", "grep", "cat-file", "merge-base"}
_GIT_WRITING = ("--output", "--ext-diff", "--textconv", "--open-files-in-pager", "-O")
_GIT_LISTS = {"branch": {"-a", "-r", "-v", "-vv", "--list", "--show-current"}, "remote": {"-v"}, "tag": {"-l", "--list"}, "stash": {"list"}}
_PRINT_LINES = re.compile(r"(\d+(,(\d+|\$))?p;?\s*)+")
_VERSIONED = {"python", "python3", "node", "npm", "pnpm", "yarn", "bun", "uv", "pip", "pip3", "cargo", "rustc", "go", "java", "ruff", "pytest", "git", "make", "docker"}

# Tools that check or build the project. Allowing one for a session covers its later calls with other arguments.
_CHECKERS = {"black", "coverage", "eslint", "flake8", "golangci-lint", "isort", "jest", "mocha", "mypy", "nox", "phpunit", "prettier", "pylint",
             "pyright", "pytest", "rspec", "rubocop", "ruff", "shellcheck", "tox", "tsc", "unittest", "vitest"}
_TASKS = {"npm": {"test", "run"}, "pnpm": {"test", "run"}, "yarn": {"test", "run"}, "bun": {"test", "run"}, "git": {"add", "commit"},
          "cargo": {"test", "check", "build", "clippy", "fmt"}, "go": {"test", "vet", "build", "fmt"}, "dotnet": {"test", "build"},
          "mvn": {"test", "verify", "compile"}, "gradle": {"test", "check", "build"}, "gradlew": {"test", "check", "build"}}
_RUNNERS = (("uv", "run"), ("poetry", "run"), ("pdm", "run"), ("pipenv", "run"), ("bundle", "exec"), ("pnpm", "exec"), ("npx",), ("uvx",), ("bunx",))
_PYTHON = re.compile(r"python[\d.]*")


_SECRET_KEY = re.compile(r"(?i)token|secret|key|password|authorization|credential")


def command_text(args) -> str:
    args = args if isinstance(args, dict) else {}
    value = args.get("argv") or args.get("command") or ""
    return " ".join(map(str, value)) if isinstance(value, list) else str(value)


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
    return text if len(text) <= limit else text[:limit] + " …(생략)"


def simple_commands(line: str) -> list[list[str]] | None:
    """The words of each command of a shell line, split at | && || ; and line ends. None when the words alone do not say what will run."""
    if _ODD_SPACE.search(line):
        return None
    commands: list[list[str]] = [[]]
    word: str | None = None
    i, n = 0, len(line)

    def end_word() -> None:
        nonlocal word
        if word is not None:
            commands[-1].append(word)
            word = None

    while i < n:
        ch = line[i]
        if ch == "'":
            end = line.find("'", i + 1)
            if end < 0:
                return None
            word, i = (word or "") + line[i + 1:end], end + 1
        elif ch == '"':
            text, i = "", i + 1
            while i < n and line[i] != '"':
                if line.startswith("$?", i):
                    text, i = text + "0", i + 2
                    continue
                if line[i] in "$`":
                    return None
                if line[i] == "\\" and line[i + 1:i + 2] in ('"', "\\", "$", "`"):
                    i += 1
                text, i = text + line[i], i + 1
            if i >= n:
                return None
            word, i = (word or "") + text, i + 1
        elif ch == "\\":
            if i + 1 >= n:
                return None
            if line[i + 1] != "\n":
                word = (word or "") + line[i + 1]
            i += 2
        elif line.startswith("$?", i):
            word, i = (word or "") + "0", i + 2
        elif (quiet := _QUIET.match(line, i)) and (word is None or ch in ">&"):
            end_word()
            i = quiet.end()
        elif ch in "$`(){}<>":
            return None
        elif ch == "&" and not line.startswith("&&", i):
            return None                                     # a background job
        elif ch in "|&;\n":
            end_word()
            commands.append([])
            i += 2 if line[i:i + 2] in ("||", "&&") else 1
        elif ch.isspace():
            end_word()
            i += 1
        elif ch == "#" and word is None:
            i = line.find("\n", i) if "\n" in line[i:] else n
        else:
            if word is None and ch in "*?[":
                word = _GLOB
            word, i = (word or "") + ch, i + 1
    end_word()
    out = []
    for words in filter(None, commands):
        while words and (m := _ASSIGNMENT.match(words[0])):
            if m.group(1) not in _HARMLESS_ENV:
                return None
            words = words[1:]
        if words:
            out.append(words)
    return out


def _has_option(args: list[str], options: tuple[str, ...]) -> bool:
    # -o also hides in -no and in -ofile, and a leading wildcard can turn into any option.
    return any(a.startswith((_GLOB, *options)) or (a[:1] == "-" and a[:2] != "--" and any(len(o) == 2 and o[1] in a[1:] for o in options)) for a in args)


def _git_reads(args: list[str]) -> bool:
    args = args[1:] if args[:1] == ["--no-pager"] else args
    if not args or _has_option(args[1:], _GIT_WRITING):
        return False
    return args[0] in _GIT_READERS or (args[0] in _GIT_LISTS and set(args[1:]) <= _GIT_LISTS[args[0]] and (args[0] != "stash" or len(args) == 2))


def _reads_only(words: list[str], root) -> bool:
    name, args = words[0], words[1:]
    if root is not None and (Path(root) / ".venv" / "bin" / name).exists() and name not in _VERSIONED:
        return False        # the project's own program of that name would run instead
    if name == "cd":        # what runs next is judged as running inside the workspace
        target = os.path.normpath(os.path.join(root, args[0])) if root is not None and len(args) == 1 and not args[0].startswith(("~", "-", _GLOB)) else ""
        return bool(target) and Path(target).resolve().is_relative_to(Path(root).resolve())
    if name in _VERSIONED and args in (["--version"], ["-V"], ["version"]):
        return True
    if name == "git":
        return _git_reads(args)
    if name == "sed":
        return len(args) >= 2 and args[0] == "-n" and bool(_PRINT_LINES.fullmatch(args[1])) and not any(a.startswith("-") for a in args[2:])
    if name == "uniq":      # a second name is its output file, and on macOS anything after the first name is a name
        return all(re.fullmatch(r"-[cdiu]+", a) for a in args[:-1])
    if name in _WRITING_OPTIONS:
        return not _has_option(args, _WRITING_OPTIONS[name]) if name != "find" else not any(a.startswith((_GLOB, *_WRITING_OPTIONS["find"])) for a in args)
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
        return bool(parts) and all(_reads_only(w, self._root) or any(tuple(w[:len(p)]) == p for p in prefixes) for w in parts)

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

    def cancel(self) -> None:
        """The turn was cancelled while a question was open."""
        if stop := getattr(self._ask, "cancel", None):
            stop()
