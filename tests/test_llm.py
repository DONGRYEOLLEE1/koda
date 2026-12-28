from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from langchain.chat_models import init_chat_model
from langchain_core.messages import HumanMessage
from pydantic import BaseModel

import koda.llm as L
from koda.config import ModelSettings
from koda.llm import (
    _UNSUPPORTED_METHODS,
    VISION_MAX_OUTPUT_TOKENS,
    _no_think,
    _derive,
    astructured,
    build_model,
    build_vision_model,
    select_provider,
    set_structured_method,
)

_BASE = {
    "primary": "local", "local_api_key": "nothing",
    "local_base_url": "http://h:1/v1", "local_model": "m",
    "fallback_enabled": True, "openai_api_key": "",
    "openai_base_url": "https://api.openai.com/v1", "openai_model": "gpt-4o-mini",
}


def _cfg(**kw):
    return ModelSettings(_env_file=None, **{**_BASE, **kw})


def test_provider_local_healthy():
    assert select_provider(_cfg(), health=lambda u, k: True)[0] == "local"


def test_provider_falls_back_when_local_down():
    assert select_provider(_cfg(openai_api_key="sk-test"), health=lambda u, k: False)[0] == "openai"


def test_provider_no_fallback_without_key():
    assert select_provider(_cfg(openai_api_key=""), health=lambda u, k: False)[0] == "local"


def test_provider_openai_primary_uses_key_without_health_check():
    # 기본 구성(primary=openai): 키가 있으면 로컬 헬스체크 없이 바로 openai
    called = []
    p, _ = select_provider(_cfg(primary="openai", openai_api_key="sk-test"),
                           health=lambda u, k: called.append(u) or True)
    assert p == "openai" and not called


def test_provider_openai_primary_falls_back_to_local_without_key():
    assert select_provider(_cfg(primary="openai", openai_api_key=""), health=lambda u, k: True)[0] == "local"
    # 로컬도 죽어 있으면 openai 로 남는다 — preflight 가 키 안내를 낸다
    assert select_provider(_cfg(primary="openai", openai_api_key=""), health=lambda u, k: False)[0] == "openai"


def _base_model():
    return init_chat_model("m.gguf", model_provider="openai", base_url="http://h:1/v1",
                           api_key="k", temperature=0, max_tokens=4096)


def test_qwen_thinking_sets_budget_extra_body():
    # 에이전트별 예산이 llama.cpp 최상위 요청 파라미터로 실린다 (chat_template_kwargs 밖!)
    cfg = _cfg(reasoning_style="qwen")
    base = _base_model()
    m = _derive(base, cfg, enabled=True, budget=512)
    assert m.extra_body == {"chat_template_kwargs": {"enable_thinking": True},
                            "thinking_budget_tokens": 512}
    assert m is not base and not base.extra_body     # 원본 인스턴스 불변 (공유 오염 방지)
    assert m.max_tokens == base.max_tokens           # 폭주 상한 등 기존 파라미터 승계
    # 서로 다른 예산 = 서로 다른 인스턴스 (reader/explore 차등 적용의 전제)
    m2 = _derive(base, cfg, enabled=True, budget=128)
    assert m2.extra_body["thinking_budget_tokens"] == 128 and m2 is not m


def test_qwen_no_think_disables_thinking_without_budget():
    m = _no_think(_base_model(), _cfg(reasoning_style="qwen"))
    assert m.extra_body == {"chat_template_kwargs": {"enable_thinking": False}}


def test_effort_style_uses_native_field_not_extra_body():
    # reasoning_effort 는 langchain_openai 정식 필드다 — extra_body 로 우회하면 Responses API
    # 변환을 타지 못한다.
    cfg = _cfg(reasoning_style="effort", reasoning_effort="high")
    on = _derive(_base_model(), cfg, enabled=True, budget=512)
    assert on.reasoning_effort == "high" and not on.extra_body
    off = _no_think(_base_model(), cfg)
    assert off.reasoning_effort == "none" and not off.extra_body


def test_off_style_sends_nothing_and_reuses_instance():
    # 미지원 엔드포인트(DeepSeek·gpt-4o)에 알 수 없는 필드를 보내면 400 이다 — 아무것도 싣지 않고,
    # 바꿀 파라미터가 없으므로 원본 인스턴스를 그대로 재사용한다.
    cfg = _cfg(reasoning_style="off")
    base = _base_model()
    assert _derive(base, cfg, enabled=True, budget=512) is base
    assert _no_think(base, cfg) is base
    assert not base.extra_body and not base.reasoning_effort


