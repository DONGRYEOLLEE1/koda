from __future__ import annotations

import asyncio
import re

from langchain_core.callbacks import BaseCallbackHandler

from ..notes import ASIDE, AT_WORK, SUB_AGENTS, agent_key
from ..tools import todo
from ..transcript import text_of
from .model import DIFF_TOOLS, ReasoningEnd, ReplyStart, TodoList, ToolEnd, ToolStart, UsageUpdate

_OUTPUT_LIMIT = 2000  # 툴 output 표시 상한 (긴 파일 내용·셸 출력 절단)
_REASONING_LIMIT = 6000  # 사고 내용 표시 상한. 어려운 문제는 8k 자를 넘기도 한다
_EDIT_OUTPUT_LIMIT = 6000  # 편집 도구 diff 는 길 수 있어 별도(더 큰) 상한 — 기본 상한이 diff 를 반토막 내는 것 방지.

# 자격증명 대입으로 보이는 줄의 값만 가려 시크릿이 스크롤백에 평문으로 남지 않게 한다. 선택적 diff 마커([+\-])를 허용해 diff 의 +/- 접두 라인도 마스킹한다. The word has to be in the line that begins there: with \s in front of it the pattern would look behind every run of empty lines, from each of them anew. The value may stand in the next line.
_SECRET_LINE = re.compile(
    r"(?im)^([+\-]?[ \t]*[\w.\-]*(?:token|secret|password|authorization|credential|api[_-]?key)[\w.\-]*\s*[=:]\s*)(\S+)"
)


def _redact(text: str) -> str:
    return _SECRET_LINE.sub(r"\1[REDACTED]", text)


def _shown(text: str, limit: int) -> str:
    """What the screen gets of a text. Cut before it is masked: an output can be megabytes long, and koda stands still while a pattern runs over it."""
    return _redact(text[:limit]) + (" …(생략)" if len(text) > limit else "")


def _about(args: dict) -> str:
    """What a command does, in the words of the agent: few people can read a shell line in passing."""
    return " ".join(str(args.get("description") or "").split())[:80]


_NAMES = {todo.NAME: "할 일 목록", "remember": "기억해 두기", "recall": "앞 대화 찾아보기", "job": "뒤에서 도는 명령 확인", "skill": "스킬 읽기", "read_artifact": "긴 출력 다시 읽기", "analyze_image": "이미지 보기"}


def tool_title(name: str, args: dict) -> str:
    """도구 + 완성된 args → 표시용 제목. 결정론으로 만들며, 예상 키가 없으면 도구 이름으로 폴백한다."""
    args = args if isinstance(args, dict) else {}
    short = name
    if name in ("run_command", "run_readonly_command"):
        cmd = args.get("command") or ""
        return _about(args) or (f"$ {cmd}".strip() if cmd else "명령")
    path = args.get("path")
    if name == "read_file":
        return f"읽기 · {path}" if path else "파일 읽기"
    if name == "search_text":
        q = args.get("query")
        return f"검색 · {q}" if q else "텍스트 검색"
    if name == "list_files":
        return f"목록 · {path}" if path and path != "." else "파일 목록"
    if name == "edit_file":
        return f"수정 · {path}" if path else "파일 수정"
    if name == "multi_edit":
        return f"다중수정 · {path}" if path else "다중 수정"
    if name == "patch_file":
        return f"패치 · {path}" if path else "라인 패치"
    if name == "write_file":
        return f"쓰기 · {path}" if path else "파일 쓰기"
    if name == "create_dir":
        return f"디렉토리 · {path}" if path else "디렉토리 생성"
    if name == "delete_path":
        return f"삭제 · {path}" if path else "삭제"
    if name == "undo":
        return "앞 요청 되돌리기"
    if name in SUB_AGENTS:
        return str(args.get("title") or args.get(SUB_AGENTS[name]) or ("탐색 위임" if name == "explore" else "일 맡기기"))
    if name == "parse_screen":
        return f"화면 분석 · {path}" if path else "화면 분석"
    if name == "render_page":
        target = args.get("target")
        return f"렌더 · {target}" if target else "렌더"
    if name == "screen_diff":
        before, after = args.get("before"), args.get("after")
        return f"화면 비교 · {before} vs {after}" if before and after else "화면 비교"
    return _NAMES.get(name, short)      # MCP·기타 도구는 이름 그대로


# 연속으로 오면 한 줄로 병합하는 탐색성 도구. 편집·실행 도구가 오면 병합이 끊긴다.
_EXPLORE_KINDS = {"read_file": "읽음", "list_files": "목록", "search_text": "검색", "run_readonly_command": "조사"}
_DOCS_MCP = {"query-docs", "resolve-library-id"}
_WEB_MCP = re.compile(r"web_search|crawl|scrape")


