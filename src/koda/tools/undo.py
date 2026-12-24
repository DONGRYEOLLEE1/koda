"""Taking back what was done for an earlier request, for a user who asks for it in words. /undo does the same for one who types it."""
from __future__ import annotations

from langchain_core.tools import tool

_LISTED, _NAMED = 12, 30       # requests in the list, files in a report


def _name(turn: dict) -> str:
    return "\"" + " ".join(turn["task"].split())[:80] + "\""


def _few(names: list[str], most: int) -> str:
    return ", ".join(names[:most]) + (f" 외 {len(names) - most}개" if len(names) > most else "")


class UndoTool:
    """The agent picks the request by its number from a list. "The last one" alone would be a guess: after an undo it can mean one step further back or the opposite."""

    def __init__(self, session, log=None):
        """log: of the running turn, which has to know what was put back."""
        self._session, self._log = session, log
        self._listed = -1       # the request in which the agent was last given the list

    def _chosen(self, number: int):
        """The way back of that request, None while there is nothing to do: the list comes first, so that a number is never a guess."""
        from ..session_turn import Undo, standing       # it needs the log of a turn, which needs the tools
        turns = self._session.turns
        turn = turns[number - 1] if 0 < number <= len(turns) and self._listed == self._session.transcript.unfinished else {}
        return Undo(self._session, turn) if turn.get("undo") and any(t is turn for t in standing(turns)) else None

    def about(self, args: dict) -> dict | None:
        """What the user is asked, None when the call will change nothing."""
        number = int(args.get("request") or 0)
        try:
            todo, left = back.plan() if (back := self._chosen(number)) else ([], [])
        except (OSError, ValueError):
            todo = []           # the tool says why
        if not todo:
            return None
        lines = [f"요청 {number} {_name(back.turn)} 에서 바꾼 파일 {len(todo)}개를 되돌립니다.", *self._files(todo, 10)]
        return {"about": "\n".join([*lines, *([f"그대로 두는 파일: {_few(left, 5)}"] if left else [])])}

    @staticmethod
    def _files(todo: list[tuple[str, str]], most: int) -> list[str]:
        from ..session_turn import UNDO_MARKS
        return [*(f"{path} ({UNDO_MARKS[mark]})" for mark, path in todo[:most]), *([f"외 {len(todo) - most}개"] if len(todo) > most else [])]

    def _list(self, number: int) -> str:
        from ..session_turn import Undo, standing
        self._listed = self._session.transcript.unfinished
        turns, there, lines = self._session.turns, {id(t) for t in standing(self._session.turns)}, []
        number_of = {t.get("request"): n for n, t in enumerate(turns, 1)}
        for n, t in reversed([*enumerate(turns, 1)]):
            if not t.get("undo") or len(lines) == _LISTED:
                continue
            if id(t) not in there:
                by = next((number_of[b] for b in t.get("undone_by", ()) if b in number_of and id(turns[number_of[b] - 1]) in there), 0)
                lines.append(f"{n}. {_name(t)}: 이미 되돌렸다" + (f". 다시 살리려면 {by}번을 되돌린다" if by else ""))
                continue
            try:
                todo, _ = Undo(self._session, t).plan()
                what = _few([path for _, path in todo], 4) or "그 뒤에 또 바뀌어 이 도구로는 되돌릴 수 없다"
            except (OSError, ValueError) as e:
                what = f"되돌릴 수 없다({e})"
            took = [m for m, u in enumerate(turns, 1) if t.get("request") in u.get("undone_by", ()) and m < n]
            lines.append(f"{n}. {_name(t)}: {what}" + (f" ({', '.join(map(str, took))}번을 되돌린 요청이라, 이것을 되돌리면 그것이 다시 살아난다)" if took else ""))
        if not lines:
            return "실패: 되돌릴 것이 없다. 이 세션의 앞 요청 중에 파일을 바꾼 것이 없다."
        head = f"{number}번은 바로 되돌릴 수 없다. " if number else ""
        return f"{head}파일을 바꾼 앞 요청을 새것부터 적었다. 사용자의 말에 맞는 것을 골라 undo(request=번호) 로 불러라. 여러 개를 되돌릴 때는 큰 번호부터 하나씩 한다.\n" + "\n".join(lines)

    def run(self, number: int) -> str:
        from ..session_turn import PUT_BACK
        if not (back := self._chosen(number)):
            return self._list(number)
        try:
            todo = back.plan()[0]
            restored, left = back.take_back(by=self._session.transcript.unfinished, log=self._log)
        except (OSError, ValueError) as e:
            return f"실패: 요청 {number} {_name(back.turn)} 은 이 도구로 되돌릴 수 없다({e}). 사용자가 원하면 직접 고쳐서 되돌려라."
        kept = f"그대로 둠: {_few(left, _NAMED)}. 그 뒤에 또 바뀌었거나, 그 요청이 바꾼 것이 아니거나, 내용이 기록되지 않았거나(비밀값, 아주 큰 파일), 쓸 수 없는 파일이다."
        if not restored:
            return f"실패: 요청 {number} {_name(back.turn)} 에서 되돌린 파일이 없다. {kept} 사용자가 원하면 직접 고쳐서 되돌려라."
        return "\n".join([f"{PUT_BACK}: 요청 {number} {_name(back.turn)} 이 바꾼 파일을 그 전으로 돌렸다.", *([kept] if left else []),
                          *self._files([(mark, path) for mark, path in todo if path in restored], _NAMED), *([f"되돌리기 직전의 파일은 {back.aside} 에 있다."] if back.aside else [])])

    def tools(self) -> list:
        @tool
        def undo(request: int = 0) -> str:
            """사용자가 앞 요청에서 한 변경을 되돌려 달라고 할 때 쓴다("방금 거 취소해줘", "그 전이 나았어", "아니다 다시 살려줘"). 기억을 더듬어 손으로 고치지 말고 이것을 쓴다.
            인자 없이 부르면 파일을 바꾼 앞 요청의 번호를 보여 준다. 그 번호로 다시 부르면 그 요청이 바꾼 파일을 모두 그 전의 내용으로 돌린다.
            한 요청에서 한 일의 일부만 뺄 때는 쓰지 말고 직접 고친다.

            Args:
                request: 되돌릴 요청의 번호. 목록을 보기 전에는 비운다
            """
            return self.run(request)
        return [undo]