def test_invalid_reasoning_style_rejected():
    import pytest
    with pytest.raises(ValueError):
        _cfg(reasoning_style="thinking")


# --- 구조화 출력: 방식 폴백 + 미지원 캐시 ---

def structured(*args, **kw):
    return asyncio.run(astructured(*args, **kw))


class _Schema(BaseModel):
    ok: bool = True


class _FakeModel:
    """with_structured_output 이 method 별로 성패를 달리하는 가짜 모델. 시도 이력을 기록한다."""

    def __init__(self, works: str | None, model_name: str = "fake"):
        self.model_name = model_name
        self._works = works        # 이 method 만 성공, 나머지는 400
        self.attempts: list[str] = []

    def with_structured_output(self, schema, method):
        self.attempts.append(method)
        works = self._works
        outer = self

        class _Runnable:
            def invoke(self, messages, config=None):
                if method != works:
                    raise _bad_request()
                return schema()

            async def ainvoke(self, messages, config=None):
                return self.invoke(messages, config)

        return _Runnable()


def _bad_request():
    e = Exception("Error code: 400 - This response_format type is unavailable now")
    e.status_code = 400
    return e


def test_structured_falls_back_to_function_calling():
    # json_schema 미지원 엔드포인트에서도 구조화 출력이 유지된다 — 텍스트 폴백으로 떨어지면
    # router 의 plan_needed 판단이 통째로 죽는다.
    m = _FakeModel(works="function_calling")
    assert structured(m, _Schema, []) is not None
    assert m.attempts == ["json_schema", "function_calling"]


def test_structured_remembers_unsupported_method():
    # 400 은 능력 부재라 재시도해도 같다 — 두 번째 호출은 json_schema 를 건너뛴다.
    m = _FakeModel(works="function_calling")
    structured(m, _Schema, [])
    m.attempts.clear()
    structured(m, _Schema, [])
    assert m.attempts == ["function_calling"]


def test_structured_returns_none_when_all_methods_fail():
    m = _FakeModel(works=None)
    assert structured(m, _Schema, []) is None      # 호출부가 텍스트 폴백으로 간다


def test_structured_does_not_cache_transient_errors():
    # 네트워크·타임아웃(400 아님)을 캐시하면 그 방식이 세션 내내 죽는다.
    class _Flaky(_FakeModel):
        def with_structured_output(self, schema, method):
            self.attempts.append(method)
            raise TimeoutError("네트워크 지연")

    m = _Flaky(works=None)
    assert structured(m, _Schema, []) is None
    assert not _UNSUPPORTED_METHODS


def test_structured_method_override_skips_probing():
    # 방식을 고정하면 미지원 방식을 아예 시도하지 않아 첫 턴의 400 왕복도 사라진다.
    set_structured_method("function_calling")
    m = _FakeModel(works="function_calling")
    assert structured(m, _Schema, []) is not None
    assert m.attempts == ["function_calling"]      # json_schema 는 시도조차 안 함


def test_structured_method_override_empty_restores_probing():
    set_structured_method("")
    m = _FakeModel(works="function_calling")
    structured(m, _Schema, [])
    assert m.attempts == ["json_schema", "function_calling"]


def test_invalid_structured_method_rejected():
    with pytest.raises(ValueError):
        _cfg(structured_method="grammar")


def test_derive_carries_responses_api_flag():
    from langchain.chat_models import init_chat_model
    base = init_chat_model("gpt-5.6-terra", model_provider="openai", base_url="https://api.openai.com/v1",
                           api_key="k", temperature=0, max_tokens=4096, use_responses_api=True)
    m = _no_think(base, _cfg(reasoning_style="effort"))
    assert m.use_responses_api is True and m.reasoning_effort == "none"


def test_health_sends_api_key_for_authenticated_gateways(monkeypatch):
    # LiteLLM 같은 게이트웨이는 키 없이 /models 를 두드리면 401 이라 "로컬 죽음"으로 오판해 폴백해 버린다.
    import httpx
    from koda.llm import _health
    seen = {}
    class _R:
        status_code = 200
    def fake_get(url, headers=None, timeout=None):
        seen["url"], seen["headers"] = url, headers or {}
        return _R()
    monkeypatch.setattr(httpx, "get", fake_get)
    assert _health("http://gw:4000/v1", "vk-secret") is True
    assert seen["url"] == "http://gw:4000/v1/models" and seen["headers"].get("Authorization") == "Bearer vk-secret"
    assert _health("http://gw:4000/v1", "") is True and "Authorization" not in seen["headers"]


