"""The tool calls of a reply. Each takes the same way (names, limits, permission, the tool, its output) and gets exactly one result, whatever happens on it."""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shlex
from contextlib import nullcontext

from langchain_core.messages import ToolMessage
from pydantic import ValidationError

from ..approvals import EDIT_TOOLS, WHY, acts_on_a_server, check_result, command_text, is_read_only, names_private
from ..artifacts import MASK, redact
from ..config import DEFAULT_CONTEXT_BUDGET, budget_scale
from ..denygate import OWN_BROWSER, SET_ASIDE, check_command
from ..notes import DECLINED
from ..textfile import printable
from ..threads import in_thread
from ..tools import OWN_TOOLS, SAFE_TOOLS
from ..tools.edit import MARKS
from ..tools.filesystem import CUT_MARK, paging_note
from ..tools.sandbox import can_seal
from ..transcript import _sendable
from .toollog import is_error

SHELL_TOOLS = ("run_command", "run_readonly_command")


def tool_error(call: dict, text: str) -> ToolMessage:
    return ToolMessage(content=text, tool_call_id=call.get("id") or "", name=call.get("name"), status="error")


# --- argument names ---

# Names other harnesses use and models have been trained on.
_ALIASES = {
    "old_text": "old", "old_string": "old", "oldText": "old", "oldString": "old",
    "new_text": "new", "new_string": "new", "newText": "new", "newString": "new",
    "file_path": "path", "filePath": "path", "filepath": "path", "filename": "path",
    "pattern": "query", "cmd": "command",
    "run_in_background": "background", "is_background": "background", "workdir": "cwd", "directory": "cwd", "working_directory": "cwd",
}
# The same for one tool, where the name means something else in the others.
_OWN_ALIASES = {
    "patch_file": {"new": "replacement", "content": "replacement"},
    "write_file": {"new": "content", "text": "content", "file_text": "content"},
    "list_files": {"depth": "max_depth"},
}
_MS_FROM = 10_000       # a time limit from here on was meant in milliseconds


def _rename(item: dict, tool: str = "") -> dict:
    out = dict(item)
    for alias, name in [*_ALIASES.items(), *_OWN_ALIASES.get(tool, {}).items()]:
        if alias in out and name not in out:
            out[name] = out.pop(alias)
    return out


def _number(value) -> float | None:
    """Also one that was written as a string."""
    try:
        number = None if isinstance(value, bool) else float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number is not None and math.isfinite(number) else None


def _limit(args: dict) -> None:
    """A time limit in seconds, whatever unit and name it came with."""
    ms, given = _number(args.pop("timeout_ms", None)), _number(args.get("timeout"))
    if given is None and ms is not None:
        args["timeout"] = max(1, round(ms / 1000))
    elif given is not None:
        args["timeout"] = max(1, round(given / 1000 if given >= _MS_FROM else given))


def _same_folder(root, folder: str) -> bool:
    try:
        return root is not None and os.path.samefile(os.path.join(root, os.path.expanduser(folder)), root)
    except (OSError, ValueError):
        return False


def normalize_args(call: dict, root=None) -> dict:
    """The same call with koda's argument names, and a list of edits that arrived as a JSON string unpacked. Every later step, the deny gate above all, reads the arguments the tool will really get. root: the workspace, where commands start anyway."""
    args = call.get("args")
    if call.get("name") not in OWN_TOOLS or not isinstance(args, dict):
        return call
    args = {k: v for k, v in _rename(args, call["name"]).items() if v is not None}       # some models send null for everything they leave open
    if call["name"] in SHELL_TOOLS and "argv" in args:      # one command only, so that what the gates read is what runs
        argv = args.pop("argv")
        args.setdefault("command", shlex.join(map(str, argv)) if isinstance(argv, list) else str(argv))
    if call["name"] in SHELL_TOOLS and isinstance(args.get("command"), str):
        if isinstance(folder := args.pop("cwd", None), str) and folder.strip() not in ("", ".") and not _same_folder(root, folder):
            args["command"] = f"cd {shlex.quote(folder)} || exit 1\n{args['command']}"        # after a cd that failed nothing may run in the wrong folder
        _limit(args)
    edits = args.get("edits")
    if isinstance(edits, str):
        try:
            edits = json.loads(edits)
        except ValueError:
            pass
    if isinstance(edits, list):
        args["edits"] = [_rename(e) if isinstance(e, dict) else e for e in edits]
    if call["name"] == "edit_file" and "edits" in args and "old" not in args:      # several edits are the other tool's work
        return {**call, "name": "multi_edit", "args": args}
    return {**call, "args": args}


