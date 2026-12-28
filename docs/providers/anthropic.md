# Anthropic

`claude-*` 모델. OpenAI 호환 API 가 아니라 Anthropic 의 Messages API 로 직접 보낸다. 공식 SDK 를 쓰므로 설치할 때 `claude` extra 를 더한다.

```bash
uv tool install --python 3.13 "koda[tui,claude] @ git+https://github.com/DONGRYEOLLEE1/koda"
```

## 환경변수

Linux / macOS

```bash
export ANTHROPIC_API_KEY=sk-ant-...
export MODEL=claude-sonnet-5-6
```

Windows 에서는 WSL2 안에서 위 Linux 블록을 쓴다. koda 는 Windows 에서 바로 돌지 않는다.

키는 https://platform.claude.com 의 API keys 에서 발급한다. API 요금은 claude.ai 구독과 따로 나간다.

## 실행

```bash
cd my-project
koda
```

## 모델

`MODEL` 만 바꾼다. 대화 도중에 `/model claude-sonnet-5-6` 처럼 바꿔도 되고, GPT 와 번갈아 써도 대화가 이어진다.

- 실제로 써 본 모델은 `claude-sonnet-5-6` 과 `claude-haiku-5-5` 다(2026-12). 버그 고치기, 이미지 읽기, 테스트 만들어 돌리기, 앞 내용 묻기로 이어지는 대화와 작은 과제 26개로 확인했다. 이미지 읽기는 Sonnet 으로만 해 봤다.
- 빠르고 싼 쪽은 `claude-haiku-5-5` 다. 작은 과제 26개를 두 번씩 돌려 52번 중 50번 풀었고, 모두 합쳐 1달러가 들지 않았다. 요청 14개가 이어지는 대화 하나에 14분쯤, 0.2달러쯤 든다. 프롬프트가 10만 토큰을 넘는 요청은 값이 다섯 배인데, 기본 창에서는 1,100번 중 3번뿐이었다. 그것도 피하려면 `CONTEXT_BUDGET_TOKENS` 를 115000 쯤으로 낮춘다.
- 사고 강도는 `medium` 이고, 판정은 `low` 로 묻는다. `REASONING_EFFORT` 나 `/model effort=high` 로 둘 다 바꾸고, `default` 면 Anthropic 의 기본값이다. Claude 의 사고는 끌 수 없어서 `none` 은 `low` 로 보낸다.
- 예전 모델이 모르는 것(지금 방식의 사고, `xhigh` 같은 강도) 때문에 거절되면 koda 가 사고와 강도를 모두 빼고 다시 묻고, 끝날 때까지 그렇게 묻는다.

## 알아둘 것

- 프롬프트 캐시를 쓴다. 도구 목록과 시스템 프롬프트, 대화의 끝에 표시를 걸어, 다음 단계부터는 앞부분을 10분의 1 이하 값으로 읽는다. 캐시는 5분 동안 쓰지 않으면 사라진다.
- 도구를 부르기 전에 모델이 하는 말은 본문처럼 화면에 보인다. 사고 내용은 서비스가 보내지 않으므로 보이지 않는다.
- Anthropic 의 형식으로 말하는 게이트웨이를 쓰면 `ANTHROPIC_BASE_URL` 에 주소를, `ANTHROPIC_API_KEY` 에 그곳의 키를 준다. 이 키는 그 주소로만 간다. OpenAI 형식의 게이트웨이라면 [openai-compatible.md](openai-compatible.md) 를 따른다.
- 서비스가 안전 기준에 따라 답을 거절하면 koda 는 그렇다고 알리고 멈춘다. 다른 모델로 몰래 넘기지 않는다.

## 문제 해결

| 증상 | 원인 → 조치 |
|---|---|
| `Claude 를 쓰려면 anthropic 패키지가 필요합니다` | `claude` extra 없이 설치했다 → 위 설치 명령을 다시 실행한다 |
| `401 invalid x-api-key` | 키가 틀렸거나 지워졌다 → `ANTHROPIC_API_KEY` 를 확인한다 |
| `400 Your credit balance is too low` | API 크레딧이 없다 → 콘솔의 Billing 에서 채운다 |
| `529 Overloaded` | 서비스가 붐빈다 → koda 가 5분 동안(`KODA_RETRY_S`) 다시 묻는다. 그래도 안 되면 잠시 뒤 이어서 한다 |
