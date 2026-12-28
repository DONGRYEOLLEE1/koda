"""A shell line read as words: which programs it starts, with which arguments and into which files. The deny gate and the approval rules both build on it.

It does not have to understand all of bash. Whatever the words do not show (a variable, a substitution, a group, a heredoc, a background job) clears Line.plain,
and a caller that needs certainty then asks a person.
"""
from __future__ import annotations

import itertools
import os
import re
from dataclasses import dataclass, field

_VARIABLE = re.compile(r"\$\w+|\$[@*#!$-]|\$\{[^}$`]*\}?")       # ${X:-$(b)} is read on at the $
_BACKTICKS = re.compile(r"(?:\\.|[^`\\])*", re.S)
_TEXT = re.compile(r"[^\\$`\"]+")
_BRACES = re.compile(r"(?<!\$)\{([^{}]*,[^{}]*)\}")
_REDIRECT = re.compile(r"&>>?|>>|>\||>&|<&|<>|<<<|<<-?|>|<")
_HEREDOC_WORD = re.compile(r"[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|\\?([\w.-]+))")
_DESCRIPTOR = re.compile(r"[ \t]*(\d+|-)(?=[ \t\n;|&<>()]|$)")      # 2>&1. With anything else attached it is a file name
# White space to Python but part of a word to the shell, or characters that have no business in a command.
_ODD = re.compile(r"[^\S \t\n]|[\x00-\x08\x0e-\x1f\x7f]")


class Word(str):
    """One argument, without its quotes. wild: it holds an unquoted wildcard and can become several file names.
    glob: it starts with one, so a name it becomes can look like an option."""

    glob = wild = False


@dataclass
class Command:
    words: list[Word] = field(default_factory=list)
    writes: list[Word] = field(default_factory=list)        # files its output goes to
    reads: list[Word] = field(default_factory=list)         # files its input comes from
    given: list[str] = field(default_factory=list)          # text it gets as input: a heredoc or <<< text
    nested: list[str] = field(default_factory=list)         # command text that runs for it in a shell of its own: $(...), `...`, <(...), ( ... ), ... &
    after: str = ""                                         # what joins it to the command before it: && || | ;
    in_pipe: bool = False                                   # a cd or a variable there ends with it
    braces: bool = False                                    # nested is a { group; }, which runs in the same shell

    def __bool__(self) -> bool:
        return any((self.words, self.writes, self.reads, self.given, self.nested))

    @property
    def piped(self) -> bool:
        return self.after == "|"

    @property
    def negated(self) -> bool:
        return "!" in self.words[:len(self.words) - len(program(self.words)[0])]


@dataclass
class Line:
    commands: list[Command]
    plain: bool                 # the words above are all there is to it


def _closing(text: str, i: int, closes: str = ")", test: bool = False, pattern: bool = False) -> int:
    """Index of the parenthesis or brace that closes the one just before i, or the end. Read as commands, because one in a quote or a comment closes nothing.
    test, pattern: see _Reader."""
    reader = _Reader(text, i)
    reader.test, reader.pattern = test, pattern
    reader.read(closes)
    return min(reader.i, len(text))


def _no_product(text: str) -> str:
    """What stands in $(...) or in (...). In a second pair of parentheses it is arithmetic, and a * there names no files."""
    return text.replace("*", "\\*") if text.startswith("(") and text.endswith(")") else text


def _alternatives(text: str) -> list[str]:
    """The words that a{b,c} becomes."""
    words = [text]
    while len(words) < 100 and any(map(_BRACES.search, words)):
        words = [w[:m.start()] + part + w[m.end():] if m else w for w in words for m in [_BRACES.search(w)] for part in (m.group(1).split(",") if m else [""])]
    return words


