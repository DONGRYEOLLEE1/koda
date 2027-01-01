"""Taking back what an earlier request has changed: /undo for a user who types it, and a tool of the agent for one who asks for it in words."""
from __future__ import annotations

from collections.abc import Iterable
from contextlib import contextmanager, suppress

from langchain_core.tools import ToolException, tool

from ..checkpoint import Change, Checkpoints, Plan
from ..facts import Fact, again, fact, joined, said
from ..files import readable
from ..prompts import note_text
from ..session import Session, SessionBusy
from ..words import phrase

_BACK = {"A": "undo_goes", "M": "undo_changes", "D": "undo_comes_back"}         # what becomes of a file, by what the turn has done to it
_NAMED = 20         # files that a question or a report names
_WORDS = 80             # characters of a request that say which one it was


def few(names: Iterable[str]) -> Fact:
    names = list(names)
    first = joined(", ", names[:_NAMED])
    return fact("few", names=first, n=len(names) - _NAMED) if len(names) > _NAMED else first


def places(stays: dict[str, str]) -> list[str]:
    """What an undo leaves, each with the place where it was before."""
    return [fact("moved", path=readable(path), old=readable(old)) if old else readable(path) for path, old in sorted(stays.items())]


def listed(changes: list[Change], stays: dict[str, str]) -> list[str]:
    """What an undo would do, for the person who is asked: a line for each file, and the names of those that stay as they are."""
    lines = [fact(_BACK[c.mark], path=readable(c.path)) for c in changes[:_NAMED]]
    if len(changes) > _NAMED:
        lines.append(fact("undo_more", n=len(changes) - _NAMED))
    if stays:
        lines.append(fact("undo_stays", files=few(places(stays))))
    return lines


def _record_of(turn: dict) -> str:
    """The id of what a turn has stored for its way back, "" without one."""
    entry = turn.get("undo")
    return entry.get("record", "") if isinstance(entry, dict) else ""           # an older koda kept something else there


def partial_undo(turn: dict) -> Fact | None:
    """What went back and what did not, also after the snapshot has expired."""
    result = turn.get("undo_result") or {}
    if result.get("restored") and result.get("remaining"):
        return fact("partial_undo", restored=few(map(readable, result["restored"])), remaining=few(map(readable, result["remaining"])))
    return None


def undo_mark(turn: dict) -> str:
    """The marker beside an earlier request in the conversation and the verifier's evidence."""
    if partial := partial_undo(turn):
        return f" ({partial})"
    return " (undone)" if turn.get("undone") else ""