# --- permission ---

_INSTEAD = {
    SET_ASIDE: " 고치기 전 코드와 비교하려던 것이면 임시 폴더를 만들어 `git archive HEAD | tar -x -C <폴더>` 로 원본을 꺼내 거기서 실행해라.",
    OWN_BROWSER: " 다른 방법으로도 띄우지 마라. 화면은 render_page 로 보고, 그것도 안 되면 화면은 확인하지 못했다고 답에 적어라.",
}


HELD_BACK = "실행하지 않았다:"         # what koda has kept from running until the user has said which one is meant, or that it may


class Gate:
    """approver: (tool name, args) -> bool. Everything outside SAFE_TOOLS is asked about, and the deny gate looks at shell commands before anybody is asked."""

    def __init__(self, approver, root=None, mcp_auto_approve=(), log=None, about=None, against=None, turns=None):
        """about: {tool: function of its arguments}. What the user is asked where the arguments do not tell, None for a call that changes nothing. against(call): (what a person has to know about a call, what the model is told where nobody is asked), or None."""
        self._approver, self._about, self._against, self._turns = approver, about or {}, against, turns or nullcontext()      # turns: a lock, because several agents can have a question at once
        self.root = root
        self._mcp_auto = frozenset(mcp_auto_approve) - OWN_TOOLS       # read-only tools of MCP servers the user has opted in
        self._log = log

    def _refuse(self, call: dict, text: str, why: str) -> ToolMessage:
        if self._log is not None:
            self._log.refuse(call, why)
        return tool_error(call, text)

    def _blocked(self, call: dict) -> ToolMessage | None:
        """The static gate. No approval, --yolo included, gets past a deny."""
        if call["name"] == "run_command" and (mark := next((m for m in (MASK, CUT_MARK) if m in command_text(call["args"])), "")):
            return self._refuse(call, f"실패: 명령에 든 {mark} 는 koda 가 {MARKS[mark]}이지 실제 내용이 아니다. 값을 옮겨 적지 말고 파일을 옮기거나 변수로 읽는 명령을 써라.", "koda 의 표시가 든 명령")
        if call["name"] != "run_command" or (hit := check_command(command_text(call["args"]), self.root)) is None:
            return None
        tier, reason = hit
        if tier == "deny":
            return self._refuse(call, f"거부됨(정적 차단): {reason}. 이 명령은 승인 여부와 무관하게 실행할 수 없다.", "안전 규칙이 막음")
        if getattr(self._approver, "auto", False):
            return self._refuse(call, f"거부됨(HITL 필수): {reason}. 자동 승인(--yolo)으로는 실행할 수 없다.{_INSTEAD.get(reason, '')}", "안전 규칙이 막음")
        return None

    def asks(self, call: dict) -> bool:
        name, args = call["name"], call["args"] or {}
        if name == "run_readonly_command":      # without a sandbox it is a shell like the other one
            return not is_read_only(command_text(args), self.root) and (not can_seal() or names_private(command_text(args), self.root))
        if (name in SAFE_TOOLS or name in self._mcp_auto) and not acts_on_a_server(name, args):
            return False
        return name != "run_command" or bool(args.get("background")) or not is_read_only(command_text(args), self.root)

    async def refusal(self, call: dict) -> ToolMessage | None:
        """The answer to a call that may not run, or None."""
        if blocked := self._blocked(call):
            return blocked
        if not self.asks(call):
            return None
        shown = call["args"]
        if call["name"] in SHELL_TOOLS and (hit := check_command(command_text(shown), self.root)):
            shown = {**shown, WHY: hit[1]}      # koda knows what will be lost, and the user may not know git
        to_know = await in_thread(self._against, call) if self._against else None
        if getattr(self._approver, "auto", False):
            if to_know:
                return tool_error(call, f"{HELD_BACK} {to_know[1]}")
            ok = self._approver(call["name"], shown)
        else:       # a person may take minutes, and on the event loop the question would also hold up cancelling the turn
            try:
                if (tell := self._about.get(call["name"])) and (shown := await in_thread(tell, call["args"] or {})) is None:
                    return None
                if to_know:
                    shown = {**shown, WHY: ". ".join(filter(None, [to_know[0], shown.get(WHY)]))}
                async with self._turns:
                    ok = await in_thread(self._approver, call["name"], shown)
            except asyncio.CancelledError:
                if stop := getattr(self._approver, "cancel", None):
                    stop()
                raise
        if ok:
            return None
        return self._refuse(call, f"거부됨: 사용자가 '{call['name']}' 실행을 승인하지 않았습니다. 같은 호출을 다시 요청하지 말고, "
                                  f"다른 방법이 없으면 무엇을 못 했는지 답에 적으세요.", DECLINED)


