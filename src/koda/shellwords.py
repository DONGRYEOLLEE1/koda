"""A shell line read as words: which programs it starts, with which arguments and into which files. The deny gate and the approval rules both build on it.

It does not have to understand all of bash. Whatever the words do not show (a variable, a substitution, a group, a heredoc, a background job) clears Line.plain, and a caller that needs certainty then asks a person.
"""
from __future__ import annotations

import itertools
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
    """One argument, without its quotes. wild: it holds an unquoted wildcard and can become several file names. glob: it starts with one, so a name it becomes can look like an option."""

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
    background: bool = False                                # nobody waits for it
    braces: bool = False                                    # nested is a { group; }, which runs in the same shell
    lists: list[str] = field(default_factory=list)          # what of nested may be no commands but words: a=(b c), [[ $x =~ ^(b|c)$ ]]. It is judged all the same, because an array can be run
    tests: list[str] = field(default_factory=list)          # what of nested stands in parentheses inside [[ ... ]]: a group or a pattern, which names files and opens none
    pattern: bool = False                                   # it may be the pattern of a case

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
    """Index of the parenthesis or brace that closes the one just before i, or the end. Read as commands, because one in a quote, a heredoc or a comment closes nothing. test, pattern: see _Reader."""
    reader = _Reader(text, i)
    reader.test, reader.pattern = test, pattern
    reader.read(closes)
    return min(reader.i, len(text))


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
        for text in _alternatives(self.word) if self.braces and not _ASSIGNMENT.match(self.word) else [self.word]:
            word = Word(text)
            word.glob, word.wild = self.glob, self.wild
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
        own = Command(after=self.line.commands[first].after, nested=[self.text[at:self.i]], background=True)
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
            self.nest(text[i + 2:end])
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
            elif ch == "|" and self.test and self.word != "]]" and text[self.i + 1:self.i + 2] != "|":        # inside [[ ]] a single one stands in a pattern: (a)|(#b)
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
                end = _closing(text, self.i + 1, test=self.test, pattern=self.pattern or self.test and (self.word is not None or self.command.words[-1:] == ["=~"]))
                if (self.word is not None or self.command.words) and not text[self.i + 1:end].strip():
                    self.end_word()
                    self.command.words.insert(len(keywords(self.command.words)), Word("function"))      # f() is function f
                    line.plain = False
                else:
                    self.nest(text[self.i + 1:end])
                    if self.test:
                        self.command.tests.append(text[self.i + 1:end])
                    if self.word is not None or self.test and self.command.words[-1:] == ["=~"]:        # a=(b c): what it stands for is not in the word. (^| )#[0-9]+ is one word, too
                        self.command.lists.append(text[self.i + 1:end])
                        self.add("$" + text[self.i:end + 1])
                self.i = end + 1
            elif ch == ")":
                self.end_word()
                if closes == ch and not (self.blocks and self.blocks[-1][0] == "case"):
                    break
                line.plain = False              # behind the pattern of a case
                for c in reversed(line.commands[self.list[0]:]):
                    c.pattern = True
                    if "case" in keywords(c.words):
                        break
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
WRAPPERS = {"env": {"-u", "-C", "-P", "-S", "--unset", "--chdir"}, "nohup": set(), "nice": {"-n", "--adjustment"}, "setsid": set(), "command": set(), "builtin": set(), "exec": {"-a"}, "time": {"-f", "-o", "--format", "--output"},
            "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"}, "caffeinate": {"-t", "-w"}, "timeout": {"-s", "-k", "--signal", "--kill-after"}, "gtimeout": {"-s", "-k", "--signal", "--kill-after"},
            "xargs": {"-I", "-n", "-P", "-L", "-d", "-E", "-s", "-S", "-a", "-J", "-R", "--arg-file", "--delimiter", "--max-args", "--max-chars", "--max-procs", "--process-slot-var"},
            "ionice": {"-c", "-n", "--class", "--classdata"}, "coproc": set(), "unbuffer": set(), "xvfb-run": {"-e", "-f", "-n", "-p", "-s", "-w", "--error-file", "--auth-file", "--server-num", "--xauth-protocol", "--server-args", "--wait"}, "busybox": set(), "watch": {"-n", "-q", "--interval", "--equexit"}, "script": {"-t", "-T"}}
_RESERVED = {"if", "then", "elif", "else", "while", "until", "do", "!"}
_BLOCKS = {"if", "for", "while", "until", "select", "case"}
_BLOCK_ENDS = {"fi", "done", "esac"}
_KEYWORDS = _RESERVED | _BLOCKS | _BLOCK_ENDS
_MAX_PLACES = 1000          # every cd that can fail doubles them
_ASSIGNMENT = re.compile(r"(\w+)(\+?)=")


