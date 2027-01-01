# 설정

[English](configuration.md) · **한국어** · [README](../README.ko.md) 로 돌아가기

셸 환경변수 → 현재 디렉터리의 `.env` → `~/.koda/.env` 순으로 읽고, 앞의 것이 이긴다. 비워 둔 값은 주지 않은 것으로 본다. 따옴표가 닫히지 않은 것처럼 읽을 수 없는 줄이 koda 의 설정이면, 그 줄을 알리고 시작하지 않는다. 폴더의 `.env` 는 거기 적힌 것을 보고 허용한 뒤에만 쓴다([safety.ko.md](safety.ko.md#폴더가-가져온-설정)). 전체 항목은 [`.env.example`](../.env.example).

같은 출처에 두 이름이 있으면 현재 이름을 우선한다. 이제 신뢰한 프로젝트의 `OPENAI_MODEL_NAME` 이 홈 파일의 `MODEL` 보다 우선한다. 프로젝트에 둘 다 있으면 프로젝트의 `MODEL` 을 쓴다. 프로젝트에서 Langfuse 키를 비워 두면 홈에 키가 있어도 추적을 끈다.

## provider

| provider | `MODEL` | 키 | 비고 |
|---|---|---|---|
| **DeepSeek** (기본) | `deepseek-*` (기본 `deepseek-flash`) | `DEEPSEEK_API_KEY` | Chat Completions. 예전 이름 `deepseek-v4-flash` 도 되고, 같은 모델이 답한다. |
| **OpenAI** | `gpt-*`, `o1`·`o3`·`o4`, `chatgpt-*` | `OPENAI_API_KEY` | Chat Completions 가 도구와 reasoning 을 함께 받지 않아 Responses API 로 보낸다. 모델의 사고는 암호화된 채 요청마다 실려 간다. OpenAI 는 따로 말하지 않으면 요청을 한동안 보관한다: [openai.md](providers/openai.md). |
| **Anthropic** | `claude-*` | `ANTHROPIC_API_KEY` | Anthropic 의 자체 API 로 보내고 프롬프트 캐시를 쓴다. `claude` extra 가 필요하다: `uv tool install --python 3.13 "koda[tui,claude] @ git+https://github.com/DONGRYEOLLEE1/koda"`. 같은 형식으로 말하는 게이트웨이는 `ANTHROPIC_BASE_URL` 에 적고, 키는 그곳의 것이 된다. |
| **llama.cpp** (로컬) | 임의, `LOCAL_MODEL_NAME` 으로 | 서버가 요구하면 `LOCAL_API_KEY` | `PRIMARY=local LOCAL_OPENAI_BASE_URL=http://localhost:8080/v1`. Qwen 의 사고를 끄는 데 필요한 것은 [providers/llama.cpp.md](providers/llama.cpp.md). |

그 밖의 OpenAI 호환 서버(vLLM, 프록시)는 `MODEL`·`OPENAI_BASE_URL`·`OPENAI_API_KEY` 로 붙는다. 주소를 주면 모델 이름이 무엇이든 그곳에 묻고, 위 표에 없는 이름에는 주소가 꼭 필요하다. 키는 받은 곳으로만 보낸다. `OPENAI_API_KEY` 는 `OPENAI_BASE_URL` 의 키이고 주소가 없으면 OpenAI 의 키다. `DEEPSEEK_API_KEY` 는 DeepSeek 으로만 간다. 그런 게이트웨이 뒤의 Claude 도 같은 방법으로 붙고 extra 가 필요 없다.

다른 설정 파일에서 모델이나 추적 서버의 주소만 바꾸면 이전 서버의 키는 새 주소에 적용되지 않는다. 필요한 키를 새 주소와 함께 설정한다. 모델을 전환하면 클라우드 키와 서버 전용 옵션은 프로토콜·호스트·포트가 모두 같은 주소에만 자동으로 적용된다. 로컬 모델로 직접 전환할 때는 같은 프로토콜을 사용하는 같은 루프백 호스트의 포트가 바뀌어도 `LOCAL_API_KEY` 를 유지한다. 비전 모델만 다른 포트에서 실행한다면 그 모델의 키를 따로 설정한다.

`PRIMARY=local` 과 세션 중 provider 바꾸기는 [features.ko.md 의 provider](features.ko.md#provider).

## 튜닝

`REASONING_EFFORT`, `THINKING_BUDGET`, `THINKING_OFF`, `EXTRA_BODY`, `KODA_TEMPERATURE`, `KODA_MAX_OUTPUT_TOKENS`, `MODEL_SILENCE_S`, `KODA_RETRY_S`, `STRUCTURED_METHOD`, `CONTEXT_BUDGET_TOKENS`, `KODA_VERIFY`, `KODA_MAX_CALLS`, `KODA_AGENTS_AT_ONCE`, `KODA_MAX_TOOL_OUTPUT`, `KODA_MCP_AUTO_APPROVE`, `KODA_COMMAND_TIMEOUT`, `KODA_SANDBOX`, `KODA_WRITABLE`, `KODA_THEME`, `KODA_LANG`, `PROJECT_RULES_MAX_CHARS`, `KODA_MEMORY_MAX_CHARS`, `LANGFUSE_*`. 필요 없는 것은 빼거나 비워 둔다.

서버가 요청을 거절하면(400, 422) koda 는 덜 담아 다시 보낸다. 먼저 선택 항목을 하나씩 빼는데 거절한 말에 이름이 나온 것부터 빼고, 그래도 안 되면 서버가 꼭 받아야 하는 것만 남긴다. 통한 방법은 끝날 때까지 그런 요청에 쓰고, 무엇을 뺐고 서버가 뭐라고 했는지 화면에 보인다.

- `REASONING_EFFORT`(기본은 없음): 모델에 요청하는 사고 강도. `low`, `high`, `max` 처럼 서버가 쓰는 이름 그대로 보낸다. 주지 않으면 OpenAI 와 Anthropic 에는 `medium` 으로, 판정은 `low` 로 묻고, 그 밖에는 아무것도 보내지 않아 모델이 제작사의 기본값대로 사고한다. `default` 는 어디에도 보내지 않고, `none` 은 사고를 끈다. 적어 준 값은 판정에도 쓴다. 세션 중에는 `/model effort=high` 로 바꾸고, `/model effort=off` 는 `none` 과 같다. 바꾼 뒤에는 서버가 대화 전체를 한 번 다시 읽는다.
- `THINKING_BUDGET`은 본 에이전트와 하위 에이전트의 응답당 추론 토큰 상한이다. 기본값은 `PRIMARY=local`이면 4,096이고 그 밖에는 상한이 없다. 로컬 서버가 자동 상한까지 추론한 뒤 정상 종료를 보고하면 턴마다 한 번 남은 작업을 확인할 수 있다. 이때 응답 공간에 따라 그 한 번만 추론 상한을 최대 8,192토큰으로 늘린다. llama.cpp처럼 추론 토큰을 따로 세지 않는 서버에서는 응답 전체에서 나머지를 뺀 값으로 판단한다. 남은 자리가 적을 때 쓰는 [메모](architecture.ko.md#컨텍스트-창)에서는 상한을 응답의 절반으로 낮춘다. 직접 지정한 상한은 유지하며 `0`이면 상한이 없다. `EXTRA_BODY`에 상한을 지정해도 자동으로 늘리지 않는다.
- `THINKING_OFF`(`{"reasoning_effort": "none"}`): 사고를 끌 때 요청에 싣는 것(JSON). 제목 같은 짧은 판단을 이렇게 묻는다. 서버마다 달라서, llama.cpp 의 Qwen 은 `{"chat_template_kwargs": {"enable_thinking": false}}` 를 받는다.
- `EXTRA_BODY`(`{}`): 주 모델에 보내는 모든 요청에 그대로 싣는 것(JSON). `{"top_k": 20}` 처럼 그 서버만 아는 항목에 쓴다.
- `KODA_TEMPERATURE`(기본은 없음): 에이전트의 샘플링 온도. 주지 않으면 보내지 않아 서버의 기본값이 쓰인다. 0 이면 같은 호출을 되풀이하는 모델도 있고, 아예 받지 않는 모델도 있다. 제목과 짧은 판단은 온도를 받는 서버면 0 으로 묻는다. koda 는 작업 중인 프로젝트의 `.env` 도 읽고 그 프로젝트의 앱이 자기 `TEMPERATURE` 를 쓸 수 있어서, 이 값과 다음 값에는 koda 의 이름을 붙였다.
- `KODA_MAX_OUTPUT_TOKENS`(32000): 사고까지 포함한 응답 하나의 상한. 프롬프트가 남긴 자리가 좁으면 koda 가 줄여 요청하고, 제목이나 사고 없이 받는 판정에는 8,192 까지만 요청한다. 서버가 이 상한을 거절하면 상한 없이 보내니, 서버가 받는 값을 적어 준다.
- `MODEL_SILENCE_S`(900): 모델 서버가 이만큼(초) 아무것도 보내지 않으면 끊긴 연결로 보고 다시 묻는다. 긴 프롬프트를 천천히 읽는 로컬 서버라면 늘린다.
- `KODA_RETRY_S`(300): 답하지 않거나 과부하인 모델 서버에 몇 초 동안 다시 물을지. 로컬 서버는 모델부터 올려야 할 수 있고, 노트북은 몇 분씩 네트워크를 떠난다. 0 이면 첫 실패에서 턴이 끝난다.
- `STRUCTURED_METHOD`(기본은 없음): 판정처럼 형식이 정해진 답을 받는 방식. `json_schema` 나 `function_calling`. 주지 않으면 OpenAI, Anthropic, 로컬 서버는 `json_schema`, 나머지는 `function_calling` 이다. 서버가 출력 형식을 거절하면 다른 방식으로 바꿔 본다.
- `LOCAL_MODEL_NAME`: 서버에 없는 이름이고 서버가 띄운 모델이 하나뿐이면 koda 가 그 모델을 쓰고 화면에 알린다.
- `CONTEXT_BUDGET_TOKENS`(122000): 프롬프트와 응답을 합친 크기. [features.ko.md 의 컨텍스트 창](features.ko.md#컨텍스트-창)을 본다. 로컬 서버가 더 작은 창을 알려 주면 그 크기로 낮춘다. 들어가야 할 프롬프트를 서버가 거절하거나 분당 한도가 작은 계정이면 여기에 맞는 크기를 적는다. 로컬 서버의 창이 32,000 토큰이 안 되면 koda 가 알린다. 더 크게 띄우는 편이 좋다.
- `KODA_VERIFY`는 기본적으로 `true`다. `false`로 설정하면 [변경 사항 검증](architecture.ko.md#바꾼-것을-판정하는-방식)과 조회만 하고 한 답의 짧은 확인을 건너뛴다. 도구로 얻은 것 없이 답한 경우의 근거 확인과 응답 중단 처리는 유지한다.
- `KODA_MAX_CALLS`(1000): 요청 하나에 쓸 수 있는 도구 호출 수. 하위 에이전트도 저마다 그만큼이다. 길을 잃은 실행을 멈추는 값이니, 지켜보는 사람이 없는 실행이면 줄인다.
- `KODA_AGENTS_AT_ONCE`(기본은 없음): 동시에 일하는 하위 에이전트 수. 주지 않으면 4이고, 로컬 서버면 1이다. 로컬 서버는 요청 둘을 한꺼번에 받으면 저마다 절반 속도로 돌기 때문이다.
- `KODA_MAX_TOOL_OUTPUT`(12000): 모델에 전하는 도구 결과의 글자 수. 많아도 `CONTEXT_BUDGET_TOKENS` 의 10분의 1이다. 원문은 `read_artifact` 로 볼 수 있다.
- `KODA_MCP_AUTO_APPROVE`에는 승인 없이 실행할 읽기 전용 도구를 적는다. 서버가 읽기 전용(`readOnlyHint`)이라고 밝히지 않은 도구라면 호출 전에 스냅샷을 뜬다. [안전 모델](safety.ko.md)과 [MCP](mcp/README.md)를 참고한다.
- `KODA_COMMAND_TIMEOUT`(60): 셸 명령이 뒤로 넘어가 작업이 되기까지의 시간(초). 에이전트가 콜마다 600 까지 더 달라고 할 수 있다.
- `KODA_SANDBOX`(`on`): 셸 명령을 둘러싸는 운영체제의 보호. [safety.ko.md](safety.ko.md)(3계층)를 본다. 어떤 컨테이너에서처럼 명령이 모두 실패하면 `off` 로 둔다.
- `KODA_WRITABLE`(비어 있음): 승인한 명령이 Linux 에서 더 쓸 수 있는 폴더. `PATH` 처럼 `:` 로 잇는다: `~/.gem:~/.composer`. 흔한 패키지 매니저의 저장소는 koda 가 알고 있다. 다른 것으로 설치하면 `Read-only file system` 으로 끝난다.
- `PROJECT_RULES_MAX_CHARS`(16000): 규칙 파일(`AGENTS.md`, `CLAUDE.md`)을 모두 합친 글자 수의 상한. 창이 32,000토큰이면 긴 규칙이 자리의 1/3 을 차지할 수 있으니 그럴 때 줄인다.
- `KODA_MEMORY_MAX_CHARS`(2500): 사용자에 대한 기억과 프로젝트에 대한 기억이 각각 가질 수 있는 글자 수. 모두 매 요청의 프롬프트에 실린다.
- `KODA_THEME`(`koda-dark`): TUI 의 색. `/theme <이름>` 으로 고르면 `~/.koda/.env` 에 적어 두어 다음에도 쓴다.
- `KODA_LANG`(시스템의 언어): 화면과 `--help` 에 나오는 koda 의 말. `en` 이나 `ko` 다. 환경변수 `KODA_LANG`, `~/.koda/.env` 의 `KODA_LANG`, `LC_ALL`, `LC_MESSAGES`, `LANG` 가운데 먼저 있는 것을 따르고, 다른 언어면 영어로 나온다. `/lang <이름>` 으로 고르면 `~/.koda/.env` 에 적어 두며 다음에 켤 때부터 적용된다. 프로젝트의 `.env` 로는 바뀌지 않는다. 에이전트의 답은 이 설정과 상관없이 요청의 언어를 따른다. `koda run` 이 쓴 글을 읽는 스크립트는 부를 때 `KODA_LANG` 을 정해 둔다. `cron` 처럼 언어가 정해지지 않은 환경에서 돌 수 있기 때문이다. 종료 코드는 어디서나 같다.
- `LANGFUSE_*`: [features.ko.md 의 추적](features.ko.md#추적-langfuse).

## 비전 모델

`VISION_MODEL`을 지정하지 않으면 주 모델이 추론을 끄고 이미지를 처리한다. 로컬 서버가 텍스트 입력만 받는다고 명시했고 별도 비전 모델도 없으면 `parse_screen`과 `analyze_image`는 도구 목록에서 빠진다. [화면 증거](visual.ko.md#도구)를 참고한다.

| 변수 | 기본값 | 의미 |
|---|---|---|
| `VISION_MODEL` | 비움 | 이미지 처리에 별도 모델을 쓸 때 지정한다. |
| `VISION_BASE_URL` | 비움 | 그 모델의 엔드포인트. 비우면 주 모델의 주소를 쓴다. 주 모델처럼 주소가 provider 를 정한다. |
| `VISION_API_KEY` | 비움 | 그 엔드포인트의 키. 비우면 그 주소의 키로 준 것을 쓴다(OpenAI 라면 `OPENAI_API_KEY`). 주 모델을 다른 서버로 전환할 때 기존 비전 키를 계속 사용하려면 해당 서버의 주소를 `VISION_BASE_URL` 에 지정한다. |
| `VISION_STRUCTURED_METHOD` | 비움 | 비전 모델만의 방식(`json_schema`, `function_calling`). 비우면 주 모델과 프로토콜·호스트·포트가 같으면 `STRUCTURED_METHOD` 를, 그 밖에는 그곳 provider 에 맞는 것을 따른다. |

화면 도구가 하는 일과 설치할 것: [visual.ko.md](visual.ko.md).

## 더 보기

- provider 별 환경변수 블록과 문제 해결: [providers/](providers/README.md).
- 읽는 순서의 자세한 설명과, 셸에 남아 `.env` 보다 먼저 적용되는 변수 확인법: [onboarding.md 5절](onboarding.md#5-설정이-읽히는-순서).
