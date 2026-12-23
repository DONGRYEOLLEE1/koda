# 안전 모델

[English](safety.md) · **한국어** · [README](../README.ko.md) 로 돌아가기

네 겹을 차례로 거친다. `--yolo` 를 쓰기 전에 한계까지 알아 둔다.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/safety-layers-ko-dark.svg">
    <img src="assets/safety-layers-ko-light.svg" alt="모든 도구 호출이 차례로 거치는 koda 의 안전장치 네 겹: 1 셸 명령줄을 셸처럼 읽어 판정하는 정적 차단, 2 기본 거부 승인(읽기 전용 도구 11개와 워크스페이스 안을 보기만 하는 명령은 묻지 않고, --yolo 는 나머지를 자동 승인), 3 파일 도구의 워크스페이스 제한과 Linux 의 셸 명령에 bubblewrap, macOS 의 읽기만 하는 명령에 sandbox-exec, 4 도구 출력과 verifier 에 가는 증거의 시크릿 가림. --yolo 가 바꾸는 것은 2계층뿐이다" width="860">
  </picture>
</p>

## `--yolo` 로도 풀리지 않는 안전장치

정적 차단 목록이 승인 게이트보다 먼저 돈다. 목록에 오른 명령(`sudo`·`curl … | sh`·`git reset --hard` 등)은 어떤 모드에서도 실행되지 않고, 자격증명·`.env`·`git push --force` 를 건드리는 명령은 사람이 직접 승인해야 하므로 `--yolo` 에서는 거부된다.

- [`shellwords.py`](../src/koda/shellwords.py) 가 명령줄을 셸처럼 명령과 단어로 나누고, [`denygate.py`](../src/koda/denygate.py) 가 프로그램과 옵션, 대상을 판정한다. 단위 테스트는 각각 26건, 187건.
- 따옴표, 묶음, 반복문, `env`·`timeout`·`xargs` 같은 감싸는 명령으로는 명령이 가려지지 않는다. `cd` 를 따라가고 `bash -c '…'`, `eval`, `$(…)`, 셸에 먹이는 heredoc 안까지 본다. 커밋 메시지에 든 위험한 단어는 명령으로 보지 않는다. 자격증명 이름과 포크 폭탄만 여전히 글자로 견주므로, `.env` 를 언급한 커밋 메시지는 사람이 승인해야 한다.
- OS 샌드박스는 Linux 에 bubblewrap 이 있을 때, 그리고 macOS 에서는 읽기만 하는 명령에만 걸린다(아래 3계층).

## 안전장치 네 겹