class _Reader:
    def __init__(self, text: str, i: int = 0):
        self.text, self.i = text, i
        self.line = Line([Command()], True)
        self.word: str | None = None
        self.glob = self.wild = self.quoted = self.braces = False
        self.into = ""                      # where the next word goes: "" arguments, ">" a file written, "<" a file read, "<<<" input
        self.heredocs: list[tuple[Command, str, bool]] = []
        self.list = 0, i                    # where the commands joined by && || | begin: in line.commands and in the text
        self.blocks: list[tuple[str, tuple]] = []   # the open if, for and case, with the value of list where they began
        self.test = False                   # inside [[ ... ]]
        self.pattern = False                # inside the parentheses of what stands behind =~: [[ $line =~ ^( #|$) ]]

    # --- pieces ---

    @property
    def command(self) -> Command:
        return self.line.commands[-1]

    def add(self, text: str) -> None:
        self.word = (self.word or "") + text

    def end_word(self) -> None:
        if self.word is None:
            return
        c = self.command
        for text in _alternatives(self.word) if self.braces and not ASSIGNMENT.match(self.word) else [self.word]:
            word = Word(text)
            word.glob, word.wild = self.glob, self.wild and not self.test
            {"": c.words, ">": c.writes, "<": c.reads, "<<<": c.given}[self.into].append(word)
        if keywords(c.words) == c.words:
            if self.word in _BLOCKS:
                self.blocks.append((self.word, self.list))
            elif self.word in _BLOCK_ENDS and self.blocks:
                self.list = self.blocks.pop()[1]
        if self.word == "[[" and keywords(c.words[:-1]) == c.words[:-1] and not self.quoted and not self.into:
            self.test = True
        elif self.word == "]]" and not self.quoted:
            self.test = False
        self.word, self.into = None, ""
        self.glob = self.wild = self.quoted = self.braces = False

    def end_command(self, joint: str = ";") -> None:
        self.end_word()
        self.into = ""
        if self.command:
            self.line.commands.append(Command(after=joint))
        elif joint != ";":
            self.command.after = joint
        if joint == "|":
            for c in self.line.commands[-2:]:
                c.in_pipe = True
        elif joint == ";":
            self.list = len(self.line.commands) - 1, self.i

    def to_background(self) -> None:
        """At the & behind a list of commands: a shell of its own runs them."""
        self.end_word()
        first, at = self.list
        own = Command(after=self.line.commands[first].after, nested=[self.text[at:self.i]])
        self.heredocs = [(own if any(command is c for c in self.line.commands[first:]) else command, end, expands) for command, end, expands in self.heredocs]
        self.line.commands[first:] = [own]
        self.line.plain = False

    def nest(self, text: str) -> None:
        self.command.nested.append(text)
        self.line.plain = False

    def expansion(self) -> None:
        """At a $ or a backtick, inside double quotes or outside of quotes."""
        text, i = self.text, self.i
        self.quoted = True          # digits that come out of an expansion are never a file descriptor
        if text.startswith("$?", i):
            self.add("0")
            self.i += 2
            return
        self.line.plain = False
        if text.startswith("$(", i):
            end = _closing(text, i + 2)
            self.nest(_no_product(text[i + 2:end]))
            self.i = end + 1
        elif text[i] == "`":
            end = _BACKTICKS.match(text, i + 1).end()
            self.nest(re.sub(r"\\([\\`$])", r"\1", text[i + 1:end]))
            self.i = end + 1
        else:
            m = _VARIABLE.match(text, i)
            self.i = m.end() if m else i + 1
        self.add(text[i:self.i])

    def text_to(self, end: str) -> None:
        """Text in which only $, ` and some backslashes mean something: up to the closing quote, or a whole heredoc (end "")."""
        text = self.text
        while self.i < len(text) and text[self.i] != end:
            ch = text[self.i]
            if m := _TEXT.match(text, self.i):
                ch = m.group(0)
            elif ch in "$`":
                self.expansion()
                continue
            elif ch == "\\" and text[self.i + 1:self.i + 2] in ('"', "\\", "$", "`", "\n"):
                self.i += 1
                ch = "" if text[self.i] == "\n" else text[self.i]
            self.add(ch)
            self.i += len(ch) or 1

    def redirect(self, op: str) -> None:
        if self.word is not None and self.word.isdigit() and not self.quoted:
            self.word = None                # the file descriptor of 2>
        self.end_word()
        self.i += len(op)
        if op in (">&", "<&") and (m := _DESCRIPTOR.match(self.text, self.i)):
            self.i = m.end()
        elif op in ("<<", "<<-"):
            self.line.plain = False
            if m := _HEREDOC_WORD.match(self.text, self.i):
                self.i = m.end()
                self.heredocs.append((self.command, m.group(1) or m.group(2) or m.group(3) or "", m.group(3) is not None and "\\" not in m.group(0)))
        else:
            self.into = ">" if ">" in op else "<<<" if op == "<<<" else "<"
            self.line.plain &= self.into == ">"

    def bodies(self) -> None:
        """The heredocs that start after this line end."""
        for command, end, expands in self.heredocs:
            m = re.compile(rf"(.*?)(?:^[\t]*{re.escape(end)}[ \t]*(?:\n|(?=\))|\Z)|\Z)", re.S | re.M).match(self.text, self.i)
            self.i = m.end()
            command.given.append(m.group(1))
            if expands:
                body = _Reader(m.group(1))
                body.text_to("")
                command.nested += body.command.nested
        self.heredocs = []
        self.list = self.list[0], self.i

    # --- the loop ---

    def read(self, closes: str = "") -> Line:
        """closes: what ends the text, when it is part of a longer one."""
        text, n, line = self.text, len(self.text), self.line
        while self.i < n:
            ch = text[self.i]
            if ch == "'" or text.startswith("$'", self.i):
                start = self.i + (2 if ch == "$" else 1)
                end = start
                while end < n and text[end] != "'":
                    end += 2 if ch == "$" and text[end] == "\\" else 1
                body = text[start:end]
                if ch == "$":
                    line.plain = False
                    try:
                        body = body.encode("latin-1", "backslashreplace").decode("unicode_escape")
                    except UnicodeDecodeError:
                        pass
                line.plain &= end < n
                self.add(body)
                self.quoted, self.i = True, end + 1
            elif ch == '"' or text.startswith('$"', self.i):
                line.plain &= ch == '"'
                self.i += 2 if ch == "$" else 1
                self.add("")
                self.text_to('"')
                line.plain &= self.i < n
                self.quoted = True
                self.i += 1
            elif ch == "\\":
                if text[self.i + 1:self.i + 2] != "\n":
                    self.add(text[self.i + 1:self.i + 2])
                    self.quoted = True
                line.plain &= self.i + 1 < n
                self.i += 2
            elif ch in "$`":
                self.expansion()
            elif ch in "<>" and text[self.i + 1:self.i + 2] == "(":
                end = _closing(text, self.i + 2)
                self.nest(text[self.i + 2:end])
                self.add(text[self.i:end + 1])
                self.i = end + 1
            elif m := _REDIRECT.match(text, self.i):
                self.redirect(m.group(0))
            elif ch == "|" and self.test and self.word != "]]" and text[self.i + 1:self.i + 2] != "|":        # in a pattern: [[ $x =~ (a)|(#b) ]]
                self.add(ch)
                self.i += 1
            elif ch in "|&;\n":
                two = text[self.i:self.i + 2]
                if ch == "&" and two != "&&":
                    self.to_background()
                self.i += 2 if two in ("||", "&&", "|&", ";;") else 1
                self.end_command("|" if ch == "|" and two != "||" else two if two in ("||", "&&") else ";")
                if ch == "\n" and self.heredocs:
                    self.bodies()
            elif ch in " \t":
                self.end_word()
                self.i += 1
            elif ch == "(" and self.word is None and self.command.words[-1:] == ["in"] and self.blocks and self.blocks[-1][0] == "case":
                self.i += 1         # case x in (a) ...: the same without it, and what follows the ) is a command
            elif ch == "(":
                matched = self.test and self.command.words[-1:] == ["=~"]
                end = _closing(text, self.i + 1, test=self.test, pattern=self.pattern or matched or self.test and self.word is not None)
                if (self.word is not None or self.command.words) and not text[self.i + 1:end].strip():
                    self.end_word()
                    self.command.words.insert(len(keywords(self.command.words)), Word("function"))      # f() is function f
                    line.plain = False
                else:
                    self.nest(_no_product(text[self.i + 1:end]))         # of an array or a pattern too: "${a[@]}" can run what stands in one
                    if self.word is not None or matched:        # a=(b c) and (^| )#[0-9]+ are one word, and what it stands for is not in it
                        self.add("$" + text[self.i:end + 1])
                self.i = end + 1
            elif ch == ")":
                self.end_word()
                if closes == ch and not (self.blocks and self.blocks[-1][0] == "case"):
                    break
                line.plain = False              # behind the pattern of a case
                for word in self.command.words:
                    word.glob = word.wild = False
                self.i += 1
                self.end_command()
            elif ch in "{}" and self.word is None and text[self.i:self.i + 2] != "{}" and (text[self.i + 1:self.i + 2] or " ") in " \t\n;|&)":
                if closes == ch:
                    break
                line.plain = False
                self.i += 1
                if ch == "{":
                    end = _closing(text, self.i, "}")
                    self.nest(text[self.i:end])
                    self.command.braces, self.i = True, end + 1
            elif ch in "{}":
                pair = text.startswith("{}", self.i)
                line.plain &= pair      # {a,b} makes several words
                self.braces |= not pair
                self.add("{}" if pair else ch)
                self.i += 2 if pair else 1
            elif ch == "#" and self.word is None and not self.pattern:
                end = text.find("\n", self.i)
                self.i = n if end < 0 else end
            else:
                if ch in "*?[":
                    self.glob |= self.word is None
                    self.wild = True
                self.add(ch)
                self.i += 1
        self.end_word()
        line.plain &= not self.into         # a redirect without a file
        line.commands = [c for c in line.commands if c]
        return line


SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
# Words in front of the program that runs, with their options that take a value.
WRAPPERS = {
    "env": {"-u", "-C", "-P", "--unset", "--chdir"},
    "nohup": set(),
    "nice": {"-n", "--adjustment"},
    "setsid": set(),
    "command": set(),
    "builtin": set(),
    "exec": {"-a"},
    "time": {"-f", "-o", "--format", "--output"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "gtimeout": {"-s", "-k", "--signal", "--kill-after"},       # the same on a Mac
    "xargs": {"-I", "-n", "-P", "-L", "-d", "-E", "-s", "-S", "-a", "-J", "-R",
              "--arg-file", "--delimiter", "--max-args", "--max-chars", "--max-procs", "--process-slot-var"},
}
_SPLIT_STRING = re.compile(r"-[i0v]*S|--split-string=?")         # env -S 'sudo id'
_RESERVED = {"if", "then", "elif", "else", "while", "until", "do", "!"}
_BLOCKS = {"if", "for", "while", "until", "select", "case"}
_BLOCK_ENDS = {"fi", "done", "esac"}
ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)(\+?)=")


def keywords(words: list[str]) -> list[str]:
    """The words in front that only shape the line: do for, then !, done."""
    return list(itertools.takewhile((_RESERVED | _BLOCKS | _BLOCK_ENDS).__contains__, words))