def test_reasoning_content_is_kept_from_stream_chunks_and_responses():
    # ChatOpenAI 는 서드파티 reasoning_content 를 버린다. 서브클래스가 additional_kwargs 에 남겨야 화면에 보인다.
    from langchain_core.messages import AIMessageChunk
    from koda.llm import ReasoningChatOpenAI
    m = ReasoningChatOpenAI(model="m", base_url="http://h:1/v1", api_key="k")
    chunk = {"choices": [{"delta": {"role": "assistant", "content": "", "reasoning_content": "먼저 "}, "finish_reason": None, "index": 0}]}
    g = m._convert_chunk_to_generation_chunk(chunk, AIMessageChunk, None)
    assert g.message.additional_kwargs["reasoning_content"] == "먼저 "
    g2 = m._convert_chunk_to_generation_chunk({"choices": [{"delta": {"content": "답", "reasoning_content": "생각"}, "index": 0}]}, AIMessageChunk, None)
    merged = g.message + g2.message
    assert merged.additional_kwargs["reasoning_content"] == "먼저 생각"   # 청크 병합 시 이어 붙는다


def test_structured_remember_false_leaves_no_cache_and_reports_errors():
    # A vision call may get a 400 for the image, not the method. Caching that would switch the
    # text calls off json_schema for the whole session.
    m = _FakeModel(works=None)
    errors = []
    assert structured(m, _Schema, [], remember=False, errors=errors) is None
    assert m.attempts == ["json_schema", "function_calling"]
    assert not _UNSUPPORTED_METHODS
    assert [getattr(e, "status_code", None) for e in errors] == [400, 400]
    # the default still remembers, and a later remember=False call skips what was remembered
    structured(_FakeModel(works="function_calling"), _Schema, [])
    assert ("fake", "json_schema") in _UNSUPPORTED_METHODS
    m2 = _FakeModel(works="function_calling")
    assert structured(m2, _Schema, [], remember=False) is not None
    assert m2.attempts == ["function_calling"]


def test_one_refused_text_does_not_switch_off_a_method():
    refused = _FakeModel(works=None)
    assert structured(refused, _Schema, []) is None and structured(refused, _Schema, [], methods=("json_schema",)) is None
    assert not _UNSUPPORTED_METHODS          # nothing went through, so it may have been the text
    assert structured(_FakeModel(works="json_schema"), _Schema, []) is not None


def test_astructured_remember_false_leaves_no_cache():
    import asyncio
    m = _FakeModel(works=None)
    errors = []
    assert asyncio.run(astructured(m, _Schema, [], remember=False, errors=errors)) is None
    assert not _UNSUPPORTED_METHODS and len(errors) == 2


def test_build_vision_model_returns_fallback_without_vision_model():
    fallback = object()
    assert build_vision_model(_cfg(), fallback) is fallback
    assert build_vision_model(_cfg(vision_base_url="http://v:1/v1", vision_api_key="vk"), fallback) is fallback


def test_build_vision_model_uses_vision_settings_and_primary_defaults():
    m = build_vision_model(_cfg(vision_model="qwen-vl", vision_base_url="http://v:1/v1", vision_api_key="vk"), object())
    assert m.model_name == "qwen-vl" and m.openai_api_base == "http://v:1/v1"
    assert m.openai_api_key.get_secret_value() == "vk"
    assert m.max_tokens == VISION_MAX_OUTPUT_TOKENS == 16384
    assert m.use_responses_api is False and m.temperature == 0

    local = build_vision_model(_cfg(vision_model="qwen-vl"), object())          # primary=local in _BASE
    assert local.openai_api_base == "http://h:1/v1" and local.openai_api_key.get_secret_value() == "nothing"

    cloud = build_vision_model(_cfg(primary="openai", openai_api_key="sk-oai", vision_model="gpt-vl"), object())
    assert cloud.openai_api_base == "https://api.openai.com/v1" and cloud.openai_api_key.get_secret_value() == "sk-oai"
    assert cloud.use_responses_api is False


