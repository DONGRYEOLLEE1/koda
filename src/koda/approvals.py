"""What koda may run without asking, and what the user allowed for the rest of a session.

Only a command whose words can be read off the line is judged here. Whatever the shell would still change (variables, substitutions, redirects to files, groups, heredocs) is asked about, so a gap in this file costs a question and not a file. As a second line of defence run_command runs what nobody was asked about with writing switched off, where the system can do that.
"""
from __future__ import annotations

import threading
import glob
import itertools
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .denygate import check_command, names_secret
from .files import _ask_git
from .shellwords import Command, Walk, Word, keywords, program, read_line
from .textfile import visible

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
    "rg": ("--pre", "--hostname-bin", "--search-zip", "-z", "-L", "--follow"),
    "sort": ("-o", "--output", "--compress-program", "--files0-from"),
    "tree": ("-o", "--output"),
    "file": ("-C", "--compile", "-f", "--files-from", "-z", "-Z", "--uncompress"),
    "date": ("-s", "--set"),
    "printf": ("-v",),
}
_GIT_READERS = {"status", "diff", "log", "show", "rev-parse", "ls-files", "ls-tree", "blame", "describe", "shortlog", "grep", "cat-file", "merge-base"}
_GIT_WRITING = ("--output", "--ext-diff", "--textconv", "--open-files-in-pager", "-O", "--show-signature", "--filters", "--submodule")
# Sections of its settings by which git can start a program, or read another place, when it only shows something, and what is harmless in them. A clone brings no settings, an unpacked archive can.
_GIT_ACTS_ON = {
    "core": "repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode|symlinks|autocrlf|eol|safecrlf|quotepath|abbrev|compression|longpaths|protecthfs|protectntfs|sharedrepository|trustctime|checkstat|untrackedcache|preloadindex|commitgraph|multipackindex|splitindex|bigfilethreshold|commentchar|whitespace|warnambiguousrefs|excludesfile|editor|sparsecheckout|sparsecheckoutcone|notesref|fsync|fsyncmethod|sshcommand|askpass|gitproxy",       # the last three are for a network, which no line that only reads goes to
    "diff": "algorithm|renames|renamelimit|colormoved|colormovedws|context|interhunkcontext|mnemonicprefix|noprefix|indentheuristic|wordregex|tool|guitool|statgraphwidth|ignoresubmodules",
    "log": "date|decorate|follow|abbrevcommit|diffmerges|excludedecoration|initialdecorationset", "blame": "date|coloring|showroot|showemail|blankboundary", "status": r"(?!submodulesummary).*", "gpg": "format",
    "remote": r"pushdefault|.*\.(?:url|pushurl|fetch|push|mirror|tagopt|prune|prunetags|skipdefaultupdate|skipfetchall|gh-resolved)", "extensions": "worktreeconfig|objectformat|refstorage|relativeworktrees",
    "filter": "(?!)", "format": "(?!)", "pretty": "(?!)", "pager": "(?!)", "hook": "(?!)", "trace2": "(?!)",
}
# Going through links or lists of names, out of the project.
_FOLLOWS_LINKS = {**dict.fromkeys(("grep", "egrep", "fgrep"), re.compile(r"-[a-zA-Z]*[RS][a-zA-Z]*|--dereference.*")), **dict.fromkeys(("ls", "du"), re.compile(r"-[a-zA-Z]*L[a-zA-Z]*|--dereference.*")),
                  "tree": re.compile("-l"), "diff": re.compile(r"-[a-zA-Z]*r[a-zA-Z]*|--recursive"), "find": re.compile("-L|-follow")}
_MOST_NAMES = 20_000        # of one wildcard. Whoever has more is asked
_GIT_LISTS = {"branch": {"-a", "-r", "-v", "-vv", "--list", "--show-current"}, "remote": {"-v"}, "tag": {"-l", "--list"}, "stash": {"list"}}
_PRINT_LINES = re.compile(r"(\d+(,(\d+|\$))?p;?\s*)+")
_FILE_PRINTERS = {"bat", "cat", "head", "less", "more", "nl", "sed", "tail"}
# Arguments that are text, whatever files there are: all of them, the first one, the one behind an option.
_TEXT_ONLY = {"basename", "dirname", "echo", "printf", "tr"}
_PATTERN_FIRST = {"egrep", "fgrep", "grep", "rg"}
_SEPARATOR = {"column": "-s", "cut": "-d", "paste": "-d", "sort": "-t"}
_VERSION_COMMAND = {"cargo", "go", "npm"}       # for the others "version" is a file or a target of the project, and docker asks its server
_VERSIONED = {"python", "python3", "node", "npm", "pnpm", "yarn", "bun", "uv", "pip", "pip3", "cargo", "rustc", "go", "java", "ruff", "pytest", "git", "make", "docker"}

