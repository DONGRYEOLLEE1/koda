# 설정

[English](configuration.md) · **한국어** · [README](../README.ko.md) 로 돌아가기

셸 환경변수 → 현재 디렉터리의 `.env` → `~/.koda/.env` 순으로 읽고, 앞의 것이 이긴다. 비워 둔 값은 주지 않은 것으로 본다. 폴더의 `.env` 는 거기 적힌 것을 보고 허용한 뒤에만 쓴다([safety.ko.md](safety.ko.md#폴더가-가져온-설정)). 전체 항목은 [`.env.example`](../.env.example).

## provider

| provider | `MODEL` | 키 | 비고 |
|---|---|---|---|
| **DeepSeek** (기본) | `deepseek-*` (기본 `deepseek-flash`) | `DEEPSEEK_API_KEY` | Chat Completions, 구조화 출력은 function calling. 예전 이름 `deepseek-v4-flash` 도 되고, 같은 모델이 답한다. |
| **OpenAI** | `gpt-*`, `o1`·`o3`·`o4`, `chatgpt-*` | `OPENAI_API_KEY` | Chat Completions 가 도구와 reasoning 을 함께 받지 않아 Responses API 로 보낸다. temperature 나 추론 강도처럼 모델이 받지 않는 값은 koda 가 거절을 보고 배워 빼고 보낸다. |
| **Anthropic** | `claude-*` | `ANTHROPIC_API_KEY` | Anthropic 의 자체 API 로 보내고 프롬프트 캐시를 쓴다. `claude` extra 가 필요하다: `uv tool install --python 3.13 "koda[tui,claude] @ git+https://github.com/DONGRYEOLLEE1/koda"`. 같은 형식으로 말하는 게이트웨이는 `ANTHROPIC_BASE_URL` 에 적고, 키는 그곳의 것이 된다. |
| **llama.cpp** (로컬) | 임의, `LOCAL_MODEL_NAME` 으로 | 서버가 요구하면 `LOCAL_API_KEY` | `PRIMARY=local LOCAL_OPENAI_BASE_URL=http://localhost:8080/v1 REASONING_STYLE=qwen STRUCTURED_METHOD=json_schema` |

그 밖의 OpenAI 호환 서버(vLLM, 프록시)는 `MODEL`·`OPENAI_BASE_URL`·`OPENAI_API_KEY` 로 붙는다. 키는 받은 곳으로만 보낸다. `OPENAI_API_KEY` 는 `OPENAI_BASE_URL` 의 키이고 주소가 없으면 OpenAI 의 키라서, DeepSeek 이나 다른 곳으로는 가지 않는다. 그런 게이트웨이 뒤의 Claude 도 같은 방법으로 붙고 extra 가 필요 없다.

프로필을 고르는 방식, `PRIMARY=local` 폴백, 세션 중 provider 바꾸기는 [features.ko.md 의 provider](features.ko.md#provider).

## 튜닝

`REASONING_STYLE`, `REASONING_EFFORT`, `REASONING_CODER`, `THINKING_BUDGET_CODER`, `THINKING_BUDGET_EXPLORE`, `KODA_TEMPERATURE`, `KODA_MAX_OUTPUT_TOKENS`, `STRUCTURED_METHOD`, `CONTEXT_BUDGET_TOKENS`, `FALLBACK_ENABLED`, `KODA_MCP_AUTO_APPROVE`, `LANGFUSE_*`. 필요 없는 것은 빼거나 비워 둔다.

- `REASONING_CODER`(`auto`): 에이전트의 사고를 켤지 정한다. `on`, `off`, `auto` 중 하나이고, `auto` 는 로컬 모델과 DeepSeek, OpenAI, Anthropic 이면 켜고 그 밖에는 끈다. GPT-6 Luna 로 작은 과제 26개를 두 번씩 재니 사고를 켰을 때 52번 중 47번, 껐을 때 37번 풀었고, 시간과 호출 수는 절반이었다. DeepSeek 는 만든 쪽의 기본값과 코딩 에이전트에 대한 권고를 따랐고, 게이트웨이와 함께 아직 재 보지 못했다. 탐색 에이전트는 언제나 켜고, OpenAI 에서 에이전트가 사고하면 verifier 도 `low` 로 사고한다. 그러자 맞는 일을 통과시킨 판정이 120번 중 96번에서 118번으로, 빠진 것을 찾아낸 판정이 48번 중 36번에서 48번으로 늘었다. TUI 에서는 `/model effort=medium` 으로 그 세션 동안 켜고 `/model effort=off` 로 끈다.
- `REASONING_EFFORT`(`medium`): 사고를 켤 때 모델에 요청하는 강도. 모델에 있는 이름은 로컬 서버가 모델 목록에서 알려 주면(Splash) 거기서, 아니면 서버의 거절 답에서 읽는다. 정한 이름이 없으면 한 단계 높은 것을 쓴다. Qwen4 에는 `low`·`high`·`xhigh` 가 있어 `high` 로 돌고, 이것이 모델 제작사의 기본값이기도 하다. `low` 는 더 빨리 답하지만 실수가 늘어난다. 세션 중에는 `/model effort=low` 로 바꾸고, 그 뒤 서버가 대화 전체를 한 번 다시 읽는다.
- `THINKING_BUDGET_CODER`(4096), `THINKING_BUDGET_EXPLORE`(512): 에이전트와 탐색 에이전트가 응답 하나에 쓰는 사고 토큰. 사고가 한도에서 잘리면 에이전트의 다음 응답은 그 1/4 만 받는다. 그러지 않으면 모델이 같은 생각을 처음부터 다시 한다. 이 값을 읽는 서버에만 보낸다. llama.cpp 와 Splash 이고, `REASONING_STYLE=qwen` 이면 vLLM 을 뺀 모든 서버다.
- `KODA_TEMPERATURE`(기본은 없음): 에이전트와 탐색 에이전트의 샘플링. 주지 않으면 로컬 서버는 자기 기본값을 쓰고 다른 provider 에는 0 을 보낸다. 판정·제목 같은 짧은 판단은 언제나 0 이다. koda 는 작업 중인 프로젝트의 `.env` 도 읽고 그 프로젝트의 앱이 자기 `TEMPERATURE` 를 쓸 수 있어서, 이 값과 다음 값에는 koda 의 이름을 붙였다.
- `KODA_MAX_OUTPUT_TOKENS`(32768): 사고까지 포함한 응답 하나의 상한. 프롬프트가 남긴 자리가 좁으면 koda 가 줄여 요청한다. 서버가 너무 크다고 거절하면 그 답에서 허용 한도를 읽어 다시 요청하고, 끝날 때까지 그 한도를 쓴다.
- `FALLBACK_ENABLED`(기본은 없음): 먼저 쓰기로 한 쪽을 쓸 수 없을 때 반대쪽으로 넘어가도 되는지. 주지 않으면 클라우드 키가 없을 때 떠 있는 로컬 서버로는 넘어가지만, `PRIMARY=local` 이 클라우드 모델로 넘어가지는 않는다. `true` 는 양쪽 다 허용하고 `false` 는 둘 다 막는다.
- `STRUCTURED_METHOD`(기본은 없음): 판정처럼 짧은 답을 받는 방식. `json_schema`·`function_calling`·`auto`. 주지 않으면 provider 를 따르고, `PRIMARY=local` 이면 둘 다 시도해 서버가 받는 쪽을 쓴다.
- `LOCAL_MODEL_NAME`: 서버에 없는 이름이고 서버가 띄운 모델이 하나뿐이면 koda 가 그 모델을 쓰고 화면에 알린다.
- `CONTEXT_BUDGET_TOKENS`(122000): 프롬프트와 응답을 합친 크기. [features.ko.md 의 컨텍스트 창](features.ko.md#컨텍스트-창)을 본다. 로컬 서버가 더 작은 창을 알려 주거나, 서버가 프롬프트를 거절하면서 창 크기를 알려 주면 그 크기로 낮춘다. 로컬 서버의 창이 32,000 토큰이 안 되면 koda 가 알린다. 더 크게 띄우는 편이 좋다.
- `KODA_MCP_AUTO_APPROVE`: [safety.ko.md](safety.ko.md)(2계층)와 [mcp/](mcp/README.md).
- `LANGFUSE_*`: [features.ko.md 의 추적](features.ko.md#추적-langfuse).

## 비전 모델

이미지 호출(`parse_screen`, `analyze_image`)은 아래를 두지 않으면 fast 모델(생각을 끈 주 모델)이 받는다. 비운 값은 실제로 쓰는 provider 를 따른다.

| 변수 | 기본값 | 의미 |
|---|---|---|
| `VISION_MODEL` | 비움 | 이미지 호출용 모델. 비우면 fast 모델(생각을 끈 주 모델)이 받는다. |
| `VISION_BASE_URL` | 비움 | 그 모델의 엔드포인트. 비우면 실제로 쓰는 provider(주 provider 가 죽어 폴백했으면 그쪽) 주소. llama.cpp 비전 지원을 `/props` 로 확인하는 주소이기도 하다. |
| `VISION_API_KEY` | 비움 | 그 엔드포인트의 키. 비우면 실제로 쓰는 provider 의 키를 쓰되 호스트가 같을 때만 쓴다. |
| `VISION_STRUCTURED_METHOD` | 비움 | 비전 모델만의 구조화 출력 방식(`json_schema`, `function_calling`, `auto`). 비우면 `STRUCTURED_METHOD` 를 따른다. |

화면 도구가 하는 일과 설치할 것: [visual.ko.md](visual.ko.md).

## 더 보기

- provider 별 환경변수 블록과 문제 해결: [providers/](providers/README.md).
- 읽는 순서의 자세한 설명과, 셸에 남아 `.env` 보다 먼저 적용되는 변수 확인법: [onboarding.md 5절](onboarding.md#5-설정이-읽히는-순서).
