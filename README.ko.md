<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img src="docs/assets/logo-light.svg" alt="koda" width="280">
  </picture>
</p>

<p align="center"><b>자기가 한 일을 스스로 검증하는 터미널 코딩 에이전트.</b></p>
<p align="center">대화 하나 안에서 프로젝트를 읽고, 고치고, 실행한다.<br>일이 끝났는지는 에이전트의 말이 아니라 diff 와 도구 실행 기록으로 판정한다.</p>

<p align="center">
  <a href="https://github.com/DONGRYEOLLEE1/koda/actions/workflows/test.yml"><img alt="tests" src="https://github.com/DONGRYEOLLEE1/koda/actions/workflows/test.yml/badge.svg"></a>
  <img alt="Python 3.13+" src="https://img.shields.io/badge/python-3.13%2B-3776ab?style=flat-square">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue?style=flat-square"></a>
</p>

<p align="center"><a href="README.md">English</a> · <b>한국어</b></p>

<p align="center">
  <img src="docs/assets/koda-demo.ko.gif" width="860" alt="터미널에서 도는 koda 0.6. 12월 합계에서 31일 내역이 빠진다고 하자 에이전트가 프로젝트를 살피고, 명령을 실행하기 전에 묻고, 바꿀 내용을 diff 카드로 보여 주고, 테스트를 돌린 뒤 답한다. 답 아래에 완료, 검증 통과라고 나온다. 이어서 파일 세 개를 하위 에이전트 셋에게 나눠 맡기고, 셋이 동시에 일하는 동안 저마다 지금 하는 일이 한 줄로 보인다.">
  <br><sub>Claude Sonnet 5.6 으로 실제 작업한 화면이다. 기다리는 시간만 줄였다.</sub>
</p>