# Tools that check or build the project. Allowing one for a session covers its later calls with other arguments.
_CHECKERS = {"black", "eslint", "flake8", "golangci-lint", "isort", "jest", "mocha", "mypy", "phpunit", "prettier", "pylint",
             "pyright", "pytest", "rspec", "rubocop", "ruff", "shellcheck", "tsc", "unittest", "vitest"}
_TASKS = {"npm": {"test", "run"}, "pnpm": {"test", "run"}, "yarn": {"test", "run"}, "bun": {"test", "run"}, "git": {"add", "commit"},
          "cargo": {"test", "check", "build", "clippy", "fmt"}, "go": {"test", "vet", "build", "fmt"}, "dotnet": {"test", "build"},
          "playwright": {"test"}, "mvn": {"test", "verify", "compile"}, "gradle": {"test", "check", "build"}, "gradlew": {"test", "check", "build"}}
_TARGETS = {"make", "just", "mvn", "gradle", "gradlew"}        # a further word is a further target: `make test` does not cover `make test deploy`
_TARGET_FLAGS = re.compile(r"((-s|-k|-q|-B|-j\d*|-Dtest=[\w.#*,+]+|--tests[ =][\w.*]+|--(silent|quiet|info|stacktrace|console=\w+))( |$))*")
_RUNNERS = (("uv", "run"), ("poetry", "run"), ("pdm", "run"), ("pipenv", "run"), ("bundle", "exec"), ("pnpm", "exec"), ("npx",), ("uvx",), ("bunx",))
_PYTHON = re.compile(r"python[\d.]*")

# What says something about the project when it ends well, and what else can have given the exit code of a line.
_CHECK_TASK = re.compile(r"(?i)(?<![a-z])(type|unit|pre|post|re)?-?(tests?|check|lint|build|compile|verify|validate|tsc|types|clippy|vet|ci|e2e|spec|coverage|all)(?![a-z])")
# A script of the project's own, by its name or by the first word it is given: ./dev test, scripts/run-tests.sh, manage.py test. And a file of tests that is run by itself.
_OWN_SCRIPT = re.compile(r"(?i)(?:run[-_]?)?(?:(?:unit|type|integration|all)[-_]?)?(?:tests?|check|lint|build|compile|verify|validate|types|ci|e2e|spec|coverage)(?:[-_](?:all|unit|types|e2e|ci|local))?")
_OWN_TASK = re.compile(r"(?i)(?:unit[-_:]?|type[-_:]?)?(?:tests?|check|lint|build|compile|verify|validate|types|ci|e2e|spec|coverage)(?::[\w:-]+)?")
_TEST_FILE = re.compile(r"(?i)tests?[_-][\w-]+\.\w+|[\w-]+[_-]tests?\.\w+|[\w-]+\.(?:test|spec)\.\w+")
_INTERPRETER = re.compile(r"python[\d.]*|(?:ba|z|da)?sh|node|ruby|php|perl")
# Formatters end well whatever they find, unless one of these words tells them to check.
_FORMATTERS = {"black": {"--check"}, "fmt": {"--check"}, "isort": {"-c", "--check", "--check-only"}, "prettier": {"-c", "--check", "-l", "--list-different"}, "ruff": {"check", "--check"}}
_RUNS_ON = re.compile(r"(?i)(dev|preview|serve|start|watch)[:_-]|.*[:_-]watch([:_-]|$)")        # start:test is a server, test:watch waits for the next change
_WATCHES = re.compile(r"(?i)--watch(-?all)?(=(?!false).*)?")
_RUNS_NOTHING = {"--version", "-V", "--help", "-h", "--collect-only", "--co", "--dry-run", "--fixtures", "--init", "--listTests", "--markers", "--print-config", "--showConfig"}
_CANNOT_FAIL = {"cd", "echo", "export", "printf", "set", "source", ".", ":", "true"}       # or the check behind them does not run
_FILTERS = {"cat", "cut", "nl", "sed", "sort", "tail", "tr", "uniq", "wc"}      # nor can these behind a pipe. head can end the check early, grep fails when it finds nothing, tee when the folder is missing
# What is over at once wherever it stands, and the words that only hold a loop or a branch together.
_OVER_AT_ONCE = _READERS | _WRITING_OPTIONS.keys() | _FILTERS | _CANNOT_FAIL | {"[", "[[", "awk", "case", "chmod", "cp", "done", "esac", "exit", "fi", "for", "git", "kill", "ln", "mkdir", "mv", "rm", "rsync", "tar", "tee", "touch", "zip"}
ELSEWHERE = {"docker", "docker-compose", "podman", "ssh"}       # what they start runs, and takes its connections, in another process or on another machine


