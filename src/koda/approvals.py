"""What koda may run without asking, and what the user allowed for the rest of a session.

Only a command whose words can be read off the line is judged here. Whatever the shell would still change (variables, substitutions, redirects to files, groups,
heredocs) is asked about, so a gap in this file costs a question and not a file. And where the system can do that, what nobody was asked about cannot write.
"""
from __future__ import annotations

import glob
import os
import re
import shlex
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .credentials import names_secret, redact
from .denygate import INTERPRETER, WRITERS, check_command
from .diffs import in_plain_text
from .files import _ask_git
from .shellwords import ASSIGNMENT, SHELLS, WRAPPERS, Command, Walk, Word, program, read_line
from .textfile import visible
from .toolnames import DELETE_TOOLS, EDIT_TOOLS, SHELL_TOOLS
from .words import phrase


# --- what a person reads ---

def command_text(args: dict) -> str:
    """The command run_command will run. Only that argument: what is judged and shown must be what runs."""
    return str(args.get("command") or "")


def acts_on_a_server(name: str, args: dict) -> bool:
    """Whether a render also presses buttons at a server, whose data is the user's. A page opened as a file changes nothing."""
    return name == "render_page" and bool(args.get("script")) and "://" in str(args.get("target") or "")


def preview(name: str, args: dict, why: str = "", who: str = "") -> str:
    """What a person is asked to allow. All of it: nobody can agree to what is left out. why: what koda knows about the call and its words do not say.
    who: the title of the sub-agent that makes it, "" for the agent itself."""
    if name in SHELL_TOOLS:
        text = "$ " + command_text(args)
        if said := " ".join(str(args.get("description") or "").split()):        # below the command, because it only is what the agent says of it
            text += "\n" + phrase("approval.described", text=said[:200])
    elif name in EDIT_TOOLS:
        text = "\n".join([str(args.get("path")), *(in_plain_text(args.get("diff") or "") or [phrase("approval.no_lines")])])
    elif name in DELETE_TOOLS or name == "undo":
        text = "\n".join(str(args[key]) for key in ("about", "path") if args.get(key))
    elif acts_on_a_server(name, args):
        text = phrase("approval.on_a_page", target=args["target"]) + f"\n{args['script']}"
    else:
        text = redact(repr(args))[0]
    return visible("\n".join(filter(None, [who and phrase("approval.who", who=who), why and phrase("approval.mind", why=why), text])))


# --- what only reads ---

# Variables in front of a command that only say how it prints.
_HOW_IT_PRINTS = re.compile(r"LANG|LC_\w+|TZ|COLUMNS|NO_COLOR|FORCE_COLOR")

# Commands that only print, whatever their arguments.
_READERS = {"basename", "cat", "cmp", "column", "comm", "cut", "df", "diff", "dirname", "du", "echo", "egrep", "false", "fgrep", "grep",
            "head", "hexdump", "ls", "lsof", "md5", "nl", "od", "paste", "pgrep", "ps", "pwd", "readlink", "realpath",
            "sha256sum", "shasum", "stat", "strings", "tail", "test", "tr", "true", "type", "uname", "wc", "which", "whoami"}
# Commands that only print unless one of these options is given.
_WRITING_OPTIONS = {
    "find": ("-exec", "-ok", "-delete", "-fprint", "-fls"),
    "jq": ("-f", "--from-file", "-L"),
    "rg": ("--pre", "--hostname-bin", "--search-zip", "-z"),
    "sort": ("-o", "--output", "--compress-program", "--files0-from"),
    "tree": ("-o", "--output"),
    "file": ("-C", "--compile", "-f", "--files-from", "-z", "-Z", "--uncompress"),
    "date": ("-s", "--set"),
    "printf": ("-v",),
}
_GIT_READERS = {"status", "diff", "log", "show", "rev-parse", "ls-files", "ls-tree", "blame", "describe", "shortlog", "grep", "cat-file", "merge-base"}
_GIT_WRITING = ("--output", "--ext-diff", "--textconv", "--open-files-in-pager", "-O", "--show-signature", "--filters", "--submodule")
_GIT_LISTS = {
    "branch": {"-a", "-r", "-v", "-vv", "--list", "--show-current"},
    "remote": {"-v"},
    "tag": {"-l", "--list"},
}
# Settings by which a repository names a program that git starts when it only shows something. A clone brings none, an unpacked archive can.
_STARTS_A_PROGRAM = re.compile(
    r"diff\.external|diff\..*\.(command|textconv)|filter\..*\.(clean|smudge|process)|gpg\.(.*\.)?program|core\.alternaterefscommand", re.I)
