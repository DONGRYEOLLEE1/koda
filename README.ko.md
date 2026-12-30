<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img src="docs/assets/logo-light.svg" alt="koda" width="184">
  </picture>
</p>

<p align="center"><strong>코드 변경 내역과 도구 실행 기록으로 작업 결과를 검증하는 터미널 코딩 에이전트</strong></p>

<p align="center">
  <a href="#빠른-시작">빠른 시작</a> ·
  <a href="docs/README.md#한국어">문서</a> ·
  <a href="benchmarks/README.md#koda-061-on-30-tasks">벤치마크</a> ·
  <a href="README.md">English</a>
</p>

<p align="center">
  <img src="docs/assets/koda-demo.ko.gif" width="760" alt="koda가 월별 보고서에서 하루가 빠지는 원인을 찾고, 수정안을 보여 준 뒤 승인을 받아 테스트를 실행합니다.">
  <br><sub>12월 합계에서 31일 내역이 빠지는 버그를 고치는 모습입니다. Claude Sonnet 5.6으로 작업한 영상에서 대기 시간만 줄였습니다.</sub>
</p>

## 빠른 시작

macOS, Linux, WSL2에서 [uv](https://docs.astral.sh/uv/)와 Git으로 설치합니다. [다른 설치 방법](docs/install.ko.md)

```sh
uv tool install --python 3.13 "koda[tui,claude] @ git+https://github.com/DONGRYEOLLEE1/koda"
```

프로젝트 폴더에서 터미널을 열고, 아래에서 사용할 모델에 맞는 항목을 펼쳐 명령을 실행하세요.

<details>
<summary><strong>OpenAI</strong></summary>

```sh
export MODEL=gpt-6-luna
export OPENAI_API_KEY="your-api-key"
koda
```

</details>

<details>
<summary><strong>Anthropic</strong></summary>

```sh
export MODEL=claude-sonnet-5-6
export ANTHROPIC_API_KEY="your-api-key"
koda
```

</details>

<details>
<summary><strong>로컬 서버</strong> · llama.cpp 또는 vLLM</summary>

도구 호출을 지원하는 모델로 서버를 띄운 뒤 아래 주소를 서버에 맞게 바꿔 주세요.

```sh
export PRIMARY=local
export LOCAL_OPENAI_BASE_URL=http://localhost:8080/v1
koda
```

</details>

설정을 [`~/.koda/.env`](docs/configuration.ko.md#provider)에 저장하면 다음에도 그대로 쓸 수 있습니다. 대화 중에는 `/model`로 모델을 바꿀 수 있습니다.

## 첫 작업

> 이 프로젝트의 테스트를 찾아서 실행해 줘. 실패하는 테스트가 있으면 코드를 고치기 전에 원인부터 설명해 줘.

수정안을 diff로 검토하고, 실행할 명령을 직접 고칠 수 있습니다. 작업이 끝나면 koda가 변경 내역과 도구 실행 기록을 요청과 대조합니다. 빠뜨린 요구사항이 있으면 같은 대화에서 한 번 더 시도합니다.

- **이어서 작업하기** · 같은 폴더에서 `koda -c`를 실행하면 마지막 대화가 열립니다.
- **변경 되돌리기** · `/undo`를 입력하면 복원할 수 있는 파일을 먼저 보여 줍니다.
- **한 번만 물어보기** · 터미널에서 `koda run "이 프로젝트는 어디서 설정을 읽어?"`를 실행하세요.

## 모델과 벤치마크

koda의 성능을 개선할 때는 주로 `qwen4`, `muse-glimmer-1.5`, `gpt-6-luna`, `haiku-5.5`, `sonnet-5.6`을 사용했습니다. [0.6.1 버전의 30개 과제 평가](benchmarks/README.md#koda-061-on-30-tasks)는 Haiku와 Sonnet으로 진행했습니다. 자체 검증이 놓친 오류도 함께 기록했습니다.

[기능](docs/features.ko.md) · [안전 모델](docs/safety.ko.md) · [아키텍처](docs/architecture.ko.md) · [개발 가이드](docs/development.ko.md) · [MIT 라이선스](LICENSE)
