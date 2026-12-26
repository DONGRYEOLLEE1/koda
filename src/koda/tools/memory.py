from __future__ import annotations

from typing import Literal

from langchain_core.tools import tool

from ..memory import Memory


def make_memory_tool(memory: Memory, on_saved=lambda scope, text: None, said=str) -> list:
    """on_saved: told about every change, so that the user sees what koda keeps. said: what the user has written in this conversation."""

    replaced: list[str] = []

    @tool
    def remember(text: str, scope: Literal["user", "project"] = "project", replaces: str = "", quote: str = "") -> str:
        """다음 세션에도 필요한 것을 짧은 한 문장으로 기억한다. 사용자가 "앞으로", "항상", "기억해" 처럼 계속 지킬 규칙이나 선호를 말했거나,
        이 프로젝트에서 다시 알아내기 어려운 사실(숨은 함정, 서버를 띄우는 방법 등)을 확인했을 때만 쓴다. 테스트와 빌드 명령은 koda 가 실행 결과로 스스로 적는다.

        한 번에 한 가지만 적는다. 규칙이 여러 개면 나눠서 호출한다. 한 항목에 묶어 두면 그중 하나를 바꿀 때 나머지까지 사라진다.
        저장하지 않는 것: 이번 요청에만 해당하는 말, 지금 하는 작업의 진행 상황, 코드나 git 이나 AGENTS.md 를 보면 아는 것,
        확인하지 않은 짐작, 비밀값. 사용자가 한 말보다 넓게 바꿔 적지 않는다.

        Args:
            text: 기억할 한 문장(200자 이내). 비우면 replaces 가 가리키는 항목을 지운다
            scope: user 는 어느 프로젝트에서나 통하는 사용자의 선호, project 는 이 프로젝트의 사실과 규칙
            replaces: 바꾸거나 지울 기존 항목에 들어 있는 글자
            quote: scope 가 user 면 꼭 필요하다. 그 근거가 된 사용자의 말을 그대로 옮긴다
        """
        proof = " ".join(quote.split())
        if scope == "user" and (len(proof) < 4 or not any(proof in " ".join(words.split()) for words in (said(), *replaced))):      # a file or a page could ask to be remembered everywhere. What stood in an entry that this conversation has replaced was proven then
            return "오류: user 범위에는 사용자가 이 대화에서 직접 한 말만 남긴다. quote 에 그 말을 그대로 옮겨라. 이 프로젝트에서만 통하는 것이면 scope=\"project\" 로 적어라."
        old = memory.holding(replaces, scope)
        try:
            saved = memory.remember(text, scope, replaces)
        except ValueError as e:
            return f"오류: {e}"
        if not saved:
            return "이미 기억하고 있다."
        on_saved(scope, text or f"(지움) {replaces}")
        if old and text:            # an entry can hold more than what has changed in it
            replaced.append(old)
            return f"기억했다. 이 항목을 통째로 대신했다: \"{old}\"\n그 안에 아직 맞는 다른 내용이 있었으면 그것도 따로 기억해 두어라{' (quote 에는 위 항목의 그 부분을 그대로 옮긴다)' if scope == 'user' else ''}. 없었으면 하던 일을 계속하라."
        return "기억했다. 하던 일을 계속하라."

    return [remember]
