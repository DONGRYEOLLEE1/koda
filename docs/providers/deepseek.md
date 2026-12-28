# DeepSeek

koda 의 기본 provider 다. 모델명을 주지 않으면 `deepseek-flash` 를 쓴다.

## 환경변수

Linux / macOS

```bash
export DEEPSEEK_API_KEY=sk-...
export MODEL=deepseek-flash      # 생략 가능 (기본값)
```

Windows 에서는 WSL2 안에서 위 Linux 블록을 쓴다. koda 는 Windows 에서 바로 돌지 않는다.

키는 https://platform.deepseek.com/api_keys 에서 발급한다. `OPENAI_API_KEY` 에 넣은 키는 DeepSeek 키의 형식일 때만 DeepSeek 으로 보낸다.

## 실행

```bash
cd my-project
koda
```

## 모델

`deepseek-flash`(기본) · `deepseek-v4-pro`. `MODEL` 만 바꾸면 된다. 이미지는 `deepseek-flash` 만 받는다. 예전 이름 `deepseek-v4-flash` 도 DeepSeek 가 아직 받아 주고, 같은 모델이 답한다.

## 알아둘 것

- base_url 은 `https://api.deepseek.com` 으로 자동 설정된다. `/anthropic` 이 붙은 주소는 Anthropic SDK 용이라 koda 에서는 쓰지 않는다.
- 에이전트는 사고를 켜고 일한다. DeepSeek 의 기본값이고, 코딩 에이전트에 권하는 설정이다. `REASONING_EFFORT` 의 `medium` 은 DeepSeek 에서 `high` 로 바뀌고, 더 세게는 `max` 다. 끄려면 `REASONING_CODER=off`. koda 의 과제로 재 본 적은 아직 없다.
- reasoning 은 `reasoning_effort` 로 제어한다. **`REASONING_STYLE=off` 로 두지 마라.** 파라미터를 안 보내면 thinking 이 켜진 채라 구조화 출력의 강제 `tool_choice` 를 400 으로 거절하고, 그러면 verifier 가 텍스트 폴백으로 떨어진다. 사고를 줄이려면 `REASONING_EFFORT=low`.
- 구조화 출력은 `function_calling` 이다. `json_schema`(`response_format`)는 이 API 가 거절한다.

## 문제 해결

| 증상                                                                         | 원인 → 조치                                                                                           |
| ---------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `The supported API model names are deepseek-flash, deepseek-v4-pro, …` | 다른 provider 의 모델명이`MODEL` 에 남아 있음 → `MODEL` 수정                                      |
| `Authentication Fails, Your api key … is invalid`                         | 다른 provider 의 키가 들어감 →`DEEPSEEK_API_KEY` 확인, `OPENAI_BASE_URL` 이 남아 있으면 `unset` |
| trace 에 `tool_choice` 400                                                  | `REASONING_STYLE=off` → 지운다                                                                      |
| `This response_format type is unavailable now`                             | `STRUCTURED_METHOD=json_schema` 잔재 → 지운다                                                       |
