from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel

import koda.llm as L
from koda.config import ModelSettings
from koda.llm import astructured, build_judge, build_model, build_vision_model

_BASE = {
    "primary": "local", "local_api_key": "nothing",
    "local_base_url": "http://h:1/v1", "local_model": "m",
    "api_key": "",
    "base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini",
}


DEEPSEEK = {"primary": "cloud", "model": "deepseek-flash", "base_url": "https://api.deepseek.com"}


def _cfg(**kw):
    return ModelSettings(_env_file=None, **{**_BASE, **kw})


def test_a_smaller_window_follows_the_served_model_and_address_only():
    first = _cfg(local_base_url="http://User:address-secret@HOST:8000/v1/?key=query-secret", local_model="same")
    L.remember_window(build_model(first), 8000)
    for address, name, limit in [
        ("http://host:8000/v1", "same", 8000),
        ("http://host:8001/v1", "same", 122000),
        ("http://host:8000/v2", "same", 122000),
        ("http://host:8000/v1", "another", 122000),
        ("http://host:8000/v1/", "same", 8000),
    ]:
        other = _cfg(local_base_url=address, local_model="configured")
        assert L.window_of(other, name) == limit
    assert "secret" not in repr(L._windows)


def test_different_protocols_at_one_address_have_separate_windows():
    address = "http://gateway.example/v1"
    chat = _cfg(primary="cloud", base_url=address, model="shared", use_responses_api=False)
    responses = chat.model_copy(update={"use_responses_api": True})
    claude = chat.model_copy(update={"anthropic_base_url": address})
    for settings, limit in [(chat, 8000), (responses, 32000), (claude, 64000)]:
        L.remember_window(build_model(settings), limit)
    assert [L.window_of(s, "shared") for s in (chat, responses, claude)] == [8000, 32000, 64000]
    assert L.window_of(claude.model_copy(update={"base_url": "http://gateway.example:80"}), "shared") == 64000


def test_one_server_omitting_finish_reasons_does_not_hide_a_broken_stream_elsewhere(tmp_path, monkeypatch):
    from harness import Run, says

    class Server:
        model_name = "shared"
        count = 0

        def __init__(self, port):
            self.openai_api_base = f"http://host:{port}/v1"

        async def astream(self, *args, **kwargs):
            self.count += 1
            yield says("first" if self.count == 1 else "second", finish=None)

    async def no_wait(*args):
        pass

    loop = Run(tmp_path, []).agent.loop
    monkeypatch.setattr(asyncio, "sleep", no_wait)
    for port, expected in [(8000, "second"), (8000, "first"), (8001, "second")]:
        loop.model = Server(port)
        assert asyncio.run(loop._ask(loop.model, [], None)).text == expected


# --- the variants of a model ---

@pytest.mark.parametrize("given, room, longer, limit", [
    ({}, 32_000, True, 8192), ({}, 12_000, True, 6000), ({}, 32_000, False, None), ({}, 3000, False, 1500),
    ({"thinking_budget": 1000}, 32_000, True, None), ({"thinking_budget": 1000}, 1500, False, 750), ({"thinking_budget": 0}, 1500, False, None), ({"primary": "cloud"}, 1500, False, None),
])
def test_one_reply_may_have_another_limit_for_its_thought(given, room, longer, limit):
    model = build_model(_cfg(**given))
    options = L.thinking_for(model, room, longer)
    assert options == ({} if limit is None else {"extra_body": {**model.extra_body, **dict.fromkeys(LIMIT, limit)}})

LIMIT = {"thinking_budget_tokens": 4096, "thinking_token_budget": 4096}
OFF = {"reasoning_effort": "none", "temperature": 0}