def _value_follows(option: str, valued: set[str]) -> bool:
    """Whether the next word is the value of this option: -n 50, --max-args 50 and -0n 50. In -n50 and -IDIR it stands in the same word."""
    letters = "".join(o[1] for o in valued if len(o) == 2)
    return option in valued or bool(letters) and re.fullmatch(f"-[^-{letters}]+[{letters}]", option) is not None


def program(words: list[str]) -> tuple[list[str], dict[str, str], bool]:
    """(the words of the program that really runs, variables set in front of it, whether xargs feeds it more arguments)"""
    words, names, fed = list(words), {}, False
    while words:
        name = words[0].rsplit("/", 1)[-1]
        if words[0] in _RESERVED:
            words = words[1:]
        elif m := ASSIGNMENT.match(words[0]):
            names[m[1]] = (f"${{{m[1]}}}" if m[2] else "") + words[0][m.end():]
            words = words[1:]
        elif name in WRAPPERS and not (name == "command" and words[1:2] in (["-v"], ["-V"])):       # command -v only looks a program up
            fed |= name == "xargs"
            words = words[1:]
            while words and words[0].startswith("-"):
                if name == "env" and (m := _SPLIT_STRING.match(words[0])):
                    text = words[0][m.end():] or "".join(words[1:2])        # in the same word or in the next
                    words = [*map(Word, text.split()), *words[1 if words[0][m.end():] else 2:]]
                    break
                words = words[2 if _value_follows(words[0], WRAPPERS[name]) else 1:]
            if name.endswith("timeout"):
                words = words[1:]           # the time itself
        else:
            break
    return words, names, fed