_SECRET_KEY = re.compile(r"(?i)token|secret|key|password|authorization|credential")


def command_text(args) -> str:
    """The command run_command will run. Only that argument: what is judged and shown must be what runs."""
    return str((args if isinstance(args, dict) else {}).get("command") or "")


def acts_on_a_server(name: str, args) -> bool:
    """Whether a render also presses buttons at a server, whose data is the user's. A page opened as a file begins with an empty storage each time and changes nothing."""
    return name == "render_page" and isinstance(args, dict) and bool(args.get("script")) and "://" in str(args.get("target") or "")


WHY = "_why"        # among the arguments that are shown: what koda knows about the call and its words do not say


def preview(name: str, args) -> str:
    """What a person is asked to allow: the command, or the path with the lines that go and come. Never the raw arguments, which can hold a key."""
    limit = 20_000        # all of it, where that can be read at all: what is left out nobody can agree to
    if name in SHELLS_ASKED:
        text = "$ " + command_text(args)
        if isinstance(args, dict) and (about := " ".join(str(args.get("description") or "").split())):        # below the command, because it only is what the agent says of it
            text += f"\n(에이전트의 설명: {about[:200]})"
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
    elif acts_on_a_server(name, args):
        text = f"{args['target']} 를 열어 실행\n{args['script']}"
    elif name == "undo":
        text = str(args.get("about") or "")
    else:
        text = repr({k: "[REDACTED]" if _SECRET_KEY.search(str(k)) else v for k, v in args.items() if k != WHY})
    if isinstance(args, dict) and args.get(WHY):
        text = f"주의: {args[WHY]}\n{text}"
    text = visible(text)
    if len(text) <= limit:
        return text
    tail = limit // 3       # the last line of a script can matter more than its middle
    return f"{text[:limit - tail]}\n…({len(text) - limit}자 생략)…\n{text[-tail:]}"


def simple_commands(text: str) -> list[Command] | None:
    """The commands of a shell line, assignments in front removed. None when the words alone do not say what will run or when output goes to a file."""
    line = read_line(text)
    if not line.plain:
        return None
    for command in line.commands:
        while command.words and (m := _ASSIGNMENT.match(command.words[0])):
            if m.group(1) not in _HARMLESS_ENV:
                return None
            command.words = command.words[1:]
        if any(target != "/dev/null" for target in command.writes) or (command.writes and not command.words):
            return None
    return [c for c in line.commands if c.words]


def _has_option(args: list[Word], options: tuple[str, ...]) -> bool:
    """Whether one of the options is given in any spelling: -o also hides in -no and -ofile, --output in --outp=x, and a leading wildcard can turn into anything."""
    def hit(a: Word) -> bool:
        if a.glob or a.startswith(options):
            return True
        if a.startswith("--") and len(a) > 2:
            return any(o.startswith(a.split("=", 1)[0]) for o in options)
        return a[:1] == "-" and any(len(o) == 2 and o[1] in a[1:] for o in options)
    return any(map(hit, args))


