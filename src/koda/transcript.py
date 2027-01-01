"""The conversation of a session: one log that only grows, and the view of it that a model is sent.

Every message joins the log once, when it is complete, and is never changed afterwards. What no longer fits the context window is taken out of the view
by further entries (short, SUMMARY), so the log itself stays whole: a session can go on after a crash, be searched later and be shown again. Between two
such entries the view only grows at its end, which is what a server's prompt cache needs to read nothing twice.
"""
from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Container
from dataclasses import dataclass, field
from pathlib import Path

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from .notes import note, note_kind
from .prompts import note_text
from .textfile import both_ends


def hide(folder: Path) -> None:
    """Keeps koda's own data in a workspace out of the user's git status."""
    ignore = folder / ".gitignore"
    if folder.name == ".koda" and not ignore.exists():
        ignore.write_text("*\n")


MESSAGES = ("user", "note", "ai", "tool")


class Decided(str):
    """Words of the user that they have not typed: what they have made of a command. They count like all others, and only a stopped turn does not give them back to the prompt."""

    about = ""          # what an agent has to know besides, when the command was that of another one


SUMMARY = "record"          # the kind of the entry that holds a summary of the old conversation, as the logs on the disk have it
ENDS = 1_000                # characters that stay of a long text once it is out of sight: of an old result, or of an old request in a summary
_HALF = re.compile("[\ud800-\udfff]")
FAILED = "Error: "           # in front of a result whose call has failed, for the model: only Claude's API has a field for it


@dataclass
class Entry:
    """One line of the log. n is its position, so other entries can point at it."""

    n: int
    kind: str               # user | note | ai | tool, and entries that are not messages: head | facts | short | SUMMARY | snapshot | edit | agent | end
    data: dict
    at: float = field(default_factory=time.time)
    _message: BaseMessage | None = None

    def measured_by(self, meter: str) -> bool:
        """A count belongs to one model at one address. Earlier versions did not record which."""
        return not meter or self.data.get("meter") == meter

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


def _words(block) -> str:
    if isinstance(block, str):
        return block
    kind = block.get("type", "text") if isinstance(block, dict) else ""
    if kind == "thinking":      # Claude reports on its work in a thought with text in it, see claude.py
        return block.get("thinking") or ""
    return (block.get("text") or block.get("refusal") or "") if kind in ("text", "refusal") else ""


def _on_the_way(block) -> bool:
    """Whether a part of a reply reports on the work and is not the answer: GPT marks it, Claude says it in a thought."""
    return isinstance(block, dict) and (block.get("phase") == "commentary" or block.get("type") == "thinking")


def text_of(content, answer: bool = False, before: str = "", part=None) -> str:
    """The words of a message. The Responses API and MCP tools give a list of blocks; reasoning and call blocks are not words. Parts of a reply, which
    are numbered, stand apart. answer: without what was said on the way, when an answer follows it. before, part: the text this one goes on from, and
    the number of its last part."""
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


def has_answer(content) -> bool:
    """Whether a reply says more than how the work goes."""
    blocks = [content] if isinstance(content, str) else content or []
    return any(_words(b).strip() and not _on_the_way(b) for b in blocks)


def part_of(content):
    """The number of the last part with words in it, if they are numbered."""
    return next((b.get("index") for b in reversed(content) if isinstance(b, dict) and _words(b)), None) if isinstance(content, list) else None


def _sendable(value):
    """Half a surrogate pair, as in a \\ud800 the model did not escape, cannot be encoded, and every later request would fail."""
    text = json.dumps(value, ensure_ascii=False)
    return json.loads(_HALF.sub("\ufffd", text)) if _HALF.search(text) else value


def own_content(message: AIMessage):
    """The content without its copies of the tool calls. The Responses API keeps them there too, and LangChain writes them again from tool_calls, so a
    call that is changed must not survive in the content."""
    content = message.content
    return [b for b in content if not (isinstance(b, dict) and b.get("type") == "function_call")] if isinstance(content, list) else content


def ends(text: str, step: int, limit: int = ENDS) -> str:
    """A long text in so many characters: its two ends, and between them how to see the whole of it."""
    if len(text) <= limit:
        return text
    mark = f"\n…{note_text('shortened', chars=len(text), step=step)}…\n"
    half = max(0, limit - len(mark)) // 2
    return text[:half] + mark + text[len(text) - half:]


def shown(e: Entry, limits: dict[int, int]) -> BaseMessage:
    """The message of an entry as the model sees it: an old result by its two ends, an old reply without its thought. Arguments stay whole, because
    models copy the calls they see, shortened ones too."""
    if e.n not in limits:
        return e.message
    if e.kind == "tool":
        return e.message.model_copy(update={"content": ends(text_of(e.message.content), e.n, limits[e.n])})
    return e.message.model_copy(update={"additional_kwargs": {k: v for k, v in e.message.additional_kwargs.items() if k != "reasoning_content"}})