class Undo:
    """The way back to before a turn, or else before the newest that has changed something and has not been taken back.

    Each use goes one turn further, never past a turn that cannot be undone: skip() does that.
    """

    def __init__(self, session: Session, turn: dict | None = None):
        self.session = session
        self.turn = turn or self._newest()
        self.aside = ""         # after run(): the folder that holds the files as they were until then

    @property
    def words(self) -> str:
        """How the request began that would be taken back."""
        words = " ".join(self.turn["task"].split())
        return words if len(words) <= _WORDS else words[:_WORDS].rstrip() + "…"

    def _newest(self) -> dict | None:
        for t in reversed(self.session.turns):
            # Each /undo goes one request further even when some files had to stay, but one that an undo has brought back can be taken back again.
            partly = (t.get("undo_result") or {}).get("restored") and not t.get("again")
            if (t.get("undo") or "answer" not in t) and not (t.get("undone") or t.get("skipped") or partly):
                return t
        return None

    @contextmanager
    def _held(self):
        """The session for this window alone, as it is now. OSError when another window has gone on in it since the user was asked."""
        with self.session.working():
            now = self._newest()
            if now is None or now.get("at") != self.turn.get("at"):
                raise OSError(fact("went_on_elsewhere"))
            self.turn = now
            yield

    def _record(self) -> str:
        """OSError when this turn has no way back."""
        if record := _record_of(self.turn):
            return record
        entry = self.turn.get("undo")
        raise OSError(isinstance(entry, dict) and again(entry.get("why")) or fact("no_way_back_old"))

    def plan(self) -> Plan:
        """OSError when this turn has no way back."""
        if "answer" not in self.turn:           # koda was killed in it, and whoever holds the session next gives it its end
            try:
                with self.session.working():
                    self.turn = self._newest() or self.turn
            except SessionBusy as e:
                raise OSError(*e.args) from None
        return Checkpoints(self.session.root).plan(self._record())

    def _mark(self, turn: dict, paths: set[str], undone: bool, left: dict[str, str] | None = None) -> None:
        """An undo of an undo only reactivates the files it actually restored. The same request may have been taken back in several steps."""
        result = turn.get("undo_result") or {}
        restored, remaining = set(result.get("restored", ())), set(result.get("remaining", ()))
        if left is not None:
            # The current plan already excludes files that are back. A new folder that git ignores, such as __pycache__/, is no work of the request. One that it has deleted is.
            before = Checkpoints(self.session.root).left_out(_record_of(turn))
            remaining = {path for path, was in left.items() if was or not path.endswith("/") or path in before and not (self.session.root / path).is_dir()}
        elif not result:                    # older sessions kept only a flag and record ids
            with suppress(OSError, ValueError):
                own, others = Checkpoints(self.session.root).files(_record_of(turn))
                paths = paths.intersection(own + others)
                if not paths:
                    return
                (restored if turn.get("undone") else remaining).update(own, others)
        if undone:
            remaining -= paths
            restored = (restored | paths) - remaining
        else:
            restored -= paths
            remaining |= paths
        turn["undone"] = bool(restored) and not remaining
        turn["undo_result"] = {"restored": sorted(restored), "remaining": sorted(remaining)}
        turn["again"] = not undone
        if took := turn.get("took_back"):
            for earlier in self.session.turns:
                if earlier is turn:
                    break
                if (record := _record_of(earlier)) in took:
                    affected = paths.intersection(took[record]) if isinstance(took, dict) else paths
                    if affected:
                        self._mark(earlier, affected, not undone)

    def take_back(self, others: bool = False, log=None) -> tuple[list[Change], dict[str, str]]:
        """(what went back, what stays). others: also what not only the edit tools have changed. log: of the turn that does it, if one does."""
        with self.session.moving:
            restored, left, self.aside = Checkpoints(self.session.root).undo(self._record(), others)
            for c in restored if log else ():
                log.was_at(c.path, c.new, c.old)
            if restored:
                paths = {c.path for c in restored}
                self._mark(self.turn, paths, True, left)
                if log and (now := self.session.begun):
                    took, record = now.setdefault("took_back", {}), self._record()
                    took[record] = sorted(paths.union(took.get(record, ())))
                    with suppress(OSError):       # keep the scope even if koda stops before the next reply
                        self.session.save()
        return restored, left

    def run(self, others: bool = False) -> tuple[list[Change], dict[str, str]]:
        with self._held():
            restored, left = self.take_back(others)
            if restored:
                files = few(readable(c.path) for c in restored)
                partial = partial_undo(self.turn)
                note = note_text("partly_undone" if partial else "undone", task=self.words, files=files, scope=partial, aside=self.aside or "(none)")
                with suppress(OSError):         # the files are back, whatever a full disk says. This goes with the next save
                    self.session.transcript.note("undone", note, files=[readable(c.path) for c in restored], remaining=sorted(map(readable, left)), aside=str(self.aside))
                    self.session.save()
            return restored, left

    def skip(self) -> None:
        """Leaves this turn as it is, so that the next /undo looks at the one before it."""
        with self._held():
            self.turn["skipped"] = True
            with suppress(OSError):             # as in run()
                self.session.save()