def _plain_repository(cwd: Path, deep: int = 0) -> bool:
    """Whether the settings of the repository around a folder, and of those inside it that it knows of, name no program and no other place. git says itself what they are, which starts nothing: they can be written in more ways than anybody would look for."""
    if not any(os.path.lexists(folder / ".git") for folder in (cwd, *cwd.parents)) and not (cwd / "HEAD").exists():
        return True
    top = next((folder for folder in (cwd, *cwd.parents) if os.path.lexists(folder / ".git")), cwd)
    said = _ask_git(cwd, "config", "--list", "--show-scope", "--includes", "--name-only", "-z")
    if said is None or deep > 3:
        return False
    scopes = iter(said.stdout.decode("utf-8", "replace").split("\0"))
    for scope, name in zip(scopes, scopes):
        section, _, rest = name.partition(".")
        if scope not in ("local", "worktree") or section not in _GIT_ACTS_ON or re.fullmatch(_GIT_ACTS_ON[section], rest):
            continue
        if not deep and name in ("core.fsmonitor", "core.hookspath", "log.showsignature"):         # switched off for a line nobody was asked about, but git does not hand that on to a repository inside this one
            continue
        if name == "core.worktree" and (r := _ask_git(cwd, "rev-parse", "--show-toplevel")) and Path(os.fsdecode(r.stdout.rstrip(b"\n"))).resolve() == top.resolve():       # every submodule has it
            continue
        return False
    held = _ask_git(cwd, "ls-files", "--stage", "-z", "--full-name", "--", ":/")
    if held is None:
        return False
    inside = (top / os.fsdecode(line.partition(b"\t")[2]) for line in held.stdout.split(b"\0") if line.startswith(b"160000 "))
    return all(_plain_repository(folder.resolve(), deep + 1) for folder in inside if os.path.lexists(folder / ".git"))


def _git_reads(args: list[str]) -> bool:
    args = args[1:] if args[:1] == ["--no-pager"] else args
    if not args or _has_option(args[1:], _GIT_WRITING) or any("%G" in a for a in args):       # a signature is checked by gpg, found through a PATH that begins in the project
        return False
    return args[0] in _GIT_READERS or (args[0] in _GIT_LISTS and set(args[1:]) <= _GIT_LISTS[args[0]] and (args[0] != "stash" or len(args) == 2))


def _files(name: str, args: list[Word]) -> list[Word]:
    """The arguments that can name a file."""
    if name in _TEXT_ONLY:
        return [a for a in args if a.wild]
    if name in _PATTERN_FIRST and "--" not in args and not _has_option(args, ("-e", "-f", "--regexp", "--file")):
        text = next((a for a in args if not a.startswith("-")), None)
    else:
        text = next((a for option, a in zip(args, args[1:]) if option == _SEPARATOR.get(name)), None)
    return [a for a in args if a is not text or a.wild]


def _stays_inside(word: Word, root: Path, cwd: Path) -> bool:
    """Whether the files a word names, if it names any, are the project's own and hold no secrets."""
    for part in {word, Word(word.partition("=")[2])} - {""}:
        path = os.path.expanduser(part)
        if path.startswith("~"):        # ~+ and ~- are folders too
            return False
        names = glob.glob(path, root_dir=cwd) if word.wild else [path]
        if len(names) > _MOST_NAMES:
            return False
        for name in names:
            place = cwd / name
            if not os.path.lexists(place):
                continue
            if names_secret(name) or not (place.resolve().is_relative_to(root) or str(place) == "/dev/null"):
                return False
    return True


def _reads_only(words: list[Word], root: Path | None, cwd: Path | None) -> bool:
    name, args = words[0], words[1:]
    if name == "cd":        # what runs next is judged there
        return cwd is not None and len(args) == 1 and not args[0].wild and not args[0].startswith(("~", "-")) and _folder(cwd, args[0]).resolve().is_relative_to(root)
    if root is not None:
        if any((root / ".venv" / "bin" / program).exists() for program in (name, "bash")):
            return False        # the project's own program of that name is meant, and that is no command of the system
        if not all(_stays_inside(a, root, cwd) for a in _files(name, args)):
            return False
    if name in _VERSIONED and (args in (["--version"], ["-V"]) or (args == ["version"] and name in _VERSION_COMMAND)):
        return True
    if name == "git":
        return _git_reads(args) and (cwd is None or _plain_repository(cwd))
    if name == "sed":
        return len(args) >= 2 and args[0] == "-n" and bool(_PRINT_LINES.fullmatch(args[1])) and not any(a.startswith("-") for a in args[2:])
    if name == "exit":
        return all(a.isdecimal() for a in args)
    if name == "uniq":      # a second name is its output file, and on macOS anything after the first name is a name
        return all(re.fullmatch(r"-[cdiu]+", a) for a in args[:-1]) and not any(a.wild for a in args)
    if name == "jq":        # its filters can print koda's own environment
        return not any(re.search(r"\benv\b|\$ENV|\b(import|include)\b", a) or re.fullmatch(r"-[a-zA-Z]*[fL].*|--from-file", a) for a in args)
    if name == "ps":        # e and -E show the environment of every process
        return not any(re.fullmatch(r"-[a-zA-Z]*E[a-zA-Z]*|[a-zA-Z]*e[a-zA-Z]*", a) or "environ" in a for a in args)
    if (follows := _FOLLOWS_LINKS.get(name)) and any(map(follows.fullmatch, args)):
        return False
    if name == "find":
        return not any(a.glob or a.startswith(_WRITING_OPTIONS["find"]) for a in args)
    if name in _WRITING_OPTIONS:
        return not _has_option(args, _WRITING_OPTIONS[name])
    return name in _READERS