_PRINT_LINES = re.compile(r"(\d+(,(\d+|\$))?p;?\s*)+")
# Arguments that are text, whatever files there are: all of them, the first one, the one behind an option.
_TEXT_ONLY = {"basename", "dirname", "echo", "printf", "tr"}
_PATTERN_FIRST = {"egrep", "fgrep", "grep", "rg"}


def simple_commands(text: str) -> list[Command] | None:
    """The commands of a shell line. None when the words alone do not say what will run or when output goes to a file."""
    line = read_line(text)
    if not line.plain:
        return None
    for command in line.commands:
        while command.words and (m := ASSIGNMENT.match(command.words[0])) and _HOW_IT_PRINTS.fullmatch(m[1]):
            command.words = command.words[1:]
        if any(target != "/dev/null" for target in command.writes) or (command.writes and not command.words):
            return None
    return [c for c in line.commands if c.words]


def _has_option(args: list[Word], options: tuple[str, ...]) -> bool:
    """Whether one of the options is given in any spelling: -o also hides in -no and -ofile, --output in --outp=x, and a leading wildcard can be anything."""
    def hit(a: Word) -> bool:
        if a.glob or a.startswith(options):
            return True
        if a.startswith("--") and len(a) > 2:
            return any(o.startswith(a.split("=", 1)[0]) for o in options)
        return a[:1] == "-" and any(len(o) == 2 and o[1] in a[1:] for o in options)
    return any(map(hit, args))


def _starts_nothing(cwd: Path) -> bool:
    """Whether the settings of the repository around a folder name no program and no other folder to look at. See also _GIT_STARTS_NOTHING in tools/shell.py."""
    top = next((folder for folder in (cwd, *cwd.parents) if os.path.lexists(folder / ".git")), None)
    if top is None:
        return True
    if not (said := _ask_git(cwd, "config", "--list", "--show-scope", "--includes", "--name-only", "-z")):
        return False
    parts = iter(os.fsdecode(said.stdout).split("\0"))
    names = {name for scope, name in zip(parts, parts) if scope in ("local", "worktree")}
    if any(map(_STARTS_A_PROGRAM.fullmatch, names)):
        return False
    if "core.worktree" not in names:
        return True
    shown = _ask_git(cwd, "rev-parse", "--show-toplevel")       # every submodule has that setting, and names itself
    return bool(shown) and Path(os.fsdecode(shown.stdout.rstrip(b"\n"))).resolve() == top.resolve()


def _git_reads(args: list[Word]) -> bool:
    args = args[1:] if args[:1] == ["--no-pager"] else args
    if not args or _has_option(args[1:], _GIT_WRITING):
        return False
    if any(map(names_secret, _files(args[0], args[1:]))):       # git log -p shows it long after the file is gone
        return False
    if args[0] == "stash":
        return args[1:] == ["list"]
    return args[0] in _GIT_READERS or args[0] in _GIT_LISTS and set(args[1:]) <= _GIT_LISTS[args[0]]


def _files(name: str, args: list[Word]) -> list[Word]:
    """The arguments that can name a file."""
    if name in _TEXT_ONLY:
        return [a for a in args if a.wild]
    pattern = None
    if name in _PATTERN_FIRST and "--" not in args and not _has_option(args, ("-e", "-f", "--regexp", "--file")):
        pattern = next((a for a in args if not a.startswith("-")), None)
    return [a for a in args if a is not pattern or a.wild]


def _stays_inside(word: Word, root: Path, cwd: Path) -> bool:
    """Whether the files a word names, if it names any, are the project's own."""
    for part in {word, Word(word.partition("=")[2])} - {""}:
        path = os.path.expanduser(part)
        if path.startswith("~"):        # ~+ and ~- are folders too
            return False
        places = [os.path.join(cwd, name) for name in (glob.glob(path, root_dir=cwd) if word.wild else [path])]
        if word.wild:       # it can stand for 60,000 names. Only the folders they are in, and those that lead elsewhere, have to be looked up
            places = {*map(os.path.dirname, places), *(p for p in places if os.path.islink(p) or p.endswith("/.."))}
        if not all(p == "/dev/null" or Path(p).resolve().is_relative_to(root) for p in places if os.path.lexists(p)):
            return False
    return True


