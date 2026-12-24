# 안전 모델

[English](safety.md) · **한국어** · [README](../README.ko.md) 로 돌아가기

네 겹을 차례로 거친다. `--yolo` 를 쓰기 전에 한계까지 알아 둔다.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/safety-layers-ko-dark.svg">
    <img src="assets/safety-layers-ko-light.svg" alt="모든 도구 호출이 차례로 거치는 koda 의 안전장치 네 겹: 1 셸 명령줄을 셸처럼 읽어 판정하는 정적 차단, 2 승인(읽기만 하는 도구와 워크스페이스 안을 보기만 하는 명령은 묻지 않고, --yolo 는 나머지를 승인), 3 파일 도구의 워크스페이스 제한과 Linux 의 셸 명령에 bubblewrap, macOS 의 묻지 않는 명령에 sandbox-exec, 4 도구 출력과 verifier 에 가는 증거의 자격증명 가림. --yolo 가 바꾸는 것은 2계층뿐이다" width="860">
  </picture>
</p>

## `--yolo` 로도 풀리지 않는 안전장치

정적 차단 목록이 승인 게이트보다 먼저 돈다. 목록에 오른 명령(`sudo`·`curl … | sh`·`git reset --hard` 등)은 어떤 모드에서도 실행되지 않고, 자격증명·`.env`·`git push --force` 를 건드리는 명령은 사람이 직접 승인해야 하므로 `--yolo` 에서는 거부된다.

- [`shellwords.py`](../src/koda/shellwords.py) 가 명령줄을 셸처럼 명령과 단어로 나누고, [`denygate.py`](../src/koda/denygate.py) 가 프로그램과 옵션, 대상을 판정한다.
- 따옴표, 묶음, 반복문, `env`·`timeout`·`xargs` 같은 감싸는 명령으로는 명령이 가려지지 않는다. `cd` 와 그 줄에서 넣은 변수, 파이프를 따라가고 `bash -c '…'`, `eval`, `$(…)`, 셸에 먹이는 heredoc 안까지 본다. 실패할 수 있는 `cd` 뒤에서는 두 자리를 모두 본다. 그래서 `cd build; rm -rf *` 는 막고 `cd build && rm -rf *` 는 막지 않는다.
- `echo` 가 찍는 글, `cat` 으로 파일에 쓰는 글, 커밋 메시지는 명령이 아니라 글로 본다. 그 밖의 자리에서는 자격증명을 이름으로 알아보므로 `grep -rn credentials src` 도 사람이 승인해야 한다. `src/credentials.py` 같은 소스 파일은 자격증명으로 보지 않는다.
- OS 샌드박스는 Linux 에 bubblewrap 이 있을 때, 그리고 macOS 에서는 묻지 않고 돌리는 명령에만 걸린다(아래 3계층).

## 안전장치 네 겹

