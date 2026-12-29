"""What may stand behind a command of the conversation, in the TUI and in `koda chat`."""
from __future__ import annotations

from .words import phrase

# Words that a command cannot use are no slip to be passed over: `/undo the last two` would take back one.
_BEHIND = {"/undo": ("skip",), "/thinking": ("show", "hide"),
           **dict.fromkeys(("/help", "/compact", "/clear", "/mcp", "/status", "/context", "/memory", "/exit", "/quit"), ())}


def unusable(name: str, words: str) -> str:
    """Why a command is not carried out with these words behind it, "" when it is."""
    if not words or words in _BEHIND.get(name, (words,)):
        return ""
    return phrase(f"command.takes.{name[1:]}") if _BEHIND[name] else phrase("command.takes_no_words", command=name)