_GIT_VALUES = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}       # options of git itself with a value behind them


def git_call(args: list[str]) -> tuple[list[str], str, list[str]]:
    """(the folders git is sent to, its subcommand or "", what stands behind that) of the words behind `git`."""
    folders = []
    while args and args[0].startswith("-"):
        folders += args[1:2] if args[0] == "-C" else []
        args = args[2 if args[0] in _GIT_VALUES else 1:]
    return folders, args[0] if args else "", args[1:]


_MOST_FOLDERS = 100         # each cd that can fail doubles them, and a line of thirty would never be done with


class Walk:
    """The folders the commands of a line can run in. A cd can fail, and only what && joins to it knows that it did not, or what comes after `cd x || exit`."""

    def __init__(self, start: set):
        self.here = set(start)
        self.stayed: set = set()        # where the shell still is when a cd in this chain of && has failed
        self.blocks = 0                 # if, for, while and case that are open. What stands in one may not run at all
        self._went_well: set = set()

    def enter(self, c: Command) -> set:
        """The folders a command can run in. To be asked about each command of a line, one after the other."""
        words = keywords(c.words)
        self.blocks += sum(w in _BLOCKS for w in words) - sum(w in _BLOCK_ENDS for w in words)
        self._went_well = self.here
        if c.after != "&&":
            self.here, self.stayed = self.here | self.stayed, set()
        if len(self.here) > _MOST_FOLDERS:
            raise OverflowError("too many folders")
        return self.here

    def leave(self, c: Command, to: set | None = None, sure: bool = False) -> None:
        """to: where a cd leads. One into a folder that is there does not fail. sure: it has been taken care of that it may."""
        if c.in_pipe and not self.blocks:           # it ends with the command there, but `ls | if cd x; then` holds as long as the block
            return
        if c.after == "||" and not self.blocks and _ends_shell(c):
            self.here = self._went_well
        elif to is None:
            return
        elif c.negated or c.after == "||":
            self.here = self.here | to
        else:
            if c.after == "&&" or self.blocks or not sure and not all(map(os.path.isdir, to)):         # behind && or in a block it may not run at all
                self.stayed = self.stayed | self.here
            self.here = to


def _ends_shell(c: Command) -> bool:
    """exit, or a { group; } with one at its end."""
    if c.braces and not c.words:
        return any(last.words[:1] == ["exit"] and last.after in ("", ";") and not last.in_pipe for last in read_line(c.nested[0]).commands[-1:])
    return c.words[:1] == ["exit"]


def read_line(text: str) -> Line:
    line = _Reader(text).read()
    line.plain &= not _ODD.search(text)
    return line