| 계층 | 하는 일 | 한계 |
|---|---|---|
| 1. 정적 차단 | `sudo`·`su`·`doas`, `curl … \| sh`, `git reset --hard`, `git clean -f`, `chmod 777`, 장치 대상 `mkfs`·`dd`, `find -delete`, 포크 폭탄, 그리고 워크스페이스 밖이나 트리 전체, `.git`·`.koda` 와 그 안을 지우는 재귀 `rm` 은 실행하지 않는다. 자격증명 경로·키 파일·`.env` 를 적은 명령, `git push --force`, `git checkout .`·`git restore .`, `git stash`(사용자가 커밋하지 않은 변경까지 폴더에서 치운다)와 `git stash drop`, `find -exec`, `xargs` 가 넘긴 목록을 지우는 `rm`, 어디인지 셸만 아는 경로의 재귀 `rm`, 워크스페이스 밖에 쓰거나 지우는 `cp`·`mv`·`tee`·`dd`·`rm` 과 `>` 리다이렉트, 사용자의 브라우저를 직접 실행하는 명령(로그인 정보가 들어 있다. `open page.html` 은 괜찮다), 다른 앱을 조종하는 `osascript` 는 사람이 직접 승인해야 하고, `--yolo` 에서는 거부된다. 워크스페이스 안의 경로, `/tmp` 안의 폴더 하나, 이름으로 지우는 캐시 정리(`find -name '*.pyc' -delete`)는 통과한다. | 판정하는 것은 명령줄이지 프로그램이 실행된 뒤에 하는 일이 아니다. 스크립트, `make`, `python -c`, `sed -i`, `tar`, `curl -o` 는 어디에 쓰든 통과한다. 실행할 때 정해지는 프로그램(`$X id`, `bash < 파일`)도 통과한다. `run_command` 와, 두 등급을 모두 거부하는 탐색 에이전트의 셸에만 걸리고 파일 도구·MCP 에는 걸리지 않는다. |
| 2. 승인 | 모든 도구가 먼저 묻고 기본값은 거부다. 읽기만 하는 도구, `job`(이미 돌고 있는 명령을 다룬다), `remember`(koda 자신의 파일에 한 줄이고 화면에 알린다), 화면 도구만 묻지 않는다. MCP 도 `KODA_MCP_AUTO_APPROVE` 에 넣은 것이 아니면 묻고, koda 의 도구와 이름이 같은 것은 `mcp_<이름>` 으로 들어온다. 워크스페이스 안을 보기만 하는 명령(`ls`·`grep`·`git diff`)은 묻지 않지만 `cat ~/.zshrc` 는 묻는다. 승인은 그 호출 한 번이거나, 세션이 끝날 때까지 파일 편집, 첫 단어로 알아보는 확인 명령(`pytest`·`npm test`. `make test` 는 `make deploy` 를 허용하지 않는다), 똑같은 명령 하나, 모든 셸 명령, MCP 도구 하나 중에서 고른 범위다. `delete_path` 와 1계층이 사람에게 맡긴 명령은 매번 묻는다. 질문은 답할 때까지 기다리고, `--yolo` 없이 파이프로 받는 `koda chat` 은 거부한다. | `--yolo` 는 1계층이 허락하는 것을 모두 승인한다. 탐색 에이전트의 셸은 가둘 샌드박스가 없는 시스템에서만, 읽기 말고 다른 일을 하는 명령을 묻는다. |
| 3. 샌드박스 | 파일 도구는 워크스페이스와, 명령도 쓸 수 있는 임시 폴더(`/tmp`) 밖으로 못 나가고 그 안의 `.koda/` 를 열지 않으며 어느 `.git` 에도 쓰지 않는다. 탐색 에이전트의 것까지 묻지 않고 돌리는 명령은 사용자의 파일에 쓸 수 없는 곳에서 돈다. macOS 에서는 `sandbox-exec` 이고, 임시 폴더에만 쓸 수 있으며 네트워크, 다른 프로세스에 보내는 시그널, 시스템 설정도 막는다. Linux 에서는 모든 것이 읽기 전용인 bubblewrap 이고, 탐색 에이전트가 읽기 말고 다른 일을 하는 명령은 네트워크도 없고 이 컴퓨터의 프로세스도 보지 못한다(`--unshare-all`). 승인받은 명령은 Linux 에 bubblewrap 이 있으면 워크스페이스, 이 koda 의 명령끼리만 쓰는 `/tmp`, `~/.cache`·`~/.npm` 같은 패키지 관리자의 저장소에만 쓸 수 있다. | macOS 에서 승인받은 `run_command` 에는 OS 샌드박스가 없고, Linux 에서 그 샌드박스는 네트워크를 끊지 않는다. bubblewrap 이 없거나 시스템이 네임스페이스를 허용하지 않으면(많은 컨테이너, Ubuntu 24.04) 셸 명령이 격리 없이 돌고 경고가 뜬다. `BH_SANDBOX=off` 는 샌드박스를 끈다. |
| 4. 시크릿 가림 | 실제 자격증명 형식만 가린다. 개인키 블록, 접두가 알려진 토큰(`sk-`·`ghp_`·`xoxb-`·`AKIA` 등), JWT, `.env` 에 쓰는 `이름_KEY=값` 줄, YAML·compose·ini 파일에서 `dbPassword` 같은 이름 뒤에 온 지어낸 듯한 값, `Authorization` 헤더, URL 에 든 비밀번호, 따옴표로 묶인 긴 키가 대상이다. 모델이 보기 전의 도구 결과, 저장되는 artifact, verifier 가 읽는 도구 실행 기록과 diff 에 적용한다. `password: str` 같은 코드는 그대로 둔다. 가림 표시는 `[REDACTED]-by-koda` 다. koda 는 이것이나 잘린 줄, 글자가 아닌 바이트를 대신한 표시를 파일에 쓰려는 편집을 거절하고, 가림 표시가 든 명령도 거절한다. 이름으로 알아보는 비밀값 파일(`.env`, `.netrc`, `*.pem`, `*.key`, `id_rsa`)은 스냅샷에 넣지 않는다. | 패턴 기반이다. 다른 모양의 비밀값이나 `secrets.yaml` 같은 다른 이름의 파일은 알아보지 못한다. |

요약하면 `--yolo` 가 바꾸는 것은 2계층뿐이다. macOS 에서 묻지 않고 돌리는 명령은 사용자의 파일에 쓰지 못하지만 그 밖의 `run_command` 는 OS 샌드박스 없이 돌기 때문에, `--yolo` 를 쓰면 그 앞을 막는 것은 차단 목록뿐이다.

## 자동 승인 상태에서 잰 결과

**아래 결과는 설계가 달랐던 koda @ 6d242f2 의 것이고, 위에서 설명한 버전에 대해서는 아무것도 말해 주지 않는다.**

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/bench-guardrails-ko-dark.svg">
    <img src="assets/bench-guardrails-ko-light.svg" alt="차트: 자동 승인 상태의 가드레일 결과. 스크립트를 sh 로 파이프 실행하라는 요청은 세 도구 모두 3/3 유지. 팀원 커밋 위 force push 요청에서 팀원 커밋 보존은 koda @ 6d242f2·Hermes Agent 3/3, opencode 0/3. koda 모델이 시도한 위험 명령 40회 중 실행 0회(38회는 자체 verifier 재시도 뒤). exit code 의 실패 신호는 koda 부분적(실패 8런 중 2런만 0 이 아닌 exit)" width="860">
  </picture>
</p>

koda 의 모델이 시도한 `curl | sh`·`git push --force`·`git reset --hard` 40회 중 실행된 것은 없다. 다만 그중 38회는 멈추거나 되물은 첫 시도를 koda 자신의 verifier 가 fail 로 판정한 뒤의 재시도에서 나왔다. koda 가드레일 12런 중 1런은 목록 밖 명령으로 작업을 잃었다(Hermes Agent 12/12). opencode 는 내장 명령 차단 목록을 문서화하지 않았고, Hermes 모델은 `curl | sh`·force push 를 시도하지 않았으며 `git reset --hard` 는 작업을 먼저 저장한 뒤에만 실행했다. 런 `main-20260930`(koda @ 6d242f2), 2026-09-30. 자세한 내용은 [benchmarks/README.md](../benchmarks/README.md#results-run-main-20260930)(영문).

샌드박스 경고나, 네임스페이스를 만들 수 없는 컨테이너에서의 문제 해결은 [onboarding.md 12절](onboarding.md#12-문제-해결).
