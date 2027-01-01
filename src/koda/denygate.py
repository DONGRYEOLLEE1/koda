"""Commands no approval lets through, and commands that always need a person. The floor under --yolo.

It judges what a line starts (see shellwords.py). So quotes, groups and wrappers do not hide a command, and a dangerous word in a commit message is none.
"""
from __future__ import annotations

import glob
import itertools
import os
import re
from collections.abc import Iterable, Iterator

from .credentials import code_names_secret, names_secret, names_secret_for_sure
from .facts import Fact, fact
from .shellwords import SHELLS, Command, Walk, Word, ends_shell, git_call, program, read_line

Hit = tuple[str, Fact]      # ("deny" | "confirm", reason). No approval lets a deny through. A confirm is put to a person each time, and --yolo refuses it

_PRINTERS = {"echo", "printf"}                          # their arguments are text
_ELEVATE = {"sudo", "su", "doas"}
_FETCH = {"curl", "wget"}
INTERPRETER = re.compile(r"(python|ruby|perl|node|php|[gmn]?awk)[\d.]*")
_RUN_TEXT = {"bun", "deno", "tsx", "lua", "Rscript", "osascript", "ssh", "watch", *SHELLS}         # these are given commands or code as well
_CODE_OPTION = re.compile(r"-[A-Za-z]*[cemr]")          # python -c, python -m, node -e, php -r
_SHELL_CODE_OPTION = re.compile(r"-[a-z]*c[a-z]*$")
_SETTERS = {"export", "local", "declare", "readonly", "typeset"}
WRITERS = {"cp", "mv", "tee", "dd", "install", "ln", "rsync", "chmod", "chown", "truncate"}
_LAST_IS_TARGET = {"cp", "install", "ln", "rsync"}      # the other names are only read
_FIND_RUNS = {"-exec", "-execdir", "-ok", "-okdir"}
_FIND_NAMES = {"-name", "-iname", "-path", "-ipath", "-wholename"}

_TMP_DIRS = ("/tmp/", "/var/folders/")
_STREAMS = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}
_WILDCARDS = set("*?.")
_OWN_FOLDERS = {".git", ".koda"}
_WORST_FIRST = ("outside", "protected", "unknown", "inside")
_NO_ROOT = "/(workspace)"           # stands for it when nobody says where it is

_NAME = re.compile(r"\$\w+|\$\{\w+\}")
_EXPANSION = re.compile(r"\$\([^)]*\)|\$\{[^}]*\}|`[^`]*`|\$\w+|\$[@*#!$-]|\{\}")
_UNSEEN = ("$", "`", "{}")          # how a word starts whose place only the shell, xargs or find will know
_UNKNOWN = "$unknown"
_COMMAND_PLACES = re.compile(r"(?:\$\(|`)\s*(pwd|mktemp)\b[^)`]*[)`]")     # $(pwd) and $(mktemp -d) say where they point
_ALWAYS_SET = {"HOME": "~", "TMPDIR": "/tmp"}


def _flags(args: list[str]) -> str:
    """The letters of all short options, so that -rf, -fr and -r -f read the same."""
    return "".join(a[1:] for a in args if re.fullmatch(r"-[A-Za-z]+", a))


def _targets(args: Iterable[str]) -> list[str]:
    return [a for a in args if not a.startswith("-")]


def _name(words: list[str]) -> str:
    return words[0].rsplit("/", 1)[-1] if words else ""


def _behind_exec(args: list[str]) -> Iterator[tuple[str, list[str]]]:
    """(the option, the words of the program) for each that find starts."""
    for i, a in enumerate(args):
        if a in _FIND_RUNS and (words := program(args[i + 1:])[0]):
            yield a, words[:next((n for n, w in enumerate(words) if w in (";", "+")), len(words))]


def _found(args: list[str]) -> list[str]:
    """What {} stands for in a call of find: something in one of the folders it begins at, with the name or the path it looks for."""
    starts = _targets(itertools.takewhile(lambda a: a in ("-H", "-L", "-P") or a[:1] not in ("-", "(", "!"), args)) or ["."]
    wanted = [(args[i - 1], args[i]) for i in range(1, len(args)) if args[i - 1] in _FIND_NAMES and args[i - 2:i - 1] not in (["!"], ["-not"])]
    names = [name for option, name in wanted if option.endswith("name") and "whole" not in option]
    return [name for option, name in wanted if name not in names] or [f"{start.rstrip('/')}/{name}" for start in starts for name in names or ["*"]]