def test_build_vision_model_follows_the_selected_provider():
    # PRIMARY=openai without a key falls back to local in select_provider; the vision calls must hit the same
    # server the /props probe looked at, not api.openai.com with an empty key.
    cfg = _cfg(primary="openai", openai_api_key="", vision_model="qwen-vl")
    fell_back = build_vision_model(cfg, object(), provider="local")
    assert fell_back.openai_api_base == "http://h:1/v1" and fell_back.openai_api_key.get_secret_value() == "nothing"
    cloud = build_vision_model(_cfg(primary="local", openai_api_key="sk-oai", vision_model="qwen-vl"), object(), provider="openai")
    assert cloud.openai_api_base == "https://api.openai.com/v1" and cloud.openai_api_key.get_secret_value() == "sk-oai"
    # explicit VISION_* still win
    pinned = build_vision_model(_cfg(vision_model="qwen-vl", vision_base_url="http://v:1/v1", vision_api_key="vk"), object(), provider="openai")
    assert pinned.openai_api_base == "http://v:1/v1" and pinned.openai_api_key.get_secret_value() == "vk"


# --- what different servers need ---

def _chunks(*pieces):
    """A stream of tool-call pieces as langchain_openai parses it."""
    return [{"choices": [{"index": 0, "delta": {"tool_calls": [p]}, "finish_reason": None}]} for p in pieces]


def _cut_calls(monkeypatch, *pieces):
    import asyncio

    from langchain_openai import ChatOpenAI

    model = build_model(_cfg())[0]

    async def stream(self, *args, **kwargs):
        for c in _chunks(*pieces):
            yield self._convert_chunk_to_generation_chunk(c, L.AIMessageChunk, None)

    monkeypatch.setattr(ChatOpenAI, "_astream", stream)

    async def run():
        out = None
        async for g in model._astream([]):
            out = g.message if out is None else out + g.message
        return out

    message = asyncio.run(run())
    return message.additional_kwargs.get("cut_calls"), [c["args"] for c in message.tool_calls]


def _piece(args, id=None, index=0, name="f"):
    return {"index": index, "id": id, "type": "function", "function": {"name": name if id else None, "arguments": args}}


def test_only_unfinished_calls_count_as_cut(monkeypatch):
    monkeypatch.setattr(L, "probe", lambda *a, **k: L.Probe(up=False))
    assert _cut_calls(monkeypatch, _piece('{"x": "on', "a"), _piece('e')) [0] == ["a"]
    assert _cut_calls(monkeypatch, _piece('{"x": "one', "a"), _piece('\ntwo"}')) == (None, [{"x": "one\ntwo"}])       # a raw line break inside a string
    assert _cut_calls(monkeypatch, _piece('{"x": 1}', "a"), _piece('{"y": 2}', "b")) == (None, [{"x": 1}, {"y": 2}])  # two calls, both numbered 0


def test_thinking_is_read_under_both_names():
    model = L._chat("m", "http://x/v1", "k")
    for name in ("reasoning_content", "reasoning"):
        chunk = {"choices": [{"index": 0, "delta": {name: "생각"}, "finish_reason": None}]}
        assert model._convert_chunk_to_generation_chunk(chunk, L.AIMessageChunk, None).message.additional_kwargs["reasoning_content"] == "생각"


@pytest.mark.parametrize("style, engine, field", [
    ("effort", "splash", "thinking_token_budget"), ("effort", "llamacpp", "thinking_budget_tokens"), ("effort", "vllm", None), ("effort", "", None),
    ("qwen", "splash", "thinking_token_budget"), ("qwen", "", "thinking_budget_tokens"), ("qwen", "vllm", None),
])
def test_thinking_limit_goes_only_where_it_is_understood(style, engine, field):
    sent = L.reasoning_params(_cfg(reasoning_style=style), True, 500, engine).get("extra_body", {})
    assert {k for k in sent if "budget" in k} == ({field} if field else set())
    assert L.thought_limit(_cfg(reasoning_style=style, thinking_budget_coder=500), "local", engine) == (500 if field else 0)        # elsewhere a long thought is a whole one
    assert not L.thought_limit(_cfg(reasoning_style=style, thinking_budget_coder=500, reasoning_coder="off"), "local", engine) and not L.thought_limit(_cfg(reasoning_style=style, thinking_budget_coder=-1), "local", engine)


def test_short_calls_ask_for_little_and_fit_a_small_window():
    base = L._chat("m", "http://x/v1", "k", max_tokens=32768)
    assert _no_think(base, _cfg()).max_tokens == 4096
    small = _cfg(context_budget_tokens=8192)
    assert _no_think(base, small).max_tokens == 2048 and build_vision_model(small, base).max_tokens == 2048
    assert _no_think(base, _cfg(reasoning_style="off")).max_tokens == 4096


def _serve(monkeypatch, *rows, status=200, error=None):
    def get(url, headers=None, timeout=None):
        if error:
            raise error
        return httpx.Response(status, json={"data": list(rows)}, request=httpx.Request("GET", url))
    monkeypatch.setattr(L.httpx, "get", get)


