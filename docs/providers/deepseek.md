# DeepSeek

koda 의 기본 provider 다. 모델명을 주지 않으면 `deepseek-flash` 를 쓴다.

## 환경변수

Linux / macOS

```bash
export DEEPSEEK_API_KEY=sk-...
export MODEL=deepseek-flash      # 생략 가능 (기본값)
```

Windows 에서는 WSL2 안에서 위 Linux 블록을 쓴다. koda 는 Windows 에서 바로 돌지 않는다.

키는 https://platform.deepseek.com/api_keys 에서 발급한다. `OPENAI_API_KEY` 에 넣은 키는 DeepSeek 으로 보내지 않는다.

## 실행

```bash
cd my-project
koda
```

## 모델

`deepseek-flash`(기본) · `deepseek-v4-pro`. `MODEL` 만 바꾸면 된다. 이미지는 `deepseek-flash` 만 받는다. 예전 이름 `deepseek-v4-flash` 도 DeepSeek 가 아직 받아 주고, 같은 모델이 답한다.

## 알아둘 것

- base_url 은 `https://api.deepseek.com` 으로 자동 설정된다. `/anthropic` 이 붙은 주소는 Anthropic SDK 용이라 koda 에서는 쓰지 않는다.
- 에이전트는 사고를 켜고 일한다. DeepSeek 의 기본값이고, 코딩 에이전트에 권하는 설정이다. 강도는 `REASONING_EFFORT` 로 바꾼다. DeepSeek 에서 `medium` 은 `high` 로 바뀌고, 더 세게는 `max`, 끄려면 `none` 이다.
- 제목과 판정은 사고를 끄고(`reasoning_effort=none`) 묻는다. 사고하는 동안에는 이 API 가 강제 `tool_choice` 를 받지 않는다.
- 형식이 정해진 답은 `function_calling` 으로 받는다. `json_schema`(`response_format`)는 이 API 가 거절한다.

## 문제 해결

| 증상                                                                         | 원인 → 조치                                                                                           |
| ---------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `The supported API model names are deepseek-flash, deepseek-v4-pro, …` | 다른 provider 의 모델명이`MODEL` 에 남아 있음 → `MODEL` 수정                                      |
| `Authentication Fails, Your api key … is invalid`                         | 다른 provider 의 키가 들어감 →`DEEPSEEK_API_KEY` 확인, `OPENAI_BASE_URL` 이 남아 있으면 `unset` |
| `This response_format type is unavailable now`                             | `STRUCTURED_METHOD=json_schema` 잔재 → 지운다                                                       |