@pytest.mark.parametrize("given, agent, quick", [
    ({}, {"extra_body": LIMIT}, OFF),
    ({"reasoning_effort": "ultra", "thinking_budget": 0}, {"reasoning_effort": "ultra"}, OFF),
    ({"reasoning_effort": "off"}, {"reasoning_effort": "none"}, OFF),
    ({"thinking_off": "{}", "thinking_budget": 9}, {"extra_body": dict.fromkeys(LIMIT, 9)}, {"temperature": 0}),
    ({"thinking_off": '{"think": false}', "extra_body": {"thinking_token_budget": 7}}, {"extra_body": {**LIMIT, "thinking_token_budget": 7}},
     {"extra_body": {"thinking_token_budget": 7, "think": False}, "temperature": 0}),
    ({"koda_temperature": 0.7, "thinking_budget": 0}, {"temperature": 0.7}, OFF),
    ({"primary": "cloud"}, {"reasoning": {"effort": "medium"}}, {"reasoning": {"effort": "none"}}),
    ({"primary": "cloud", "reasoning_effort": "default"}, {}, {"reasoning": {"effort": "none"}}),
    ({"primary": "cloud", "base_url": "http://own.example/v1"}, {}, OFF),
])
def test_what_a_request_says_about_thinking(given, agent, quick):
    for is_quick, wanted in ((False, agent), (True, quick)):
        payload = build_model(_cfg(**given), quick=is_quick)._get_request_payload("x")
        assert {k: payload[k] for k in ("reasoning_effort", "reasoning", "extra_body", "temperature") if k in payload} == wanted


@pytest.mark.parametrize("given, effort", [
    ({}, "none"), (DEEPSEEK, "none"), ({"primary": "cloud"}, "low"), ({"primary": "cloud", "reasoning_effort": "high"}, "high"),
    ({"primary": "cloud", "reasoning_effort": "none"}, "none"),
])
def test_a_verdict_is_thought_about_a_little_where_that_can_be_had(given, effort):
    assert build_judge(_cfg(**given)).reasoning_effort == effort


def test_short_calls_ask_for_little_and_fit_a_small_window():
    assert build_model(_cfg()).max_tokens == 32_000 and build_model(_cfg(), quick=True).max_tokens == 8192
    small = _cfg(context_budget_tokens=8192)
    assert build_model(small, quick=True).max_tokens == build_vision_model(small).max_tokens == 2048
    assert build_model(_cfg(koda_max_output_tokens=4000), quick=True).max_tokens == 4000


def test_a_server_may_be_silent_for_as_long_as_the_setting_says():
    model = build_model(_cfg(silence_s=1800))
    assert model.stream_chunk_timeout == 1800 and model.request_timeout[1] == 1800


# --- answers in a given form ---

class _Schema(BaseModel):
    ok: bool = True


@pytest.mark.parametrize("given, method", [
    ({}, "json_schema"), ({"structured_method": "function_calling"}, "function_calling"), ({"primary": "cloud"}, "json_schema"), (DEEPSEEK, "function_calling"),
])
def test_an_answer_in_a_given_form_is_asked_for_as_the_server_wants_it(monkeypatch, given, method):
    from langchain_openai import ChatOpenAI
    seen, model = [], build_model(_cfg(**given))
    answer = RunnableLambda(lambda messages: _Schema())
    monkeypatch.setattr(ChatOpenAI, "with_structured_output", lambda self, schema, *, method, **kw: seen.append(method) or answer)
    assert asyncio.run(astructured(model, _Schema, "x")) == _Schema() and seen == [method]


def test_an_answer_that_cannot_be_had_is_none():
    def refuses(messages):
        raise ValueError("no response_format here")

    assert asyncio.run(astructured(SimpleNamespace(with_structured_output=lambda schema: RunnableLambda(refuses)), _Schema, "x")) is None
    with pytest.raises(ValueError):
        _cfg(structured_method="grammar")


def test_a_gateway_that_wants_a_key_is_shown_it(monkeypatch):
    seen = {}

    def get(url, headers=None, timeout=None):
        seen.update(url=url, headers=headers)
        return httpx.Response(200, json={"data": []}, request=httpx.Request("GET", url))
    monkeypatch.setattr(httpx, "get", get)
    assert L.probe("http://gw:4000/v1", "vk-secret").up and seen == {"url": "http://gw:4000/v1/models", "headers": {"Authorization": "Bearer vk-secret"}}


def test_reasoning_content_is_kept_from_stream_chunks_and_responses():
    from langchain_core.messages import AIMessageChunk
    from koda.llm import ReasoningChatOpenAI
    m = ReasoningChatOpenAI(model="m", base_url="http://h:1/v1", api_key="k")
    chunk = {"choices": [{"delta": {"role": "assistant", "content": "", "reasoning_content": "먼저 "}, "finish_reason": None, "index": 0}]}
    g = m._convert_chunk_to_generation_chunk(chunk, AIMessageChunk, None)
    assert g.message.additional_kwargs["reasoning_content"] == "먼저 "
    g2 = m._convert_chunk_to_generation_chunk({"choices": [{"delta": {"content": "답", "reasoning_content": "생각"}, "index": 0}]}, AIMessageChunk, None)
    merged = g.message + g2.message
    assert merged.additional_kwargs["reasoning_content"] == "먼저 생각"