def test_window_and_engine_come_from_the_model_that_is_used(monkeypatch):
    _serve(monkeypatch, {"id": "embed", "max_model_len": 8192, "owned_by": "vllm"}, {"id": "chat", "max_model_len": 131072, "owned_by": "splash"})
    settings, model, said = L.match_local_server(_cfg(local_model="chat"))
    assert (model.context, model.engine, said) == (131072, "splash", "") and settings.context_budget_tokens == 122000
    assert "chat" in L.match_local_server(_cfg(local_model="gone"))[2]


def test_one_model_under_two_names_is_still_the_served_model(monkeypatch):
    _serve(monkeypatch, {"id": "qwen", "root": "/m/qwen.gguf"}, {"id": "gpt-4o", "root": "/m/qwen.gguf"})
    assert L.match_local_server(_cfg(local_model="old-name"))[0].local_model == "qwen"
    _serve(monkeypatch, {"id": "llama3:latest"}, {"id": "other"})
    assert L.match_local_server(_cfg(local_model="llama3"))[0].local_model == "llama3:latest"


def test_a_server_without_a_model_list_is_up(monkeypatch):
    _serve(monkeypatch, status=404)
    assert L.probe("http://x/v1").up and not L._health("http://x/v1") and L.match_local_server(_cfg())[2] == ""
    _serve(monkeypatch, error=httpx.ReadTimeout("slow"))
    assert L.probe("http://x/v1").up
    for gone in (httpx.ConnectError("no"), httpx.InvalidURL("bad port")):
        _serve(monkeypatch, error=gone)
        assert not L.probe("http://x/v1").up and "응답하지 않는다" in L.match_local_server(_cfg())[2]


def test_errors_are_told_apart():
    class E(Exception):
        def __init__(self, status, text):
            super().__init__(text)
            self.status_code = status

    from langchain_core.exceptions import ContextOverflowError
    assert L.is_overflow(E(400, "maximum context length is 4096")) and L.is_overflow(ContextOverflowError("x")) and not L.is_overflow(E(500, "context length"))
    assert L.is_transient(E(429, "slow down")) and not L.is_transient(E(429, "insufficient_quota")) and L.is_transient(E(429, "Rate limit reached. Try again in 20s. Add a card at https://x/account/billing")) and not L.is_transient(E(404, "x"))
    assert L.output_limit(E(400, "Invalid max_tokens value, the valid range of max_tokens is [1, 8192]"), 32768) == 8192
    assert L.output_limit(E(400, "Error code: 400 - {'error': {'message': 'max_tokens is too large', 'code': 400}}"), 32768) == 4096        # the status is no limit
    assert L.output_limit(E(400, "max_tokens must be at most 8,192 (request 12345)"), 10000) == 8192 and L.output_limit(E(400, "Range of max_tokens should be [1, 64]"), 32768) == 4096
    assert L.output_limit(E(400, "max_tokens is not valid"), 32768) == 4096 and L.output_limit(E(400, "bad tool schema 123"), 32768) == 0


@pytest.mark.parametrize("text, window", [
    ("This model's maximum context length is 32768 tokens. However, you requested 40000 tokens (30000 in the messages, 10000 in the completion).", 32768),
    ("the request exceeds the available context size (16384 tokens), try increasing it", 16384),
    ("prompt exceeds the context window: 176022 tokens > 131071 maximum input tokens", 131071),
    ("prompt is too long: 210,000 tokens > 200,000 maximum", 200000),
    ("Your input exceeds the context window of this model.", 0),
])
def test_window_a_refusal_names(text, window):
    class E(Exception):
        status_code = 400
        body = {"error": {"message": text}, "request_id": "9999"}

    assert L.named_window(E(f"Error code: 400 - {text}")) == window


@pytest.mark.parametrize("wanted, offered, taken", [("medium", ["low", "medium", "xhigh"], "medium"), ("medium", ["low", "high", "xhigh"], "high"), ("medium", ["minimal", "high"], "high"), ("high", ["low", "medium", "xhigh"], "xhigh"), ("xhigh", ["low", "high"], "high"), ("minimal", ["high", "low"], "low"), ("medium", [], "")])
def test_effort_is_the_nearest_a_model_has(monkeypatch, wanted, offered, taken):
    assert L.nearest_effort(wanted, offered) == taken
    _serve(monkeypatch, {"id": "chat", "reasoning": {"thinks": True, "efforts": offered}})
    assert L.match_local_server(_cfg(local_model="chat", reasoning_effort=wanted))[0].reasoning_effort == (taken or wanted)