def names_private(command: str, root, start: Path | None = None) -> bool:
    """Whether a line names something in the user's home folder outside the project, goes there, or takes a link of the project that leads there. A sandbox that only keeps from writing shows it to whoever asks. start: the folder it runs in, when that is not root."""
    try:
        home, root = Path.home().resolve(), Path(root).resolve()
    except RuntimeError:
        return False
    if home == home.parent:        # a container without one
        return False

    def private(path) -> bool:
        ends = (Path(path).resolve(), Path(os.path.normpath(path)).resolve())       # `cd link/..` comes back to where it was, `cat link/../a` does not
        return any(p.is_relative_to(home) and not p.is_relative_to(root) for p in ends)

    def links_out(folder: Path) -> bool:
        names = (Path(at, name) for at, folders, files in os.walk(folder) for name in (*folders, *files))
        return any(n >= _MOST_NAMES or path.is_symlink() and private(path) for n, path in enumerate(names))

    try:
        for c, here in with_folders(read_line(command).commands, start or root):
            words = c.words[len(keywords(c.words)):]
            if words[:1] in (["cd"], ["pushd"]) and (len(words) == 1 or words[1].startswith(("-", "$", "~"))):
                return True         # alone it goes home
            follows = words and (option := _FOLLOWS_LINKS.get(words[0])) and any(map(option.fullmatch, words[1:]))
            scripts = " ".join([*(w for w in words if re.search(r"[\s'\"(]", w)), *c.given])
            for cwd in here:
                if follows and links_out(cwd) or any(names_private(inner, root, cwd) for inner in c.nested):
                    return True
                for word in (*c.words, *c.reads):
                    for part in {str(word), word.partition("=")[2]} - {""}:
                        names = itertools.islice(glob.iglob(part, root_dir=cwd), _MOST_NAMES) if word.wild else [os.path.expanduser(part)]
                        if any(os.path.lexists(cwd / name) and private(cwd / name) for name in names):
                            return True
                if any(private(cwd / name) for name in re.findall(r"\.\./[^\s'\";|&<>()]*", scripts)):
                    return True
    except (OSError, ValueError):          # not a usable name
        return True
    # As it is spelled anywhere in the line, a script for an interpreter included.
    if re.search(r"\$\{HOME[^}]", command):
        return True
    return any(private(root / os.path.expanduser(re.sub(r"^\$(HOME\b|\{HOME\})", "~", name).split("*")[0]))
               for name in re.findall(r"(?:~|\$HOME\b|\$\{HOME\}|/)[^\s'\";|&<>()]*", command))


def _folder(cwd: Path, target: str) -> Path:
    return Path(os.path.normpath(cwd / target))


def with_folders(commands: list[Command], root: Path | None) -> Iterator[tuple[Command, set[Path]]]:
    """Each command of a line with the folders it can run in."""
    walk = Walk({root})
    for c in commands:
        here = walk.enter(c)
        yield c, here
        if c.words[:1] == ["cd"] and root is not None and len(c.words) == 2:
            walk.leave(c, {_folder(cwd, c.words[1]) for cwd in here}, {cwd for cwd in here if not _folder(cwd, c.words[1]).is_dir()})
        else:
            walk.leave(c, here, here)


def _more_than_reads(command: str, root) -> list[list[Word]] | None:
    """The commands of a line that can do more than print. None when the words alone do not say what will run, or when there are none."""
    commands = simple_commands(command)
    if not commands:
        return None
    root = Path(root).resolve() if root is not None else None
    try:
        return [c.words for c, here in with_folders(commands, root) if not all(_reads_only(c.words, root, cwd) for cwd in here)]
    except (OSError, ValueError):       # not a usable file name
        return None