def _reads_only(words: list[Word], root: Path | None, cwd: Path | None) -> bool:
    name, args = words[0], words[1:]
    if name == "cd":        # what runs next is judged there
        plain = cwd is not None and len(args) == 1 and not args[0].wild and not args[0].startswith(("~", "-"))
        return plain and _folder(cwd, args[0]).resolve().is_relative_to(root)
    if root is not None and not all(_stays_inside(a, root, cwd) for a in _files(name, args)):
        return False
    if INTERPRETER.fullmatch(name):
        return args in (["--version"], ["-V"], ["-v"])
    if name in ("which", "type") and root is not None and any((root / p).resolve().is_relative_to(root) for p in os.environ.get("PATH", "").split(os.pathsep) if p):
        return False        # such a folder is left out of PATH for what nobody was asked about, and the answer would be wrong
    if name == "git":
        return _git_reads(args) and (cwd is None or _starts_nothing(cwd))
    if name == "sed":
        return len(args) >= 2 and args[0] == "-n" and bool(_PRINT_LINES.fullmatch(args[1])) and not any(a.startswith("-") for a in args[2:])
    if name == "exit":
        return all(a.isdecimal() for a in args)
    if name == "uniq":      # a second name is its output file, and on macOS anything after the first name is a name
        return all(re.fullmatch(r"-[cdiu]+", a) for a in args[:-1]) and not any(a.wild for a in args)
    if name == "jq" and any(re.search(r"\b(import|include)\b", a) for a in args):       # a filter can read any .json with these
        return False
    if name == "ps":        # e and -E show the environment of every process
        return not any(re.fullmatch(r"-[a-zA-Z]*E[a-zA-Z]*|[a-zA-Z]*e[a-zA-Z]*", a) or "environ" in a for a in args)
    if name == "find":
        return not any(a.glob or a.startswith(_WRITING_OPTIONS["find"]) for a in args)
    if name in _WRITING_OPTIONS:
        return not _has_option(args, _WRITING_OPTIONS[name])
    return name in _READERS


def _folder(cwd: Path, target: str) -> Path:
    return Path(os.path.normpath(cwd / target))


def with_folders(commands: list[Command], root: Path | None) -> Iterator[tuple[Command, set[Path]]]:
    """Each command of a line with the folders it can run in."""
    walk = Walk({root})
    for c in commands:
        here = walk.enter(c)
        yield c, here
        words = program(c.words)[0]
        walk.leave(c, {_folder(cwd, words[1]) for cwd in here} if root is not None and words[:1] == ["cd"] and len(words) == 2 else None)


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


def looks_into_home(command: str, root) -> bool:
    """Whether a line goes to the user's home folder or names something in it that is not the project's. What only keeps from writing would show it."""
    root, home = Path(root).resolve(), Path(os.path.expanduser("~")).resolve()
    at_home = re.compile(rf"(?:~|\$HOME|\$\{{HOME\}}|{re.escape(os.path.expanduser('~'))})/[^\s'\"()]*")          # also in code for an interpreter

    def private(word: str, cwd: Path) -> bool:
        paths = [os.path.expanduser(re.sub(r"^\$\{?HOME\}?", "~", name)) for name in {str(word), *at_home.findall(word)}]
        found = (Path(cwd, name) for path in paths for name in (glob.glob(path, root_dir=cwd) if getattr(word, "wild", False) else [path]))
        return any(os.path.lexists(p) and p.resolve().is_relative_to(home) and not p.resolve().is_relative_to(root) for p in found)

    try:
        for c, here in with_folders(read_line(command).commands, root):
            words = program(c.words)[0]
            if words == ["cd"] or any(looks_into_home(inner, root) for inner in c.nested) or any(private(w, cwd) for cwd in here for w in (*words[1:], *c.reads, *c.given)):
                return True
    except (OSError, ValueError):       # not a usable file name
        return True
    return False


# --- what the user has allowed for the session ---

_MOST_IN_A_QUESTION = 3         # commands. Nobody reads more of them before a yes
_AS_TOLD = {*WRITERS, "rm", "source", ".", "eval"}       # what they do is said by their arguments alone, so a yes to one call is none to the next


def _kinds(words: list[Word], root: Path | None) -> list[tuple[str, ...]]:
    """The words by which a command is allowed, once without the files of the project and once with them, because a file can come to be in between.
    One behind `run` is a program and counts. Empty for a program that does whatever its arguments say."""
    names = [w.rsplit("/", 1)[-1] for w in words]
    at = next((i for i, w in enumerate(words) if not ASSIGNMENT.match(w)), None)
    if at is None or names[at] in _AS_TOLD:
        return []
    if any(name in SHELLS or name in WRAPPERS or INTERPRETER.fullmatch(name) and after != "-m" for name, after in zip(names, [*words[1:], ""])):
        return []

    def is_file(word: str) -> bool:
        return root is not None and ("/" in word or "." in word) and os.path.lexists(root / word) and _stays_inside(Word(word), root, root)

    told = [w for before, w in zip(words[at:], words[at + 1:]) if before in ("run", "exec") or not is_file(w)]
    return [(*words[:at + 1], *told), tuple(words)]


