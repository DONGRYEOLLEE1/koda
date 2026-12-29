"""What the agent tells the screen while it works, and how the screen says it.

An event is `kind` or `kind:which`, made of ids, names and numbers. The words below are there to be read and to be translated, and nothing koda does
may hang on them.
"""
from __future__ import annotations

_SAID = {
    "verify": "결과를 검증하는 중",
    "edit": "검증에서 걸린 것을 고치는 중",
    "wait:server": "모델 서버를 기다리는 중",
    "wait:memo": "앞부분을 줄이기 전에 알아낸 것을 적는 중",
    "note:shortened": "오래된 도구 결과를 줄임",
    "note:summary": "앞부분을 요약으로 줄임",
    "note:cut": "한 번에 받은 결과가 많아 줄임",
    "note:no_undo": "git 이 없거나 폴더가 너무 커서 이 턴의 수정은 /undo 로 되돌릴 수 없음",
    "note:no_tracing": "Langfuse 의 키만 있고 LANGFUSE_HOST 가 없어 추적하지 않음. docker compose 로 띄운 것이면 http://localhost:28900 을 적으세요",
    "note:fell_back": "이어서 진행하지 못해 앞의 답을 씀",
    "lost:endless": "같은 말이 끝없이 되풀이되어 그 응답만 다시 요청함",
    "sent_back:empty": "빈 응답이라 이어서 다시 요청함",
    "sent_back:language": "사용자가 쓰지 않는 문자가 섞여 다시 요청함",
    "sent_back:job": "뒤에서 돌린 명령의 결과까지 보고 다시 답함",
    "sent_back:no_work": "도구를 쓰지 않고 답해 다시 요청함",
}
_OF_A_KIND = {
    "tool": "도구 실행: {}",
    "lost": "모델 연결 오류({}), 그 호출만 다시 시도함",
    "heartbeat": "진행 중… ({} 경과)",
    "think": "생각 중… (~{} tok)",
    "memory": "기억: {}",
    "picture": "이미지: {}",
}


def says(event: str) -> str:
    if event in _SAID:
        return _SAID[event]
    kind, _, which = event.partition(":")
    if kind == "todo":          # todo:<done>/<all>:<what is worked on>
        done, _, now = which.partition(":")
        return f"할 일 {done}" + (f" · 지금: {now}" if now else "")
    if kind == "agent":         # agent:<key>:<state>:<calls>:<seconds>:<title>, see notes.agent_key
        _, state, calls, seconds, title = which.split(":", 4)
        if state == "begins":
            return f"하위 에이전트 · {title} · 시작"
        return f"하위 에이전트 · {title} · {'끝남' if state == 'ends' else '멈춤'} · 도구 {calls}번 · {seconds}초"
    return _OF_A_KIND.get(kind, "{}").format(which)
