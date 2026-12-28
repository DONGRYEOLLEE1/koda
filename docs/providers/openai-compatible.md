# OpenAI 호환 엔드포인트 (vLLM · 프록시 · 자체 호스팅)

주소를 직접 주는 모든 경우다. koda 는 이런 서버에 대해 아무것도 가정하지 않고, 필요한 것은 아래 변수로 정한다.

## 환경변수

Linux / macOS

```bash
export MODEL=my-model
export OPENAI_BASE_URL=https://my-host/v1
export OPENAI_API_KEY=...               # 서버가 키를 안 보면 아무 값이나
```

Windows 에서는 WSL2 안에서 위 Linux 블록을 쓴다. koda 는 Windows 에서 바로 돌지 않는다.

## 실행

```bash
cd my-project
koda
```

## 서버에 맞추기

사고 강도와 상한, 온도는 적어 준 것만 보낸다. 서버가 요청을 거절하면 koda 가 선택 항목을 하나씩 빼며 다시 보내고, 무엇을 뺐고 서버가 뭐라고 했는지 화면에 보인다. 그 말이 보이면 아래에서 맞는 것을 적는다.

| 변수 | 언제 |
|---|---|
| `REASONING_EFFORT` | 기본 강도를 바꿀 때. 서버가 쓰는 이름을 그대로 적는다 |
| `THINKING_BUDGET` | 한 번에 사고할 토큰을 막을 때. llama.cpp, vLLM, Splash 가 읽는다 |
| `THINKING_OFF` | 사고를 끄는 방법이 `{"reasoning_effort": "none"}` 이 아닐 때. vLLM 의 Qwen 은 `{"chat_template_kwargs": {"enable_thinking": false}}` 도 받고, 사고하지 않는 모델이면 `{}` 를 준다 |
| `STRUCTURED_METHOD` | 판정이 늘 `unverified` 일 때. 기본은 `function_calling` 이고, vLLM 과 llama.cpp 는 `json_schema` 도 받는다 |
| `EXTRA_BODY` | 그 서버만의 값을 모든 요청에 실을 때 |

llama.cpp 는 [llama.cpp.md](llama.cpp.md) 를 따른다. LiteLLM 게이트웨이 뒤의 vLLM(실측 `qwen3.8-27b`)은 기본값 그대로 된다. 그 모델의 `REASONING_EFFORT` 는 `low`·`medium`·`xhigh` 다.

## 문제 해결

| 증상 | 조치 |
|---|---|
| `서버가 받지 않아 요청에서 뺍니다: … reasoning_effort` | 사고하지 않는 모델 → `THINKING_OFF={}` |
| 판정이 늘 `unverified` 이고 `response_format` 이나 `tool_choice` 를 탓한다 | `STRUCTURED_METHOD` 를 다른 쪽으로 바꾼다 |
| 도구 호출이 안 됨 | 서버가 `tools` 를 지원하는지 확인 (vLLM 은 `--enable-auto-tool-choice --tool-call-parser`) |