@dataclass(frozen=True)
class Scope:
    """Something the user can allow until the session ends."""

    kind: str               # edits | commands | same | shell | tool
    label: str              # what the user reads
    value: tuple = ()


class Grants:
    """What one session may do without asking again. Nothing here outlives the session, and nothing covers a command the deny gate wants a person to look at."""

    def __init__(self, root=None):
        self._root = Path(root).resolve() if root is not None else None
        self.scopes: list[Scope] = []

    def add(self, scope: Scope) -> None:
        if scope not in self.scopes:
            self.scopes.append(scope)

    def _allowed(self, kind: str) -> set:
        return {value for s in self.scopes if s.kind == kind for value in s.value or ("",)}

    def covers(self, name: str, args: dict) -> bool:
        if name in EDIT_TOOLS:
            return bool(self._allowed("edits"))
        if name not in SHELL_TOOLS:
            return name in self._allowed("tool")
        command = command_text(args)
        if check_command(command, self._root):
            return False
        if self._allowed("shell") or command in self._allowed("same"):
            return True
        parts = _more_than_reads(command, self._root)
        return parts is not None and all(self._allowed("commands") & set(_kinds(words, self._root)) for words in parts)

    def offers(self, name: str, args: dict) -> list[Scope]:
        """What a person may allow beyond this one call, narrowest first."""
        if name in EDIT_TOOLS:
            return [Scope("edits", phrase("approval.edits"))]
        if name in DELETE_TOOLS or name == "undo":
            return []
        if name not in SHELL_TOOLS:
            return [Scope("tool", phrase("approval.tool", tool=name), (name,))]
        command = command_text(args)
        if check_command(command, self._root):
            return []
        narrow = Scope("same", phrase("approval.same_command"), (command,))
        kinds = [_kinds(words, self._root) for words in _more_than_reads(command, self._root) or []]
        said = dict.fromkeys(f"`{_begins(shlex.join(both[0]))} …`" for both in kinds if both)
        if kinds and all(kinds) and len(said) <= _MOST_IN_A_QUESTION:
            with_files = any(without != whole for without, whole in kinds)
            narrow = Scope("commands", phrase("approval.commands_and_files" if with_files else "approval.commands", commands=visible(", ".join(said))), tuple(k for both in kinds for k in both))
        return [narrow, Scope("shell", phrase("approval.all_commands"))]


def _begins(command: str, most: int = 60) -> str:
    """The words a kind of command begins with. The whole command stands above them, and a commit message among them can be a page."""
    words = " ".join(command.split())
    return words if len(words) <= most else words[:most].rstrip()


@dataclass(frozen=True)
class Changed:
    """A yes to another command than the agent has asked for: the one the person has made of it."""

    command: str


class SessionApprover:
    """approver(name, args, why) with a person at the keyboard: True or a Changed for yes, False for no, None when they have written something instead, which
    reaches the agent like whatever else they say. why: what koda has to say about a call, which is heard each time, whatever was allowed.
    ask(name, args, offers, stop, why) returns the same, or a Scope for the session. stop: an event that takes the question back."""

    def __init__(self, ask, root=None, *, grants: Grants | None = None):
        self._ask = ask
        self.grants = grants if grants is not None else Grants(root)
        self._one, self._stop = threading.Lock(), threading.Event()
        self._closed = False

    def __call__(self, name: str, args: dict, why: str = "") -> bool | Changed | None:
        stop = self._stop
        if self.allowed(name, args, why):
            return not stop.is_set()
        with self._one:     # explorers that work side by side can ask at the same moment, and then an answer could reach the wrong question
            if self._closed or stop.is_set():
                return False
            if self.allowed(name, args, why):       # by the answer to the question before
                return not stop.is_set()
            answer = self._ask(name, args, self.grants.offers(name, args), stop, why)
            if self._closed or stop.is_set():
                return False
            if isinstance(answer, Scope):
                self.grants.add(answer)
                return True
            return answer if answer is None or isinstance(answer, Changed) else answer is True

    def allowed(self, name: str, args: dict, why: str = "") -> bool:
        """For the session, so nobody is asked."""
        return not why and self.grants.covers(name, args) and not self._closed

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

    def close(self) -> None:
        """Retire a turn's callback. The next turn can still use the session's grants."""
        self._closed = True
        self.cancel()