def test_only_a_refused_effort_is_replaced():
    class E(Exception):
        status_code = 400

    assert L.effort_instead(E("Unsupported value: 'reasoning_effort' does not support 'none' with this model. Supported values are: 'low', 'medium', and 'high'."), "none") == "low"
    assert L.effort_instead(E("{'loc': ['body', 'reasoning_effort'], 'msg': \"Input should be 'low' or 'high'\"}"), "medium") == "high"
    assert L.effort_instead(E("{'loc': ['body', 'reasoning_effort'], 'msg': \"Input should be 'low', 'medium' or 'high'\", 'input': 'xhigh'}"), "xhigh") == "high"       # it repeats what it was given
    assert not L.effort_instead(E("reasoning_effort: Supported values are: 'medium', 'high'"), "high", {"medium"})       # it has refused both
    assert not L.effort_instead(E("Unexpected reasoning effort low. Supported types are low."), "low") and not L.effort_instead(E("Supported image formats: png"), "medium")


def test_errors_are_known_by_the_classes_they_are_built_on():
    # Newer versions of langchain-openai raise classes of their own.
    import httpx
    import openai
    request = httpx.Request("POST", "http://h/v1")
    answer = lambda status: httpx.Response(status, request=request)

    class OpenAIConnectionError(openai.APIConnectionError):
        pass

    class OpenAITimeoutError(openai.APITimeoutError):
        pass

    class OpenAIStreamServerError(openai.APIError):
        pass

    class OpenAIInvalidRequestError(openai.BadRequestError):
        pass

    class OpenAIRateLimitError(openai.RateLimitError):
        pass

    lost, busy = OpenAIConnectionError(message="Connection error.", request=request), OpenAIRateLimitError("slow down", response=answer(429), body=None)
    for e in (lost, OpenAITimeoutError(request), OpenAIStreamServerError("The server had an error", request=request, body=None), openai.APIError("overloaded", request=request, body=None), busy):
        assert L.is_transient(e), type(e)
    assert not L.is_transient(OpenAIInvalidRequestError("no such field", response=answer(400), body=None)) and not L.is_transient(ValueError("x"))
    assert "연결하지 못했습니다" in L.explain(lost) and "연결하지 못했습니다" not in L.explain(busy)
    assert L.is_overflow(OpenAIStreamServerError("This model's maximum context length is 32768 tokens", request=request, body=None)) and not L.is_overflow(lost)


def test_failures_the_responses_api_tells_of_inside_a_stream():
    # Newer versions of langchain-openai make a ValueError of the event, for response.failed and for error.
    def told(code, text):
        return ValueError(f"ResponseError(code='{code}', message='{text}', param=None)"), ValueError(f"{code}: {text}")

    for e in told("rate_limit_exceeded", "Rate limit reached for gpt-5 on tokens per min (TPM): Limit 30000, Used 29000. Please try again in 8s."):
        assert L.is_transient(e) and not L.is_overflow(e)
    for e in told("context_length_exceeded", "Your input exceeds the context window of this model."):
        assert L.is_overflow(e) and not L.is_transient(e)
    for e in (*told("insufficient_quota", "You exceeded your current quota."), *told("invalid_prompt", "Your prompt was flagged.")):
        assert not L.is_transient(e) and not L.is_overflow(e)


def test_what_was_learnt_about_one_effort_leaves_the_others_alone():
    def asked(effort):
        return L.agent_model(L._chat("m", "http://x/v1", "k"), _cfg(reasoning_style="effort", reasoning_effort=effort), "local", True)

    L.remember_effort(asked("medium"), "high")
    assert [asked(effort)._get_request_payload([HumanMessage("x")])["reasoning_effort"] for effort in ("medium", "low", "xhigh")] == ["high", "low", "xhigh"]        # /model effort=low has to change something


@pytest.mark.parametrize("given, thinks", [
    ({"openai_model": "gpt-6-luna"}, True), ({"openai_model": "gpt-6-luna", "reasoning_coder": "off"}, False), ({"openai_model": "deepseek-flash"}, True),
    ({"openai_model": "gpt-6-luna", "openai_base_url": "https://llm.example.com/v1"}, False), ({"openai_model": "gpt-6-luna", "use_responses_api": False}, False),
])
def test_the_agent_thinks_where_its_thoughts_come_back(given, thinks):
    assert L.coder_thinks(_cfg(**given), "openai") is thinks