# --- limits ---

_WARN_AT = 0.8
_IN_ALL = 5             # a long list of repairs took 460 calls and was cut short with two of 42 to go
_SAME_NOTE, _SAME_STOP = 3, 5      # identical calls in a row with an identical result: say so, then stop running them
_SAME_END = 3                      # refusals of that same call before the run is wound up: the model is stuck
_ROUND = 6                         # longest round of calls that is recognised when it comes again and again


def changes_something(call: dict) -> bool:
    """Whether a call is work on the task and not a look at it. A test, a linter and a build are looks."""
    if call["name"] == "run_command":
        return not is_read_only(command := command_text(call["args"])) and not check_result(command)
    return call["name"] in EDIT_TOOLS or call["name"] in ("delete_path", "delegate")


class Limits:
    """How many calls one request may make: so many without a change in between, which is a run that got lost, and _IN_ALL times as many altogether. A limit has to end the run: refusing calls alone is a request the model can ignore, and it kept calling for hundreds of rounds in tests."""

    def __init__(self, max_calls: int):
        self.max = max_calls
        self.used = self.idle = 0           # calls of the request, and those since the last change
        self._done: list[tuple] = []        # (call, result) in order
        self._insisted = 0
        self._warned = False

    @property
    def spent(self) -> bool:
        return self.idle >= self.max or self.used >= self.max * _IN_ALL

    @property
    def over(self) -> str:
        """Why no more tools run, or "" while they may."""
        if self._insisted >= _SAME_END:
            return f"같은 호출을 {self._rounds()[1] + self._insisted}번 되풀이해 여기서 멈춘다"
        if self.idle >= self.max:
            return f"아무것도 바꾸지 않은 채 도구를 {self.max}번 호출했다"
        return f"이 요청에 쓸 수 있는 도구 호출 {self.max * _IN_ALL}회를 모두 썼다" if self.spent else ""

    def forgive(self) -> None:
        """Repeated calls are forgotten, the number of calls is not."""
        self._done, self._insisted = [], 0

    @staticmethod
    def _key(call: dict) -> tuple:
        args = {k: v for k, v in call["args"].items() if k not in _HARMLESS} if isinstance(call["args"], dict) else call["args"]        # the same command under another heading is the same
        return call["name"], json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)

    def _rounds(self) -> tuple[int, int]:
        """(calls in a round, rounds) that the run ends with: the same calls with the same results, over and over. One call repeated is a round of one."""
        for size in range(1, _ROUND + 1):
            last, rounds = self._done[-size:], 1
            while len(last) == size and self._done[-size * (rounds + 1):-size * rounds] == last:
                rounds += 1
            if rounds >= _SAME_NOTE:
                return size, rounds
        return 1, 1

    def refusal(self, call: dict) -> ToolMessage | None:
        if over := self.over:
            return tool_error(call, f"실행하지 않음(도구 호출 상한): {over}. 더는 도구를 호출하지 말고, 지금까지 수집한 정보만으로 최종 답을 작성하라.")
        self.used, self.idle = self.used + 1, self.idle + 1
        size, rounds = self._rounds()
        if rounds >= _SAME_STOP and self._done[-size][0] == self._key(call):
            self._insisted += 1
            return tool_error(call, f"실행하지 않음: 같은 호출을 {rounds}번 되풀이했고 결과가 매번 같았다. 다른 방법을 쓰거나, 확인이 끝났으면 다음 단계로 넘어가라.")
        return None

    def noted(self, call: dict, result: ToolMessage) -> ToolMessage:
        """Adds what the model should know about its own calls: repeated identical results, or a limit that comes near."""
        self._done = [*self._done[-_ROUND * _SAME_STOP:], (self._key(call), result.content)]
        self._insisted = 0
        if changes_something(call) and (result.content.startswith("exit_code=0") if call["name"] == "run_command" else not is_error(result.content)):
            self.idle, self._warned = 0, False
        size, rounds = self._rounds()
        if rounds >= _SAME_NOTE:
            result.content += f"\n(koda: 같은 호출{'' if size == 1 else f' {size}개'}{'을' if size == 1 else '를'} {rounds}번 되풀이했고 결과가 같다. 새로 알 수 있는 것이 없다.)"
        count, most = (self.idle, self.max) if self.used < self.max * _IN_ALL * _WARN_AT else (self.used, self.max * _IN_ALL)
        if count >= max(1, int(most * _WARN_AT)) and not self._warned:
            self._warned = True
            result.content += f"\n(koda: {'바꾼 것 없이 ' if most == self.max else ''}도구 호출 {count}/{most}회. 남은 호출 안에서 수정과 확인을 마무리하라.)"
        return result


