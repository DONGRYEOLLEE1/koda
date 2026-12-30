"""Shortcuts on a keyboard that writes other letters than Latin ones.

Textual has the terminal name every key by the letter it writes. With a Korean, Russian or Greek keyboard Ctrl+C is then "ctrl+ㅊ", and nothing is bound to that.
The protocol has an answer that holds for every language: on request the terminal also names the key that stands in the same place of a Latin keyboard.
https://sw.kovidgoyal.net/kitty/keyboard-protocol/#report-alternates
"""
from __future__ import annotations

import codecs
import re
from functools import partial

from textual import _xterm_parser
from textual.driver import Driver
from textual.drivers import linux_driver
from textual.events import Key

_ASKS = "\x1b[>"        # Textual's request, up to the sum of what it wants to know
_PLACE_TOO = 4
_KEY = re.compile(r"\x1b\[(\d+)(?::\d*)?(?::(\d+))?(?:;(\d*)(?::\d+)?)?(?:;([\d:]*))?([u~A-Z])")        # letter:capital:place;held;what is written
_UNFINISHED = re.compile(r"\x1b\[[\d:;]+")
_WRITING = re.compile(r"\x1b\[[\d:]*;[\d:]*;[\d:]*")          # what is written has begun. Nothing else can be long
_SHORTCUT = 2 | 4 | 8 | 16 | 32     # alt, ctrl, super, hyper, meta: what makes a key more than a letter when it is held
_SILENT = 4 | 8                     # with ctrl or super it writes nothing itself. Alt does, on many keyboards
# Characters of one message before Textual takes it for text. An input method can hand over a whole sentence with one key. For anything else the limit has
# to stay as it is: what is pasted can hold the beginning of a message, and all that is read as one is typed, Enter for Enter.
_USUAL, _LONGEST = getattr(_xterm_parser, "_MAX_SEQUENCE_SEARCH_THRESHOLD", 32), 4_096


def as_textual_reads(sequence: str, foreign: bool = True) -> list[str]:
    """A message about a key with one name for it: the letter it writes, or for a shortcut the key in the place of one that is not Latin.
    foreign: the keyboard writes other letters. Such a one can have a sign in the place of a letter: Greek has a semicolon where the q is.
    A syllable that such a key has cut off, or Esc or Tab, comes in the same message, and was written before it."""
    if (m := _KEY.fullmatch(sequence)) is None:
        return [sequence]
    letter, place, held, written, end = m.groups()
    code, holds, before = int(letter), int(held or 1) - 1, []
    latin = 32 < code < 127 and not (foreign and not chr(code).isalnum() and chr(int(place or 0)).isalpha())
    if place and holds & _SHORTCUT and not latin and not 0xE000 <= code <= 0xF8FF:        # the last ones are F13, the keypad and their like
        letter = place
    if holds & _SILENT or code in (9, 13, 27, 127):
        before, written = [c for n in (written or "").split(":") if n and (c := chr(int(n))).isprintable()], ""
    return [*before, f"\x1b[{letter}" + f";{held or ''}" * bool(held or written) + f";{written}" * bool(written) + end]


class _Parser(_xterm_parser.XTermParser):
    _foreign = True         # until a Latin letter has been written

    def _sequence_to_key_events(self, sequence: str, alt: bool = False):
        _xterm_parser._MAX_SEQUENCE_SEARCH_THRESHOLD = _LONGEST if _WRITING.fullmatch(sequence) else _USUAL
        if alt and sequence == "\r":       # Option+Enter of a terminal of the old kind. Textual makes a plain Enter of it, which would send the prompt
            yield Key("alt+enter", None)
        elif not _UNFINISHED.fullmatch(sequence):
            for one in as_textual_reads(sequence, self._foreign):
                for key in super()._sequence_to_key_events(one, alt=alt):
                    if (key.character or "").isalpha():
                        self._foreign = not key.character.isascii()
                    yield key


class _Driver(linux_driver.LinuxDriver):
    def write(self, data: str) -> None:
        if data.startswith(_ASKS) and data.endswith("u") and data[len(_ASKS):-1].isdigit():
            data = f"{_ASKS}{int(data[len(_ASKS):-1]) | _PLACE_TOO}u"
        super().write(data)


def _forgiving(encoding: str):
    """A byte that is none of UTF-8, as from a terminal that is set to something else, would end the thread that reads the keys, and koda with it."""
    return partial(codecs.getincrementaldecoder(encoding), "replace")


def driver(chosen: type[Driver]) -> type[Driver]:
    """The driver Textual has chosen, with such shortcuts. In a test or a browser there are no keys of a terminal, and a Textual that reads them in another
    way than this one knows keeps its own."""
    own = _xterm_parser.XTermParser
    if chosen is not linux_driver.LinuxDriver or linux_driver.XTermParser not in (own, _Parser) or not hasattr(own, "_sequence_to_key_events"):
        return chosen
    linux_driver.XTermParser = _Parser
    linux_driver.getincrementaldecoder = _forgiving
    return _Driver
