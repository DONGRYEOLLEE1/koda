from __future__ import annotations

from typing import Callable

from textual.message import Message

# 출력이 unified diff 훅인 편집 도구 — tool_handler(별도 trim 상한)·widgets(diff 색상 렌더)의 단일 출처.
DIFF_TOOLS = frozenset({"edit_file", "multi_edit", "patch_file"})


class SessionMessage(Message):
    """세션 하나에 속한 worker → UI 메시지. runner.post 가 session_id 를 채워 두면 앱이 그 세션의 대화 영역으로 보낸다(동시 실행 라우팅)."""

    session_id = ""


class TokenChunk(SessionMessage):
    """답변 본문 토큰 (astream_agent on_token 통과분)."""

    def __init__(self, text: str) -> None:
        self.text = text
        super().__init__()


class PhaseEvent(SessionMessage):
    """단계/도구/think/heartbeat 이벤트 (astream_agent·graph on_phase 통과분)."""

    def __init__(self, phase: str) -> None:
        self.phase = phase
        super().__init__()


class ApprovalRequest(SessionMessage):
    """위험 도구 승인 요청. resolve(True | Scope | False) 가 threading.Event 를 풀어 worker 를 재개한다. offers 는 이번 세션 동안 허용할 수 있는 범위(approvals.Scope) 목록이다."""

    def __init__(self, tool: str, args: object, resolve: Callable[[object], None], offers=()) -> None:
        self.tool = tool
        self.args = args
        self.resolve = resolve
        self.offers = list(offers)
        super().__init__()


class ApprovalExpired(SessionMessage):
    """Nobody answered in time, so the call was refused. The question goes away with it."""

    def __init__(self, request: ApprovalRequest) -> None:
        self.request = request
        super().__init__()


class UndoDone(SessionMessage):
    """/undo 가 끝남. note 는 알림 문구, ok 가 거짓이면 되돌리지 못했다."""

    def __init__(self, note: str, ok: bool = True) -> None:
        self.note = note
        self.ok = ok
        super().__init__()


class TurnDone(SessionMessage):
    """턴 종료. result 는 run_task 반환 dict 그대로, turns 는 세션 누적 턴 수. stopped 는 답이 나온 뒤의 작업(메모리·압축)을 사용자가 끊었다는 뜻이다."""

    def __init__(self, result: dict, turns: int, stopped: bool = False) -> None:
        self.result = result
        self.turns = turns
        self.stopped = stopped
        super().__init__()


class TurnCancelled(SessionMessage):
    """사용자가 Ctrl+C 로 턴을 중단함. did 는 그때까지 실제로 실행된 것의 기록이고, 비어 있으면 히스토리에 남긴 것도 없다."""

    def __init__(self, did: str = "") -> None:
        self.did = did
        super().__init__()


class TurnFailed(SessionMessage):
    """턴 실행 예외 (chat 의 '턴 실패: ...' 와 동등). did 는 TurnCancelled 와 같다."""

    def __init__(self, error: str, did: str = "") -> None:
        self.error = error
        self.did = did
        super().__init__()


class SessionClosed(Message):
    """세션 저장·메모리 추출 완료 — 앱 종료 신호."""

    def __init__(self, session_id: str, saved: bool) -> None:
        self.session_id = session_id
        self.saved = saved
        super().__init__()


class CompactDone(SessionMessage):
    """/compact 슬래시 커맨드 완료 — 압축 결과 안내."""

    def __init__(self, note: str, stopped: bool = False) -> None:
        self.note = note
        self.stopped = stopped
        super().__init__()


class ToolStart(SessionMessage):
    """툴 실행 시작 (langchain on_tool_start). run_id 로 ToolEnd 와 매칭하며, raw args 는 싣지 않는 표시 전용 채널이다. target 은 탐색성 도구일 때 (종류, 대상) 이고 그 외는 None."""

    def __init__(self, run_id: str, name: str, title: str, target: tuple[str, str] | None = None) -> None:
        self.run_id = run_id
        self.name = name
        self.title = title
        self.target = target
        super().__init__()


class ToolEnd(SessionMessage):
    """툴 실행 종료. output 은 redaction+길이 절단이 끝난 표시용 문자열, ok 는 성공 여부, name 은 도구 이름(diff 렌더 분기용)."""

    def __init__(self, run_id: str, output: str, ok: bool = True, name: str = "") -> None:
        self.run_id = run_id
        self.output = output
        self.ok = ok
        self.name = name
        super().__init__()


class Delivered(SessionMessage):
    """What the user sent during the turn has reached the agent."""

    def __init__(self, texts: list[str]) -> None:
        self.texts = texts
        super().__init__()


class ReplyStart(SessionMessage):
    """A model call begins. What it prints until the next one is one reply, and a retry takes back exactly that."""


class ReasoningEnd(SessionMessage):
    """LLM 호출 하나가 끝났을 때의 사고 내용(reasoning_content). 스트리밍하지 않고 완료 후 한 번에 싣는다."""

    def __init__(self, run_id: str, text: str) -> None:
        self.run_id = run_id
        self.text = text
        super().__init__()


class MemorySaved(SessionMessage):
    """턴 완료 후 메모리 판정으로 항목이 저장됨 (유형, 항목)."""

    def __init__(self, kind: str, note: str) -> None:
        self.kind = kind
        self.note = note
        super().__init__()


class UsageUpdate(SessionMessage):
    """LLM 호출 하나의 토큰 사용량. input 은 그 호출의 프롬프트 크기(현재 컨텍스트 점유의 근사값)."""

    def __init__(self, input_tokens: int, output_tokens: int) -> None:
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        super().__init__()


class McpLoaded(Message):
    """MCP 서버 연결(또는 재연결)이 끝남. servers 는 연결 결과가 채워진 McpServer 목록."""

    def __init__(self, servers: list) -> None:
        self.servers = servers
        super().__init__()