def test_images_go_to_the_main_model_unless_another_is_named():
    same = build_vision_model(_cfg(vision_base_url="http://v:1/v1"))
    assert (same.model_name, same.openai_api_base, same.reasoning_effort, same.max_tokens) == ("m", "http://h:1/v1", "none", 30_500)
    m = build_vision_model(_cfg(vision_model="qwen-vl", vision_base_url="http://v:1/v1", vision_api_key="vk", vision_structured_method="json_schema"))
    assert (m.model_name, m.openai_api_base, m.openai_api_key.get_secret_value(), m.structured_method) == ("qwen-vl", "http://v:1/v1", "vk", "json_schema")


def test_the_model_for_images_is_asked_as_the_server_at_its_address_wants_it():
    key = lambda m: m.openai_api_key.get_secret_value()
    main = _cfg(local_api_key="mine", structured_method="json_schema", extra_body={"budget": 9}, vision_model="vl", api_key="sk-oai", base_url="")
    beside = build_vision_model(main)
    assert (beside.openai_api_base, key(beside), beside.structured_method, beside.extra_body) == ("http://h:1/v1", "mine", "json_schema", {"budget": 9})
    away = build_vision_model(main.model_copy(update={"vision_base_url": "http://v:1/v1"}))
    assert (key(away), away.structured_method, away.extra_body) == ("nothing", "function_calling", None)            # neither the key nor the settings go along
    openai = build_vision_model(main.model_copy(update={"vision_base_url": "https://api.openai.com/v1"}))
    assert (key(openai), openai.structured_method, openai.use_responses_api) == ("sk-oai", "json_schema", True)


# --- what different servers need ---

def _chunks(*pieces):
    """A stream of tool-call pieces as langchain_openai parses it."""
    return [{"choices": [{"index": 0, "delta": {"tool_calls": [p]}, "finish_reason": None}]} for p in pieces]


def _cut_calls(monkeypatch, *pieces):
    import asyncio

    from langchain_openai import ChatOpenAI

    model = build_model(_cfg())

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
    assert _cut_calls(monkeypatch, _piece('{"x": "on', "a"), _piece('e')) [0] == ["a"]
    assert _cut_calls(monkeypatch, _piece('{"x": "one', "a"), _piece('\ntwo"}')) == (None, [{"x": "one\ntwo"}])       # a raw line break inside a string
    assert _cut_calls(monkeypatch, _piece('{"x": 1}', "a"), _piece('{"y": 2}', "b")) == (None, [{"x": 1}, {"y": 2}])  # two calls, both numbered 0


def test_thinking_is_read_under_both_names():
    model = build_model(_cfg())
    for name in ("reasoning_content", "reasoning"):
        chunk = {"choices": [{"index": 0, "delta": {name: "생각"}, "finish_reason": None}]}
        assert model._convert_chunk_to_generation_chunk(chunk, L.AIMessageChunk, None).message.additional_kwargs["reasoning_content"] == "생각"


def _serve(monkeypatch, *rows, status=200, error=None):
    def get(url, headers=None, timeout=None):
        if error:
            raise error
        return httpx.Response(status, json={"data": list(rows)}, request=httpx.Request("GET", url))
    monkeypatch.setattr(L.httpx, "get", get)


def test_name_and_window_come_from_the_model_that_is_used(monkeypatch):
    _serve(monkeypatch, {"id": "embed", "max_model_len": 8192}, {"id": "chat", "max_model_len": 32768}, {"id": "llama3:latest"})
    settings, model, said = L.match_local_server(_cfg(local_model="chat"))
    assert (model.id, said, settings.context_budget_tokens) == ("chat", "", 32768)
    assert L.match_local_server(_cfg(local_model="llama3"))[0].local_model == "llama3:latest"
    settings, model, said = L.match_local_server(_cfg(local_model="gone"))
    assert settings.local_model == "gone" and "LOCAL_MODEL_NAME" in said and "chat" in said        # the user has to say which
    _serve(monkeypatch, {"id": "chat"})
    assert L.match_local_server(_cfg(local_model="gone"))[0].local_model == "chat"


