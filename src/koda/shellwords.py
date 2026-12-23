"""A shell line read as words: which programs it starts, with which arguments and into which files. The deny gate and the approval rules both build on it.

It does not have to understand all of bash. Whatever the words do not show (a variable, a substitution, a group, a heredoc, a background job) clears Line.plain, and a caller that needs certainty then asks a person.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_NAME = re.compile(r"\$(\w+|[@*#!$-])|\$\{(\w+)\}|\$\{[^}]*\}")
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
    after: str = ""                                         # what joins it to the command before it: && || | ;

    @property
    def piped(self) -> bool:
        return self.after == "|"


@dataclass
class Line:
    commands: list[Command]
    nested: list[str]           # command text the shell runs along the way: $(...), `...`, <(...)
    plain: bool                 # the words above are all there is to it


def _closing(text: str, i: int) -> int:
    """Index of the parenthesis that closes the one just before i, or the end."""
    depth, quote = 1, ""
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 1
        elif quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if not depth:
                return i
        i += 1
    return len(text)


class _Reader:
    def __init__(self, text: str):
        self.text, self.i = text, 0
        self.line = Line([Command()], [], not _ODD.search(text))
        self.word: str | None = None
        self.glob = self.wild = self.quoted = False
        self.into = ""                      # where the next word goes: "" arguments, ">" a file written, "<" a file read
        self.heredocs: list[tuple[str, bool]] = []

    # --- pieces ---

    def add(self, text: str) -> None:
        self.word = (self.word or "") + text

    def end_word(self) -> None:
        if self.word is None:
            return
        word = Word(self.word)
        word.glob, word.wild = self.glob, self.wild
        command = self.line.commands[-1]
        if self.into == ">":
            command.writes.append(word)
        elif not self.into:
            command.words.append(word)
        self.word, self.into = None, ""
        self.glob = self.wild = self.quoted = False

    def end_command(self, joint: str = ";") -> None:
        self.end_word()
        self.into = ""
        last = self.line.commands[-1]
        if last.words or last.writes:
            self.line.commands.append(Command(after=joint))
        elif joint != ";":
            last.after = joint

    def nest(self, text: str) -> None:
        self.line.nested.append(text)
        self.line.plain = False

    def expansion(self) -> None:
        """At a $ or a backtick, inside double quotes or outside of quotes."""
        text, i = self.text, self.i
        self.quoted = True          # digits that come out of an expansion are never a file descriptor
        if text.startswith("$?", i):
            self.add("0")
            self.i += 2
        elif text.startswith("$(", i):
            end = _closing(text, i + 2)
            inner = text[i + 2:end]
            self.nest(inner)
            self.add(f"$({' '.join(inner.split())})")
            self.i = end + 1
        elif text[i] == "`":
            end = text.find("`", i + 1)
            end = len(text) if end < 0 else end
            self.nest(text[i + 1:end])
            self.add(text[i:end + 1])
            self.i = end + 1
        else:
            self.line.plain = False
            m = _NAME.match(text, i)
            self.add(f"${m.group(1) or m.group(2)}" if m and (m.group(1) or m.group(2)) else m.group(0) if m else "$")
            self.i = m.end() if m else i + 1

    def double_quoted(self) -> None:
        self.i += 1
        self.add("")
        while self.i < len(self.text) and self.text[self.i] != '"':
            ch = self.text[self.i]
            if ch in "$`":
                self.expansion()
                continue
            if ch == "\\" and self.text[self.i + 1:self.i + 2] in ('"', "\\", "$", "`", "\n"):
                self.i += 1
                ch = "" if self.text[self.i] == "\n" else self.text[self.i]
            self.add(ch)
            self.i += 1
        self.line.plain &= self.i < len(self.text)
        self.i += 1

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
                self.heredocs.append((m.group(1) or m.group(2) or m.group(3) or "", m.group(3) is not None and "\\" not in m.group(0)))
        else:
            self.into = ">" if ">" in op else "<"
            self.line.plain &= self.into == ">"

    def bodies(self) -> None:
        """The heredocs that start after this line end. A body is data, unless a shell reads it."""
        for end, expands in self.heredocs:
            m = re.compile(rf"(.*?)(?:^[\t]*{re.escape(end)}[ \t]*$|\Z)", re.S | re.M).match(self.text, self.i)
            body, self.i = m.group(1), m.end()
            reader = next((c for c in reversed(self.line.commands) if c.words), None)
            if reader and any(w.rsplit("/", 1)[-1] in SHELLS for w in reader.words):
                self.nest(body)
            elif expands:
                for k in range(len(body)):
                    if body.startswith("$(", k) and body[k - 1:k] != "\\":
                        self.nest(body[k + 2:_closing(body, k + 2)])
        self.heredocs = []

    # --- the loop ---

    def read(self) -> Line:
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
            elif ch == '"':
                self.double_quoted()
                self.quoted = True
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
            elif ch in "|&;\n":
                two = text[self.i:self.i + 2]
                line.plain &= ch != "&" or two == "&&"
                self.i += 2 if two in ("||", "&&", "|&", ";;") else 1
                self.end_command("|" if ch == "|" and two != "||" else two if two in ("||", "&&") else ";")
                if ch == "\n" and self.heredocs:
                    self.bodies()
            elif ch in " \t":
                self.end_word()
                self.i += 1
            elif ch in "()":
                line.plain = False
                self.i += 1
                self.end_command()
            elif ch in "{}":
                if self.word is None and text[self.i:self.i + 2] != "{}" and (text[self.i + 1:self.i + 2] or " ") in " \t\n;|&)":
                    self.end_command()      # { a group; }
                    line.plain = False
                    self.i += 1
                else:
                    pair = text.startswith("{}", self.i)
                    line.plain &= pair      # {a,b} makes several words
                    self.add("{}" if pair else ch)
                    self.i += 2 if pair else 1
            elif ch == "#" and self.word is None:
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
        line.commands = [c for c in line.commands if c.words or c.writes]
        return line


SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
# Words in front of the program that runs, with their options that take a value.
WRAPPERS = {"env": {"-u", "-C", "-S"}, "nohup": set(), "nice": {"-n"}, "setsid": set(), "command": set(), "builtin": set(), "exec": {"-a"}, "time": set(), "stdbuf": {"-i", "-o", "-e"},
            "caffeinate": {"-t", "-w"}, "timeout": {"-s", "-k", "--signal", "--kill-after"}, "gtimeout": {"-s", "-k"}, "xargs": {"-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a", "-J", "-R"}}
_RESERVED = {"if", "then", "elif", "else", "while", "until", "do", "!", "{"}
_ASSIGNMENT = re.compile(r"(\w+)\+?=")


def program(words: list[str]) -> tuple[list[str], dict[str, str], bool]:
    """(the words of the program that really runs, variables set in front of it, whether xargs feeds it more arguments)"""
    words, names, fed = list(words), {}, False
    while words:
        name = words[0].rsplit("/", 1)[-1]
        if words[0] in _RESERVED:
            words = words[1:]
        elif m := _ASSIGNMENT.match(words[0]):
            names[m.group(1)] = words[0][m.end():]
            words = words[1:]
        elif name in WRAPPERS:
            fed |= name == "xargs"
            words = words[1:]
            while words and words[0].startswith("-"):
                words = words[2 if words[0] in WRAPPERS[name] else 1:]
            if name in ("timeout", "gtimeout"):
                words = words[1:]
        else:
            break
    return words, names, fed


def read_line(text: str) -> Line:
    return _Reader(text).read()