def keywords(words: list[str]) -> list[str]:
    """The words in front that only shape the line: do for, then !, done."""
    return list(itertools.takewhile(_KEYWORDS.__contains__, words))


_IN_ONE_WORD = {"env": re.compile(r"-[i0v]*S|--split-string=?"), "script": re.compile(r"-[aefq]*c|--command=?")}
_NEVER = re.compile(r"(?!)")


def _value_follows(option: str, valued: set[str]) -> bool:
    """Whether the next word is the value of this option: -n 50, --max-args 50 and -0n 50, where only the last letter takes one. In -n50 and -IDIR the value stands in the same word."""
    letters = "".join(o[1] for o in valued if len(o) == 2)
    return option in valued or bool(letters) and re.fullmatch(f"-[^-{letters}]+[{letters}]", option) is not None


def _to_shell(line: str) -> list[str]:
    return [Word("sh"), Word("-c"), Word(line)]


def program(words: list[str]) -> tuple[list[str], dict[str, str], bool]:
    """(the words of the program that really runs, variables set in front of it, whether xargs feeds it more arguments)"""
    words, names, fed = list(words), {}, False
    while words:
        name = words[0].rsplit("/", 1)[-1]
        if words[0] in _RESERVED:
            words = words[1:]
        elif m := _ASSIGNMENT.match(words[0]):
            names[m.group(1)] = (f"${{{m.group(1)}}}" if m.group(2) else "") + words[0][m.end():]
            words = words[1:]
        elif name in WRAPPERS and not (name == "command" and words[1:2] in (["-v"], ["-V"])):       # command -v only looks a program up
            fed |= name == "xargs"
            words, first = words[1:], {"timeout": 1, "gtimeout": 1, "script": 1}.get(name, 0)        # a time, a file
            while words and (words[0].startswith("-") or name == "script" and first):
                if m := _IN_ONE_WORD.get(name, _NEVER).match(words[0]):     # the command stands in one word, the same or the next
                    text, words = (words[0][m.end():], words[1:]) if words[0][m.end():] else ("".join(words[1:2]), words[2:])
                    if name == "script":
                        return _to_shell(text), names, fed
                    words, first = [*map(Word, text.split()), *words], 0
                    break
                first = first if words[0].startswith("-") else 0        # script takes options behind its file too
                words = words[2 if _value_follows(words[0], WRAPPERS[name]) else 1:]
            if name == "watch" and words:
                return _to_shell(" ".join(words)), names, fed
            words = words[first:]
        else:
            break
    return words, names, fed


class Walk:
    """Where the commands of a line run. A cd can fail, and only what && joins to it knows that it did not; one inside if, for or case may not run at all. So there can be several places."""

    def __init__(self, start: set):
        self.start = self.here = set(start)
        self.done, self.failed = set(start), set()          # the places after the last command, by how it ended
        self.blocks: list[tuple[Command, set, set]] = []    # the open ones, where a branch of them begins, and where branches have ended

    def enter(self, c: Command) -> set:
        """The places the next command can run in."""
        if c.after == "&&":
            here, self.done = self.done or self.failed, set()
        elif c.after == "||":
            here, self.failed = self.failed or self.done, set()
        else:
            here, self.done, self.failed = self.done | self.failed, set(), set()
        here = here or self.start
        words = set(keywords(c.words))
        if self.blocks:
            block, begin, ended = self.blocks.pop()
            if words & _BLOCK_ENDS:
                here = begin if c.in_pipe or block.in_pipe else here | begin | ended
            else:
                if words & {"then", "do"}:          # the condition may have moved
                    begin = here | begin
                elif words & {"else", "elif"}:
                    here, ended = begin, here | ended
                elif "case" in block.words:         # any command can be the first of a branch
                    here = ended = here | begin | ended
                self.blocks.append((block, begin, ended))
        if words & _BLOCKS:
            self.blocks.append((c, here, set()))
        if len(here) > _MAX_PLACES:
            raise OverflowError("too many places")
        self.here = here
        return here

    def leave(self, c: Command, done: set, failed: set) -> None:
        """done, failed: the places after the command went well and after it did not."""
        if c.in_pipe:
            done = failed = self.here
        if c.negated:
            done, failed = failed, done
        self.done, self.failed = self.done | done, self.failed | failed


def read_line(text: str) -> Line:
    line = _Reader(text).read()
    line.plain &= not _ODD.search(text)
    return line