def test_only_an_explicit_text_only_model_loses_image_calls(monkeypatch):
    _serve(monkeypatch, {"id": "messages", "architecture": {"input_modalities": ["text"]}}, {"id": "splash", "input_modalities": ["text"]},
           {"id": "images", "architecture": {"input_modalities": ["text", "image"]}}, {"id": "splash-vl", "input_modalities": ["text", "image"]},
           {"id": "unspecified"}, {"id": "empty", "architecture": {"input_modalities": []}},
           {"id": "unexpected", "architecture": "model"}, {"id": "unknown", "architecture": {"input_modalities": "text"}})
    for name in ("messages", "splash", "images", "splash-vl", "unspecified", "empty", "unexpected", "unknown"):
        settings, model, _ = L.match_local_server(_cfg(local_model=name))
        assert model.id == name
        assert model.can_read_images(settings) == (name not in ("messages", "splash"))
        assert model.can_read_images(settings.model_copy(update={"vision_model": "external"}))


def test_a_busy_server_does_not_reuse_the_model_list_of_another_account(monkeypatch):
    address = "http://user:address-secret@server/v1"
    _serve(monkeypatch, {"id": "text", "architecture": {"input_modalities": ["text"]}})
    first = L.probe(address, "account-secret")
    _serve(monkeypatch, error=httpx.ReadTimeout("busy"))
    assert L.probe(address, "account-secret") == first
    assert L.probe(address, "other").models == ()
    assert "secret" not in repr(L._probed)


def test_a_server_without_a_model_list_is_up(monkeypatch):
    _serve(monkeypatch, status=404)
    assert L.probe("http://x/v1").up and L.match_local_server(_cfg())[2] == ""
    _serve(monkeypatch, error=httpx.ReadTimeout("slow"))
    assert L.probe("http://x/v1").up
    for gone in (httpx.ConnectError("no"), httpx.InvalidURL("bad port")):
        _serve(monkeypatch, error=gone)
        assert not L.probe("http://x/v1").up and "응답하지 않습니다" in L.match_local_server(_cfg())[2]


def _refusal(status, said, headers=None, **body):
    """What the package of OpenAI raises for an answer of the server."""
    import openai
    answer = httpx.Response(status, headers=headers, request=httpx.Request("POST", "http://x"))
    return openai.APIStatusError(said, response=answer, body={"message": said, **body})


@pytest.mark.parametrize("said", [
    "This model's maximum context length is 32768 tokens. However, you requested 40000 tokens (30000 in the messages, 10000 in the completion).",
    "Your input exceeds the context window of this model.",
    "prompt is too long: 210,000 tokens > 200,000 maximum",
    "input length and `max_tokens` exceed context limit: 188240 + 21333 > 200000",
    "the request exceeds the available context size (16384 tokens), try increasing it",
    "The input token count (1200000) exceeds the maximum number of tokens allowed (1048576).",
    "This model's maximum prompt length is 131072 but the request contains 537812 tokens.",
    "Invalid request: Your request exceeded model token limit: 131072",
    "Range of input length should be [1, 129024]",
    "Prompt exceeds max length",
])
def test_a_prompt_that_is_too_long_is_known_in_the_words_of_every_service(said):
    assert L.is_overflow(_refusal(400, said)) and not L.is_transient(_refusal(400, said)) and not L.is_overflow(_refusal(500, said))


def test_errors_are_told_apart_by_the_names_the_services_give_them():
    from langchain_core.exceptions import ContextOverflowError
    for e in (_refusal(400, "Please reduce it.", code="context_length_exceeded"), _refusal(413, ""), ContextOverflowError("x")):
        assert L.is_overflow(e)
    for said in ("max_tokens is too large: 32768. This model supports at most 16384 completion tokens", "Invalid 'input[3].call_id': string too long."):
        assert not L.is_overflow(_refusal(400, said))
    assert L.is_transient(_refusal(429, "Rate limit reached. Add a card at https://x/account/billing", code="rate_limit_exceeded"))
    assert not L.is_transient(_refusal(429, "You exceeded your current quota", code="insufficient_quota")) and not L.is_transient(_refusal(404, "x"))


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
    cut = OpenAIStreamServerError("The server had an error", request=request, body=None)
    assert [L.how_lost(e) for e in (lost, OpenAITimeoutError(request), busy, cut, ConnectionError("x"), TimeoutError())] == ["unreached", "silent", "429", "cut", "cut", "silent"]
    assert L.how_lost(_refusal(500, "model requires more\n memory")) == "500, model requires more memory"           # which waiting may not mend
    assert "연결하지 못했습니다" in L.explain(lost) and "연결하지 못했습니다" not in L.explain(busy)
    assert L.is_overflow(OpenAIStreamServerError("This model's maximum context length is 32768 tokens", request=request, body=None)) and not L.is_overflow(lost)


