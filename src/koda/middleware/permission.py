from __future__ import annotations

import asyncio

from langchain.agents.middleware import AgentMiddleware

from ..denygate import check_command
from ..notes import DECLINED
from ..tools import SAFE_TOOLS
from .tool_calls import tool_error


def _command_text(call: dict) -> str:
    args = call.get("args") or {}
    v = args.get("argv") or args.get("command") or ""
    return " ".join(map(str, v)) if isinstance(v, list) else str(v)


class PermissionMiddleware(AgentMiddleware):
    """approver: (tool_name, args) -> bool. SAFE_TOOLS 외 전부 게이트, denygate 가 앞단에서 hard deny/confirm 을 가른다."""

    def __init__(self, approver, agent: str = "main", mcp_auto_approve=(), root=None, log=None):
        super().__init__()
        self._approver = approver
        self._agent = agent
        self._mcp_auto = frozenset(mcp_auto_approve)  # 자동 승인 허용된 읽기 전용 MCP 이름(opt-in)
        self._root = root
        self._log = log

    def _refuse(self, call: dict, text: str, why: str):
        if self._log is not None:
            self._log.refuse(call, why)
        return tool_error(call, text)

    def _blocked(self, call: dict):
        """The static gate. No approval, --yolo included, gets past a deny."""
        if call.get("name") != "run_command":
            return None
        hit = check_command(_command_text(call), self._root)
        if hit is None:
            return None
        tier, reason = hit
        if tier == "deny":
            return self._refuse(call, f"거부됨(정적 차단): {reason}. 이 명령은 승인 여부와 무관하게 실행할 수 없다.", "안전 규칙이 막음")
        if getattr(self._approver, "auto", False):  # confirm: 자동 승인 무효
            return self._refuse(call, f"거부됨(HITL 필수): {reason}. 자동 승인(--yolo)으로는 실행할 수 없다.", "안전 규칙이 막음")
        return None

    def _needs_approval(self, call: dict) -> bool:
        return call.get("name") not in SAFE_TOOLS and call.get("name") not in self._mcp_auto

    def _no(self, call: dict):
        return self._refuse(call, f"거부됨: 사용자가 '{call.get('name')}' 실행을 승인하지 않았습니다. 같은 호출을 다시 요청하지 말고, "
                                  f"다른 방법이 없으면 무엇을 못 했는지 답에 적으세요.", DECLINED)

    def wrap_tool_call(self, request, handler):
        call = getattr(request, "tool_call", {}) or {}
        if blocked := self._blocked(call):
            return blocked
        if self._needs_approval(call) and not self._approver(call.get("name"), call.get("args")):
            return self._no(call)
        return handler(request)

    async def awrap_tool_call(self, request, handler):
        call = getattr(request, "tool_call", {}) or {}
        if blocked := self._blocked(call):
            return blocked
        if self._needs_approval(call):
            # A person may take minutes to answer. Asked on the event loop, the question would also hold up cancelling the turn.
            ask = self._approver if getattr(self._approver, "auto", False) else None
            ok = ask(call.get("name"), call.get("args")) if ask else await asyncio.to_thread(self._approver, call.get("name"), call.get("args"))
            if not ok:
                return self._no(call)
        return await handler(request)
