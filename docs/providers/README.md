# docs/providers/

엔드포인트를 회사(provider)별로 한 문서씩 모았다. 각 문서는 **복사해서 붙이는 환경변수 블록 → 실행 → 모델 → 알아둘 것** 순서이고, 설치 스크립트는 없다. 환경변수 몇 줄이 전부라 숨은 상태가 남지 않는다.

| 문서 | 대상 | 필요한 것 |
|---|---|---|
| [deepseek.md](deepseek.md) | DeepSeek (기본 provider) | `DEEPSEEK_API_KEY` |
| [openai.md](openai.md) | OpenAI `gpt-*` · `o*` | `OPENAI_API_KEY` + `MODEL` |
| [anthropic.md](anthropic.md) | Anthropic `claude-*` | `ANTHROPIC_API_KEY` + `MODEL` + `claude` extra |
| [llama.cpp.md](llama.cpp.md) | 로컬 `llama-server` | `PRIMARY=local` + 서버 주소·모델 |
| [inner-vllm.md](inner-vllm.md) | 사내 vLLM 서버 (LiteLLM 게이트웨이, 포트 4000) | `PRIMARY=local` + 주소·`qwen3.8-27b`·Virtual Key |
| [openai-compatible.md](openai-compatible.md) | vLLM · 프록시 · 자체 호스팅 | `MODEL` + `OPENAI_BASE_URL` + 키 |

## 동작 원리

어디에 물을지는 주소가 정한다. `OPENAI_BASE_URL` 을 주지 않았을 때만 `MODEL` 의 접두로 provider 를 알아본다. 그래서 provider 전환은 **`MODEL` 과 그 provider 의 키를 바꾸는 것**이 전부이고, 다른 provider 에서 쓰던 `OPENAI_BASE_URL` 이 남아 있으면 지워야 한다. 401·404 의 흔한 원인이 이 잔재다.

provider 마다 koda 가 알아야 하는 것(API 형태, 형식이 정해진 답을 받는 방식)은 `src/koda/config.py` 의 `PROVIDER_PROFILES` 에 한 행씩 있다. 같은 일을 하는 환경변수를 주면 그 값이 이긴다. 자기 서버에는 행이 없고, 아무것도 가정하지 않는다.

서버가 요청을 400 이나 422 로 거절하면 koda 는 온도, 사고 강도, 사고 상한 같은 선택 항목을 하나씩 빼며 다시 보내고, 마지막에는 모델, 메시지, 도구처럼 꼭 필요한 것만 담는다. 통한 방법은 끝날 때까지 그런 요청에 쓰고, 무엇을 뺐는지 화면에 한 번 보인다.

환경변수 대신 파일을 쓰려면 같은 내용을 `CWD/.env` 나 `~/.koda/.env` 에 둔다(환경변수가 파일보다 우선). 전체 항목은 `.env.example`.

## 엔드포인트 호환

provider 별 환경변수 블록·문제 해결은 위 표의 각 문서에 있다.

| provider | 모델명 (`MODEL`) | base_url | 키 | API 형태 | 형식이 정해진 답 (`STRUCTURED_METHOD`) | 비고 |
|---|---|---|---|---|---|---|
| **OpenAI** | `gpt-*`, `o1/o3/o4*`, `chatgpt-*`, `ft:*` | `https://api.openai.com/v1` | `OPENAI_API_KEY` | Responses | `json_schema` | Chat Completions 는 도구 + `reasoning_effort≠none` 을 400 으로 거절해 Responses API 로 보낸다. 사고는 암호화된 채 요청에 실려 가고(`include=reasoning.encrypted_content`), 서버에는 저장하지 않는다(`store=false`) |
| **DeepSeek** (기본) | `deepseek-*` | `https://api.deepseek.com` | `DEEPSEEK_API_KEY` | Chat Completions | `function_calling` | `json_schema` 거절. 사고하는 동안에는 강제 `tool_choice` 도 거절하므로 판정은 사고를 끄고 묻는다. 앞선 답 하나라도 `reasoning_content` 가 없으면 대화 전체를 거절해, 빈 것이라도 늘 싣는다. `/anthropic` 경로는 Anthropic SDK 용이라 쓰지 않는다 |
| **Anthropic** | `claude-*` | `https://api.anthropic.com` | `ANTHROPIC_API_KEY` | Messages (자체 API) | `output_config.format` | `claude` extra 의 공식 SDK 로 보낸다(`src/koda/claude.py`). 사고 강도는 `output_config.effort` 이고, 사고를 끌 수 없어 `none` 은 `low` 로 보낸다. temperature 와 강제 `tool_choice` 는 거절하므로 보내지 않는다 |
| **로컬 서버** (llama.cpp, vLLM …) | 임의 (`LOCAL_MODEL_NAME`) | `LOCAL_OPENAI_BASE_URL` (기본 `http://localhost:8080/v1`) | `LOCAL_API_KEY` | Chat Completions | `json_schema` | `PRIMARY=local` 로 쓴다. 사고는 4,096토큰까지다(`THINKING_BUDGET`). 사고를 끄는 방법이 서버마다 달라 `THINKING_OFF` 에 적는다 |
| **자체 호스팅·기타 OpenAI 호환** | 임의 | `OPENAI_BASE_URL` 명시 | `OPENAI_API_KEY` | Chat Completions | `function_calling` | 사고에 대해서는 아무것도 보내지 않는다. 필요한 것은 `REASONING_EFFORT`·`THINKING_BUDGET`·`THINKING_OFF` 에 적는다 |

## 새 provider 추가

1. 실측한다: 도구 × reasoning 조합, `json_schema`/`function_calling` 구조화 출력, Chat Completions/Responses 중 무엇이 되는지.
2. `src/koda/config.py` 의 `PROVIDER_PROFILES` 에 행을 추가한다. 모델명 접두는 그 행의 `models` 에 적는다.
3. `docs/providers/<이름>.md` 를 위 형식으로 쓰고, 위 [엔드포인트 호환](#엔드포인트-호환) 표에 행을 추가한다.
4. 설정 파일 없는 워크스페이스에서 실제 질의를 돌려 langfuse trace 에 400 이 없는지 확인한다.