def test_failures_the_responses_api_tells_of_inside_a_stream():
    # LangChain makes a ValueError of the event, for response.failed and for error.
    def told(code, text):
        return ValueError(f"ResponseError(code='{code}', message='{text}', param=None)"), ValueError(f"{code}: {text}")

    for e in (*told("rate_limit_exceeded", "Rate limit reached for gpt-5 on tokens per min (TPM): Limit 30000, Used 29000."), *told("server_is_overloaded", "Our servers are overloaded.")):
        assert L.is_transient(e) and not L.is_overflow(e)
    for e in told("rate_limit_exceeded", "Request too large for gpt-5 on tokens per min (TPM): Limit 30000, Requested 41883."):
        assert L.is_overflow(e) and not L.is_transient(e)               # waiting never helps
    assert L.explain(told("insufficient_quota", "You exceeded your current quota.")[0]).endswith("You exceeded your current quota.")
    for e in told("context_length_exceeded", "Your input is too much for this model."):
        assert L.is_overflow(e) and not L.is_transient(e)
    for e in (*told("insufficient_quota", "You exceeded your current quota."), *told("invalid_prompt", "Your prompt was flagged.")):
        assert not L.is_transient(e) and not L.is_overflow(e)


def test_names_an_app_uses_for_itself_do_not_reach_koda(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("TEMPERATURE=0.9\nMAX_OUTPUT_TOKENS=512\nKODA_TEMPERATURE=\nCONTEXT_BUDGET_TOKENS=\nKODA_RETRY_S=20\n")
    settings = ModelSettings(_env_file=str(tmp_path / ".env"))
    assert settings.koda_temperature is None and settings.koda_max_output_tokens == 32000 and settings.context_budget_tokens == 122000
    assert settings.koda_retry_s == 20


def test_a_server_that_has_its_hands_full_is_taken_at_its_last_word(monkeypatch):
    _serve(monkeypatch, {"id": "m", "context_length": 32768})
    L.match_local_server(_cfg())
    _serve(monkeypatch, error=httpx.ReadTimeout("busy"))
    assert L.match_local_server(_cfg())[0].context_budget_tokens == 32768


def test_window_that_is_too_small_is_named(monkeypatch):
    for window, warned in ((16_384, True), (32_768, False), (0, False)):
        monkeypatch.setattr(L, "probe", lambda *a: L.Probe(up=True, models=(L.Served("m", window),)))
        settings, _, said = L.match_local_server(_cfg())
        assert ("컨텍스트 창이" in said) is warned and settings.context_budget_tokens == (window or 122_000)


def test_a_server_that_names_a_time_is_asked_again_then():
    minutes = _refusal(429, "slow down", {"retry-after": "300"})
    assert L.asked_to_wait(minutes) == 300 and L.is_transient(minutes)
    assert L.asked_to_wait(_refusal(429, "slow down", {"retry-after-ms": "1500"})) == 1.5 and L.asked_to_wait(_refusal(503, "overloaded")) == 0
    assert "뒤에 다시 물으라고" in L.explain(_refusal(429, "weekly limit", {"retry-after": "7200"}))         # longer than koda asks again, see KODA_RETRY_S


def test_errors_are_told_in_a_line_and_with_what_to_do():
    assert L.explain(_refusal(400, "no such model"), _cfg(primary="cloud")) == "모델 서버의 답 400: no such model"
    assert "모델 이름과 주소(https://api.openai.com/v1)" in L.explain(_refusal(404, "not found"), _cfg(primary="cloud"))
    assert "잔액" in L.explain(_refusal(429, "You exceeded your current quota", code="insufficient_quota"))
    assert "s3cret" not in L.explain(_refusal(401, "no"), _cfg(primary="local", local_base_url="http://me:s3cret-word@h/v1"))
    assert "API 키를 확인하세요" in L.explain(_refusal(401, "invalid key"), _cfg(primary="cloud")) and "잔액" in L.explain(_refusal(402, "no credit"))
    assert len(L.explain(_refusal(502, "<!DOCTYPE html><html><head><title>502 Bad Gateway</title></head><body>" + "<p>x</p>" * 2000))) < 700


# --- what is sent ---

def _sent(messages, **given):
    """The messages of a request as they go out, and whatever else it is asked."""
    model = build_model(_cfg(**given))
    return model._get_request_payload(messages)["messages"], lambda **kw: model._get_request_payload(messages, **kw)


STOPPED = [HumanMessage("고쳐줘"), AIMessage("", tool_calls=[{"name": "f", "args": {}, "id": "a"}]), ToolMessage("ok", tool_call_id="a"), HumanMessage("계속")]


def test_a_word_of_the_assistant_stands_between_a_result_and_the_user():
    # Templates such as Mistral's want the roles to alternate, and after a turn that was stopped they do not.
    sent, _ = _sent(STOPPED)
    assert [m["role"] for m in sent] == ["user", "assistant", "tool", "assistant", "user"] and not any("reasoning_content" in m for m in sent)
    sent, _ = _sent(STOPPED, **DEEPSEEK)
    assert [m["reasoning_content"] for m in sent if m["role"] == "assistant"] == ["", ""]       # DeepSeek refuses a conversation where one lacks it


def test_thoughts_go_back_and_the_beginning_of_a_conversation_never_changes():
    thought = AIMessage("셋", additional_kwargs={"reasoning_content": "생각"})
    talk = [HumanMessage("하나"), AIMessage("둘"), HumanMessage("더"), thought, HumanMessage("또"), AIMessage("넷")]
    sent, payload = _sent(talk)
    assert [m.get("reasoning_content") for m in sent if m["role"] == "assistant"] == [None, "생각", ""]
    assert all(_sent(talk[:n])[0] == sent[:n] for n in range(1, 6))
    assert not any("reasoning_content" in m for m in payload(left_out=L.BARE)["messages"])           # a strict server may refuse just that


def test_a_reply_is_limited_by_the_name_every_server_knows():
    payload = _sent(STOPPED, koda_max_output_tokens=500)[1]
    assert payload()["max_tokens"] == 500 and payload(max_completion_tokens=300)["max_tokens"] == 300 and "max_completion_tokens" not in payload()
    assert build_model(_cfg(primary="cloud", koda_max_output_tokens=500))._get_request_payload(STOPPED)["max_output_tokens"] == 500


# --- what a server does not take ---

def _asked(refuses, kind=("http://x", "m", "high"), optional=("effort", "limit"), forced=False):
    """What ask() makes of a server that refuses such requests: (the answer or the error, what was left out of each request, what the user heard)."""
    seen, heard = [], []

    async def send(left_out):
        seen.append(left_out)
        if e := refuses(left_out):
            raise e
        return "answer"

    try:
        return asyncio.run(L.ask(send, kind, optional, forced, heard.append)), seen, heard
    except Exception as e:
        return e, seen, heard


@pytest.mark.parametrize("field, says, steps", [
    ("limit", "Unrecognized request argument supplied: limit", [(), ("limit",)]),           # the effort the user has set stays
    ("effort", "Unexpected level medium", [(), ("effort",)]),
    ("limit", "Unexpected value 4096", [(), ("effort",), ("effort", "limit")]),
    ("stream_options", "Unrecognized request argument supplied: stream_options", [(), ("effort",), ("effort", "limit"), L.BARE]),
])
def test_what_a_server_refuses_is_left_out_from_then_on_and_only_there(field, says, steps):
    refuses = lambda left_out: None if field in left_out or left_out == L.BARE else _refusal(400, says)
    said, seen, heard = _asked(refuses)
    assert said == "answer" and seen == steps and says in heard[0]
    assert _asked(refuses)[1:] == ([steps[-1]], []) and _asked(refuses, ("http://x", "m", "none"))[1] == seen


def test_a_refusal_that_has_another_reason_is_told_and_teaches_nothing():
    said, seen, heard = _asked(lambda left_out: _refusal(400, "second" if left_out else "no such model"))
    assert "no such model" in str(said) and len(seen) == 4 and not heard and not L._left_out
    for e in (_refusal(400, "maximum context length is 4096"), _refusal(401, "bad key"), _refusal(429, "slow down")):
        assert _asked(lambda left_out: e)[:2] == (e, [()])
    form = _asked(lambda left_out: None if left_out else _refusal(400, "no json_schema with thinking"), forced=True)
    assert form == ("answer", [(), L.BARE], []) and not L._left_out


def test_a_field_that_is_refused_goes_alone():
    model = build_model(_cfg(reasoning_effort="medium", koda_temperature=0.5))
    talk = [HumanMessage("하나"), AIMessage("둘", additional_kwargs={"reasoning_content": "생각"}), HumanMessage("셋")]
    without = lambda *names: model._get_request_payload(talk, left_out=names)
    assert "reasoning_effort" not in without("reasoning_effort") and without("reasoning_effort")["extra_body"] == LIMIT          # the limit of a thought stays
    assert without("thinking_budget_tokens")["extra_body"] == {"thinking_token_budget": 4096} and "extra_body" not in without(*LIMIT)
    assert without("temperature", "reasoning_effort", *LIMIT)["messages"][1]["reasoning_content"] == "생각"
    assert set(without(*L.BARE)) == {"model", "messages", "stream"}


def test_optional_fields_and_refused_thoughts_are_scoped_to_the_protocol():
    cfg = _cfg(primary="cloud", base_url="http://user:password@gateway.example/v1", model="shared", reasoning_effort="high",
               extra_body={"metadata": {"tag": "private-option"}})
    chat = build_model(cfg)
    responses = build_model(cfg.model_copy(update={"use_responses_api": True}))
    messages = [AIMessage([{"type": "reasoning", "id": "private-thought"}])]

    async def refuse(left_out):
        if "reasoning_effort" not in left_out or L.THOUGHTS not in left_out:
            raise _refusal(400, "unsupported")
        return left_out

    async def accept(left_out):
        return left_out

    first = asyncio.run(chat._ask(refuse, messages, {}))
    assert set(first) == {"reasoning_effort", L.THOUGHTS}
    assert set(asyncio.run(chat._ask(accept, messages, {}))) == set(first)
    assert asyncio.run(responses._ask(accept, messages, {})) == ()
    assert all(secret not in repr((L._left_out, L._unread)) for secret in ("private-option", "password", "private-thought"))


def test_what_is_no_reply_and_a_proxy_that_cannot_be_used_are_told_in_words(monkeypatch, tmp_path):
    async def nothing(self, *args, left_out=(), **kwargs):
        return
        yield
    monkeypatch.setattr(L.ChatOpenAI, "_astream", nothing)
    model = build_model(_cfg(primary="local", local_base_url="http://h"))
    with pytest.raises(L.NoReply) as e:
        asyncio.run(model.ainvoke([HumanMessage("x")], stream=True))
    assert "/v1" in L.explain(e.value, _cfg(primary="local", local_base_url="http://h")) and "http://h" in L.explain(e.value, _cfg(primary="local", local_base_url="http://h"))
    assert "--with socksio" in L.explain(ImportError("Using SOCKS proxy, but the 'socksio' package is not installed."))
    monkeypatch.setenv("all_proxy", "socks://me:secret@127.0.0.1:1080/")
    assert L.explain(ValueError("Unknown scheme for proxy URL")).startswith("프록시 설정 all_proxy=socks://… 은(는)")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "gone.pem"))
    assert "SSL_CERT_FILE=" in L.explain(FileNotFoundError(2, "No such file or directory"))


