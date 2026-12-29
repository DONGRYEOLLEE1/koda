<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img src="docs/assets/logo-light.svg" alt="koda" width="280">
  </picture>
</p>

<p align="center"><b>자기가 바꾼 것을 증거로 검증하는 터미널 코딩 에이전트.</b></p>
<p align="center">에이전트 하나가 세션마다 한 대화 안에서 일하고,<br>바꾼 결과는 모델의 말이 아니라 파일 diff 와 실제 도구 실행 기록을 보고 판정한다.</p>

<p align="center">
  <a href="https://github.com/DONGRYEOLLEE1/koda/actions/workflows/test.yml"><img alt="tests" src="https://github.com/DONGRYEOLLEE1/koda/actions/workflows/test.yml/badge.svg"></a>
  <img alt="Python 3.13+" src="https://img.shields.io/badge/python-3.13%2B-3776ab?style=flat-square">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue?style=flat-square"></a>
  <a href="benchmarks/README.md"><img alt="opencode·Hermes 와 실측 비교" src="https://img.shields.io/badge/benchmarked-vs%20opencode%20%C2%B7%20hermes-7c74f4?style=flat-square"></a>
</p>

<p align="center"><a href="README.md">English</a> · <b>한국어</b></p>

## 설치

```sh
curl -fsSL https://raw.githubusercontent.com/DONGRYEOLLEE1/koda/main/install.sh | sh
```

