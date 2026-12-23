# llama.cpp (로컬)

`llama-server` 의 OpenAI 호환 엔드포인트. `PRIMARY=local` 로 쓴다. 서버가 죽어 있으면 koda 가 시작할 때 알린다. API 키(DeepSeek·OpenAI)가 있는 쪽으로 폴백하게 하려면 `FALLBACK_ENABLED=true` 를 준다.

## 서버

```bash
llama-server -m model.gguf --port 8080 --jinja
```

`--reasoning-budget` 플래그 없이 띄운다. 있으면 koda 가 요청마다 보내는 사고 예산(`thinking_budget_tokens`)이 무시된다.

## 환경변수

Linux / macOS

```bash
export PRIMARY=local
export LOCAL_OPENAI_BASE_URL=http://localhost:8080/v1
export LOCAL_MODEL_NAME=Qwen3.6-35B-A3B-UD-Q5_K_XL.gguf
export REASONING_STYLE=qwen STRUCTURED_METHOD=json_schema
```

Windows (PowerShell)

```powershell
$env:PRIMARY = "local"
$env:LOCAL_OPENAI_BASE_URL = "http://localhost:8080/v1"
$env:LOCAL_MODEL_NAME = "Qwen3.6-35B-A3B-UD-Q5_K_XL.gguf"
$env:REASONING_STYLE = "qwen"; $env:STRUCTURED_METHOD = "json_schema"
```

## 실행

```bash
cd my-project
koda
```

## 알아둘 것

- `REASONING_STYLE=qwen` 은 `chat_template_kwargs.enable_thinking` 과 `thinking_budget_tokens` 로 사고를 켜고 끈다. 예산은 에이전트 4096 · 탐색 에이전트 512 다(`THINKING_BUDGET_CODER`·`THINKING_BUDGET_EXPLORE`). verifier 는 사고를 끄고, 에이전트도 끄려면 `REASONING_CODER=off` 를 준다.
- `STRUCTURED_METHOD=json_schema` 는 문법 강제라 enum 밖 토큰이 아예 생성되지 않는다. llama.cpp 에서 가장 안정적이다.
- `CONTEXT_BUDGET_TOKENS`(기본 122000)는 프롬프트와 응답을 합친 크기다. 서버의 `n_ctx` 를 넘지 않게 맞춘다. 서버가 `/models` 에 더 작은 창 크기를 적어 주면 koda 가 그 값으로 낮추고, 32,000 토큰이 안 되면 일을 이어 가기 어렵다고 알린다.
- 에이전트 호출에는 temperature 를 보내지 않아 서버의 샘플링 기본값이 쓰인다. 고정하려면 `KODA_TEMPERATURE` 를 준다.
- `LOCAL_MODEL_NAME` 이 서버에 없는 이름이어도 서버가 띄운 모델이 하나뿐이면 그 모델을 쓴다.
- `REASONING_STYLE`·`STRUCTURED_METHOD` 는 전역이라 **`FALLBACK_ENABLED=true` 로 API 에 폴백될 때도 그대로 적용**된다. DeepSeek 는 `json_schema` 를 거절하므로 폴백 중에는 구조화 출력이 텍스트 폴백으로 떨어진다. 폴백을 주로 쓰게 되면 두 변수를 `unset` 한다.
- 이미지 분석(`analyze_image`)은 서버가 `mmproj` 와 함께 떠야 동작한다.
