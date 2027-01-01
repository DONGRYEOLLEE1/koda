# llama.cpp (로컬)

`llama-server` 의 OpenAI 호환 엔드포인트. `PRIMARY=local` 로 쓴다. 서버가 죽어 있으면 koda 가 시작할 때 알린다. 스스로 클라우드 모델로 넘어가지는 않는다.

## 서버

```bash
llama-server -m model.gguf --port 8080 --jinja
```

`--reasoning-budget` 플래그 없이 띄운다. 있으면 koda 가 요청마다 보내는 사고 상한(`THINKING_BUDGET`)이 무시된다.

## 환경변수

Linux / macOS

```bash
export PRIMARY=local
export LOCAL_OPENAI_BASE_URL=http://localhost:8080/v1
export LOCAL_MODEL_NAME=Qwen3.6-35B-A3B-UD-Q5_K_XL.gguf
export THINKING_OFF='{"chat_template_kwargs": {"enable_thinking": false}}'      # Qwen 의 사고를 끄는 방법
```

Windows 에서는 WSL2 안에서 위 Linux 블록을 쓴다. koda 는 Windows 에서 바로 돌지 않는다.

## 실행

```bash
cd my-project
koda
```

## 알아둘 것

- `THINKING_OFF` 는 제목과 판정처럼 짧은 호출이 사고 없이 답하게 하는 데 쓴다. 모델의 템플릿이 받는 것을 적는다. 에이전트의 사고까지 끄려면 `REASONING_EFFORT=none` 을 함께 준다.
- 자동 추론 상한은 응답당 4,096토큰이다. 이 한도에 도달하고 서버가 정상 종료를 알리면 한 턴에 한 번 남은 작업을 확인하면서 추론 상한을 최대 8,192토큰까지 늘릴 수 있다. `THINKING_BUDGET`으로 상한을 직접 지정하면 그대로 유지한다. `0`이면 별도 추론 상한 없이 `KODA_MAX_OUTPUT_TOKENS`까지 쓸 수 있다.
- 판정은 `json_schema` 로 받는다. 문법으로 형식을 강제해 정해진 값 밖의 토큰이 아예 생성되지 않는다.
- `CONTEXT_BUDGET_TOKENS`(기본 122000)는 프롬프트와 응답을 합친 크기다. 서버의 `n_ctx` 를 넘지 않게 맞춘다. 서버가 `/models` 에 더 작은 창 크기를 적어 주면 koda 가 그 값으로 낮추고, 32,000 토큰이 안 되면 일을 이어 가기 어렵다고 알린다.
- 에이전트에는 temperature 를 보내지 않아 서버의 샘플링 기본값이 쓰인다. 고정하려면 `KODA_TEMPERATURE` 를 준다.
- `LOCAL_MODEL_NAME` 이 서버에 없는 이름이어도 서버가 띄운 모델이 하나뿐이면 그 모델을 쓴다.
- 이미지 분석(`analyze_image`)은 서버가 `mmproj` 와 함께 떠야 동작한다.
