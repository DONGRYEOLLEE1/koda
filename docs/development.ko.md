# 개발

[English](development.md) · **한국어** · [README](../README.ko.md) 로 돌아가기

```sh
git clone https://github.com/DONGRYEOLLEE1/koda && cd koda
uv sync --extra tui --extra visual --extra claude            # extra 를 빼면 몇 개가 깨지고 TUI, 렌더, Claude 테스트는 건너뛴다
.venv/bin/python -m playwright install chromium               # 없으면 렌더 테스트(tests/test_screen_render.py)가 건너뛴다
uv run python -m pytest --ignore=tests/test_live_llm.py -q   # `uv run pytest` 는 스크립트를 못 찾을 때가 있다
```

- CI 워크플로는 `main` push 와 PR 마다 `ubuntu-latest` 의 Python 3.14(`.python-version`)로 이 가운데 빠른 테스트만 돌린다. `tests/slow.txt` 에 있는 것과 페이지 렌더는 자기 컴퓨터에서만 도니, 병합하기 전에 위 명령을 돌린다. `tests/test_live_llm.py` 는 실제 엔드포인트를 불러서 뺀다.
- `uv tool install --python 3.13 -e ".[tui]" --force` 로 설치하면 PATH 의 `koda` 가 작업 트리의 코드로 돈다.

에이전트의 동작을 바꾸거나 도구를 더하는 방법은 [architecture.ko.md 의 구성 요소](architecture.ko.md#구성-요소)(**프롬프트** 항목), 벤치마크 재현은 [benchmarks/README.md 의 Reproduce](../benchmarks/README.md#reproduce)(영문), 셸에 export 한 설정 변수를 테스트가 걷어내는 방식(격리), 로컬 Langfuse, 문제 해결은 [onboarding.md 11절](onboarding.md#11-개발-환경).