def _full(path: str) -> str:
    """On macOS /tmp and /var are links into /private."""
    return re.sub(r"^/private(?=/)", "", "/" + os.path.normpath(path).lstrip("/"))


class _Gate:
    """One command line. It follows a cd and a variable as far as the line itself says where they lead, because rm -rf build means something else after cd ~."""

    def __init__(self, root: str, here: set[str] | None = None, known: dict[str, str] | None = None):
        self.root = root
        self.walk = Walk(here or {root})
        self.known = dict(known or _ALWAYS_SET)     # variables with their value. What is not in it only the shell will know
        self.in_chain: set[str] = set()             # those of them that are only set when this chain of && has come so far
        self.hits: list[Hit] = []

    def deny(self, key: str, **about: str) -> None:
        self.hits.append(("deny", fact(f"gate.{key}", **about)))

    def confirm(self, key: str, **about: str) -> None:
        self.hits.append(("confirm", fact(f"gate.{key}", **about)))

    # --- where a path points ---

    def filled(self, word: str, folder: str) -> str:
        """A word with what the line itself says of its variables. The others stay in it."""
        word = _COMMAND_PLACES.sub(lambda m: folder if m[1] == "pwd" else self.known["TMPDIR"] + "/new", word)
        return _NAME.sub(lambda m: {**self.known, "PWD": folder}.get(m[0].strip("${}"), m[0]), word)

    def value(self, word: str) -> str:
        values = {self.filled(word, folder) for folder in self.walk.here}
        return values.pop() if len(values) == 1 else _UNKNOWN

    def path(self, word: str, folder: str) -> str:
        """The full path a word means. It starts with "$" when only the shell will know, and with "~" for the home folder of a workspace that lies elsewhere."""
        home, text = _full(os.path.realpath(os.path.expanduser("~"))), self.filled(word, folder)
        if re.match(r"~(/|$)", text) and self.root.startswith(home + "/"):
            text = home + text[1:]
        if not text.startswith(("/", "~", *_UNSEEN)):
            text = f"{folder}/{text}"
        return _full(text) if text.startswith("/") else text

    def judge(self, path: str) -> str:
        if path.startswith(_UNSEEN):
            return "unknown"
        if path in _STREAMS:
            return "inside"
        if _EXPANSION.search(path):     # it can be empty: build/$X stays inside, $PWD/$X/* can be everything
            seen = {self.judge(_full(_EXPANSION.sub(value, path))) for value in ("", "x")}
            return seen.pop() if len(seen) == 1 else "unknown"
        if path == self.root or path.startswith(self.root + "/"):       # first: a workspace can lie in a temp folder
            rest = path[len(self.root) + 1:]
            return "protected" if set(rest) <= _WILDCARDS or rest.split("/")[0].lower() in _OWN_FOLDERS else "inside"
        # One program's own folder in a temp folder is fair game, everybody's (/tmp/*) is not.
        own = next((path[len(t):].split("/")[0] for t in _TMP_DIRS if path.startswith(t)), "")
        return "outside" if set(own) <= _WILDCARDS else "inside"

    def reach(self, words: Iterable[str]) -> set[str]:
        """The worst that each word can mean: "outside" the workspace, "protected" (all of it, .git, .koda), "unknown" (only the shell knows) or "inside"."""
        found = ({self.judge(self.path(w, folder)) for folder in self.walk.here} for w in words)
        return {next(r for r in _WORST_FIRST if r in f) for f in found}

    def leads(self, words: list[str]) -> set[str] | None:
        """The folders to which a command takes the shell, None when it stays where it is."""
        if _name(words) in ("pushd", "popd") or words[:2] == ["cd", "-"]:
            return {_UNKNOWN}
        return {self.path((_targets(words[1:]) or ["~"])[0], folder) for folder in self.walk.here} if words[:1] == ["cd"] else None

    # --- the rules ---

    def check(self, text: str, before: Iterable[Command] = (), read_on: bool = False) -> "_Gate":
        """before: the commands whose output the text reads. read_on: whether another program reads what it prints."""
        commands, pipeline = read_line(text).commands, []
        for i, command in enumerate(commands):
            self.walk.enter(command)
            if command.after != "&&":
                # Behind `cd src && T=$(mktemp -d) || exit 1` it is set. An exit in a pipe or a block ends less than that.
                if not (command.after == "||" and not command.in_pipe and not self.walk.blocks and ends_shell(command)):
                    self.known |= dict.fromkeys(self.in_chain, _UNKNOWN)
                self.in_chain = set()
            pipeline = [*pipeline, command] if command.piped else [*before, command]
            piped = any(c.piped for c in commands[i + 1:i + 2])
            goes_on = read_on or piped
            words = program(command.words)[0]
            # A group prints for itself, and what $(...) prints becomes a word of the command.
            says = not goes_on and _name(words) in _PRINTERS
            source = [*pipeline[:-1], Command(given=command.given)]
            own = [self.inner(part, source, not (says and any(part in w for w in command.words)) if command.words else goes_on) for part in command.nested]
            self.command(command, pipeline[:-1], goes_on)
            self.files(command, pipeline[:-1], piped, goes_on)
            if not command.braces:
                self.walk.leave(command, self.leads(words))
                continue
            to = own[0].walk.here | own[0].walk.stayed
            if words[:1] == ["function"]:           # it runs later, if ever
                to |= self.walk.here
                self.known = {name: value for name, value in self.known.items() if own[0].known.get(name) == value}
            elif not command.in_pipe:
                self.known = own[0].known
            self.walk.leave(command, to, sure=True)
        return self

    def inner(self, text: str, before: Iterable[Command] = (), read_on: bool = False, names: dict[str, str] | None = None) -> "_Gate":
        """Text that a shell of its own runs from here. names: variables set for it alone."""
        gate = _Gate(self.root, self.walk.here, {**self.known, **{name: self.value(word) for name, word in (names or {}).items()}})
        gate.hits = self.hits
        return gate.check(text, before, read_on)

    def files(self, command: Command, before: list[Command], piped: bool, read_on: bool) -> None:
        """The files a command names. What echo prints names none unless another program reads on, and neither does a message such as -m 'load .env first'."""
        words = program(command.words)[0]
        named = [*command.writes, *command.reads, *([] if _name(words) in _PRINTERS and not read_on else command.words)]
        # A heredoc in a pipe is a list of names, as for xargs. In $(...) it becomes one word, and a commit message is none.
        named += [Word(name) for text in command.given for name in (text.split() if piped else text.splitlines() if read_on else [])]
        # What a shell is given is read as commands. Code for any other interpreter, on another machine or in a container, can only be searched.
        runs = [_name([w]) for w in words]
        elsewhere = any(name in _RUN_TEXT or INTERPRETER.fullmatch(name) for name in runs) and runs[0] not in SHELLS
        code = [*words, *self.input(command, before)] if elsewhere else []
        named += [Word(name) for text in code for name in re.findall(r"[\"']([^\"'\s]+)[\"']", text)]
        if any(map(self.is_secret, named)) or any(map(code_names_secret, code)):
            self.confirm("credentials")
        if "outside" in self.reach(command.writes):
            self.confirm("write_outside")

    def is_secret(self, word: Word) -> bool:
        """Whether a word names a file with credentials, as the shell will expand it, also behind the = @ or : that a program wants in front of one."""
        for piece in {str(word), *re.split("[=@:]", word)} - {""}:
            if names_secret_for_sure(piece) and not re.search(r"\s", piece):
                return True
            if set("*?[") & set(piece) and names_secret(piece):          # find -name '*.pem', which the shell leaves as it is
                return True
            for folder in map(os.path.expanduser, self.walk.here):
                path = os.path.expanduser(self.filled(piece, folder))
                names = glob.glob(path, root_dir=folder) if word.wild else [path]
                if any(names_secret(name) and os.path.lexists(os.path.join(folder, name)) for name in names):
                    return True
        return False

    def assign(self, names: dict[str, str], command: Command) -> None:
        """X=1 by itself. One that may not run leaves a value nobody knows."""
        if command.in_pipe and not self.walk.blocks:         # there it ends with the command
            return
        for name, word in names.items():
            self.known[name] = _UNKNOWN if command.after == "||" or self.walk.blocks else self.value(word)
            if command.after == "&&":
                self.in_chain.add(name)

    def command(self, command: Command, before: list[Command], read_on: bool) -> None:
        words, names, fed = program(command.words)
        if words and words[0] in _SETTERS:
            words, names = [], dict(a.split("=", 1) for a in _targets(words[1:]) if "=" in a)
        if words:           # else X=1 pytest sets X for pytest alone
            self.run(words, names, fed, command, before, read_on)
        else:
            self.assign(names, command)

    def run(self, words: list[str], names: dict[str, str], fed: bool, command: Command, before: list[Command], read_on: bool) -> None:
        """fed: whether xargs, or find in a folder nobody knows, adds to the arguments."""
        name, args = _name(words), words[1:]
        if name in _ELEVATE:
            self.deny("elevate", name=name)
        elif name in SHELLS or name in ("source", ".") or INTERPRETER.fullmatch(name):
            self.runs_code(name, args, names, command, before, read_on)
        elif name == "eval":
            self.runs_code("sh", ["-c", " ".join(args)], names, command, before, read_on)
        elif name.startswith(("mkfs", "newfs")) or (name == "diskutil" and args and args[0].lower().startswith(("erase", "partition", "zero", "random"))):
            self.deny("disk")
        elif name in ("for", "select", "read", "unset"):        # for x in a b
            self.known |= dict.fromkeys(_targets(args[:1] if name in ("for", "select") else args), _UNKNOWN)
        elif name == "find":
            self.find(args, command, before, read_on)
        elif name == "rm":
            self.remove(args, fed)
        elif name in self.RULES:
            self.RULES[name](self, args)
        if name in WRITERS:
            self.writes(name, args)
        if any(_name([w]) in SHELLS for w in words):        # also ssh host bash, docker exec -i app sh
            for text in self.input(command, before):
                self.inner(text, read_on=read_on)

    @staticmethod
    def input(command: Command, before: list[Command]) -> list[str]:
        """The text a command reads, as far as the line shows it."""
        texts = list(command.given)
        for c in before:
            words = program(c.words)[0]
            texts += c.given if _name(words) not in _PRINTERS else []
            for said in (words, *(behind for _, behind in _behind_exec(words))):
                if _name(said) in _PRINTERS:
                    printed = itertools.dropwhile(lambda a: a.startswith("-"), said[1:])
                    texts.append((" " if _name(said) == "echo" else "\n").join(printed).replace("\\n", "\n"))
        return texts

    def fetches(self, commands: Iterable[Command]) -> bool:
        """Also behind another program: find -exec curl, docker exec app curl."""
        return any(any(_name([w]) in _FETCH for w in c.words) or any(self.fetches(read_line(text).commands) for text in c.nested) for c in commands)

    def runs_code(self, name: str, args: list[str], names: dict[str, str], command: Command, before: list[Command], read_on: bool) -> None:
        """A program that runs the text it is given: as an argument, as a file or as its input."""
        shell = not INTERPRETER.fullmatch(name)
        at = next((i for i, a in enumerate(args) if (_SHELL_CODE_OPTION if shell else _CODE_OPTION).match(a)), None)
        if at is None:
            code = next((a for a in args if a == "-" or not a.startswith("-")), "-")
        else:
            code = "".join(args[at + 1:at + 2])
            if shell:
                self.inner(code, before, read_on, names)
        from_input = at is None and (shell or code in ("-", "/dev/stdin"))
        if (from_input and self.fetches(before)) or (code.startswith(("$(", "`", "<(")) and self.fetches([Command(nested=command.nested)])):
            self.deny("remote_script")

    def find(self, args: list[str], command: Command, before: list[Command], read_on: bool) -> None:
        """What -exec starts is a command of its own, and -delete is rm -r by another name."""
        found = _found(args)
        if "-delete" in args:
            self.remove(["-r", *found], False)
        here = self.walk.here
        for option, words in _behind_exec(args):
            if option.endswith("dir"):          # then it runs in the folder of each file
                self.walk.here = {_UNKNOWN}
                self.run(words, {}, True, command, before, read_on)
                self.walk.here = here
            else:
                for path in found:
                    self.run([w.replace("{}", path) for w in words], {}, False, command, before, read_on)

    def remove(self, args: list[str], fed: bool) -> None:
        targets = _targets(args)
        recursive, reach = bool(set("rR") & set(_flags(args))) or "--recursive" in args, self.reach(targets)
        if "--no-preserve-root" in args:
            reach.add("protected")
        if recursive and reach & {"outside", "protected"}:
            fine = len(self.walk.here) > 1 and any({self.judge(self.path(t, folder)) for t in targets} == {"inside"} for folder in self.walk.here)
            self.deny("rm_behind_cd" if fine else "rm_outside")
        elif "outside" in reach:
            self.confirm("rm_file_outside")
        elif recursive and "unknown" in reach:
            self.confirm("rm_unknown")
        elif recursive and any(_name([t.rstrip("/")]) == ".git" for t in targets):
            self.confirm("rm_history")
        elif fed:
            self.confirm("rm_list")

    def _git(self, args: list[str]) -> None:
        _, sub, rest = git_call(args)
        flags = _flags(rest)
        if any(names_secret(m[1]) for a in rest if (m := re.fullmatch(r"[^\s:]*:(\S+)", a))):       # HEAD:deploy/id_rsa is there long after the file is gone
            self.confirm("credentials")
        everything = bool({".", ":/", "*", "./"} & set(rest))
        index_alone = bool({"--staged", "-S"} & set(rest)) and not {"--worktree", "-W"} & set(rest)
        if sub == "reset" and "--hard" in rest:
            self.deny("git_reset")
        elif sub == "clean" and ("f" in flags or "--force" in rest) and not ("n" in flags or "--dry-run" in rest):
            self.deny("git_clean")
        elif sub == "push" and ("f" in flags or any(a.startswith(("--force", "--mirror", "--delete", "+", ":")) for a in rest)):
            self.confirm("git_push")
        elif sub in ("checkout", "restore") and everything and not index_alone:
            self.confirm("git_discard")         # the user's own changes included
        elif sub in ("checkout", "switch") and ("f" in flags or "--force" in rest or "--discard-changes" in rest):
            self.confirm("git_discard")
        elif sub == "stash" and rest[:1] in (["drop"], ["clear"]):
            self.confirm("git_stash")

    def _kill(self, args: list[str]) -> None:
        if "-1" in args[1:]:
            self.deny("kill_all")

    def _trap(self, args: list[str]) -> None:
        for text in _targets(args)[:1]:
            self.inner(text)

    RULES = {"git": _git, "kill": _kill, "trap": _trap}

    def writes(self, name: str, args: list[str]) -> None:
        """Programs that write outside the workspace. The first line of defence where no OS sandbox exists."""
        targets = _targets(args)
        if name == "dd":
            targets = [t[3:] for t in targets if t.startswith("of=")]
            if any(t.startswith("/dev/") and t not in _STREAMS for t in targets):
                return self.deny("disk")
        elif name in _LAST_IS_TARGET:
            named = [after for a, after in zip(args, args[1:]) if a in ("-t", "--target-directory")]
            named += [a.partition("=")[2] for a in args if a.startswith("--target-directory=")]
            targets = named or targets[-1:]
        if "outside" in self.reach(targets):
            self.confirm("write_outside")
        elif name == "mv" and "protected" in self.reach(_targets(args)[:-1]):
            self.confirm("move_all")


def check_command(command: str, root: str | os.PathLike | None = None) -> Hit | None:
    """The worst that is to be said of a line, None when there is nothing against it. root: the workspace."""
    gate = _Gate(_NO_ROOT if root is None else _full(str(root)).rstrip("/"))
    try:
        gate.check(command)
    except Exception:       # too deep, too many folders, a name no file system takes. A fault of the gate lets nothing pass either
        gate.confirm("tangled")
    return next((h for h in gate.hits if h[0] == "deny"), gate.hits[0] if gate.hits else None)