class Transcript:
    """path None: a conversation that is not kept, such as a sub-agent's."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self.entries: list[Entry] = []
        self._size = 0              # of the file, as far as this process has read or written it
        self._torn = False          # the file ends in the middle of a line, which koda was writing when it was killed
        self.writing = ""           # the reply that is on its way, as far as it stands on the screen
        self.reads: dict = {}       # of the newest step, by call, until a reply has come to a request that showed them, see seen.pending_reads()
        self.held: dict[int, int] = {}      # limits for a single request, see Context.room_for_a_memo(). The log does not hear of them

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
        return self.add("user", text=text, **({"decided": True} if isinstance(text, Decided) else {}))

    def note(self, kind: str, text: str, **more) -> Entry:
        return self.add("note", note=kind, text=text, **more)

    def ai(self, m: AIMessage, meter: str = "") -> Entry:
        self.writing = ""
        meta = {k: v for k, v in (m.response_metadata or {}).items() if k in ("finish_reason", "status", "model_name", "id")}
        return self.add("ai", content=_sendable(m.content), thinking=_sendable((m.additional_kwargs or {}).get("reasoning_content") or ""),
                        calls=[{"name": c["name"], "args": _sendable(c["args"]), "id": c["id"]} for c in m.tool_calls],
                        usage=dict(m.usage_metadata) if m.usage_metadata else None, meta=meta, **({"meter": meter} if meter and m.usage_metadata else {}))

    def tool(self, m: ToolMessage) -> Entry:
        """For whoever opens the session again: pictures, their files among its artifacts, fate, "never" for a call that has not run, "cut" for one whose end
        nobody has seen, args, where the person has changed them, the diff of an edit, and the seconds it took, without those it has waited for a yes."""
        ok, more = m.status != "error", {name: value for name in ("fate", "args", "diff") if (value := m.additional_kwargs.get(name))}
        if (took := m.additional_kwargs.get("took")) is not None:
            more["took"] = took
        if pictures := m.additional_kwargs.get("pictures"):
            more["pictures"] = ["/".join(Path(p).parts[-2:]) for p in pictures]
        return self.add("tool", call=m.tool_call_id, name=m.name, content=m.content if ok else f"{FAILED}{m.content}", ok=ok, **more)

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
        return "\n\n".join(e.data["text"] for e in self.entries[start:] if e.kind == "user") if start >= 0 else ""

    def requests(self, before: int) -> list[tuple[int, list[str], str]]:
        """What the user has asked for in front of entry `before`, one item per request: (its entry, its words and what was added during the work,
        koda's note when it was broken off or "")."""
        out, over, last = [], True, None
        for e in self.entries[:before]:
            if e.kind == "user":
                if over:
                    out.append((e.n, [e.data["text"]], ""))
                else:
                    out[-1][1].append(e.data["text"])
                over = False
            elif e.kind == "end":
                over = True
            elif e.kind == "note" and e.data["note"] in ("stopped", "limit") and out:
                if last.kind != "ai" or last.data["calls"]:         # behind an answer only its check was stopped
                    out[-1] = *out[-1][:2], e.data["text"]
                over = over or e.data["note"] == "stopped"
            last = e if e.kind in MESSAGES else last
        return out

    def answer_since(self, start: int) -> str:
        """The newest answer behind entry `start`. Words in front of a call are none, and one that the output limit has cut goes on in the next reply."""
        text, goes_on = "", False
        for e in self.entries[start:]:
            if e.kind == "ai" and not e.data["calls"]:
                text, goes_on = (text if goes_on else "") + text_of(e.data["content"], answer=True), True
            elif e.kind in ("ai", "tool") or e.kind == "note" and e.data["note"] not in ("cut", "memo"):
                goes_on = False
        return text

    def counts(self, reply: Entry) -> bool:
        """Whether a reply without calls is an answer. Behind one that is none stands a note of koda. One the verifier has objected to stays on the screen."""
        behind = self.entries[reply.n + 1:reply.n + 2]
        return not behind or behind[0].kind != "note" or behind[0].data["note"] == "verify"

    @property
    def answer(self) -> str:
        """The newest answer to that request, "" when there is none. Its check may be missing, or may have objected."""
        start = self.unfinished
        replies = [e for e in self.entries[start:] if e.kind == "ai" and not e.data["calls"]] if start >= 0 else []
        return self.answer_since(start).strip() if replies and self.counts(replies[-1]) else ""

    def mend(self) -> None:
        """Makes a conversation that was cut off one that can go on. Only for the koda that holds the session."""
        if self.unfinished < 0:
            return
        self.close_calls()
        self.note("stopped", note_text("killed"))

    def close_calls(self, begun: Container[str] | None = None) -> None:
        """Calls without a result get one, because no server takes a call without it. begun: the ids of those that have run, None when nobody knows."""
        last = self.last("ai")
        changed = {e.data["call"]: e.data["args"] for e in self.entries[last.n:] if e.kind == "change"} if last else {}         # by the person, before they ran
        for call in self.open_calls():
            ran = begun is None or call["id"] in begun
            text, more = note_text("interrupted" if ran else "not_begun"), {"fate": "cut" if ran else "never"}
            if ran and (args := changed.get(call["id"])):
                text += "\n" + note_text("rewritten_cut", command=both_ends(" ".join(str(args.get("command")).split()), 300))
                more["args"] = args
            self.tool(ToolMessage(text, tool_call_id=call["id"], name=call["name"], status="error", additional_kwargs=more))

    def open_calls(self) -> list[dict]:
        """Calls of the last reply without a result."""
        last = next((e for e in reversed(self.entries) if e.kind == "ai"), None)
        if last is None:
            return []
        done = {e.data["call"] for e in self.entries[last.n + 1:] if e.kind == "tool"}
        return [c for c in last.data.get("calls") or [] if c["id"] not in done]

    def call_of(self, result: Entry) -> dict:
        """The call a result has come from. Of the reply before it, because some servers number the calls of every reply from 0."""
        reply = next((e for e in reversed(self.entries[:result.n]) if e.kind == "ai"), None)
        return next((c for c in reply.data["calls"] if c["id"] == result.data["call"]), {}) if reply else {}

    def unread(self) -> list[Entry]:
        """The results of the newest step, while the agent has not answered to them."""
        last = self.last("ai")
        return [e for e in self.entries[last.n:] if e.kind == "tool"] if last else []

    def last(self, *kinds: str) -> Entry | None:
        return next((e for e in reversed(self.entries) if e.kind in kinds), None)

    @property
    def start(self) -> int:
        """First entry the model still sees as it was. A summary stands for what lies before it."""
        summary = self.last(SUMMARY)
        return summary.data["keep"] if summary else 0

    @property
    def limits(self) -> dict[int, int]:
        """{entry: characters its result may still have} for the steps that have been shortened, 0 for a reply."""
        short = self.last("short")
        return ({int(n): limit for n, limit in short.data["limits"].items()} if short else {}) | self.held

    @property
    def changed_at(self) -> int:
        """Position of the last entry that changed the view behind the model's back. What a server counted before it no longer holds."""
        return max((e.n for kind in (SUMMARY, "short") if (e := self.last(kind))), default=-1)

    @property
    def ratio(self) -> float:
        return self.ratio_for("")

    def ratio_for(self, meter: str) -> float:
        """Tokens a server counts for one that koda estimates, as they were known when the view was cut last. Until the next reply there is nothing better."""
        return (e := self.last(SUMMARY)) and e.measured_by(meter) and e.data.get("ratio") or 1.0

    @property
    def counted(self) -> int:
        return self.counted_by("")

    def counted_by(self, meter: str) -> int:
        """Tokens the server counted for the newest reply and its prompt. 0 before the first reply and right after the view was cut."""
        for e in reversed(self.entries[self.changed_at + 1:]):
            if e.kind == "ai" and (usage := e.data.get("usage")):
                if not e.measured_by(meter):
                    return 0
                return (usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0)
        return 0

    def steps(self) -> list[Entry]:
        """The messages the model still sees."""
        return [e for e in self.entries[self.start:] if e.kind in MESSAGES]

    def view(self, *more: HumanMessage) -> list[BaseMessage]:
        """The messages of the next request, without the system message. more: stands at the end of this one request and is not kept."""
        limits, out = self.limits, []
        if summary := self.last(SUMMARY):
            out.append(note("summary", summary.data["text"]))
        for m in [*(shown(e, limits) for e in self.steps()), *more]:
            if isinstance(m, HumanMessage) and out and isinstance(out[-1], HumanMessage):       # some chat templates insist on turns
                m = _joined(out.pop(), m)
            out.append(m)
        return out



def _joined(a: HumanMessage, b: HumanMessage) -> HumanMessage:
    """Two messages in the user's place as one. It counts as the user's as soon as one of them is."""
    text = f"{text_of(a.content)}\n\n{text_of(b.content)}"
    kinds = note_kind(a), note_kind(b)
    return note(kinds[1], text) if all(kinds) else HumanMessage(text)