def test_cancelling_a_turn_sharing_the_event_loop_leaves_other_connections_open(monkeypatch):
    from koda.connections import connections

    monkeypatch.delenv("OPENAI_PROXY", raising=False)

    async def exercise():
        ready = asyncio.Event()
        cancelled = []

        async def other_turn():
            async with connections():
                cancelled.append(L._client())
                ready.set()
                await asyncio.Future()

        async with connections():
            current = L._client()
            assert current is not None
            other = asyncio.create_task(other_turn())
            await ready.wait()
            other.cancel()
            with pytest.raises(asyncio.CancelledError):
                await other
            assert cancelled[0] is not current and cancelled[0].is_closed
            assert L._client() is current and not current.is_closed
        assert current.is_closed

    asyncio.run(exercise())


def test_anthropic_clients_are_scoped_by_turn_and_timeout(monkeypatch):
    from koda.claude import ClaudeChat
    from koda.connections import connections

    class Fake:
        closed = False

        def __init__(self, **kw):
            self.timeout = kw["timeout"]

        def with_options(self, **kw):
            return self

        async def close(self):
            self.closed = True

    monkeypatch.setattr(pytest.importorskip("anthropic"), "AsyncAnthropic", Fake)

    async def exercise():
        model = ClaudeChat(model_name="same", api_key="placeholder")
        async with connections():
            a = model._client()
            b = model.model_copy(update={"silence_s": 4})._client()
            assert b is not a and b.timeout.read == 4
            async with connections():
                child = model._client()
                assert child is not a
            assert child.closed and not a.closed and model._client() is a
        assert a.closed and b.closed

    asyncio.run(exercise())


