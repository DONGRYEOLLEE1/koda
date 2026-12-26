"""The conversation of a session: one log that only grows, and the view of it that a model is sent.

Every message joins the log once, when it is complete, and is never changed afterwards. What no longer fits the context window is taken out of the view by further entries (short, record), so the log itself stays whole: a session can go on after a crash, be searched later and be shown again. Between two such entries the view only grows at its end, which is what a server's prompt cache needs to read nothing twice.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from .notes import MEMOS, note, note_kind

def hide(folder: Path) -> None:
    """Keeps koda's own data in a workspace out of the user's git status."""
    ignore = folder / ".gitignore"
    if folder.name == ".koda" and not ignore.exists():
        ignore.write_text("*\n")


MESSAGES = ("user", "note", "ai", "tool")
ADDED = "\n\n(작업 중에 덧붙인 요청) "
_HALF = re.compile("[\ud800-\udfff]")
KEEP_THOUGHT = 300          # characters left of old thinking: its end, where the decision is
INTERRUPTED = "오류: 이 호출이 끝나기 전에 koda 가 멈췄다. 어디까지 됐는지 모르니 필요하면 지금 상태를 확인하라."
KILLED = "(koda: 앞 요청을 하는 도중에 koda 가 꺼졌다. 마지막 호출이 실제로 끝났는지는 알 수 없다. 이어서 할 때는 같은 일을 되풀이하기 전에 지금 상태부터 확인하라.)"


@dataclass
class Entry:
    """One line of the log. n is its position, so other entries can point at it."""

    n: int
    kind: str               # user | note | ai | tool, and entries that are not messages: head | facts | short | record
    data: dict
    at: float = field(default_factory=time.time)
    _message: BaseMessage | None = None

    @property
    def message(self) -> BaseMessage:
        """The message this entry stands for. The same whether the entry was just made or read back from disk, or the prompt cache would miss after a resume."""
        if self._message is None:
            d = self.data
            if self.kind == "user":
                self._message = HumanMessage(d["text"])
            elif self.kind == "note":
                self._message = note(d["note"], d["text"])
            elif self.kind == "ai":
                extra = {"reasoning_content": d["thinking"]} if d.get("thinking") else {}
                self._message = AIMessage(d.get("content") or "", tool_calls=[{**c, "type": "tool_call"} for c in d.get("calls") or []],
                                          additional_kwargs=extra, usage_metadata=d.get("usage"), response_metadata=d.get("meta") or {})
            else:
                self._message = ToolMessage(d["content"], tool_call_id=d["call"], name=d.get("name"), status="success" if d.get("ok", True) else "error")
        return self._message


BROKEN_OFF = "This part of the response was interrupted before it finished."        # what the service of Claude puts in the place of a report that a limit has cut. It goes back as it is, and is nobody's words


def _words(block) -> str:
    if isinstance(block, str):
        return block
    kind = block.get("type", "text") if isinstance(block, dict) else ""
    return (block.get("text") or block.get("refusal") or "") if kind in ("text", "refusal") else (block.get("thinking") or "").replace(BROKEN_OFF, "") if kind == "thinking" else ""        # Claude reports on its work in a thought with text in it, see claude.py


def _on_the_way(block) -> bool:
    """Whether a part of a reply reports on the work and is not the answer: GPT marks it, Claude says it in a thought."""
    return isinstance(block, dict) and (block.get("phase") == "commentary" or block.get("type") == "thinking")


def text_of(content, answer: bool = False, before: str = "", part=None) -> str:
    """The words of a message. The Responses API and MCP tools give a list of blocks; reasoning and call blocks are not words. Parts of a reply, which are numbered, stand apart. answer: without what was said on the way, when an answer follows it. before, part: the text this one goes on from, and the number of its last part."""
    if isinstance(content, str):
        return content
    blocks = [b for b in content or [] if _words(b)]
    if answer and (last := [b for b in blocks if not _on_the_way(b)]):
        blocks = last
    out = ""
    for b in blocks:
        at = b.get("index") if isinstance(b, dict) else None
        if (before or out) and None not in (at, part) and at != part and not (out or before).endswith("\n"):
            out += "\n\n"
        out, part = out + _words(b), at
    return out


def part_of(content):
    """The number of the last part with words in it, if they are numbered."""
    return next((b.get("index") for b in reversed(content) if isinstance(b, dict) and _words(b)), None) if isinstance(content, list) else None


def _sendable(value):
    """Half a surrogate pair, as in a \\ud800 the model did not escape, cannot be encoded, and every later request would fail."""
    text = json.dumps(value, ensure_ascii=False)
    return json.loads(_HALF.sub("\ufffd", text)) if _HALF.search(text) else value


def own_content(message: AIMessage):
    """The content without its copies of the tool calls. The Responses API keeps them there too, and LangChain writes them again from tool_calls, so a call that is changed must not survive in the content."""
    content = message.content
    return [b for b in content if not (isinstance(b, dict) and b.get("type") == "function_call")] if isinstance(content, list) else content


def shortened(m: BaseMessage, limit: int, step: int = 0) -> BaseMessage:
    """An old step without its bulk: both ends of a result and the end of the thinking. Arguments stay whole, because models copy the calls they see, shortened ones too."""
    if isinstance(m, ToolMessage):
        text = text_of(m.content)
        if len(text) <= limit + 100:        # the note would be as long as what it saves
            return m
        head = limit * 2 // 3
        return m.model_copy(update={"content": f"{text[:head]}\n…(koda: 자리를 아끼려고 {len(text)}자 중 {limit}자만 남겼다. 전문은 recall(step={step}))…\n{text[head - limit:]}"})
    if isinstance(m, AIMessage):
        thought = m.additional_kwargs.get("reasoning_content") or ""
        if len(thought) > KEEP_THOUGHT:
            end = thought[-KEEP_THOUGHT:]
            return m.model_copy(update={"additional_kwargs": {**m.additional_kwargs, "reasoning_content": end[end.find(" ") + 1:]}})
    return m


class Transcript:
    """path None: a conversation that is not kept, such as a sub-agent's."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self.entries: list[Entry] = []
        self._size = 0              # of the file, as far as this process has read or written it
        self._torn = False          # the file ends in the middle of a line, which koda was writing when it was killed
        self.writing = ""           # the reply that is on its way, as far as it stands on the screen

    # --- writing ---

    def add(self, kind: str, message: BaseMessage | None = None, **data) -> Entry:
        entry = Entry(len(self.entries), kind, data, _message=message)
        self.keep(entry)            # first, so that memory never holds a step the file does not have
        self.entries.append(entry)
        return entry

    def keep(self, *entries: Entry) -> None:
        """Writes the new entries, and all of them when there is no file: a new session, one of an older koda, or somebody has cleaned up under an open one."""
        if self.path is None:
            return
        if not self.path.exists():
            entries = [*self.entries, *entries]
            if not entries:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            hide(self.path.parent.parent)
            self._size, self._torn = 0, False
        # One write per step: a killed koda leaves whole lines, and at most the last one broken.
        lines = "".join(json.dumps({"n": e.n, "at": round(e.at, 3), "kind": e.kind, **e.data}, ensure_ascii=False) + "\n" for e in entries).encode("utf-8", "replace")
        lines = b"\n" * self._torn + lines
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)      # tool results can hold what only the user may read
        written = 0
        try:
            while written < len(lines):
                written += os.write(fd, lines[written:])
        finally:        # the disk can be full in the middle of a line, and what comes next must not be glued to it
            os.close(fd)
            self._size, self._torn = self._size + written, self._torn if not written else written < len(lines)

    @property
    def outdated(self) -> bool:
        """Whether another koda has written to the file."""
        return self.path is not None and self.path.is_file() and self.path.stat().st_size != self._size

    def user(self, text: str) -> Entry:
        return self.add("user", text=text)

    def note(self, kind: str, text: str, stands: bool = False) -> Entry:
        """stands: a check objects, but not to what was answered before the user added something."""
        return self.add("note", note=kind, text=text, **({"stands": True} if stands else {}))

    def ai(self, m: AIMessage) -> Entry:
        self.writing = ""
        meta = {k: v for k, v in (m.response_metadata or {}).items() if k in ("finish_reason", "status", "model_name", "id")}
        return self.add("ai", content=_sendable(m.content), thinking=_sendable((m.additional_kwargs or {}).get("reasoning_content") or ""),
                        calls=[{"name": c["name"], "args": _sendable(c["args"]), "id": c["id"]} for c in m.tool_calls],
                        usage=dict(m.usage_metadata) if m.usage_metadata else None, meta=meta)

    def tool(self, m: ToolMessage) -> Entry:
        return self.add("tool", call=m.tool_call_id, name=m.name, content=m.content, ok=m.status != "error")

    # --- reading ---

    @classmethod
    def load(cls, path: Path) -> "Transcript":
        """A log from disk. Nothing is written, because another koda may be at work in this session: see mend()."""
        t = cls(path)
        data = path.read_bytes()
        text, t._size = data.decode("utf-8", "replace"), len(data)
        for line in text.split("\n"):       # splitlines() would also end a line at U+2028, which JSON leaves as it is
            try:
                d = json.loads(line)
                t.entries.append(Entry(len(t.entries), d.pop("kind"), {k: v for k, v in d.items() if k not in ("n", "at")}, d.get("at") or 0.0))
            except (ValueError, KeyError, AttributeError):
                continue
        t._torn = bool(text) and not text.endswith("\n")
        return t

    def end(self) -> None:
        """The turn is over and stored. Whatever follows a request without this mark was cut off."""
        self.close_calls()          # koda fell back on an earlier answer when the log could not take a result
        self.add("end")

    @property
    def unfinished(self) -> int:
        """Entry of the last request when it never came to an end: koda was killed, or another koda is still at it. -1 when there is none."""
        found = -1
        for e in reversed(self.entries):
            if e.kind == "end" or e.kind == "note" and e.data["note"] == "stopped":
                break
            if e.kind == "user":        # the first one after the last end; those behind it were sent during the work
                found = e.n
        return found

    @property
    def asked(self) -> str:
        """The last request that has not come to an end, with what the user added during the work. "" when there is none."""
        start = self.unfinished
        return ADDED.join(e.data["text"] for e in self.entries[start:] if e.kind == "user") if start >= 0 else ""

    def _asked(self, before: int) -> list[tuple[int, str, str]]:
        out, over, last = [], True, None
        for e in self.entries[:before]:
            if e.kind == "user":
                if over:
                    out.append((e.n, e.data["text"], ""))
                else:
                    out[-1] = out[-1][0], out[-1][1] + ADDED + e.data["text"], out[-1][2]
                over = False
            elif e.kind == "end":
                over = True
            elif e.kind == "note" and e.data["note"] in ("stopped", "limit") and out:
                if last.kind != "ai" or last.data["calls"]:         # behind an answer only its check was stopped
                    out[-1] = *out[-1][:2], e.data["text"]
                over = over or e.data["note"] == "stopped"
            last = e if e.kind in MESSAGES else last
        return out

    def requests(self, before: int) -> list[tuple[str, str]]:
        """What the user has asked for in front of entry `before`, one item per request: (its words with what was added during the work, koda's note when it was broken off or "")."""
        return [(text, note) for _, text, note in self._asked(before)]

    def begun(self, request: int) -> int:
        """Entry of the request where the work of the one at `request` began: of the first of those in front of it that were broken off, one after the other. A request that was broken off is not done, and "go on" belongs to it."""
        for n, _, note in reversed(self._asked(request)):
            if not note:
                break
            request = n
        return request

    def answer_in(self, start: int, end: int | None = None) -> str:
        """The answer that ends entries[start:end]. One that was cut by the output limit and went on is a single one; words in front of a call are none."""
        since = self.entries[start:end]
        entries = [e for before, e in zip([None, *since], since) if e.kind in MESSAGES
                   and not (e.kind == "note" and e.data["note"] in (*MEMOS, "jotted")) and not (before and before.kind == "note" and before.data["note"] in MEMOS)]
        cut = lambda: bool(entries) and entries[-1].kind == "note" and entries[-1].data["note"] == "cut"
        pieces: list[str] = []
        while cut():        # it ended on a reply that was dropped
            entries.pop()
        while entries and entries[-1].kind == "ai" and not entries[-1].data["calls"]:
            pieces.insert(0, text_of(entries.pop().data["content"], answer=True))
            if not cut():
                break
            while cut():
                entries.pop()
        return "".join(pieces)

    @property
    def answer(self) -> str:
        """The answer to that request, when it is the last thing in the conversation: only its check was missing."""
        last = next((e for e in reversed(self.entries) if e.kind in MESSAGES), None)
        return self.answer_in(self.unfinished).strip() if last and last.n > self.unfinished >= 0 and last.kind == "ai" and not last.data["calls"] else ""

    @property
    def answered(self) -> str:
        """The answer to the first part of that request, when the user then added something. One that a check has refuted since is none."""
        return self.answered_before(len(self.entries))

    def answered_before(self, entry: int) -> str:
        """The same as it was in front of `entry`."""
        if (start := self.unfinished) < 0:
            return ""
        refuted = [e.n for e in self.entries[start:entry] if e.kind == "note" and e.data["note"] in ("job", "leave", "todo", "given_up", "no_work", "verify") and not e.data.get("stands")]
        since = [e for e in self.entries[max([start, *refuted]):entry + 1] if not (e.kind == "note" and e.data["note"] == "cut")]         # the first half of an answer is one, too, when the user speaks before the second
        parts = [self.answer_in(start, e.n + 1).strip() for e, after in zip(since, since[1:]) if e.kind == "ai" and not e.data["calls"] and after.kind == "user"]
        return "\n\n".join(filter(None, parts))

    @property
    def rejected(self) -> Entry | None:
        """The answer to that request the verifier has objected to, when no other has taken its place."""
        since = self.entries[self.unfinished:] if self.unfinished >= 0 else []
        stood = [(e, after) for e, after in zip(since, since[1:]) if e.kind == "ai" and not e.data["calls"] and (after.kind == "user" or after.kind == "note" and after.data["note"] == "verify")]
        return stood[-1][0] if stood and stood[-1][1].kind == "note" else None

    @property
    def answered_at(self) -> float:
        """When the newest answer to that request came that is still on the screen, also one after which the user has added something or to which the verifier has objected. 0 when there is none."""
        since = self.entries[self.unfinished:] if self.unfinished >= 0 else []
        return max((e.at for e, after in zip(since, [*since[1:], None]) if e.kind == "ai" and not e.data["calls"]
                    and (after is None or after.kind == "user" or after.kind == "note" and after.data["note"] == "verify")), default=0.0)

    def mend(self) -> None:
        """Makes a conversation that was cut off one that can go on. Only for the koda that holds the session."""
        if self.unfinished < 0:
            return
        self.close_calls()
        self.note("stopped", KILLED)

    def close_calls(self) -> None:
        """Calls without a result get one, because no server takes a call without it."""
        for call in self.open_calls():
            self.tool(ToolMessage(INTERRUPTED, tool_call_id=call["id"], name=call["name"], status="error"))

    def open_calls(self) -> list[dict]:
        """Calls of the last reply without a result."""
        last = next((e for e in reversed(self.entries) if e.kind == "ai"), None)
        if last is None:
            return []
        done = {e.data["call"] for e in self.entries[last.n + 1:] if e.kind == "tool"}
        return [c for c in last.data.get("calls") or [] if c["id"] not in done]

    def last(self, *kinds: str) -> Entry | None:
        return next((e for e in reversed(self.entries) if e.kind in kinds), None)

    @property
    def start(self) -> int:
        """First entry the model still sees as it was. What lies before it is in the record."""
        record = self.last("record")
        return record.data["keep"] if record else 0

    @property
    def limits(self) -> dict[int, int]:
        """{entry: characters its result may still have} for the steps that have been shortened. 0 for a reply: only its thinking is."""
        short = self.last("short")
        return {int(n): limit for n, limit in short.data["limits"].items()} if short else {}

    @property
    def changed_at(self) -> int:
        """Position of the last entry that changed the view behind the model's back. What a server counted before it no longer holds."""
        return max((e.n for kind in ("record", "short") if (e := self.last(kind))), default=-1)

    @property
    def counted(self) -> int:
        """Tokens the server counted for the newest reply and its prompt. 0 before the first reply and right after the view was cut."""
        for e in reversed(self.entries[self.changed_at + 1:]):
            if e.kind == "ai" and (usage := e.data.get("usage")):
                return (usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0)
        return 0

    def steps(self) -> list[Entry]:
        """The messages the model still sees."""
        return [e for e in self.entries[self.start:] if e.kind in MESSAGES]

    def view(self, *more: HumanMessage) -> list[BaseMessage]:
        """The messages of the next request, without the system message. more: stands at the end of this one request and is not kept."""
        limits, out = self.limits, []
        if record := self.last("record"):
            out.append(note("record", record.data["text"]))
        for m in [*(shortened(e.message, limits[e.n], e.n) if e.n in limits else e.message for e in self.steps()), *more]:
            if isinstance(m, HumanMessage) and out and isinstance(out[-1], HumanMessage):       # some chat templates insist on turns
                m = _joined(out.pop(), m)
            out.append(m)
        return out



def _joined(a: HumanMessage, b: HumanMessage) -> HumanMessage:
    """Two messages in the user's place as one. It counts as the user's as soon as one of them is."""
    text = f"{text_of(a.content)}\n\n{text_of(b.content)}"
    kinds = note_kind(a), note_kind(b)
    return note(kinds[1], text) if all(kinds) else HumanMessage(text)