def is_read_only(command: str, root=None) -> bool:
    """Whether a shell line can only print. Such a line is as harmless as read_file, so nobody is asked."""
    return not check_command(command, root) and _more_than_reads(command, root) == []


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
    return not _TARGETS & {w.rsplit("/", 1)[-1] for w in prefix} or bool(_TARGET_FLAGS.fullmatch(" ".join(words[len(prefix):])))


def _is_check(words: list[str]) -> bool:
    """Whether a command that ends well says something about the project: a test run, a linter, a build. Decided by the program, because grep pytest checks nothing."""
    name, first = words[0].rsplit("/", 1)[-1], words[1:2]
    if (name in ("bash", "sh") and first == ["-n"]) or (name == "node" and first in (["--check"], ["--test"])) or (_PYTHON.fullmatch(name) and first == ["-m"] and words[2:3] in (["py_compile"], ["compileall"], ["doctest"])):
        return True
    prefix = _prefix(words)
    if _RUNS_NOTHING & set(words) or any(map(_WATCHES.fullmatch, words)):
        return False
    if not prefix:
        return bool(_own_check(words))
    if prefix[0] == "git" or _RUNS_ON.match(prefix[-1]):
        return False
    tool = prefix[-1].rsplit("/", 1)[-1]
    return bool(_FORMATTERS[tool] & set(words[len(prefix):])) if tool in _FORMATTERS else tool in _CHECKERS or bool(_CHECK_TASK.search(tool))


def _own_check(words: list[str]) -> str:
    """The name of a check that is a script of the project's own, "" for anything else."""
    for runner in _RUNNERS:
        if tuple(words[:len(runner)]) == runner:
            words = words[len(runner):]
    given = bool(words) and bool(_INTERPRETER.fullmatch(words[0].rsplit("/", 1)[-1]))
    script, *more = words[given:] or [""]
    if not script or script[0] in "-/~$" or not given and "/" not in script:        # a program of the system
        return ""
    name, task = script.rsplit("/", 1)[-1], more[0] if more else ""
    if _OWN_TASK.fullmatch(task) and not _RUNS_ON.match(task):
        return f"{name} {task}"
    return name if _OWN_SCRIPT.fullmatch(name.partition(".")[0]) else "test file" if _TEST_FILE.fullmatch(name) else ""


def check_kind(words: list[str]) -> str:
    """What a check is, whatever starts it: "pytest" for uv run pytest and for python3 -m pytest, "npm run typecheck", "dev test" for ./dev test. "" for what checks nothing, and for a look at the syntax of a file, which is the same in every project."""
    if not words or not _is_check(words):
        return ""
    prefix = _prefix(words)
    if not prefix:
        return _own_check(words)
    for runner in _RUNNERS:
        if prefix[:len(runner)] == runner:
            prefix = prefix[len(runner):]
    return prefix[2] if prefix[1:2] == ("-m",) else " ".join((prefix[0].rsplit("/", 1)[-1], *prefix[1:]))


def check_result(command: str, code: int | None = None) -> str:
    """What the exit code of a line says about the tests, linters and builds in it: "decides" whether they went well, is "unclear" because another command can have given it, or "" when the line runs none. code None: what holds for every code. Lines run with pipefail."""
    commands = read_line(command).commands
    says, can_fail = [], []
    for c in commands:
        words, _, fed = program(c.words)
        name = words[0].rsplit("/", 1)[-1] if words else ""
        if c.nested and not words:      # ( a group ) ends with the code of its last command
            says.append(check_result(c.nested[-1], code))
        else:
            says.append(("unclear" if fed else "decides") if words and _is_check(words) else "")
        can_fail.append(not says[-1] and bool(words or c.nested) and name not in _CANNOT_FAIL and not (c.piped and name in _FILTERS))
    if not any(says):
        return ""
    last = max((i for i, c in enumerate(commands) if c.after in ("", ";")), default=0)       # the code is that of the commands from here on
    if any(says[:last]) or "unclear" in says or any(c.negated or c.background for c in commands[last:]) or any(c.after == "||" for c in commands[last + 1:]):
        return "unclear"
    # 0 proves that every part went well. Any other code can come from any part.
    return "decides" if code == 0 or not any(can_fail[last:]) else "unclear"


def only_looks(command: str, root) -> bool:
    """Whether a line does nothing but print, test, lint and build. A file somebody works on is not changed by that."""
    parts = None if check_command(command, root) else _more_than_reads(command, root)
    return parts is not None and all((words := program(w)[0]) and _is_check(words) for w in parts)


