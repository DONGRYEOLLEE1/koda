"""What may stand behind a command of the conversation, in the TUI and in `koda chat`."""
from __future__ import annotations

# Words that a command cannot use are no slip to be passed over: `/undo the last two` would take back one.
_BEHIND = {"/undo": ("skip",), "/thinking": ("show", "hide"),
           **dict.fromkeys(("/help", "/compact", "/clear", "/mcp", "/status", "/context", "/memory", "/exit", "/quit"), ())}


def unusable(name: str, words: str) -> str:
    """Why a command is not carried out with these words behind it, "" when it is."""
    if not words or words in _BEHIND.get(name, (words,)):
        return ""
    allowed = " 또는 ".join(_BEHIND[name])
    why = f"{name} 뒤에는 {allowed} 만 쓸 수 있습니다" if allowed else f"{name} 는 뒤에 적은 말을 쓰지 않습니다"
    return f"{why}. 실행하지 않았습니다. 부탁하는 말이면 / 없이 보내세요."
