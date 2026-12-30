"""Words in letters that the user does not write. Models slip them into an answer. Whether they are meant only the model can say, so it is told."""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from itertools import groupby

_CODE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.S)
_EVERYWHERE = {"LATIN", "GREEK"}        # programs and formulas are written in them in every language
_JAPANESE = {"HIRAGANA", "KATAKANA", "CJK"}         # the one language that takes several scripts for a sentence


@lru_cache(maxsize=10_000)
def _script(letter: str) -> str:
    """HANGUL, CJK, CYRILLIC: the first word of the name Unicode gives it. "" for what is no letter of its own."""
    if unicodedata.category(letter) not in ("Lo", "Ll", "Lu", "Lt"):
        return ""
    return unicodedata.name(unicodedata.normalize("NFKC", letter)[0], "").partition(" ")[0]


def _known(said: str) -> set[str]:
    """The scripts of somebody who writes like that."""
    known = {_script(c) for c in set(said)} | _EVERYWHERE | {""}
    return known | _JAPANESE if known & {"HIRAGANA", "KATAKANA"} else known


def foreign(text: str, said: str) -> bool:
    """Whether a text is in another language than what the user has said, as far as letters tell: most of the one, outside of code, is in a script of which the other has no letter.
    The letters of English are known to everybody, so English for somebody who writes Korean shows only in what the user has said."""
    ours, theirs = ([script for c in _CODE.sub(" ", t) if (script := _script(c))] for t in (text, said))
    lacks = lambda scripts, known: 2 * sum(script not in known for script in scripts) > len(scripts)
    return bool(ours and theirs) and (lacks(ours, _known(said)) or lacks(theirs, _known(text)))


def strange(text: str, said: str) -> list[str]:
    """The words of `text`, outside of code, in a script of which `said` has no letter."""
    known = _known(said)
    return list(dict.fromkeys("".join(run) for script, run in groupby(_CODE.sub(" ", text), _script) if script not in known))