def prints_files(command: Command) -> bool:
    """Whether the output of a command is the content of the files it is given."""
    name, args = command.words[0], command.words[1:]
    return name in _FILE_PRINTERS and not (name == "sed" and _has_option(args, ("-i", "--in-place")))


def _last_first(command: str) -> Iterator[list[Word]]:
    """The programs a line starts, the last one first, each with its arguments. What only reads on behind a pipe is left out."""
    for c in reversed(read_line(command).commands):
        words = program(c.words)[0]
        if c.piped and not (words and _is_check(words)):
            continue
        if words:
            yield words
        else:       # a group, or X=$(...)
            for text in reversed(c.nested):
                yield from _last_first(text)


def _checks_elsewhere(words: list[Word]) -> bool:
    """Whether docker or ssh has a check to run: as words of its own, as a line in one word, or as the service with whose end `docker compose up` ends."""
    return bool(ELSEWHERE & set(words)) and any(w.startswith("--exit-code-from") or _is_check(words[i:]) or " " in w and ends_with_check(w) for i, w in enumerate(words))


def ends_with_check(command: str) -> bool:
    """Whether a line is over when the test run, linter or build in it is, also one in a container or on another machine. What runs behind one can be a server, unless it is known to be over at once."""
    for words in _last_first(command):
        name = words[0].rsplit("/", 1)[-1]
        if name not in _OVER_AT_ONCE or name == "tail" and _has_option(words[1:], ("-f", "-F", "--follow")):
            return _is_check(words) or _checks_elsewhere(words)
    return False


SHELLS_ASKED = ("run_command", "run_readonly_command")      # tools whose command decides, not their name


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
        if name not in SHELLS_ASKED:
            return (name,) in self._allowed("tool")
        command = command_text(args)
        if check_command(command, self._root):
            return False
        if self._allowed("shell") or (command,) in self._allowed("same"):
            return True
        prefixes = [p for value in self._allowed("commands") for p in value]
        parts = _more_than_reads(command, self._root)
        return parts is not None and all(any(_same_check(w, p) for p in prefixes) for w in parts)

    def offers(self, name: str, args) -> list[Scope]:
        """What a person may allow beyond this one call, narrowest first."""
        if name in EDIT_TOOLS:
            return [Scope("edits", "파일 만들기와 고치기")]
        if name in ("delete_path", "undo"):
            return []
        if name not in SHELLS_ASKED:
            return [Scope("tool", f"{name} 도구", (name,))]
        command = command_text(args)
        if check_command(command, self._root):
            return []
        parts = _more_than_reads(command, self._root) or []
        prefixes = [p for w in parts if (p := _prefix(w)) and _same_check(w, p)]
        if parts and len(prefixes) == len(parts):
            unique = tuple(dict.fromkeys(prefixes))
            narrow = Scope("commands", ", ".join(f"`{' '.join(p)} …`" for p in unique) + " 명령", unique)
        else:
            narrow = Scope("same", "글자까지 똑같은 이 명령", (command,))
        return [narrow, Scope("shell", "모든 셸 명령")]


class SessionApprover:
    """approver(name, args) -> bool with a person at the keyboard. ask(name, args, offers, stop) returns True for once, a Scope for the session, anything else for no. stop: an event that takes the question back."""

    def __init__(self, ask, root=None):
        self._ask = ask
        self.grants = Grants(root)
        self._one, self._stop = threading.Lock(), threading.Event()

    def __call__(self, name: str, args) -> bool:
        stop = self._stop
        told = isinstance(args, dict) and WHY in args         # that is said to a person each time, whatever they have allowed for the session
        if not told and self.grants.covers(name, args):
            return True
        with self._one:     # explorers that work side by side can ask at the same moment, and then an answer could reach the wrong question
            if stop.is_set():
                return False
            if not told and self.grants.covers(name, args):      # by the answer to the question before
                return True
            answer = self._ask(name, args, self.grants.offers(name, args), stop)
            if isinstance(answer, Scope):
                self.grants.add(answer)
                return True
            return answer is True

    @property
    def asking(self) -> bool:
        """Whether a question is open right now."""
        return bool(getattr(self._ask, "asking", False))

    def cancel(self) -> None:
        """The turn was stopped: takes back the open question and those that wait behind it."""
        stop, self._stop = self._stop, threading.Event()
        stop.set()
        if take_back := getattr(self._ask, "cancel", None):
            take_back()