def tool_target(name: str, args: dict) -> tuple[str, str] | None:
    """탐색성 도구면 (종류, 짧은 대상)을 돌려준다. 병합 줄의 제목 재료이며, 그 외 도구는 None."""
    args = args if isinstance(args, dict) else {}
    kind = _EXPLORE_KINDS.get(name)
    if kind == "읽음":
        return kind, str(args.get("path") or "?")
    if kind == "목록":
        return kind, str(args.get("path") or ".")
    if kind == "검색":
        return kind, f'"{args.get("query") or ""}"'
    if kind == "조사":
        return kind, _about(args) or f"$ {str(args.get('command') or '')[:40]}"
    if name in _DOCS_MCP:
        return "문서", name
    if _WEB_MCP.search(name):
        return "웹", f'"{args.get("query") or ""}"'
    return None


class ToolActivityHandler(BaseCallbackHandler):
    """툴 실행을 관측해 TUI 로 post 한다. run_id 로 start↔end 를 매칭하며, post 는 thread-safe 하다."""

    def __init__(self, post) -> None:
        self._post = post
        self._names: dict[str, str] = {}  # run_id → 도구명. on_tool_end 의 trim 상한·diff 렌더 분기에 쓴다.

    def on_tool_start(self, serialized, input_str, *, run_id=None, inputs=None, **kwargs) -> None:
        name = (serialized or {}).get("name") or "tool"
        self._names[str(run_id)] = name
        args = inputs if isinstance(inputs, dict) else {}
        if name == todo.NAME:           # the list itself stands on the screen, so there is no step to show
            self._post(TodoList([t if isinstance(t, dict) else t.model_dump() for t in args.get("todos") or []]))
            return
        starts = agent_key(args.get("title", ""), args.get(SUB_AGENTS[name])) if name in SUB_AGENTS else ""
        self._post(ToolStart(str(run_id), name, tool_title(name, args), tool_target(name, args), AT_WORK.get(), starts, _shown(str(args.get("command") or ""), _OUTPUT_LIMIT)))

    def on_tool_end(self, output, *, run_id=None, **kwargs) -> None:
        name = self._names.pop(str(run_id), "")
        if name == todo.NAME:
            return
        limit = _EDIT_OUTPUT_LIMIT if name in DIFF_TOOLS else _OUTPUT_LIMIT
        self._post(ToolEnd(str(run_id), _shown(_to_text(output), limit), ok=True, name=name, agent=AT_WORK.get()))

    # A call beside the conversation, such as a judge's, is no reply of the agent. Only its tokens count. A sub-agent has a conversation of its own, so nothing of its replies belongs here.

    def on_chat_model_start(self, serialized, messages, *, run_id=None, tags=None, **kwargs) -> None:
        if ASIDE not in (tags or ()) and not AT_WORK.get():
            self._post(ReplyStart())

    def on_llm_end(self, response, *, run_id=None, tags=None, **kwargs) -> None:
        # 스트리밍이어도 여기엔 청크가 합쳐진 메시지가 온다. reasoning_content 는 서버가 본문과 따로 주는 사고 내용.
        for gens in getattr(response, "generations", None) or []:
            for g in gens:
                msg = getattr(g, "message", None)
                text = (getattr(msg, "additional_kwargs", None) or {}).get("reasoning_content")
                if text and text.strip() and ASIDE not in (tags or ()) and not AT_WORK.get():        # of a sub-agent the screen shows the steps, and counts the tokens
                    self._post(ReasoningEnd(str(run_id), _shown(text.strip(), _REASONING_LIMIT)))
                usage = getattr(msg, "usage_metadata", None) or {}
                if usage.get("input_tokens"):
                    self._post(UsageUpdate(int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)))

    def on_tool_error(self, error, *, run_id=None, **kwargs) -> None:
        name = self._names.pop(str(run_id), "")
        if not isinstance(error, asyncio.CancelledError):       # the user stopped the turn, and the screen says so itself
            self._post(ToolEnd(str(run_id), f"오류: {type(error).__name__}: {error}", ok=False, name=name, agent=AT_WORK.get()))


def _to_text(output) -> str:
    """ToolMessage 나 원시 반환값에서 표시 텍스트를 뽑는다."""
    content = getattr(output, "content", output)
    return content if isinstance(content, str) else text_of(content) or str(content)       # tools of servers give a list of blocks
