"""Words in letters that the user does not write. Models slip them into an answer, above all those of the language koda's prompts are in.
Whether they are meant only the model can say, so it is told."""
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
    """Whether most of `text`, outside of code, is in a script of which `said` has no letter. A name in it is not enough, and neither is a user who has not written a letter."""
    known, scripts = _known(said), [script for c in _CODE.sub(" ", text) if (script := _script(c))]
    return any(map(_script, said)) and 2 * sum(script not in known for script in scripts) > len(scripts)


def strange(text: str, said: str) -> list[str]:
    """The words of `text`, outside of code, in a script of which `said` has no letter."""
    known = _known(said)
    return list(dict.fromkeys("".join(run) for script, run in groupby(_CODE.sub(" ", text), _script) if script not in known))
