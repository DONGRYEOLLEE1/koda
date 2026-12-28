# 설치

[English](install.md) · **한국어** · [README](../README.ko.md) 로 돌아가기

```sh
curl -fsSL https://raw.githubusercontent.com/DONGRYEOLLEE1/koda/main/install.sh | sh
```

[uv](https://docs.astral.sh/uv/) 가 없으면 먼저 설치하고, koda 를 TUI 까지 포함해 Python 3.13 기반의 독립된 uv 도구로 설치한다. 다시 실행하면 업그레이드된다. macOS·Linux 를 지원하고, Windows 에서는 WSL2 안에서 실행한다.

## 설치 스크립트 옵션

옵션은 `… | sh -s -- <옵션>` 처럼 파이프 뒤에 넘기거나, 표의 같은 줄에 있는 환경변수로 준다([`install.sh`](../install.sh)).

| 옵션 | 환경변수 | 하는 일 |
|---|---|---|
| `--ref <git-ref>` | `KODA_REF` | 설치할 브랜치·태그·커밋(기본 `main`) |
| `--python <version>` | `KODA_PYTHON` | koda 도구 환경의 Python(기본 3.13) |
| `--no-modify-path` | `KODA_NO_MODIFY_PATH=1` | 셸 설정 파일을 건드리지 않는다 |
| `--uninstall` | | koda 를 제거한다(`uv tool uninstall koda`) |

## 다른 설치 방법

```sh
# 브랜치·태그·커밋 고정
curl -fsSL https://raw.githubusercontent.com/DONGRYEOLLEE1/koda/main/install.sh | sh -s -- --ref <ref>

# uv 로 직접 (uv 는 requires-python 을 보고 인터프리터를 고르지 않으므로 --python 을 준다)
uv tool install --python 3.13 "koda[tui] @ git+https://github.com/DONGRYEOLLEE1/koda"

# 클론해서 설치. -e 면 작업 트리의 코드가 그대로 돈다
git clone https://github.com/DONGRYEOLLEE1/koda && cd koda
uv tool install --python 3.13 -e ".[tui]"
```

TUI 없이 `koda run`·`koda chat` 만 쓸 거라면 `[tui]` 를 뺀다. Anthropic 의 모델을 쓰려면 `claude` 를 더한다(`koda[tui,claude]`). Linux 에서 화면 도구를 쓰려면 `visual` 을 더하고(`koda[tui,visual]`) `"$(uv tool dir)/koda/bin/python" -m playwright install --with-deps chromium` 을 실행한다: [visual.ko.md](visual.ko.md#설치). 제거는 `uv tool uninstall koda`.

## 업그레이드

설치 스크립트를 다시 실행한다. 더해 둔 extra 는 그대로 남는다. 버전은 `koda --version` 으로 본다.

- 세션과 기억, `/undo` 기록은 이제 프로젝트가 아니라 `~/.koda/projects/` 에 있다. 프로젝트에서 처음 시작할 때 예전 버전이 `.koda/` 에 남긴 것을 옮겨 이어서 쓸지 묻는다.
- 프로젝트의 `.env` 와 `mcps/` 는 허용한 뒤에만 쓴다: [safety.ko.md](safety.ko.md#폴더가-가져온-설정). 스크립트에서는 먼저 `koda trust --yes` 를 실행하거나 koda 를 `--trust` 로 시작한다.
- `DEEPSEEK_API_KEY` 는 DeepSeek 으로만 보내고, `OPENAI_API_KEY` 는 DeepSeek 으로 보내지 않는다. 게이트웨이에는 `OPENAI_BASE_URL` 옆에 적은 `OPENAI_API_KEY` 가 간다.
- 사고 강도는 `REASONING_EFFORT` 하나로, 길이는 `THINKING_BUDGET` 으로 정하고, 로컬 서버에 더 필요한 것은 `THINKING_OFF` 와 `EXTRA_BODY` 에 적는다: [configuration.ko.md](configuration.ko.md#튜닝). `REASONING_STYLE`, `REASONING_CODER`, `THINKING_BUDGET_CODER`, `STRUCTURED_METHOD=auto` 는 0.4 까지 예전 뜻대로 통한다. `THINKING_BUDGET_EXPLORE` 와 `FALLBACK_ENABLED` 는 없어졌고, 적혀 있으면 koda 가 알린다. koda 가 스스로 로컬 서버와 클라우드 사이를 넘어가는 일은 이제 없다.
- MCP 도구의 이름은 `mcp__<서버>__<도구>` 이고, 서버 정의는 `.json` 파일에서만 읽는다: [mcp/README.md](mcp/README.md).
- `BH_SANDBOX` 의 이름은 `KODA_SANDBOX` 다.
- `LANGFUSE_HOST` 에는 이제 기본값이 없다. `docker compose` 로 띄운 것이면 `http://localhost:28900` 을 적는다.
- 이름만으로 provider 를 알 수 없는 `MODEL` 에는 `OPENAI_BASE_URL` 이 꼭 필요하다. 다른 provider 를 쓰다 남은 `OPENAI_BASE_URL` 도 이제 그대로 쓴다.
- 컨테이너에서는 `~/.koda` 를 볼륨으로 두어야 다시 만들어도 세션이 남는다. 끝난 프로세스가 정리되도록 `--init` 으로 띄운다.

## 다음 단계

- 첫 실행: README 의 [빠른 시작](../README.ko.md#빠른-시작).
- 설정과 provider: [configuration.ko.md](configuration.ko.md).
- 사용자용·개발용 설치의 차이, 지금 어떤 코드가 도는지 확인하기, 설치 문제 해결: [onboarding.md 3절](onboarding.md#3-설치)·[12절](onboarding.md#12-문제-해결).
