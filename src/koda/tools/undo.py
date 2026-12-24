"""Taking back a turn for a user who asks for it in words. /undo does the same for one who types it."""
from __future__ import annotations

from langchain_core.tools import tool

_NAMED = 30


def _request(back) -> str:
    return " ".join(back.turn["task"].split())[:80]


def _files(todo: list[tuple[str, str]]) -> list[str]:
    from ..session_turn import UNDO_MARKS
    return [*(f"{path} ({UNDO_MARKS[mark]})" for mark, path in todo[:_NAMED]), *([f"외 {len(todo) - _NAMED}개"] if len(todo) > _NAMED else [])]


def about_undo(session, args: dict) -> dict:
    """What the user is shown before it happens."""
    from ..session_turn import Undo
    back = Undo(session, "undo" if args.get("bring_back") else "work")
    try:
        return {"about": "\n".join([f"되돌릴 요청: {_request(back)}", *_files(back.plan()[0])]) if back.turn else "되돌릴 것이 없다"}
    except (OSError, ValueError) as e:
        return {"about": f"되돌릴 수 없는 요청이다: {e}"}


def make_undo_tool(session) -> list:
    from ..session_turn import BROUGHT_BACK, Undo       # it needs the log of a turn, which needs the tools

    @tool
    def undo(bring_back: bool = False) -> str:
        """사용자가 앞 요청에서 한 변경을 되돌려 달라고 할 때 쓴다("방금 거 취소해줘", "그 전이 나았어"). 기억을 더듬어 손으로 고치지 말고 이것을 쓴다.
        파일을 바꾼 앞 요청 중 가장 최근 것 하나를 골라 그 요청이 바꾼 파일을 모두 그 전의 내용으로 돌린다. 한 번 더 부르면 그 앞의 요청을 되돌린다.
        그 요청에서 한 일의 일부만 빼거나, 뒤의 변경은 두고 더 앞의 것만 뺄 때는 쓰지 말고 직접 고친다.

        Args:
            bring_back: True 면 반대로, 이 도구로 되돌렸던 것을 다시 살린다("아니다, 다시 살려줘")
        """
        kind = "undo" if bring_back else "work"
        back = Undo(session, kind)
        if back.turn is None:
            return "실패: 다시 살릴 것이 없다. 되돌리기만 한 요청이 없거나 이미 살렸다." if bring_back else "실패: 되돌릴 것이 없다. 이 세션의 앞 요청 중에 파일을 바꾼 것이 없거나 이미 되돌렸다."
        name = _request(back)
        try:
            todo = back.plan()[0]
            restored, left = back.take_back(by=session.transcript.unfinished)
        except (OSError, ValueError) as e:
            return f"실패: \"{name}\" 요청은 이 도구로 되돌릴 수 없다({e}). 사용자가 원하면 직접 고쳐서 되돌려라."
        if not restored:
            return f"실패: 요청 \"{name}\" 이 바꾼 파일이 그 뒤에 또 바뀌어 되돌리지 못했다. 직접 고쳐서 되돌려라."
        done = f"{BROUGHT_BACK}: 요청 \"{name}\" 에서 되돌렸던 것을 다시 살렸다." if bring_back else f"되돌림: 요청 \"{name}\" 이 바꾼 파일을 그 전으로 돌렸다."
        lines = [done, *_files([(mark, path) for mark, path in todo if path in restored])]
        if left:
            lines.append("그대로 둠(그 뒤에 또 바뀌었거나 그 요청이 바꾼 것이 아님): " + ", ".join(left[:_NAMED]))
        if (before := Undo(session, kind)).turn and not bring_back:
            lines.append(f"한 번 더 부르면 그 앞의 요청 \"{_request(before)}\" 을 되돌린다. 사용자가 거기까지 원할 때만 부른다.")
        return "\n".join(lines)

    return [undo]
