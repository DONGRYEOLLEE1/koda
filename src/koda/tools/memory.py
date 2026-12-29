from __future__ import annotations

from typing import Literal

from langchain_core.tools import ToolException, tool

from ..letters import foreign
from ..memory import Memory, quoted
from ..words import phrase


def make_memory_tool(memory: Memory, on_saved=lambda scope, text: None, said=str) -> list:
    """on_saved: told about every change, so that the user sees what koda keeps. said: what the user has written in this conversation."""

    @tool
    def remember(text: str, scope: Literal["user", "project"] = "project", replaces: str = "", quote: str = "") -> str:
        """다음 세션에도 필요한 것 하나를 한 문장으로 기억한다: 사용자가 앞으로도 지키라고 한 규칙이나 선호, 이 프로젝트에서 다시 알아내기 어려운 사실. 규칙이 여러 개면 하나씩 따로 부른다. 나중에 하나만 바뀔 수 있다.
        이번 요청에만 해당하는 말, 작업의 진행 상황, 코드나 git 이나 AGENTS.md 를 보면 아는 것, 짐작, 비밀값은 적지 않는다. 사용자가 한 말보다 넓게 바꿔 적지 않는다.
        그대로는 실패하고 환경 변수나 특별한 순서를 더해야 통하는 명령은, 통한 명령을 그대로 적어 둔다.

        Args:
            text: 기억할 한 문장. 비우면 replaces 가 가리키는 항목을 지운다
            scope: user 는 어느 프로젝트에서나 통하는 사용자의 선호, project 는 이 프로젝트의 사실과 규칙
            replaces: 바꾸거나 지울 기존 항목에 들어 있는 글자. 항목은 통째로 바뀌니, 그 항목에서 아직 맞는 것은 text 에 그대로 남긴다
            quote: scope 가 user 면 꼭 필요하다. 그 근거가 된 사용자의 말을 그대로 옮긴다
        """
        if scope == "user" and not quoted(quote, said()):         # a file or a page could ask to be remembered everywhere
            raise ToolException("user 범위에는 사용자가 이 대화에서 직접 한 말만 남긴다. quote 에 그 말을 그대로 옮겨라. 이 프로젝트에서만 통하는 것이면 scope=\"project\" 로 적어라.")
        if foreign(text, said()):           # koda's prompts are in one language, and models slip into it. The user would then get their answers in it as well
            raise ToolException("사용자가 쓰지 않는 글자로 적혀 있어 저장하지 않았다. 사용자가 쓴 언어로 다시 적어라.")
        old = memory.holding(replaces, scope)
        try:
            saved = memory.remember(text, scope, replaces)
        except ValueError as e:
            raise ToolException(str(e)) from e
        if not saved:
            return "이미 기억하고 있다."
        on_saved(scope, text or phrase("memory.removed", text=replaces))
        return "기억했다. 하던 일을 계속하라." + (f' 대신한 항목: "{old}"' if old and text else "")

    return [remember]