def test_one_lost_connection_does_not_prevent_the_rest_from_closing():
    from koda.connections import clients, connections
    from unittest.mock import AsyncMock

    async def exercise():
        lost, other, http = AsyncMock(), AsyncMock(), AsyncMock()
        lost.close.side_effect = OSError("already gone")
        async with connections():
            clients().anthropic.update({("a", "", 1): lost, ("b", "", 1): other})
            clients().http = http
        lost.close.assert_awaited_once()
        other.close.assert_awaited_once()
        http.aclose.assert_awaited_once()

    asyncio.run(exercise())


@pytest.mark.parametrize("name", ["claude-test", "gpt-test"])
def test_clients_do_not_inherit_host_cache_or_verbose_output(name):
    from langchain_core.caches import InMemoryCache
    from langchain_core.globals import get_llm_cache, get_verbose, set_llm_cache, set_verbose

    previous, verbose = get_llm_cache(), get_verbose()
    cache = InMemoryCache()
    try:
        set_llm_cache(cache)
        set_verbose(True)
        model = build_model(ModelSettings(model=name))
        assert model.cache is False and model.verbose is False
        assert get_llm_cache() is cache and get_verbose() is True
    finally:
        set_llm_cache(previous)
        set_verbose(verbose)


@pytest.mark.parametrize("failure", [None, ValueError, asyncio.CancelledError])
def test_client_cleanup_preserves_the_outcome_of_the_turn(failure):
    from contextlib import nullcontext
    from unittest.mock import AsyncMock

    from koda.connections import clients, connections

    async def exercise():
        first, other, http = AsyncMock(), AsyncMock(), AsyncMock()
        first.close.side_effect = RuntimeError("closed loop")
        http.aclose.side_effect = RuntimeError("already closed")
        with pytest.raises(failure, match="turn") if failure else nullcontext():
            async with connections():
                clients().anthropic.update({("one", "", 1): first, ("two", "", 1): other})
                clients().http = http
                if failure:
                    raise failure("turn")
        first.close.assert_awaited_once()
        other.close.assert_awaited_once()
        http.aclose.assert_awaited_once()

    asyncio.run(exercise())


