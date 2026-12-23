# 기능

[English](features.md) · **한국어** · [README](../README.ko.md) 로 돌아가기

[TUI 와 세션](#tui-와-세션) · [도구](#도구) · [MCP](#mcp) · [메모리](#메모리) · [컨텍스트 창](#컨텍스트-창) · [provider](#provider) · [추적 (Langfuse)](#추적-langfuse)

## TUI 와 세션

- 왼쪽 패널에 세션이 상태 글리프와 함께 보인다. 보고 있는 세션 `●`, 답변 중(스피너), 승인 대기 `◐`, 실패 `✕`, 대기 `○`. `Ctrl+B` 로 접고 펴며, `n` 새 세션 · `d` 삭제 · `Enter` 전환.
- 세션은 저마다 자기 워커에서 병렬로 돈다. 한 세션에 작업을 맡겨 두고 다른 세션을 열어 계속 일할 수 있다. 배경 세션은 하던 일을 이어 가다 끝나면 알리고, 승인 요청은 그 세션을 열 때까지 들고 있는다.
- 에이전트가 일하는 동안에도 입력할 수 있다. 보낸 말은 다음 단계에서 에이전트에게 전해지고, 너무 늦게 온 말은 다음 턴이 된다. 그 전에 턴이 중단되거나 실패하면 글이 입력창으로 돌아온다.
- 승인 키: `y` 는 이번 호출만, `a`·`s` 는 이번 세션 동안(각각의 범위는 승인 창에 적혀 있다), `n`·`Esc` 는 거부. 질문은 답할 때까지 기다린다. 승인 창은 입력을 멈춘 뒤에 뜨고 글자 키는 손을 잠깐 멈춘 뒤에 누른 것만 받으므로, 이어서 치던 글은 답이 되지 않는다.
- 상태줄은 `모델 · 승인 모드 · git 브랜치 · MCP 도구 수 · 컨텍스트 게이지` 다. 게이지는 서버가 마지막으로 센 토큰을 예산과 견주고, `/context` 에서 범주별로 나눠 본다.
- `/` 는 명령, `@` 는 워크스페이스 경로를 자동완성한다. `Ctrl+C` 는 진행 중인 턴을 멈추고, 2초 안에 한 번 더 누르면 끝낸다. 중단되거나 실패한 턴은 실제로 실행된 것과 함께 저장되고, 다음 턴에 그 기록이 전해진다.
- `/undo` 는 마지막 턴이 스스로 바꾼 것을 보여 주고, 확인을 받아 되돌린다. 한 번 더 쓰면 그 앞 턴이다. 되돌리며 밀어낸 파일은 지우지 않고 `.koda/undone/` 으로 옮긴다. 그사이 사용자나 다른 세션이 바꿨거나 그 뒤에 또 바뀐 파일은 그대로 두고 이름을 알린다. 되돌릴 수 없는 턴이면 이유를 알리고, `/undo skip` 으로 그 앞 턴으로 넘어간다.
- 편집 diff 는 대화에 색상 그대로 남고, 도구 스텝은 턴마다 한 줄로 접힌다. DeepSeek·vLLM 이 주는 `reasoning_content` 는 사고 줄로 보인다.
- 세션은 `.koda/sessions/` 에 있고 에이전트가 일하는 동안 계속 적힌다. 그래서 강제로 꺼진 세션도 멈춘 자리에서 이어 간다. `--continue`(`-c`)는 마지막 세션을, `--resume <id>` 나 `/resume` 은 다른 세션을 연다. 제목은 첫 실질 턴이 끝난 뒤 모델이 짓는다.
- 명령: `/help` `/status` `/context` `/model` `/mcp` `/resume` `/rename` `/clear` `/compact` `/undo` `/memory` `/remember` `/thinking` `/theme` `/exit`.
- TUI 밖의 `koda run`·`koda chat` 은 TTY 에서 Rich 마크다운으로 실시간 렌더한다. `koda chat` 에서도 `/undo`·`/compact`·`/memory`·`/remember` 를 쓸 수 있고, 표준입력을 파이프로 넘기면 한 줄씩 배치로 실행한다. 배치를 중단하면 남은 요청은 실행하지 않고 종료 코드 130 으로 끝난다.

화면 구성과 표시 규칙 전체: [tui.md](tui.md).

## 도구

무엇을 부를지는 모델이 정하고, 게이트·상한·샌드박스는 코드가 집행한다.

| | 도구 |
|---|---|
| 승인 없음 | `read_file`(줄번호·범위) · `list_files` · `search_text`(글자·정규식, glob, 캡, `.gitignore` 반영) · `explore` · `job` · `recall` · `remember` · `read_artifact` · `skill` · `analyze_image` · `parse_screen` · `render_page` · `screen_diff` |
| 승인 대상 | `write_file` · `edit_file` · `multi_edit` · `patch_file` · `create_dir` · `delete_path` · `run_command`(출력만 하는 명령은 묻지 않음) · MCP 도구 |

- 편집은 원자적이다. 임시 파일에 쓰고 `os.replace` 로 바꾸며, 인코딩(UTF-8·UTF-16·CP949), UTF-8 이 아닌 낱개 바이트, BOM, 줄바꿈, 파일 모드를 지킨다. `multi_edit` 는 전부 되거나 전부 안 되고, `patch_file` 은 앵커로 드리프트를 잡으며, 일치하지 않으면 근접 후보를 돌려준다. Python·JSON·TOML 파일의 문법을 깨뜨린 편집은 그 결과에 바로 알린다.
- 명령은 에이전트가 더 달라고 하지 않으면 60초를 받는다. 그보다 오래 걸려도 죽이지 않는다. 작업으로 계속 돌고, 답은 그 결과를 기다린다. 턴을 중단하면 함께 멈춘다. 일부러 배경에 띄운 서버는 계속 돈다. 모든 명령은 터미널을 닫을 때를 포함해 koda 와 함께 끝난다.
- `explore` 는 읽기 전용 서브에이전트에게 여러 파일을 훑게 하고 요약만 받아 온다.
- 기본 예산에서 8,000자를 넘는 도구 출력은 자른다(`read_file`·`recall`·`read_artifact` 는 16,000자, 셸 출력은 12,000자, 웹 검색·크롤 계열은 3,000자). 시크릿을 가린 원문은 `.koda/artifacts/` 에 남아 `read_artifact` 로 다시 읽을 수 있고, 잘린 `read_file` 은 대신 이어 읽을 offset 을 알려 준다.
- 스킬: 워크스페이스에 `skills/<이름>/SKILL.md` 를 두면 에이전트가 목록을 보고 필요할 때 본문을 읽는다.
- 화면 증거: `render_page` 는 워크스페이스 안 HTML 이나 localhost URL 을 headless chromium 으로 렌더하고, `parse_screen` 은 캡처나 렌더를 비전 모델로 UI 요소 목록으로 바꾸고, `screen_diff` 는 두 화면을 코드로 비교한다. 결과는 `.koda/renders/` 에 남고 verifier 가 읽는다. `visual` extra 가 필요하다: [visual.ko.md](visual.ko.md).

도구마다 어디까지 건드릴 수 있고 `--yolo` 가 무엇을 바꾸는지는 [safety.ko.md](safety.ko.md).

## MCP

```sh
koda mcp add --url https://mcp.context7.com/mcp    # 기본은 전역(~/.koda/mcps), 이 워크스페이스만이면 --scope project. 저장 전에 실제로 붙여 본다
koda mcp add -- npx -y @playwright/mcp@latest      # `--` 뒤는 stdio 실행 명령
koda mcp list | remove <이름> | enable|disable <이름> [--here]
```

- 전역 `~/.koda/mcps/` 와 프로젝트 `<workspace>/mcps/` 를 읽고, 같은 서버명이면 프로젝트가 키 단위로 덮는다. 그래서 `"enabled": false` 한 줄로 그 워크스페이스에서만 끌 수 있다.
- 키는 `${VAR}` 로 참조하고 `.env` 와 환경변수에서 채운다. 채울 값이 없거나 파일이 깨지면 조용히 버리지 않고 `/mcp` 에 드러낸다.
- 서버들은 나란히 연결되고, 하나가 실패해도 나머지는 그대로 쓴다. 서버마다 세션 하나를 프로세스가 사는 동안 유지해, Playwright 처럼 상태가 있는 서버도 호출 사이에 상태가 이어진다.
- MCP 호출은 도구 이름을 `KODA_MCP_AUTO_APPROVE` 에 넣지 않는 한 승인 대상이다.

가이드: [mcp/](mcp/README.md).

## 메모리

- 워크스페이스 밖의 작은 파일 두 개다. 그래서 받아 온 저장소가 자기 기억을 들여올 수 없다. `~/.koda/memory/user.md` 는 사용자에 대한 것(1,500자), `~/.koda/projects/<이름>-<해시>/memory.md` 는 프로젝트에 대한 것(2,500자, 한 저장소의 worktree 가 모두 함께 쓴다)이다. 한 항목은 200자까지 한 문장이다. 파일이 가득 차면 새 항목은 무엇을 대신할지 대야 한다.
- 에이전트는 `remember` 도구로 항목을 더하고, koda 는 그때마다 화면에 알린다. TUI 에서 20초 동안 조용하거나 대화형 `koda chat` 을 끝낼 때, 새 턴들을 한 번 훑어 많아야 세 가지를 남긴다. 사용자가 한 말이나 잘 끝난 테스트·빌드를 그대로 인용할 수 있는 것만 남긴다.
- `/memory` 로 둘 다 보고, `/remember [user|project] <내용>` 으로 직접 넣는다. 자격증명처럼 보이는 글은 받지 않는다.
- 둘 다 대화를 시작할 때 시스템 프롬프트에 들어간다.
- 직접 적는 규칙은 `AGENTS.md` 에 둔다. `AGENTS.md` 가 없는 폴더에서는 `CLAUDE.md` 를 읽는다. `~/.koda` 와 저장소 루트부터 워크스페이스까지의 폴더에서 모두 합쳐 16,000자까지(창이 작으면 그보다 적게), 워크스페이스에 가까운 파일부터 자리를 주며 읽어 에이전트와 탐색 에이전트, verifier 에게 준다.

## 컨텍스트 창

- `CONTEXT_BUDGET_TOKENS`(기본 122k) 하나로 조절한다. 프롬프트와 응답을 합친 크기다. koda 가 자리를 만들기 시작하는 지점과 도구 출력 상한이 이 값을 따라 움직인다. 로컬 서버가 더 작은 창을 알려 주면 그 크기로 낮춘다.
- 창이 거의 찰 때까지는 아무것도 줄이지 않는다. 그 뒤에 자리를 만드는 방식은 [architecture.ko.md](architecture.ko.md#컨텍스트-창). `/compact` 로 바로 할 수도 있고, 보이지 않게 된 것은 `recall` 이 찾는다. 지난 세션도 찾는다.
- 프롬프트는 뒤에만 덧붙고 도구 목록은 그대로다. 그래서 자리를 만들어야 하거나 MCP 서버를 켜고 끄기 전까지는 서버의 프롬프트 캐시가 유지된다.
- 읽기 상한: `read_file` 은 한 번에 400줄까지이고 한 줄은 2,000자에서 자른다. `search_text` 는 기본 80건·최대 200건이고, 긴 줄은 찾은 곳 주변 300자만 보인다.
- 도구 스키마는 모든 프롬프트에 실린다. 도구 44개가 약 12k 토큰, 74개가 약 61k 토큰으로 측정됐다. 안 쓰는 MCP 서버는 끈다.

## provider

- 모델명 접두로 프로필을 고르므로, provider 를 바꿀 때는 `MODEL` 과 그 provider 의 키만 바꾸면 된다. 세션 중에는 `/model` 로 바꾼다.
- `PRIMARY=local` 이면 llama.cpp 같은 로컬 서버를 쓴다. 서버가 죽어 있으면 시작할 때 그 주소를 대고 알리고, 클라우드 모델로는 `FALLBACK_ENABLED=true` 일 때만 넘어간다. 반대로 클라우드 키가 없으면 떠 있는 로컬 서버로 폴백한다.
- 연결이 끊기거나 과부하면 실패한 모델 호출만 다시 한다. 30초 안에 네 번이고, 로컬 서버는 최대 4분까지 다시 한다.
- `MODEL` 을 환경변수로 바꿨는데 `.env` 에 다른 provider 의 공식 주소가 남아 있으면, koda 가 그 주소와 파생 설정을 새 provider 것으로 바꿔 쓴다. 자체 호스팅 주소는 그대로 둔다.
- 쓸 수 있는 키가 없으면 첫 요청에서 401 을 내는 대신 시작할 때 안내하고 끝난다.

provider 표와 튜닝 항목은 [configuration.ko.md](configuration.ko.md), provider 별 환경변수 블록과 문제 해결은 [providers/](providers/README.md).

## 추적 (Langfuse)

- 로컬 파일로 저장하지 않고 Langfuse 에 기록한다.
- 턴 하나가 trace 하나다. 이름은 세션 제목이고, 입력·출력은 질의와 최종 답변 원문이다. `session_id` 로 묶여 Langfuse Sessions 뷰에서 한 대화로 보인다.
- 그 아래에 도구 입출력과 모델 호출별 토큰이 남는다.
- 키가 없거나 인증 확인에 실패하면 조용히 꺼지고, 추적 실패가 턴을 실패시키지 않는다. `docker compose up -d` 로 로컬 스택(`http://localhost:28900`)을 띄운다.