[설치](#설치) · [빠른 시작](#빠른-시작) · [요청이 처리되는 과정](#요청이-처리되는-과정) · [성능](#성능) · [설계 원칙](#설계-원칙) · [구조](#구조) · [문서](#문서)

## 설치

```sh
curl -fsSL https://raw.githubusercontent.com/DONGRYEOLLEE1/koda/main/install.sh | sh
```

[uv](https://docs.astral.sh/uv/) 가 없으면 먼저 설치하고, koda 를 전용 Python 3.13 위에 설치한다. 다시 실행하면 업그레이드된다. macOS 와 Linux 에서 되고, Windows 에서는 WSL2 안에서 쓴다.

Claude 모델을 쓰려면 패키지가 하나 더 필요하다. 이렇게 설치하면 함께 들어간다.

```sh
uv tool install --python 3.13 "koda[tui,claude] @ git+https://github.com/DONGRYEOLLEE1/koda"
```

버전 고정, 화면 없는 설치, 클론해서 설치, 제거: [docs/install.ko.md](docs/install.ko.md).

<!-- CODESPACES: public 전환 후 아래 뱃지를 추가한다
[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/DONGRYEOLLEE1/koda?quickstart=1)
(.devcontainer/ 가 DEEPSEEK_API_KEY 를 권장 시크릿으로 묻는다. 컴퓨트 비용은 방문자 계정에 청구된다.) -->

## 빠른 시작

```sh
export DEEPSEEK_API_KEY=sk-...
cd your-project
koda
```

기본 모델은 DeepSeek 이다. 다른 모델은 이름과 키를 준다.

| 모델 | 설정 |
|---|---|
| DeepSeek | `DEEPSEEK_API_KEY` |
| OpenAI | `MODEL=gpt-6-luna` 와 `OPENAI_API_KEY` |
| Claude | `MODEL=claude-sonnet-5-6` 과 `ANTHROPIC_API_KEY` |
| 직접 띄운 서버(llama.cpp, vLLM) | `PRIMARY=local` 과 `LOCAL_OPENAI_BASE_URL=http://localhost:8080/v1` |

`~/.koda/.env` 에 한 줄씩 적어 두면 계속 쓰인다. 대화 도중에는 `/model` 로 바꾼다. 자세한 것은 [docs/configuration.ko.md](docs/configuration.ko.md#provider).

- `koda -c` 는 그 폴더에서 마지막으로 하던 세션을 이어 간다. koda 가 강제로 꺼진 뒤에도 된다.
- `koda run "calc.py 에 sub 함수를 추가하고 테스트해줘" --yolo` 는 화면 없이, 묻지 않고 요청 하나를 처리한다. 어떻게 끝났는지는 종료 코드로 안다. `0` 완료, `1` 검증을 통과하지 못했거나 답이 없음, `2` 설정 오류나 예외, `3` 확인하지 못함, `130` 직접 중단.
- 답은 요청한 언어로 한다. koda 가 화면에 쓰는 말은 시스템 언어를 따라 한국어나 영어이고, `/lang` 으로 바꾼다.

## 요청이 처리되는 과정

| | 화면 | 안에서 하는 일 |
|---|---|---|
| **1** | 요청이 상자로 보인다 | 세션의 대화에 붙는다. 한 단계를 디스크에 적은 뒤에 다음 단계로 가므로, 강제로 꺼져도 그 자리에서 이어 간다. |
| **2** | `탐색 · 읽기 5 · 검색 1` | 읽기와 검색은 묻지 않고, 여러 개를 동시에 한다. |
| **3** | 명령이나 diff 가 담긴 카드 | 바꾸거나 실행하기 전에 묻는다. 승인하거나 거부하거나, 명령을 직접 고치거나, 말로 답한다. 처음 바꾸기 전에 폴더의 스냅샷을 떠 둔다. |
| **4** | diff 와, 도는 명령의 마지막 몇 줄 | 오래 걸리는 명령은 뒤에서 계속 돈다. 그동안 보낸 말은 에이전트의 다음 단계에 전해진다. |
| **5** | `하위 에이전트 3 · 3 진행` | 큰 일일 때만이다. 서로 기대지 않는 조각을 에이전트가 나눠 맡긴다. 넷까지 동시에 돌고, 저마다 지금 하는 일과 사용자를 기다리는지를 한 줄로 알린다. |
| **6** | `✓ 완료 · 32s · 검증 통과` | 답을 내놓기 전에 결과를 살핀다. 답이 있는가, 아직 도는 명령이 있는가, 실제로 한 일이 있는가, diff 와 도구 기록이 요청과 맞는가. 빠진 것이 있으면 같은 대화로 한 번 돌려보낸다. |

마지막 줄은 `확인하지 못함` 이나 `검증을 통과하지 못함` 일 수도 있고, 누르면 이유가 나온다. `/undo` 를 치거나 "그거 되돌려줘" 라고 말하면 그 요청이 바꾼 것을 되돌린다.

## 성능

koda 0.6.1 로 2026-12-30 에 과제 30개를 모델마다 두 번씩 돌렸다. 도중에 사람이 돕지 않았고, 결과는 에이전트가 보지 못하는 테스트와 검사로 채점했다.

| | Claude Haiku 5.5 | Claude Sonnet 5.6 |
|---|---:|---:|
| 실제 버그 수정 16개, 두 번씩 | 31 / 32 | 30 / 32 |
| 일상 요청 14개, 두 번씩 | 26 / 28 | 28 / 28 |
| 요청 14개로 만든 프로그램, 검사 121개 중 통과 | 119, 117 | 121, 121 |
| 과제당 시간(중앙값) | 67초 | 51초 |
| 과제당 비용(평균) | $0.02 | $0.17 |

- **버그 수정:** click, tenacity, tomlkit, sqlite-utils, mistune, more-itertools, boltons, parse 에 실제로 있었던 버그다. 고치기 전의 코드와 증상 설명만 주고, 원래 저장소가 그 버그를 고치며 넣은 테스트로 채점한다. 20분 안에 답을 내지 못하면 실패로 센다. Sonnet 이 놓친 두 번이 모두 이 경우이고, 고친 코드 자체는 맞았다.
- **일상 요청:** 함수 이름 바꾸기, 기능 빼기, 프로젝트 규칙 지키기, 옛 인코딩 파일, 성공할 수 없는 스크립트, 코드에 대한 질문, 파일 하나짜리 새 프로그램, 앞의 요청에 이어지는 요청. 과제별 결과는 [benchmarks/](benchmarks/README.md#koda-061-on-30-tasks)(영문)에 있다.
- **긴 대화:** 창고 관리 프로그램 하나를 요청 14개에 걸쳐 만들고 고친다. 처음에 정한 규칙을 끝까지 지켜야 한다.

과제는 직접 골랐고 수도 적다. 어느 정도를 기대할 수 있는지 보여 줄 뿐 순위가 아니다. 마지막 검증도 보증은 아니다. Haiku 의 틀린 결과 3개가 모두 검증을 통과했다. 이 버전은 기본 모델인 DeepSeek 으로는 재지 않았고, 다른 도구와도 비교하지 않았다. opencode, Hermes Agent 와 견준 [예전 비교](benchmarks/README.md#koda-010-opencode-and-hermes)는 구조가 다르던 koda 0.1.0 의 것이고, 그때는 편집 과제에서 둘에 뒤졌다.

## 설계 원칙

- **에이전트 하나, 대화 하나.** 계획자, 라우터, 리뷰어를 사이에 세우지 않는다. 일을 넘길 때마다 읽은 것을 잃기 때문이다. 같은 에이전트가 답하고, 조사하고, 고치고, 실행한다. 하위 에이전트는 떼어 낸 조각을 맡아 보고만 돌려준다.
- **코드는 사실을 다루고, 뜻은 모델이 판단한다.** 바뀐 파일, 종료 코드, 크기는 코드가 계산한다. 사람이나 프로그램이 무슨 뜻으로 한 말인지를 낱말 목록으로 정하지 않는다. 그래서 어느 언어에서나 똑같이 동작한다.
- **주장은 증거가 아니다.** verifier 는 스냅샷 두 개의 차이와 koda 가 직접 적은 도구 기록을 읽는다. 에이전트가 쓴 요약은 주장으로만 친다. 판정도 모델 호출이라 점검일 뿐 보증은 아니다.
- **결정은 사용자가 한다.** 파일을 바꾸기 전에, 그리고 보여 주기만 하는 것이 아닌 명령을 실행하기 전에 묻는다. 그 세션 동안 묻지 않게 허용할 수도 있다. `sudo` 나 `curl … | sh` 같은 명령은 `--yolo` 에서도 실행하지 않는다. 클론한 저장소에 딸려 온 MCP 서버, 주소, 키는 내용을 보고 허용한 뒤에만 쓴다. [안전 모델](docs/safety.ko.md)
- **잃어버리지 않는다.** 컨텍스트 창이 거의 차면 에이전트가 아직 필요한 것을 적어 두고, 가장 오래된 부분은 요약으로 바꾼다. 디스크의 대화는 그대로 남고, 에이전트는 앞의 어느 단계든 다시 찾아본다.
- **매일 쓰는 도구로 만든다.** 특정 벤치마크나 특정 모델만을 위한 규칙은 넣지 않는다.

## 구조

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-ko-dark.svg">
    <img src="docs/assets/architecture-ko-light.svg" alt="koda 아키텍처를 위에서 아래로 그린 그림. koda, koda chat, koda run 이 요청을 세션마다 하나뿐인 대화에 넣는다. 에이전트 루프는 모델에 응답을 요청하고 응답이 부른 도구를 실행한다. 응답이 도구를 부르지 않으면 검사 다섯이 결과를 본다. 빈 답, 다른 언어, 아직 도는 명령, 도구를 하나도 쓰지 않은 답, 그리고 스냅샷 두 개의 diff 와 koda 가 적은 도구 실행 기록과 앞선 요청들을 읽는 verifier 다. 처음으로 문제를 찾은 검사가 같은 대화에 지시를 돌려보낸다. 모든 도구 호출은 상한, 차단 게이트, 승인, 워크스페이스 샌드박스, 자격증명 가림을 거친다. 프롬프트는 뒤에만 덧붙고, 창이 거의 차면 메모, 줄인 도구 결과, 가장 오래된 부분의 요약으로 자리를 만든다. 대화와 스냅샷과 기억은 워크스페이스가 아니라 홈 폴더에 둔다" width="860">
  </picture>
</p>

루프는 모델에 답을 청하고, 답이 부른 도구를 실행한다. 도구를 부르지 않는 답이 나오면 결과를 검사한다. 프롬프트는 뒤에만 덧붙으므로 서버의 프롬프트 캐시가 유지된다.

| 부분 | 위치 | 하는 일 |
|---|---|---|
| 루프 | [`agent/loop.py`](src/koda/agent/loop.py) | 모델에 묻고, 도구를 실행하고, 결과를 검사한다 |
| 도구 호출 | [`agent/calls.py`](src/koda/agent/calls.py) | 모든 호출이 같은 길을 간다: 상한, 차단 게이트, 승인, 스냅샷, 도구, 출력 |
| Verifier | [`agent/verify.py`](src/koda/agent/verify.py) | 바꾼 것을 diff 와 기록으로 판정한다 |
| 컨텍스트 | [`agent/context.py`](src/koda/agent/context.py) | 창이 거의 차면 자리를 만든다 |
| 하위 에이전트 | [`agent/crew.py`](src/koda/agent/crew.py) | 일을 나눠 맡기고 보고를 모은다 |
| 세션 | [`transcript.py`](src/koda/transcript.py), [`checkpoint.py`](src/koda/checkpoint.py) | 대화를 보관하고, verifier 와 `/undo` 가 쓸 스냅샷을 뜬다 |
| 프롬프트와 문구 | [`prompts/`](src/koda/prompts), [`words/`](src/koda/words) | 모델이 읽는 글은 영어로, 사용자가 읽는 글은 한국어와 영어로 둔다 |
| 화면 | [`tui/`](src/koda/tui) | Textual 로 만든 터미널 화면 |

검사 하나하나, 판정 방식, 컨텍스트 창, koda 가 무엇을 어디에 두는지: [docs/architecture.ko.md](docs/architecture.ko.md).

## 이런 것도 한다

- **여러 세션을 동시에.** 하나가 뒤에서 일하는 동안 다른 세션을 쓴다. 사용자가 필요하면 알린다. [기능](docs/features.ko.md#tui-와-세션)
- **기억과 규칙.** 앞으로 지키라고 한 것은 다음 세션에도 남는다. `AGENTS.md` 나 `CLAUDE.md` 의 규칙과 `skills/` 의 스킬도 읽는다. [메모리](docs/features.ko.md#메모리)
- **웹 페이지.** 페이지를 그려 보고, 버튼을 눌러 보고, 스크립트 오류를 읽고, 두 화면을 비교한다. macOS 에서는 따로 설치할 것이 없다. [화면 증거](docs/visual.ko.md)
- **MCP 서버.** `koda mcp add` 로 모든 프로젝트나 이 프로젝트에 붙인다. [MCP](docs/features.ko.md#mcp)

## 문서

| 주제 | 문서 |
|---|---|
| 처음이라면 | [온보딩](docs/onboarding.md) · [설치](docs/install.ko.md) · [TUI 안내](docs/tui.md) |
| 동작 원리 | [기능](docs/features.ko.md) · [구조](docs/architecture.ko.md) · [안전 모델](docs/safety.ko.md) · [화면 증거](docs/visual.ko.md) |
| 설정 | [설정과 provider](docs/configuration.ko.md) · [provider 별 설정](docs/providers/README.md) · [MCP](docs/mcp/README.md) |
| 개발 | [개발](docs/development.ko.md) · [벤치마크](benchmarks/README.md) |

문서마다 무엇이 있는지: [docs/README.md](docs/README.md#한국어).

## 라이선스

MIT. [LICENSE](LICENSE) 를 본다.
