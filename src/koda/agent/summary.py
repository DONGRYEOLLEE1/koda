"""What stands for the beginning of a conversation that no longer fits: the model's own summary, what koda saw happen, and the user's words as they were."""
from __future__ import annotations

import re

from ..prompts import load_prompt
from ..transcript import Entry, Transcript, text_of
from .context import count_tokens
from .toollog import EDIT_TOOLS, SHELL_TOOLS

_WORDS_TOKENS = 6000        # of the user's earlier messages, newest first
_LONG = 6000                # characters from which one earlier message is shown by its two ends
_COMMANDS, _READS = 20, 40
_EXIT = re.compile(r"^exit_code=(-?\d+)")


def usable(text: str) -> bool:
    """Whether a reply is a summary and not the next step of the work."""
    return len(text) > 80 and text.count("## ") >= 2


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit * 2 // 3]}\n…({len(text) - limit}자 생략)…\n{text[-limit // 3:]}"


def _calls(entries: list[Entry]) -> list[tuple[dict, str, bool]]:
    """(call, result, whether it did its job) in the order they were made."""
    results = {}
    out = []
    for e in reversed(entries):     # ids can start again with every reply, so a result belongs to the nearest call in front of it
        if e.kind == "tool":
            results[e.data["call"]] = e
        elif e.kind == "ai":
            for c in reversed(e.data["calls"]):
                r = results.pop(c["id"], None)
                out.append((c, text_of(r.data["content"]) if r else "", bool(r and r.data["ok"] and not text_of(r.data["content"]).startswith("오류"))))
    return out[::-1]


def record(entries: list[Entry]) -> str:
    """What koda saw the tools do. Rebuilt from the log each time, so it does not drift like a summary of a summary."""
    edits: dict[str, int] = {}
    reads: dict[str, None] = {}
    commands = []
    for call, result, ok in _calls(entries):
        name, args = call["name"], call["args"] if isinstance(call["args"], dict) else {}
        path = str(args.get("path") or args.get("file_path") or "")
        if name in EDIT_TOOLS and ok:
            edits[path] = edits.get(path, 0) + 1
        elif name == "read_file" and ok:
            reads.pop(path, None)
            reads[path] = None
        elif name in SHELL_TOOLS:
            m = _EXIT.match(result)
            commands.append(f"`{_clip(' '.join(str(args.get('command') or '').split()), 160)}` → {m.group(0) if m else '끝나지 않음'}")
    lines = []
    if edits:
        lines.append("- 바꾼 파일: " + ", ".join(f"{p}({n}회)" if n > 1 else p for p, n in edits.items()))
    if commands:
        lines.append(f"- 실행한 명령 {len(commands)}건" + (f" 중 마지막 {_COMMANDS}건" if len(commands) > _COMMANDS else "") + ":\n" + "\n".join(f"  - {c}" for c in commands[-_COMMANDS:]))
    if reads:
        lines.append("- 읽은 파일: " + ", ".join(list(reads)[-_READS:]))
    return "\n".join(lines)


def words(entries: list[Entry], current: int) -> tuple[str, str]:
    """(the user's earlier messages, the request that is still being worked on), word for word. The newest have the first claim on the space."""
    earlier, used = [], 0
    said = [e for e in entries if e.kind == "user"]
    for e in reversed([e for e in said if e.n < current]):
        text = _clip(e.data["text"], _LONG)
        used += count_tokens([e.message]) if len(text) == len(e.data["text"]) else _LONG // 3
        if used > _WORDS_TOKENS:
            earlier.append("(더 오래된 말은 길이 때문에 뺐다.)")
            break
        earlier.append(text)
    now = [e.data["text"] for e in said if e.n >= current]
    return "\n\n".join(f"- {t}" for t in reversed(earlier)), "\n\n".join(now)


def compose(model_words: str, transcript: Transcript, first: int, current: int, extra: str = "") -> str:
    """The text that replaces everything before entry `first`. current: entry of the running request, or a position after the end when none runs."""
    gone = transcript.entries[:first]
    earlier, now = words(gone, current)
    objection = next((e.data["text"] for e in reversed(gone) if e.kind == "note" and e.n > current and e.data["note"] in ("verify", "no_work", "job")), "")
    parts = [load_prompt("compact_head"), model_words or "## 요약\n\n(모델이 요약을 만들지 못했다. 아래 기록과 파일의 지금 상태로 판단하라.)"]
    if kept := "\n".join(filter(None, [record(gone), extra])):
        parts.append("## koda 가 기록한 사실 (위 요약과 다르면 이쪽이 맞다)\n\n" + kept)
    if earlier:
        parts.append("## 사용자가 앞서 한 말 (원문. 이미 처리한 요청이지만 여기서 정한 규칙은 계속 지킨다)\n\n" + earlier)
    if now:
        parts.append("## 지금 하고 있는 요청 (원문. 아직 끝나지 않았다. 처음부터 다시 하지 말고 이어서 하라)\n\n" + now)
    if objection:
        parts.append("## 이 요청에 대해 koda 가 마지막으로 돌려보낸 의견\n\n" + objection)
    return "\n\n".join(parts)
