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
                note = note_text("undone", task=self.words, files=files, aside=self.aside or "(없음)")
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
                    files += f" (수정 도구만으로 바뀐 것이 아닌 것: {few(map(readable, others))})"
            except (OSError, ValueError) as e:
                files = str(e)
            lines.append(f"- {id} \"{Undo(self._session, turn).words}\"{' (되돌림)' if turn.get('undone') else ''}: {files}")
        if not lines:
            raise ToolException("되돌릴 것이 없다. 이 세션의 앞 요청 중에 파일을 바꾸고 그 기록이 남은 것이 없다.")
        return ("파일을 바꾼 앞 요청을 새것부터 적었다. 사용자의 말에 맞는 것을 골라 그 id 로 다시 불러라. "
                "여러 개를 되돌릴 때는 새것부터 하나씩 한다.\n" + "\n".join(lines))

    def run(self, id: str, everything: bool = False) -> tuple[str, tuple[Fact, ...]]:
        """(report, with what the record of the turn says of it when files went back)"""
        if not (turn := self._turns().get(id)):
            return self._list(), ()
        undo = Undo(self._session, turn)
        try:
            plan = undo.plan()
            restored, left = undo.take_back(everything, self._log)
        except (OSError, ValueError) as e:
            raise ToolException(f"요청 \"{undo.words}\" 은 이 도구로 되돌릴 수 없다({e}). 사용자가 원하면 직접 고쳐서 되돌려라.") from None
        others = [] if everything else plan.others
        first = fact("undone" if restored else "undone_nothing", request=undo.words)
        report = [first, *listed(restored, {})]
        if others:
            report += ["다음은 아직 그대로다. 수정 도구만으로 바뀐 것이 아니라, 그 요청의 명령이 바꿨거나 그 사이에 다른 곳에서 바뀌었다. 괄호는 되돌리면 될 일이다.",
                       *listed(others, {})]
            if plan.ran:
                report.append("그 요청이 실행한 것: " + few(f"`{text}`" for text in plan.ran))
            report.append("사용자의 말이 그 요청 전체를 뜻하면 everything=true 로 다시 불러 이것까지 되돌려라. "
                          "그 요청의 명령이 바꾼 것으로 보이지 않는 파일이 섞여 있으면 사용자의 것일 수 있으니 먼저 물어라.")
        if stays := {path: old for path, old in left.items() if path not in {c.path for c in others}}:
            report.append(f"되돌릴 수 없는 것: {few(places(stays))}. 그 뒤에 또 바뀌었거나, 내용이 기록되지 않았다.")
        if not restored and not others:
            raise ToolException("\n".join(report))
        if undo.aside:
            report.append(f"되돌리기 직전의 파일은 {undo.aside} 에 있다.")
        return "\n".join(report), (first,) if restored else ()

    def tools(self) -> list:
        @tool(response_format="content_and_artifact")
        def undo(request: str = "", everything: bool = False) -> tuple[str, tuple[Fact, ...]]:
            """사용자가 앞 요청에서 한 변경을 되돌려 달라고 할 때 쓴다("방금 거 취소해줘", "그 전이 나았어", "아니다 다시 살려줘").
            기억을 더듬어 손으로 고치지 말고 이것을 쓴다. 인자 없이 부르면 파일을 바꾼 앞 요청의 목록을 보여 준다.
            거기 적힌 id 로 다시 부르면, 그 요청에서 수정 도구로 바꾼 파일을 모두 그 전의 내용으로 돌린다.
            명령이 바꿨거나 그 사이에 다른 곳에서 바뀐 파일은 이름만 알려 주니, 사용자의 말이 그 요청 전체를 뜻하면 everything=true 로 함께 되돌린다.
            한 요청에서 한 일의 일부만 뺄 때는 쓰지 말고 직접 고친다.

            Args:
                request: 되돌릴 요청의 id. 목록을 보기 전에는 비운다
                everything: 수정 도구만으로 바뀐 것이 아닌 파일까지 되돌린다
            """
            return self.run(request, everything)
        return [undo]