class UndoTool:
    """The agent picks the request from a list, by an id. A number would be a guess that hits something: "one step back" is not request 1."""

    def __init__(self, session: Session, log=None):
        """log: of the running turn, which has to know what was put back."""
        self._session, self._log = session, log

    def _turns(self) -> dict[str, dict]:
        """{id: turn} of the requests that have a way back, the newest first."""
        return {record[:6]: t for t in reversed(self._session.turns) if (record := _record_of(t))}

    def about(self, args: dict) -> dict | None:
        """What the user is asked, None when the call will change nothing."""
        if not (turn := self._turns().get(str(args.get("request") or ""))):
            return None
        undo, everything = Undo(self._session, turn), bool(args.get("everything"))
        try:
            plan = undo.plan()
        except TimeoutError as e:
            return {"about": phrase("undo.asks_blindly", request=undo.words, why=e)}
        except (OSError, ValueError):
            return None         # the tool says why
        others = plan.others if everything else []
        if not plan.own and not others:
            return None
        lines = [phrase("undo.asks", request=undo.words, n=len(plan.own) + len(others))]
        if others:
            lines += [*listed(plan.own, {}), phrase("undo.others"), *listed(others, plan.stays)]
        else:
            lines += listed(plan.own, plan.without_others)
        return {"about": "\n".join(map(said, lines))}

    def _list(self) -> str:
        store, lines = Checkpoints(self._session.root), []
        for id, turn in self._turns().items():
            try:
                own, others = store.files(_record_of(turn))
                files = few(map(readable, own))
                if others:
                    files += f" (not changed by the edit tools alone: {few(map(readable, others))})"
            except (OSError, ValueError) as e:
                files = str(e)
            lines.append(f"- {id} \"{Undo(self._session, turn).words}\"{undo_mark(turn)}: {files}")
        if not lines:
            raise ToolException("There is nothing to undo. No earlier request of this session has changed files and left a record of it.")
        return note_text("undo_list") + "\n" + "\n".join(lines)

    def run(self, id: str, everything: bool = False) -> tuple[str, tuple[Fact, ...]]:
        """(report, with what the record of the turn says of it when files went back)"""
        if not (turn := self._turns().get(id)):
            return self._list(), ()
        undo = Undo(self._session, turn)
        try:
            plan = undo.plan()
            restored, left = undo.take_back(everything, self._log)
        except (OSError, ValueError) as e:
            raise ToolException(f"The request \"{undo.words}\" cannot be undone with this tool ({e}). If the user wants it, take its changes back yourself by editing the files.") from None
        others = [] if everything else plan.others
        partial = restored and partial_undo(turn)
        first = joined(" · ", [undo.words, partial]) if partial else fact("undone" if restored else "undone_nothing", request=undo.words)
        report = [first, *listed(restored, {})]
        if others:
            report += ["The following are still as they are. They were not changed by the edit tools alone: a command of that request has changed them, or they have changed elsewhere in the meantime. The brackets say what would happen if they were undone.",
                       *listed(others, {})]
            if plan.ran:
                report.append("What that request has run: " + few(f"`{text}`" for text in plan.ran))
            report.append("If the user's words mean that request as a whole, call this again with everything=true to undo these too. "
                          "If there are files among them that do not look as if a command of that request has changed them, they may be the user's own, so ask first.")
        changed = plan.changed_since.intersection(left)
        if changed:
            report.append(note_text("undo_changed_since", paths=few(map(readable, sorted(changed)))))
        excluded = changed.union(c.path for c in others)
        if stays := {path: old for path, old in left.items() if path not in excluded}:
            report.append(note_text("undo_left", paths=few(places(stays))))
        if not restored and not others:
            raise ToolException("\n".join(report))
        if undo.aside:
            saved = few(readable(c.path) for c in restored if c.new)
            report.append(note_text("undo_aside", paths=saved, aside=undo.aside))
        return "\n".join(report), (first,) if restored else ()

    def tools(self) -> list:
        @tool(response_format="content_and_artifact")
        def undo(request: str = "", everything: bool = False) -> tuple[str, tuple[Fact, ...]]:
            """Use it when the user asks for the changes of an earlier request to be undone ("undo what you just did", "it was better before", "no, bring it back").
            Use this and do not repair things by hand from memory. Called without arguments, it shows the list of earlier requests that have changed files.
            With a request id, each file is checked separately. A file edited since that request is skipped automatically, even with everything=true. Use this tool when the user wants those later edits preserved.
            By default it restores the agent's edits. Set everything=true to also restore eligible changes made by commands when the user asks for the whole request.
            Only use a manual edit if the user wants part of a change within a file.

            Args:
                request: The id of the request to undo. Leave it empty until you have seen the list
                everything: Also undoes files that were not changed by the edit tools alone
            """
            return self.run(request, everything)
        return [undo]