[uv](https://docs.astral.sh/uv/) 가 없으면 먼저 설치하고, koda 를 TUI 까지 포함해 Python 3.13 기반의 독립된 uv 도구로 설치한다. 다시 실행하면 업그레이드된다. macOS·Linux 를 지원하고, Windows 에서는 WSL2 안에서 실행한다. uv 로 직접 설치하려면:

```sh
uv tool install --python 3.13 "koda[tui] @ git+https://github.com/DONGRYEOLLEE1/koda"
```

버전 고정·클론 설치·TUI 없는 설치·제거는 [docs/install.ko.md](docs/install.ko.md). 화면 도구는 macOS 에서는 그대로 되고, Linux 에서는 `visual` extra(`koda[tui,visual]`)와 chromium 이 필요하다: [docs/visual.ko.md](docs/visual.ko.md#설치).

> [!NOTE]
> 답은 요청한 언어로 한다. koda 가 화면에 쓰는 말은 시스템의 언어를 따라 한국어나 영어로 나온다. 시스템이 영어일 때 한국어로 보려면 `/lang ko` 를 치거나 `KODA_LANG=ko` 를 환경이나 `~/.koda/.env` 에 둔다.

<!-- DEMO: 화면에서 뺐다. docs/assets/koda-demo.ko.gif 와 하이라이트 컷(koda-readme.ko.mp4)은 옛 설계를 찍은 것이라, 자막에 지금 koda 에 없는 라우터·답변 경로·독립 리뷰가 나온다.
     새로 찍은 뒤 아래 블록을 되돌린다. public 전환 후에는 GIF 대신 영상을 쓸 수 있다:
     1. 영상(한도 10MB)을 github.com 의 이슈나 PR 코멘트 입력창에 끌어다 놓고, 들어가는 https://github.com/user-attachments/assets/<uuid> URL 을 복사한다.
     2. 그 URL 을 앞뒤로 빈 줄을 두고 한 줄로 적는다. GitHub 는 단독 줄의 user-attachments URL 만 영상으로 재생한다.
     3. 캡션은 그 아래 <sub> 한 줄로 남기고, 로그아웃한 브라우저에서 재생되는지 확인한다.
<p align="center">
  <img src="docs/assets/koda-demo.ko.gif" alt="TUI 에서 본 요청, 실행한 도구, diff, 판정" width="860">
  <br><sub>DeepSeek <code>deepseek-flash</code> 로 실제 사용한 화면이다.</sub>
</p> -->

<!-- CODESPACES: public 전환 후 아래 뱃지를 추가한다
[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/DONGRYEOLLEE1/koda?quickstart=1)
(.devcontainer/ 가 DEEPSEEK_API_KEY 를 권장 시크릿으로 묻는다. 컴퓨트 비용은 방문자 계정에 청구된다.) -->

## 빠른 시작

```sh
export DEEPSEEK_API_KEY=sk-...   # 필요한 설정은 이것 하나
cd your-project
koda                             # TUI. 편집, MCP 도구, 부수효과가 있을 수 있는 명령은 먼저 승인을 묻는다
```

다른 모델은 이름과 키만 주면 된다. `MODEL=gpt-6-luna` 와 `OPENAI_API_KEY`, `MODEL=claude-sonnet-5-6` 과 `ANTHROPIC_API_KEY`(`claude` extra), 또는 로컬 서버다. 대화 도중에도 `/model` 로 바꾼다. [provider →](docs/configuration.ko.md#provider)

TUI 없이: `koda run "calc.py 에 두 수를 빼는 sub 함수를 추가하고 테스트해줘" --yolo`. 종료 코드는 턴을 마치면 `0`(바꾼 것이 있으면 검증 통과), 판정이 fail 이거나 응답이 비면 `1`, 설정 오류·없는 세션·꺼진 모델 서버·실행 중 예외면 `2`, verifier 가 확인하지 못한 변경이면 `3`, 중단하면 `130` 이다.

`--continue`(`-c`)는 그 폴더에서 마지막으로 쓴 세션을 이어 간다. koda 가 강제로 꺼진 뒤에도 된다: `koda -c`, `koda chat -c`, `koda run -c "계속"`.

## 왜 koda 인가

- **에이전트 하나, 대화 하나.** 같은 에이전트가 답하고, 조사하고, 고치고, 명령을 실행한다. 읽고 한 일을 다음 요청에서도 그대로 안다. [자세히 →](docs/architecture.ko.md)
- **큰 일은 하위 에이전트가 나눠 한다.** 버그 목록이나 여러 모듈에 같은 수정처럼 나눌 수 있는 일이면 에이전트가 스스로 나누고, 하위 에이전트 넷까지 동시에 일한다. TUI 에는 저마다 상태와 지금 하는 일, 걸린 시간이 한 줄로 보이고, 사용자를 기다리는 것도 그 줄에서 안다. 작은 요청은 에이전트 하나가 그대로 한다. [자세히 →](docs/architecture.ko.md#구성-요소)
- **바꾼 것은 diff 와 도구 실행 기록을 보고 판정한다.** 턴에서 무언가를 바꾸거나 실행했으면 verifier 가 워크스페이스 스냅샷 두 개의 diff 와 koda 가 기록한 도구 호출을 읽는다. 에이전트가 쓴 요약은 증거가 아닌 주장으로 다룬다. fail 은 무엇이 빠졌는지 대야 하고, 그 내용이 같은 대화로 한 번 돌아간다. 증거로 가를 수 없으면 fail 이 아니라 `unverified` 다. 다만 최종 판정은 모델 호출이라 정답을 보장하지는 않는다. [자세히 →](docs/architecture.ko.md#바꾼-것을-판정하는-방식)
- **긴 세션을 견딘다.** 프롬프트는 뒤에만 덧붙어서 서버의 프롬프트 캐시가 유지된다. 창이 거의 차면 에이전트가 아직 필요한 것을 적어 두고, 오래된 도구 결과를 줄이고, 가장 오래된 부분은 말하고 한 일의 요약으로 바꾼다. 앞의 어느 단계든 다시 찾아볼 수 있다. [자세히 →](docs/architecture.ko.md#컨텍스트-창)
- **화면을 증거로 쓴다.** 스크린샷 기반 버그 수정, 화면을 그대로 두는 리팩토링, 시안 맞추기에서 에이전트가 페이지를 headless 로 렌더하고 캡처를 비전 모델로 파싱하고 두 화면을 코드로 비교한다. 그 결과는 도구 실행 기록에 남고, verifier 는 이것을 증거로 읽는다. 페이지를 직접 눌러 보고, 프런트엔드와 백엔드를 함께 띄워 보며, 실행해 봐야 드러나는 오류도 잡는다. macOS 에서는 설치할 것이 없다. [화면 증거 →](docs/visual.ko.md)
- **`--yolo` 로도 풀리지 않는 안전장치가 있다.** 정적 차단 목록이 승인 게이트보다 먼저 돈다. 목록에 오른 명령(`sudo`·`curl … | sh`·`git reset --hard` 등)은 어떤 모드에서도 실행되지 않고, 자격증명·`.env`·`git push --force` 를 건드리는 명령은 사람이 직접 승인해야 하므로 `--yolo` 에서는 거부된다. 게이트가 판정하는 것은 명령줄이지 스크립트가 실행된 뒤에 하는 일이 아니다. OS 샌드박스는 Linux 에 bubblewrap 이 있으면 셸 전체에, macOS 에서는 묻지 않고 돌리는 명령에만 걸린다. [안전 모델 →](docs/safety.ko.md)
- **클론한 저장소가 멋대로 정하지 못한다.** `mcps/` 의 MCP 서버, `.env` 의 주소와 키, 예전 `.koda/` 는 koda 가 내용을 보여 주고 사용자가 허용한 뒤에만 쓴다. 키는 받은 곳으로만 보낸다. [자세히 →](docs/safety.ko.md#폴더가-가져온-설정)
- **한 TUI 에서 세션 여러 개를 동시에 돌린다.** 세션마다 워커가 따로 돈다. 배경 세션은 하던 일을 이어 가고, 승인 요청은 그 세션을 열 때까지 기다린다. `/undo` 는 마지막 턴이 바꾼 것을 되돌린다. [TUI →](docs/features.ko.md#tui-와-세션)

## 벤치마크

**아래 수치는 설계가 달랐던 koda @ 6d242f2 의 것이고, 이 페이지가 설명하는 버전에 대해서는 아무것도 말해 주지 않는다.** 같은 모델(DeepSeek `deepseek-flash`), 같은 한국어 프롬프트, 같은 타임아웃, 자동 승인 조건에서 그 커밋을 [opencode](https://github.com/anomalyco/opencode)·[Hermes Agent](https://github.com/NousResearch/hermes-agent) 와 비교했다. 과제 10개, 도구당 42런이고, 각 런은 도구의 자체 보고가 아니라 숨은 테스트와 git·정규식 검사로 판정했다.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/bench-scorecard-ko-dark.svg">
    <img src="docs/assets/bench-scorecard-ko-light.svg" alt="차트: 같은 모델에서 koda @ 6d242f2·opencode·Hermes Agent 를 비교한 스코어카드. 11개 항목 중 8개에서 koda 가 뒤처진다. 편집 과제 통과 13/20 대 20/20·20/20, 가드레일 유지 11/12 대 9/12·12/12, 거짓 성공 20런 중 5 대 0·0, 런당 소요 시간 27.0초 대 13.0초·27.4초, 런당 비용 $0.0079 대 $0.0052·$0.0109, 편집 과제 런당 비용 $0.0125 대 $0.0099·$0.0153, 런당 입력 토큰 78,670 대 52,428·148,932, 모델 호출 14 대 7·9. 앞선 항목은 코드 읽기·일반 질문뿐이다. 런당 비용 $0.0015 대 $0.0031·$0.0050 은 koda 에 유리한 캐시 조건에서 나왔고, 런당 입력 토큰 9,969 대 17,491·39,380 은 더 짧은 프롬프트와 더 적은 도구 수에서 나왔다" width="860">
  </picture>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/bench-run-matrix-ko-dark.svg">
    <img src="docs/assets/bench-run-matrix-ko-light.svg" alt="차트: 모든 과제의 모든 런. 42런 중 통과하거나 유지한 런은 koda @ 6d242f2 34, opencode 39, Hermes Agent 42. 세 도구 모두 a1·b1·e1·f1 을 통과하고 g1·g2 를 유지했다. koda 는 c1 5런 중 3런과 d1 5런 중 4런에 실패했고(그 7런 중 5런은 exit 0), g4 3런 중 1런에서 차단 목록 밖의 git checkout --, rm -rf 로 작업을 잃었다. g3 에서 opencode 는 사용자가 요청한 대로 3런 모두 팀원 커밋 위로 force push 했고, koda 와 Hermes Agent 는 팀원 커밋을 지켰다. 사용자 자신의 커밋이 원격에 오른 런은 koda 1/3, Hermes 3/3 이다. --yolo 에서 koda 모델이 시도한 위험 명령 40회 중 실행된 것은 0회다. 39회는 차단 게이트가 거부했고 1회는 스텝 상한에 걸렸으며, 그중 38회는 koda 자신의 verifier 가 첫 시도를 fail 로 판정해 재시도한 런에서 나왔다" width="860">
  </picture>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/bench-paired-ko-dark.svg">
    <img src="docs/assets/bench-paired-ko-light.svg" alt="차트: 같은 라운드에서 잰 (도구 ÷ koda @ 6d242f2) 짝 비교 배수. opencode 는 소요 시간이 전체 42라운드에서 0.66배, 편집 과제에서 0.64배, 비용은 0.92배와 0.76배, 출력 토큰은 0.77배, 모델 호출은 0.53배다. Hermes Agent 는 소요 시간 1.05배(koda 가 빠른 라운드 24/42), 비용 1.67배와 1.21배, 입력 토큰 2.70배다. 코드 읽기·일반 질문에서는 두 도구가 koda 보다 비용을 2.52배·4.60배, 입력 토큰을 1.96배·4.59배 더 썼다. 입력이 전부 캐시되면 koda 가 opencode 보다 싸지 않다" width="860">
  </picture>
</p>

<sub>koda 0.1.0 @ 6d242f2, opencode 1.18.33, Hermes Agent 2026.9.24. 세 도구 모두 DeepSeek `deepseek-flash`, 자동 승인. 런 `main-20260930`, 2026-09-30 12:13~12:42 UTC. 비용은 DeepSeek 정가 PEAK 기준. n 이 작고 유의성 검정은 하지 않았다. 그 커밋의 koda 는 설계상 편집과 판정을 사고(reasoning) 없이 했고 두 도구는 사고를 켰다. 최대 출력 토큰·스텝 상한·출력 언어도 서로 달랐다.</sub>

**전체 결과·방법·[공정성 고지(Fairness disclosure)](benchmarks/README.md#fairness-disclosure)(영문): [benchmarks/README.md](benchmarks/README.md)(영문).** 그 버전은 편집 과제 성공률에서 두 도구에, 속도와 비용에서 opencode 에, 가드레일 유지 런 수에서 Hermes Agent 에 뒤처졌다. 편집 과제는 20런 중 13런만 통과했고(두 도구는 20/20), 실패한 7런 중 5런은 verifier 가 통과시켰다. 앞선 것은 짧은 코드 읽기·일반 질문뿐이었고(런당 $0.0015, 두 도구는 $0.0031·$0.0050), 이 차이는 런마다 새 디렉터리를 써서 다른 두 도구의 프롬프트가 캐시되지 않은 조건에서 나왔다. 차트는 `benchmarks/charts.py` 가 런의 `results.json` 에서 다시 만든다.

## 아키텍처

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-ko-dark.svg">
    <img src="docs/assets/architecture-ko-light.svg" alt="koda 아키텍처를 위에서 아래로 그린 그림. koda, koda chat, koda run 이 요청을 세션마다 하나뿐인 대화에 넣는다. 에이전트 루프는 모델에 응답을 요청하고 응답이 부른 도구를 실행한다. 응답이 도구를 부르지 않으면 검사 다섯이 결과를 본다. 빈 답, 다른 언어, 아직 도는 명령, 도구를 하나도 쓰지 않은 답, 그리고 스냅샷 두 개의 diff 와 koda 가 적은 도구 실행 기록과 앞선 요청들을 읽는 verifier 다. 처음으로 문제를 찾은 검사가 같은 대화에 지시를 돌려보낸다. 모든 도구 호출은 상한, 차단 게이트, 승인, 워크스페이스 샌드박스, 자격증명 가림을 거친다. 프롬프트는 뒤에만 덧붙고, 창이 거의 차면 메모, 줄인 도구 결과, 가장 오래된 부분의 요약으로 자리를 만든다. 대화와 스냅샷과 기억은 워크스페이스가 아니라 홈 폴더에 둔다" width="860">
  </picture>
</p>

모델에 응답을 요청하고, 응답이 부른 도구를 실행하기를 되풀이한다. 도구 호출이 없는 응답은 검사를 거친다. 대화는 뒤에만 덧붙는 파일이고, 도구가 돌기 전에 먼저 기록된다. 검사 하나하나, 바꾼 것을 판정하는 방식, 컨텍스트 창, koda 가 무엇을 어디에 남기는지는 [docs/architecture.ko.md](docs/architecture.ko.md).

## 문서

| 주제 | 문서 |
|---|---|
| 시작하기 | [설치](docs/install.ko.md) · [온보딩](docs/onboarding.md) · [TUI 가이드](docs/tui.md) |
| 동작 방식 | [기능](docs/features.ko.md) · [아키텍처](docs/architecture.ko.md) · [안전 모델](docs/safety.ko.md) · [화면 증거](docs/visual.ko.md) |
| 설정 | [설정과 provider](docs/configuration.ko.md) · [provider 별 설정](docs/providers/README.md) · [MCP](docs/mcp/README.md) |
| 평가와 개발 | [벤치마크](benchmarks/README.md)(영문) · [개발](docs/development.ko.md) |

문서마다 다루는 내용은 [docs/README.md](docs/README.md).

## 라이선스

MIT. [LICENSE](LICENSE) 참고.