# --- output ---

_ENDS_COUNT = (*SHELL_TOOLS, "job")       # the verdict of a test run or a build is at the end, and so is what a server has just said
_AT_ONCE = 0.8         # characters the results of one reply may have together, per token of the window
_SEARCH_TOOLS = ("web_search", "crawl", "scrape", "deep_research")      # tools of servers that return whole pages
_NUMBERED = re.compile(r"^\s*(\d+)\| ", re.M)
_PAGE_TOTAL = re.compile(r"\n…\(총 (\d+)줄 중 [^\n]*$")


def _cut_page(content: str, cap: int) -> str:
    """Shorten a read_file page at a line end and tell the model where to continue. A bare cut would hide both the real length and the next offset."""
    numbers = _NUMBERED.findall(content)
    if not numbers:
        return ""
    total = _PAGE_TOTAL.search(content)
    kept = content[: max(content.rfind("\n", 0, cap), content.find("\n"))]
    last = _NUMBERED.findall(kept)[-1]
    return kept + paging_note(int(numbers[0]), int(last), int(total.group(1) if total else numbers[-1]))


_ARTIFACT = re.compile(r"\[(\S+) \d+-\d+/(\d+)줄\]\n")


def _cut_artifact(content: str, cap: int) -> str:
    """A page of a stored output, shortened at a line end. Storing the page as another artifact would send the model from one to the next."""
    head, kept = _ARTIFACT.match(content), content[: content.rfind("\n", 0, cap)]
    lines = re.findall(r"^\s*(\d+): ", kept, re.M)
    if not head or not lines:
        return ""
    return f"{kept}\n…(여기까지 보였다. 이어서 보려면 read_artifact('{head[1]}', start_line={int(lines[-1]) + 1}), 총 {head[2]}줄)"