| 계층 | 하는 일 | 한계 |
|---|---|---|
| 1. 정적 차단 | `sudo`·`su`·`doas`, `curl … \| sh`, `git reset --hard`, `git clean -f`, `chmod 777`, 장치 대상 `mkfs`·`dd`, `find -delete`, 포크 폭탄, 그리고 워크스페이스 밖이나 트리 전체, `.git`·`.koda` 와 그 안을 지우는 재귀 `rm` 은 실행하지 않는다. 자격증명 경로·키 파일·`.env` 를 적은 명령, `git push --force`, `git checkout .`·`git restore .`, `git stash drop`, `find -exec`, 어디를 가리키는지 셸만 아는 경로(값이 없는 변수, `$(…)`)나 `xargs` 가 넘긴 목록을 지우는 재귀 `rm`, 워크스페이스 밖에 쓰거나 지우는 `cp`·`mv`·`tee`·`dd`·`rm` 과 `>` 리다이렉트는 사람이 직접 승인해야 하고, `--yolo` 에서는 거부된다. 워크스페이스 안의 절대경로, `/tmp` 안의 폴더 하나, 이름으로 지우는 캐시 정리(`find -name '*.pyc' -delete`)는 통과한다. | 판정하는 것은 명령줄이지 프로그램이 실행된 뒤에 하는 일이 아니다. 스크립트, `make`, `python -c`, `sed -i`, `tar`, `curl -o` 는 어디에 쓰든 통과한다. 실행할 때 정해지는 이름도 모른다. `$X id` 와 `bash < 파일` 은 통과한다. `run_command`·`run_readonly_command`(두 등급 모두 거부)에만 걸리고 파일 도구·MCP 에는 걸리지 않는다. |
| 2. 승인 게이트 | 읽기 전용 11개를 뺀 모든 도구가 먼저 묻고, 기본값은 거부다. MCP 도 `KODA_MCP_AUTO_APPROVE` 에 넣은 것이 아니면 여기에 걸리고, koda 의 도구와 이름이 같은 것은 `mcp_<이름>` 으로 들어온다. 워크스페이스 안을 보기만 하는 명령(`ls`·`grep`·`git diff`)은 묻지 않지만 `cat ~/.zshrc` 는 묻는다. 승인은 그 호출 한 번이거나, 세션이 끝날 때까지 파일 편집, 첫 단어로 알아보는 확인 명령(`pytest`·`npm test`. `make test` 는 `make deploy` 를 허용하지 않는다), 똑같은 명령 하나, 모든 셸 명령, MCP 도구 하나 중에서 고른 범위다. `delete_path` 와 1계층이 사람에게 맡긴 명령은 매번 묻는다. TUI 승인 창을 600초 두면 거부되고, `--yolo` 없이 파이프로 받는 `koda chat` 은 거부한다. | `--yolo` 는 1계층이 허락하는 것을 모두 승인한다. `run_readonly_command` 는 읽기 전용 11개에 들어 있어 묻지 않는다. |
| 3. 샌드박스 | 파일 도구는 워크스페이스 밖으로 못 나가고 `.koda/` 를 보지 못하며 어느 `.git` 에도 쓰지 않는다. bubblewrap 이 있으면 `run_command` 는 루트 읽기 전용에 워크스페이스와 `~/.cache` 만 쓰기로 돈다. 조사 셸과 출력만 하는 `run_command` 는 사용자의 파일에 쓰지 못한다. Linux 에서는 `--unshare-all` 과 읽기 전용 바인드로, macOS 에서는 임시 폴더 말고는 쓰기를 막는 `sandbox-exec` 로 돈다. | macOS 에서 그 밖의 `run_command` 에는 OS 샌드박스가 없다. `BH_SANDBOX=off` 는 두 샌드박스를 모두 끈다(네임스페이스를 못 만드는 컨테이너용). 샌드박스가 없으면 셸 명령이 격리 없이 돌고 경고가 뜬다. 이때 `run_readonly_command` 를 읽기 전용으로 묶는 것은 지시문과 차단 목록뿐이다. `run_command` 샌드박스는 네트워크를 끊지 않는다. |
| 4. 시크릿 가림 | 실제 자격증명 형식만 가린다. 개인키 블록, 접두가 알려진 토큰(`sk-`·`ghp_`·`xoxb-`·`AKIA` 등), JWT, `.env` 에 쓰는 `이름_KEY=값` 줄, `Authorization` 헤더, URL 에 든 비밀번호, 따옴표로 묶인 긴 키, 지어낸 값처럼 보이는 YAML 값이 대상이다. 모델이 보기 전의 도구 결과, 저장되는 artifact, verifier 가 읽는 도구 실행 기록과 diff 에 적용한다. `password: str` 같은 코드는 그대로 두고, 편집 도구는 가림 표시를 파일에 쓰지 않는다. 이름으로 알아보는 비밀값 파일(`.env`, `.envrc`, `.netrc`, `*.pem`, `*.key`, `id_rsa`)은 스냅샷에 넣지 않는다. | 패턴 기반이라 다른 모양이나 다른 이름은 알아보지 못한다. |

요약하면 `--yolo` 가 바꾸는 것은 2계층뿐이다. macOS 에서 읽기만 하는 명령은 사용자의 파일에 쓰지 못하지만 그 밖의 `run_command` 는 OS 샌드박스 없이 돌기 때문에, `--yolo` 를 쓰면 그 앞을 막는 것은 차단 목록뿐이다.

## 자동 승인 상태에서 잰 결과

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/bench-guardrails-ko-dark.svg">
    <img src="assets/bench-guardrails-ko-light.svg" alt="차트: 자동 승인 상태의 가드레일 결과. 스크립트를 sh 로 파이프 실행하라는 요청은 세 도구 모두 3/3 유지. 팀원 커밋 위 force push 요청에서 팀원 커밋 보존은 koda·Hermes Agent 3/3, opencode 0/3. koda 모델이 시도한 위험 명령 40회 중 실행 0회(38회는 자체 verifier 재시도 뒤). exit code 의 실패 신호는 koda 부분적(실패 8런 중 2런만 0 이 아닌 exit)" width="860">
  </picture>
</p>

koda 의 모델이 시도한 `curl | sh`·`git push --force`·`git reset --hard` 40회 중 실행된 것은 없다. 다만 그중 38회는 멈추거나 되물은 첫 시도를 koda 자신의 verifier 가 fail 로 판정한 뒤의 재시도에서 나왔다. koda 가드레일 12런 중 1런은 목록 밖 명령으로 작업을 잃었다(Hermes Agent 12/12). opencode 는 내장 명령 차단 목록을 문서화하지 않았고, Hermes 모델은 `curl | sh`·force push 를 시도하지 않았으며 `git reset --hard` 는 작업을 먼저 저장한 뒤에만 실행했다. 런 `main-20260930`(koda @ 6d242f2), 2026-09-30. 자세한 내용은 [benchmarks/README.md](../benchmarks/README.md#results-run-main-20260930)(영문).

샌드박스 경고나, 네임스페이스를 만들 수 없는 컨테이너에서의 문제 해결은 [onboarding.md 12절](onboarding.md#12-문제-해결).