def test_claude_only_process_does_not_load_the_openai_adapter():
    import subprocess
    import sys
    from pathlib import Path

    code = """
import sys
from koda.agent import run_task
from koda.config import ModelSettings
from koda.llm import build_model
assert build_model(ModelSettings(model="claude-test")).model_name == "claude-test"
assert "langchain_openai" not in sys.modules
assert "koda.openai_chat" not in sys.modules
"""
    subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1] / "src", check=True)


@pytest.mark.parametrize("other", ["https://new.example/v1", "https://first.example:9443/v1", "http://first.example/v1"])
def test_implicit_vision_key_stays_with_its_initial_service(other):
    from koda.config import switch_model

    original = ModelSettings(model="one", base_url="https://first.example/v1", api_key="first-chat",
                             vision_model="image", vision_api_key="first-vision")
    assert build_vision_model(original).openai_api_key.get_secret_value() == "first-vision"
    switched = switch_model(original, "two", "custom", other, "next-chat")
    assert build_vision_model(switched).openai_api_key.get_secret_value() == "next-chat"
    explicit = switch_model(original.model_copy(update={"vision_base_url": original.base_url}), "two", "custom", other, "next-chat")
    pinned = build_vision_model(explicit)
    assert pinned.openai_api_base == original.base_url and pinned.openai_api_key.get_secret_value() == "first-vision"


def test_a_vision_service_on_another_port_does_not_get_the_chat_key():
    model = build_vision_model(_cfg(local_api_key="chat-only", vision_model="vl", vision_base_url="http://h:2/v1"))
    assert model.openai_api_key.get_secret_value() == "nothing"