class Output:
    """What a tool returns, made fit for the conversation: credentials masked, long output cut with a way back to the whole (store)."""

    def __init__(self, store=None, context_budget: int = DEFAULT_CONTEXT_BUDGET, max_chars: int = 8000, search_max_chars: int = 3000):
        scale = budget_scale(context_budget)
        self._store = store
        self._max, self._search_max = int(max_chars * scale), int(search_max_chars * scale)
        self._at_once = int(context_budget * _AT_ONCE)
        self.together = 1       # calls of the reply that is being worked on

    def _cap(self, name: str) -> int:
        cap = self._max
        if name in ("read_file", "recall", "read_artifact"):
            cap *= 2
        elif name in _ENDS_COUNT:
            cap = cap * 3 // 2
        elif any(k in name.lower() for k in _SEARCH_TOOLS):
            cap = self._search_max
        return min(cap, max(self._at_once // self.together, cap // 4))       # ten files at once share the room, page by page, or they would fill a small window in one step

    def _note(self, name: str, content: str, cap: int) -> str:
        try:
            ref = self._store.save(name or "tool", content) if self._store else None
        except OSError:
            ref = None
        if ref is None:
            return f"\n…(도구 출력 {len(content)}자 중 {cap}자로 절단)"
        return (f"\n…(도구 출력 {len(content)}자 중 {cap}자로 절단 — 전체는 "
                f"read_artifact('{ref['id']}', start_line, end_line) 로 조회, 총 {ref['lines']}줄)")

    def _cut(self, name: str, content: str, cap: int) -> str:
        if name == "read_file" and (page := _cut_page(content, cap)) or name == "read_artifact" and (page := _cut_artifact(content, cap)):
            return page
        note = self._note(name, content, cap)
        if name in _ENDS_COUNT:
            return f"{content[:cap // 4]}\n…({len(content) - cap}자 생략)…\n{content[-(cap - cap // 4):]}{note}"
        return content[:cap] + note

    def whole(self, name: str, content: str) -> bool:
        """Whether fit() leaves a result of this tool as long as it is."""
        return len(redact(printable(content))[0]) <= self._cap(name)

    def fit(self, result: ToolMessage) -> ToolMessage:
        """The result as one text. MCP tools return a list of blocks, and most models here take text only and refuse a request with a picture in it, so a picture is only named."""
        name, content, cap = result.name or "", result.content, self._cap(result.name or "")
        if not isinstance(content, str):
            content = "\n".join(b if isinstance(b, str) else b.get("text") or f"({b.get('type')}: 도구가 돌려준 그림이나 파일은 여기 싣지 못한다. 글로 된 결과를 주는 도구를 쓰거나, 파일로 저장해 analyze_image 로 보라)" for b in content)
        content = redact(printable(content))[0] or "(출력 없음)"
        result.content = self._cut(name, content, cap) if len(content) > cap else content
        return result


# --- running ---

def _alone(name: str) -> bool:
    """Whether later calls can depend on this one. A render only writes under .koda, but the comparison after it reads what it wrote; and who waits for a job wants its result before the next step."""
    return name not in SAFE_TOOLS or name in ("render_page", "job", "remember", "delegate")


_HARMLESS = {"description", "explanation", "reason", "justification"}      # other harnesses ask for these; leaving them out changes nothing


def _unknown(tool, args: dict) -> list[str]:
    schema = tool.args_schema
    if isinstance(schema, dict) and not isinstance(schema.get("properties"), dict):        # the tool of a server that says nothing about its arguments. langchain-core calls that none since 1.9.7
        return []
    return [a for a in args if a not in tool.args and a not in _HARMLESS]


def _what_is_wrong(tool, args: dict, error: ValidationError) -> str:
    problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or '인자'}: {e['msg']}" for e in error.errors()[:5])
    if isinstance(edits := args.get("edits"), str):     # a list written as a string, with a slip in it
        try:
            json.loads(edits)
        except ValueError as e:
            problems += f"; edits 가 문자열로 왔고 JSON 으로 읽히지 않는다: {e}"
    if unknown := _unknown(tool, args):
        problems += f"; 없는 인자: {', '.join(unknown)}"
    return f"오류: 인자가 맞지 않아 실행하지 않았다({problems}). {tool.name} 의 인자: {', '.join(tool.args)}"


def _wrong(tool, args: dict) -> str:
    """Why the tool cannot take these arguments, or ""."""
    if _sendable(args) is not args:         # no file, command or server can take it, and what is cleaned of it would say something else
        return "오류: 인자에 짝이 없는 서로게이트(글자의 반쪽)가 있어 실행하지 않았다. \\ud83d 라는 표기 자체를 적으려던 것이면 JSON 안에서는 역슬래시를 두 번 써라(\\\\ud83d). 이모지는 글자 그대로 적으면 된다."
    if isinstance(tool.args_schema, type):      # tools of servers bring a JSON schema, and the server checks
        try:
            tool.args_schema.model_validate(args)
        except ValidationError as e:
            return _what_is_wrong(tool, args, e)
    return ""


def _left_out(tool, args: dict) -> str:
    """An argument the tool does not have is dropped on the way, and the model has to know."""
    unknown = _unknown(tool, args)
    return f"\n(koda: {tool.name} 에 없는 인자라 무시했다: {', '.join(unknown)}. 있는 인자: {', '.join(tool.args)})" if unknown else ""


class Calls:
    """before_change is awaited once, ahead of the first call that can change files. remark(call, result): what koda has to say behind the result of a call that went well."""

    def __init__(self, tools: list, gate: Gate, limits: Limits, output: Output, callbacks=(), before_change=None, remark=None, edits=None):
        """edits: a lock. Two agents that change one file at the same moment would each write what the other has not seen."""
        self.tools, self._edits = {t.name: t for t in tools}, edits or nullcontext()
        self.at_once: frozenset[str] = frozenset()      # tools that otherwise wait for each other and need not here
        self.gate, self.limits, self.output = gate, limits, output
        self._config = {"callbacks": list(callbacks)}
        self._before_change, self._remark = before_change, remark

    async def run(self, calls: list[dict], done) -> None:
        """Runs the calls in the order the model wrote them: neighbouring reads side by side, any other call after all earlier ones and before all later ones, so that a test sees the edit in front of it. done(message) takes each result as soon as it may."""
        group: list[dict] = []
        self.output.together = max(1, len(calls))
        for call in [*map(self._normal, calls), None]:
            works = call is not None and call["name"] in self.at_once
            fits = call is not None and (works or not _alone(call["name"]))
            if group and not (fits and works == (group[-1]["name"] in self.at_once)):        # a file that is read beside a sub-agent may be one it is about to change
                await self._side_by_side(group, done)
                group = []
            if fits:
                group.append(call)
            elif call is not None:
                done(await self.one(call))

    def _normal(self, call: dict) -> dict:
        try:
            return normalize_args(call, self.gate.root)
        except Exception:       # arguments nobody has thought of. The tool says what is wrong with them
            return call

    async def _side_by_side(self, calls: list[dict], done) -> None:
        if len(calls) < 2:
            for call in calls:
                done(await self.one(call))
            return
        tasks = [asyncio.ensure_future(self.one(c)) for c in calls]
        try:
            await asyncio.wait(tasks)
        finally:        # also when the turn is cancelled: what is finished counts
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for t in tasks:
                if not t.cancelled() and t.exception() is None:
                    done(t.result())

    async def one(self, call: dict) -> ToolMessage:
        try:
            return self.limits.refusal(call) or self.limits.noted(call, await self._result(call))
        except Exception as e:
            return tool_error(call, f"오류: 이 호출을 처리하지 못했다({type(e).__name__}: {e}). 도구는 실행됐을 수 있으니 필요하면 지금 상태를 확인하라")

    async def _result(self, call: dict) -> ToolMessage:
        tool = self.tools.get(call["name"])
        if tool is None:
            return tool_error(call, f"오류: '{call['name']}' 도구는 없다. 쓸 수 있는 도구: {', '.join(self.tools)}")
        if wrong := _wrong(tool, call["args"]):     # before a person is asked about a call that cannot run
            return tool_error(call, wrong)
        if refused := await self.gate.refusal(call):
            return refused
        if self._before_change and _alone(call["name"]) and self.gate.asks(call):
            await self._before_change()
        try:
            async with self._edits if call["name"] in EDIT_TOOLS else nullcontext():
                result = await tool.ainvoke({"name": call["name"], "args": call["args"], "id": call["id"], "type": "tool_call"}, self._config)
        except ValidationError as e:
            return tool_error(call, _what_is_wrong(tool, call["args"], e))
        except Exception as e:      # the model can react to an error; without this one missing permission ends the whole turn
            return tool_error(call, f"오류: {type(e).__name__}: {e}")
        if not isinstance(result, ToolMessage):
            result = ToolMessage(result if isinstance(result, (str, list)) else str(result), tool_call_id=call["id"], name=call["name"])
        result = self.output.fit(result)
        result.content += _left_out(tool, call["args"])
        if self._remark and not is_error(result.content):
            result.content += self._remark(call, result.content)
        return result
