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
            if (t.get("undo") or "answer" not in t) and not t.get("undone") and not t.get("skipped"):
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

    def _mark(self, turn: dict, undone: bool) -> None:
        """Taking back a turn in which the agent has undone another brings that one to life again."""
        turn["undone"] = undone
        for t in self.session.turns:
            if _record_of(t) in turn.get("took_back", ()):
                self._mark(t, not undone)

    def take_back(self, others: bool = False, log=None) -> tuple[list[Change], dict[str, str]]:
        """(what went back, what stays). others: also what not only the edit tools have changed. log: of the turn that does it, if one does."""
        with self.session.moving:
            restored, left, self.aside = Checkpoints(self.session.root).undo(self._record(), others)
            for c in restored if log else ():
                log.was_at(c.path, c.new)
            if restored:
                self._mark(self.turn, True)
                if log and (now := self.session.begun):
                    now.setdefault("took_back", []).append(self._record())
        return restored, left

    def run(self, others: bool = False) -> tuple[list[Change], dict[str, str]]:
        with self._held():
            restored, left = self.take_back(others)
            if restored:
                files = few(readable(c.path) for c in restored)
                note = note_text("undone", task=self.words, files=files, aside=self.aside or "(none)")
                with suppress(OSError):         # the files are back, whatever a full disk says. This goes with the next save
                    self.session.transcript.note("undone", note, files=[readable(c.path) for c in restored], aside=str(self.aside))         # for the screen, also when the session is opened again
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
            lines.append(f"- {id} \"{Undo(self._session, turn).words}\"{' (undone)' if turn.get('undone') else ''}: {files}")
        if not lines:
            raise ToolException("There is nothing to undo. No earlier request of this session has changed files and left a record of it.")
        return ("These are the earlier requests that have changed files, the newest first. Pick the one that fits the user's words and call this again with its id. "
                "To undo several, take them one by one, the newest first.\n" + "\n".join(lines))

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
        first = fact("undone" if restored else "undone_nothing", request=undo.words)
        report = [first, *listed(restored, {})]
        if others:
            report += ["The following are still as they are. They were not changed by the edit tools alone: a command of that request has changed them, or they have changed elsewhere in the meantime. The brackets say what would happen if they were undone.",
                       *listed(others, {})]
            if plan.ran:
                report.append("What that request has run: " + few(f"`{text}`" for text in plan.ran))
            report.append("If the user's words mean that request as a whole, call this again with everything=true to undo these too. "
                          "If there are files among them that do not look as if a command of that request has changed them, they may be the user's own, so ask first.")
        if stays := {path: old for path, old in left.items() if path not in {c.path for c in others}}:
            report.append(f"What cannot be undone: {few(places(stays))}. It was changed again afterwards, or its content was not recorded.")
        if not restored and not others:
            raise ToolException("\n".join(report))
        if undo.aside:
            report.append(f"The files as they were right before the undo are in {undo.aside}.")
        return "\n".join(report), (first,) if restored else ()

    def tools(self) -> list:
        @tool(response_format="content_and_artifact")
        def undo(request: str = "", everything: bool = False) -> tuple[str, tuple[Fact, ...]]:
            """Use it when the user asks for the changes of an earlier request to be undone ("undo what you just did", "it was better before", "no, bring it back").
            Use this and do not repair things by hand from memory. Called without arguments, it shows the list of earlier requests that have changed files.
            Called again with an id from that list, it puts all files that the edit tools have changed in that request back to what was in them before.
            Files that a command has changed, or that have changed elsewhere in the meantime, are only named. If the user's words mean that request as a whole, undo them as well with everything=true.
            To take out only a part of what was done in one request, do not use it, make the edit yourself.

            Args:
                request: The id of the request to undo. Leave it empty until you have seen the list
                everything: Also undoes files that were not changed by the edit tools alone
            """
            return self.run(request, everything)
        return [undo]