def test_thinking_that_is_switched_off_stays_off(monkeypatch):
    _serve(monkeypatch, {"id": "chat", "reasoning": {"efforts": ["low", "high"]}})
    assert L.match_local_server(_cfg(local_model="chat", reasoning_effort="none"))[0].reasoning_effort == "none"


def test_names_an_app_uses_for_itself_do_not_reach_koda(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("TEMPERATURE=0.9\nMAX_OUTPUT_TOKENS=512\nKODA_TEMPERATURE=\nCONTEXT_BUDGET_TOKENS=\n")
    settings = ModelSettings(_env_file=str(tmp_path / ".env"))
    assert settings.koda_temperature is None and settings.koda_max_output_tokens == 32768 and settings.context_budget_tokens == 122000


def test_a_server_that_has_its_hands_full_is_not_gone(monkeypatch):
    said = SimpleNamespace(status_code=200, json=lambda: {"data": [{"id": "m", "context_length": 32768}]})
    answers = [said, httpx.ReadTimeout("busy"), httpx.ReadTimeout("busy")]

    def get(url, **kw):
        a = answers.pop(0) if "one" in url else httpx.ReadTimeout("busy")
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(L.httpx, "get", get)
    s = ModelSettings(_env_file=None, primary="local", local_base_url="http://one/v1", local_model="m", fallback_enabled=True, openai_api_key="k", context_budget_tokens=122_000)
    for _ in range(2):
        assert L.match_local_server(s)[0].context_budget_tokens == 32768        # what it said last still holds
    assert L.select_provider(s)[0] == "local"
    assert L.select_provider(s.model_copy(update={"local_base_url": "http://two/v1"}))[0] == "local"      # never sent to the cloud because of it


def test_window_that_is_too_small_is_named(monkeypatch):
    for window, warned in ((16_384, True), (32_768, False), (0, False)):
        monkeypatch.setattr(L, "probe", lambda *a: L.Probe(up=True, healthy=True, models=(L.Served("m", window, "", ""),)))
        settings, _, said = L.match_local_server(ModelSettings(_env_file=None, primary="local", local_model="m"))
        assert ("컨텍스트 창이" in said) is warned and settings.context_budget_tokens == (window or 122_000)


@pytest.mark.parametrize("status, headers, said, seconds", [
    (429, {"retry-after": "45"}, "slow down", 45), (429, {"retry-after-ms": "1500"}, "slow down", 1.5), (429, {"retry-after": "3600"}, "slow down", 90),
    (429, {}, "Rate limit reached. Please try again in 8.64s.", 8.64), (429, {}, "Please try again in 1m2s.", 62), (429, {}, "Please try again in 120ms.", 0.12), (503, {}, "overloaded", 0),
])
def test_a_server_that_names_a_time_is_asked_again_then(status, headers, said, seconds):
    import openai
    e = openai.RateLimitError(said, response=httpx.Response(status, headers=headers, request=httpx.Request("POST", "http://x")), body={"message": said})
    assert L.asked_to_wait(e) == pytest.approx(seconds)


def test_a_request_larger_than_a_minute_allows_is_a_full_window():
    import openai
    said = "Request too large for gpt-5 on tokens per min (TPM): Limit 30000, Requested 45000. The input or output tokens must be reduced."
    e = openai.RateLimitError(said, response=httpx.Response(429, request=httpx.Request("POST", "http://x")), body={"message": said})
    assert not L.is_transient(e) and L.is_overflow(e) and L.named_window(e) == 30_000 and not L.output_limit(e, 32_768)


def test_errors_are_told_in_a_line_and_with_what_to_do():
    import openai
    def failed(status, said):
        return openai.APIStatusError(said, response=httpx.Response(status, request=httpx.Request("POST", "http://x")), body=None)

    page = L.explain(failed(502, "<!DOCTYPE html><html><head><title>502 Bad Gateway</title></head><body>" + "<p>x</p>" * 200 + "</body></html>"))
    assert page == "모델 서버의 답 502: 502 Bad Gateway"
    assert "API 키를 확인하세요" in L.explain(failed(401, "invalid key"), _cfg(primary="openai")) and "잔액" in L.explain(failed(402, "no credit"))


def test_a_template_that_wants_the_roles_to_alternate_gets_them_so():
    # Mistral's. After a turn that was stopped a user message stands behind a tool result, and every further request of the session failed.
    import openai
    from langchain_core.messages import AIMessage, ToolMessage
    model = L._chat("devstral", "http://x/v1", "k")
    messages = [HumanMessage("고쳐줘"), AIMessage("", tool_calls=[{"name": "f", "args": {}, "id": "a"}]), ToolMessage("ok", tool_call_id="a"), HumanMessage("계속")]
    roles = lambda: [m["role"] for m in model._get_request_payload(messages)["messages"]]
    said = "After the optional system message, conversation roles must alternate user/assistant/user/assistant/..."
    e = openai.InternalServerError(said, response=httpx.Response(500, request=httpx.Request("POST", "http://x")), body={"message": said})
    assert roles() == ["user", "assistant", "tool", "user"] and not L.is_transient(e) and L.learns(model, e) and not L.learns(model, e)
    assert roles() == ["user", "assistant", "tool", "assistant", "user"]


def _refusal(status, said, **sent):
    import openai
    request = httpx.Request("POST", "http://x", json=sent) if sent else httpx.Request("POST", "http://x")
    return openai.APIStatusError(said, response=httpx.Response(status, request=request), body={"message": said})


@pytest.mark.parametrize("effort, said, then", [
    ("medium", "Unsupported parameter: 'temperature' is not supported with this model.", {"temperature": None, "reasoning_effort": "medium"}),
    ("medium", "`temperature` is deprecated for this model.", {"temperature": None, "reasoning_effort": "medium"}),
    ("xhigh", "Invalid reasoning_effort: xhigh. Valid values are: high, low, medium, none", {"temperature": 0, "reasoning_effort": "high"}),
    ("medium", '"qwen3-coder:30b" does not support thinking', {"temperature": 0, "reasoning_effort": None}),
    ("none", "Reasoning is mandatory for this endpoint and cannot be disabled.", {"temperature": 0, "reasoning_effort": None}),
])
def test_a_refusal_teaches_what_was_refused_and_no_more(effort, said, then):
    model = L._chat("big", "http://x/v1", "k", temperature=0, reasoning_effort=effort)
    asks = lambda m: m._get_request_payload([HumanMessage("x")])
    sent = {k: v for k, v in asks(model).items() if k != "messages"}
    assert L.learns(model, _refusal(400, said, **sent)) and {k: asks(model).get(k) for k in then} == then
    assert L.learns(model, _refusal(400, said, **sent))          # a request that was on its way at its side
    assert {k: asks(model).get(k) for k in then} == then
    if "Valid values" not in said:         # the same words for a request without it are about something else, and nothing is repeated without end
        assert not L.learns(model, _refusal(400, said, **{k: v for k, v in asks(model).items() if k != "messages"}))
    other = L._chat("big", "http://x/v1", "k", temperature=0, reasoning_effort="low")
    assert asks(other)["reasoning_effort"] == "low"          # what the user has set for the agent stays when only the judges' was refused


@pytest.mark.parametrize("status, said", [
    (401, "Incorrect API key provided"), (404, "The model `x` does not exist or you do not have access to it."), (400, "Invalid 'temperature': must be at most 2"),
    (400, "Invalid schema for function 'heat': In context=('properties', 'temperature'), 'default' is not permitted"),
    (400, "max_completion_tokens is too large: 32768. This model supports at most 16384 completion tokens"), (400, "Your request was rejected as a result of our safety system."), (429, "Rate limit reached"),
])
def test_other_refusals_teach_nothing(status, said):
    assert not L.learns(L._chat("big", "http://x/v1", "k", temperature=0, reasoning_effort="medium"), _refusal(status, said, temperature=0, reasoning_effort="medium", max_completion_tokens=32768)) and not L._refused.get("big")


def test_the_judge_thinks_a_little_where_that_costs_little():
    base = init_chat_model("m", model_provider="openai", base_url="http://h:1/v1", api_key="k", max_tokens=32_000)
    openai = _cfg(primary="openai", reasoning_effort="high")
    judge = L.judge_model(base, openai, "openai")
    assert judge.reasoning_effort == "low" and judge.max_tokens > _no_think(base, openai).max_tokens and openai.reasoning_effort == "high"
    deepseek = _cfg(primary="openai", openai_model="deepseek-flash", openai_base_url="https://api.deepseek.com")
    assert deepseek.provider_name == "deepseek"
    for settings, provider in ((deepseek, "openai"), (_cfg(primary="openai", openai_base_url="https://other.example/v1"), "openai"), (_cfg(reasoning_style="effort"), "local"),
                               (_cfg(primary="openai", reasoning_effort="none"), "openai"), (_cfg(primary="openai", reasoning_coder="off"), "openai")):
        assert L.judge_model(base, settings, provider).reasoning_effort == "none"
