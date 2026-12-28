"""Shortcuts on a keyboard that writes other letters than Latin ones.

Textual has the terminal name every key by the letter it writes. With a Korean, Russian or Greek keyboard Ctrl+C is then "ctrl+ㅊ", and nothing is bound to that.
The protocol has an answer that holds for every language: on request the terminal also names the key that stands in the same place of a Latin keyboard.
https://sw.kovidgoyal.net/kitty/keyboard-protocol/#report-alternates
"""
from __future__ import annotations

import re

from textual.driver import Driver
from textual.drivers import linux_driver

_ASKS = "\x1b[>"        # Textual's request, up to the sum of what it wants to know
_PLACE_TOO = 4
_KEY = re.compile(r"\x1b\[(\d+):\d*(?::(\d+))?((?:;(\d+))?.*)u", re.S)
_HELD = 2 | 4 | 8 | 16 | 32     # alt, ctrl, super, hyper, meta. With one of them a key is a shortcut and writes nothing


def one_key(sequence: str) -> str:
    """What the terminal says of a key, with only one name for it, as Textual can read it: the letter it writes, or for a shortcut the key in the place of one that is not Latin."""
    if (m := _KEY.fullmatch(sequence)) is None:
        return sequence
    letter, place, rest, held = m.groups()
    if place and int(letter) > 127 and int(held or 1) - 1 & _HELD:
        letter = place
    return f"\x1b[{letter}{rest}u"


class _Parser(linux_driver.XTermParser):
    def _sequence_to_key_events(self, sequence: str, *args):
        return super()._sequence_to_key_events(one_key(sequence), *args)


class _Driver(linux_driver.LinuxDriver):
    def write(self, data: str) -> None:
        if data.startswith(_ASKS) and data.endswith("u") and data[len(_ASKS):-1].isdigit():
            data = f"{_ASKS}{int(data[len(_ASKS):-1]) | _PLACE_TOO}u"
        super().write(data)


def driver(chosen: type[Driver]) -> type[Driver]:
    """The driver Textual has chosen, with such shortcuts. In a test or a browser there are no keys of a terminal, and a Textual that reads them in another
    way than this one knows keeps its own."""
    if chosen is not linux_driver.LinuxDriver or not hasattr(linux_driver.XTermParser, "_sequence_to_key_events"):
        return chosen
    linux_driver.XTermParser = _Parser
    return _Driver
