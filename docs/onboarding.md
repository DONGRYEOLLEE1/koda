# 온보딩 가이드

설치부터 첫 작업, 설정, 개발 환경까지 순서대로 따라가면 된다. 각 절 끝의 링크는 더 깊은 참고 문서다.

## 1. koda 한눈에

koda 는 워크스페이스(작업 디렉터리) 안에서 파일을 읽고 고치고 명령을 실행하는 코딩 에이전트다. 에이전트는 하나이고 세션마다 한 대화 안에서 일하므로, 앞에서 읽고 한 일을 다음 요청에서도 그대로 안다.

```
요청 → 에이전트 ⇄ 도구       답하고, 조사하고, 고치고, 실행한다
          │
          ▼ 도구 호출이 없는 답
         검사                 비었나? 다른 언어인가? 아직 도는 명령이 있나? 한 일이 없나? 증거가 맞나?
          │                   문제가 있으면 같은 대화로 돌려보낸다
          ▼
          답
```

무언가를 바꾸거나 실행한 턴은 마지막에 verifier 가 판정한다. 턴 시작 대비 변경분(diff)과 실제 도구 실행 기록을 증거로 `pass`·`fail`·`unverified`(증거로 가를 수 없음) 중 하나를 고르고, `fail` 이면 빠진 점을 적어 한 번 돌려보낸다. 에이전트의 "했다" 는 주장은 증거로 치지 않는다. 읽기만 한 턴에는 판정이 없다. 더 자세한 설명은 [아키텍처](architecture.ko.md) 에 있다.

## 2. 준비물

- Python 3.13 이상, [uv](https://docs.astral.sh/uv/)
- 모델 서비스 하나와 그 키. 기본은 DeepSeek(`deepseek-flash`)이고, OpenAI·Anthropic·로컬 llama.cpp·자체 호스팅 서버도 쓸 수 있다
- (선택) Docker. langfuse 추적 스택에 쓴다
- (선택, Linux) bubblewrap. 셸 명령을 OS 수준으로 격리한다. macOS 에는 없어서 묻지 않고 돌리는 명령만 `sandbox-exec` 로 막고, 나머지 셸 명령에는 정적 차단 목록과 승인만 적용된다

## 3. 설치

쓰기만 할 거라면 설치 스크립트 한 줄이면 된다. uv 가 없으면 먼저 설치하고, koda 를 TUI 까지 포함해 Python 3.13 기반의 독립된 uv 도구로 설치한다. 다시 실행하면 업그레이드된다.

```bash
curl -fsSL https://raw.githubusercontent.com/DONGRYEOLLEE1/koda/main/install.sh | sh
# 버전 고정: … | sh -s -- --ref <태그·브랜치·커밋>    셸 설정 파일을 건드리지 않기: --no-modify-path    제거: --uninstall
```

저장소를 받아 직접 설치하는 방식은 둘이다. **코드를 고칠 생각이 있으면 개발용으로 설치한다.**

```bash
git clone https://github.com/DONGRYEOLLEE1/koda && cd koda

uv tool install --python 3.13 ".[tui]"        # 사용자용: 소스를 복사해 설치한다
uv tool install --python 3.13 -e ".[tui]"     # 개발용: 소스 디렉터리를 가리킨다 (editable)
```

`--python 3.13` 은 빼지 않는다. `uv tool install` 은 `requires-python` 도, 저장소의 `.python-version` 도 보고 인터프리터를 고르지 않아서, uv 의 기본 인터프리터가 3.12 이하면 설치가 실패한다(설치 스크립트는 이 옵션을 알아서 붙인다).

| | 사용자용 | 개발용 (`-e`) |
|---|---|---|
| 설치 형태 | site-packages 로 복사 | 소스 디렉터리를 가리키는 링크 |
| 코드 수정 반영 | 재설치해야 반영된다 | 다음 실행부터 반영된다 |
| 다른 워크스페이스에서 실행하면 | 설치 시점의 코드가 돈다 | 저장소의 현재 코드가 돈다 |

어느 쪽이든 `koda` 명령을 어디서나 쓸 수 있다. 이미 설치된 것을 다른 방식으로 바꿀 때는 `--force` 를 붙인다.

개발용으로 설치했어도 다음 경우에는 재설치해야 한다.

- `pyproject.toml` 의 의존성을 추가하거나 버전을 바꿨을 때
- `[project.scripts]` 진입점이나 extra 구성을 바꿨을 때

지금 어떤 코드가 도는지는 이렇게 확인한다.

```bash
"$(uv tool dir)/koda/bin/python" -c "import koda; print(koda.__file__)"
# …/site-packages/koda/__init__.py   → 사용자용 (복사본)
# …/koda/src/koda/__init__.py        → 개발용 (저장소)
```

TUI 없이 자동화 경로만 쓸 거라면 extra 를 빼고 `uv tool install --python 3.13 .` 로 설치해도 된다. 그러면 `koda`(TUI)는 설치 안내만 내고 끝나고, `koda run`·`koda chat` 은 그대로 쓴다.

## 4. 첫 실행

```bash
export DEEPSEEK_API_KEY=sk-...    # 기본 모델의 키. 설정은 이것뿐이다
cd my-project
koda                               # TUI 진입 (= koda tui)
```

쓸 수 있는 키가 없으면 첫 요청에서 401 을 내는 대신, 시작할 때 무엇을 넘겨야 하는지 안내하고 끝난다.

승인 모드는 두 가지다.

- `koda`: 파일 쓰기·삭제·명령 실행·MCP 도구를 쓰기 전에 승인을 묻는다. `ls`·`grep`·`git diff` 처럼 워크스페이스 안을 보기만 하는 명령은 묻지 않고, 승인할 때 이번 세션 동안 허용할 수도 있다(7절)
- `koda --yolo`: 자동으로 승인한다. 그래도 재앙적 명령(`sudo`·`rm -rf /`·`curl … | sh`·`git reset --hard` 등)은 막히고, 자격증명·`.env` 접근이나 `git push --force` 처럼 사람이 확인해야 하는 명령은 실행되지 않는다

처음 해 볼 만한 요청이다.

```
» 이 프로젝트 구조 파악해줘
» README 에서 설치 방법만 요약해줘
» calc.py 에 두 수를 빼는 sub 함수를 추가하고 테스트해줘
```

## 5. 설정이 읽히는 순서

설정은 세 곳에서 읽고, 위에 있는 것이 이긴다. 비워 둔 값은 주지 않은 것으로 본다.

1. 셸 환경변수
2. 현재 디렉터리의 `.env`(`koda trust` 로 허용한 폴더만)
3. `~/.koda/.env` (모든 워크스페이스에 공통으로 깔린다)

키처럼 어디서나 쓰는 값은 `~/.koda/.env` 에 두고, 프로젝트마다 다른 값만 그 디렉터리의 `.env` 에 둔다. 전체 항목은 저장소의 [`.env.example`](../.env.example) 에 있다.

주소를 주지 않으면 koda 는 모델명으로 provider 를 정하고, API 형태처럼 그곳에 맞는 것을 스스로 채운다. 그래서 provider 를 바꿀 때는 `MODEL` 과 그 provider 의 키만 바꾸면 된다.

| `MODEL` 접두 | provider | 키 |
|---|---|---|
| `deepseek-*` (기본 `deepseek-flash`) | DeepSeek | `DEEPSEEK_API_KEY` |
| `gpt-*` · `o1` · `o3` · `o4` · `chatgpt-*` | OpenAI | `OPENAI_API_KEY` |
| `claude-*` | Anthropic (`claude` extra 필요) | `ANTHROPIC_API_KEY` |
| 그 밖의 이름 | 자체 호스팅, 프록시 | `OPENAI_BASE_URL` 을 함께 준다. `OPENAI_API_KEY` 는 그곳의 키가 된다 |

로컬 llama.cpp 를 주로 쓰려면 `PRIMARY=local` 로 바꾼다. 로컬 서버가 꺼져 있으면 koda 가 시작할 때 알린다. 스스로 API 로 넘어가지는 않는다. provider 별 환경변수 블록과 문제 해결은 [providers/](providers/README.md) 에 있다.

> **남아 있는 변수를 조심한다.** 환경변수가 파일을 이기므로, 다른 provider 를 쓰던 셸에 `OPENAI_BASE_URL`·`REASONING_EFFORT`·`STRUCTURED_METHOD` 가 남아 있으면 `.env` 를 아무리 고쳐도 반영되지 않고 401·404 가 난다. `OPENAI_BASE_URL` 이 있으면 모델명이 무엇이든 그리로 간다. 먼저 이렇게 확인한다.
>
> ```bash
> env | grep -E '^(MODEL|PRIMARY|OPENAI_|DEEPSEEK_|ANTHROPIC_|LOCAL_|REASONING_|THINKING_|EXTRA_|STRUCTURED_)'
> ```

## 6. 쓰는 방법 세 가지

| 명령 | 용도 |
|---|---|
| `koda` (= `koda tui`) | 사람이 쓰는 기본 화면. 세션 여러 개를 동시에 돌린다 |
| `koda run "작업"` | 요청 하나를 실행하고 끝난다. 스크립트·자동화용이다 |
| `koda chat` | 줄 단위 REPL. 표준입력을 파이프로 넘기면 한 줄씩 배치로 실행한다 |
| `koda trust` | 폴더가 koda 에 정해 둔 것(`mcps/`, `.env`, 예전 `.koda`)을 보고 허용하거나 거둔다. `--yes` 는 묻지 않는다 |

| 옵션 | 뜻 |
|---|---|
| `--workspace <경로>` | 작업할 디렉터리 (기본: 현재 디렉터리) |
| `--yolo` | 위험 도구 자동 승인 |
| `--no-mcp` | 외부 MCP 를 건너뛰어 빠르게 뜬다 |
| `--trust` | 폴더가 정해 둔 `mcps/` 와 `.env` 를 이번 실행에만 허용한다 |
| `--mcps-dir <경로>` | 프로젝트 MCP 설정 폴더 (기본: `<workspace>/mcps`) |
| `-c`, `--continue` | 이 폴더에서 마지막으로 쓴 세션을 이어서 연다. 강제로 꺼진 세션도 된다 |
| `--resume <세션ID>` | 저장된 세션을 이어서 연다 |
| `--version` | 설치된 버전 |

`koda run` 의 종료 코드로 결과를 가를 수 있다. 턴을 마치면 0(바꾼 것이 있으면 검증 통과), 판정이 fail 이거나 최종 응답이 비면 1, 설정 오류·없는 세션·꺼진 모델 서버·예외면 2, verifier 가 확인하지 못한 변경이면 3, 중단하면 130 이다. 파이프로 넘긴 `koda chat` 은 도중에 끊긴 요청에서 멈추고 2(사용자가 중단했으면 130)로 끝난다. 끝까지 돌면 가장 나쁜 결과를 따른다. 판정이 fail 이거나 응답이 비면 1, 확인하지 못한 변경이면 3, 그 밖에는 0 이다.

```bash
koda run "calc.py 에 sub 함수를 추가해줘" --workspace . --yolo
koda run --continue "테스트도 추가해줘" --yolo      # 같은 세션에서 이어서
```

## 7. TUI 기본 조작

| 키 | 동작 |
|---|---|
| `Enter` | 보내기. 에이전트가 일하는 중이면 다음 단계에서 전해진다 |
| `Ctrl+J` | 줄바꿈 (터미널이 지원하면 `Alt+Enter`·`Shift+Enter` 도 된다) |
| `/` | 슬래시 명령 후보. 이어서 치는 글자로 좁혀진다 |
| `@` | 워크스페이스 파일·폴더 후보 |
| `PgUp` · `PgDn` · `Home` · `End` | 대화를 넘겨 보기. `Home`·`End` 는 입력창이 비어 있을 때 |
| `Tab` | 답할 카드로, 그 위의 접힌 줄로 올라가기. `Enter` 로 펼치고 `Esc` 로 돌아온다 |
| `Ctrl+B` | 세션 목록으로 가기. `Enter` 열기 · `n` 새 세션 · `d` 삭제 · `Esc` 입력창으로 · 다시 `Ctrl+B` 접기 |
| `Ctrl+P` | 명령 찾기 |
| `Ctrl+O` | 에이전트가 만든 가장 최근 이미지를 대화 옆 창에 크게 보기 (Ghostty·kitty) |
| `Ctrl+C` | 답변 중이면 그 턴을 중단한다. 2초 안에 한 번 더 누르면 끝낸다 |
| `Ctrl+Q` | 끝낸다. 진행 중인 턴이 있으면 알리고, 2초 안에 한 번 더 누르면 멈추고 끝낸다 |
| 승인 카드의 `↑↓` · 번호 | 입력창 위에 뜬 카드에서 답을 고르고 `Enter`. 고르는 대신 할 말을 적어 보내면 실행하지 않고 그 말을 에이전트에게 전한다. `Esc` 는 바로 거부한다. 되돌리기·삭제를 묻거나 에이전트가 물어볼 때도 같은 카드다 |

| 명령 | 동작 |
|---|---|
| `/help` | 명령 목록 |
| `/status` | 세션·모델·환경 |
| `/context` | 컨텍스트 예산을 범주별(시스템 프롬프트·도구·MCP·스킬·메모리·대화)로 나눠 본다 |
| `/model` | 세션 중 모델 전환 |
| `/mcp` | MCP 서버 상태·도구 목록, 추가·삭제·재연결 |
| `/resume` · `/rename <이름>` · `/clear` | 세션 열기 · 이름 바꾸기 · 새 세션 |
| `/compact` | 마지막 답만 남기고 앞부분을 요약으로 바꿔 자리를 만든다 |
| `/undo` | 마지막 턴에서 편집 도구가 바꾼 파일을 확인을 받아 되돌린다. 명령이나 다른 곳에서 바뀐 파일은 따로 묻는다. 한 번 더 쓰면 그 앞 턴이다. 되돌릴 수 없는 턴은 `/undo skip` 으로 건너뛴다 (`koda chat` 에도 있다) |
| `/remember [user\|project] <내용>` · `/memory` | 메모리에 넣기 · 보기 |
| `/thinking [show\|hide]` · `/theme [이름]` | 사고 줄 표시 전환 · 테마 전환 |
| `/exit` | 끝내기 |

화면 구성과 표시 규칙의 전체 설명은 [TUI 가이드](tui.md) 에 있다.

## 8. koda 가 만드는 파일

koda 의 파일은 홈 디렉터리의 `~/.koda/` 에 있다. 워크스페이스마다 `projects/` 아래에 폴더가 하나씩 생기고, 이름 뒤의 해시는 폴더의 전체 경로로 만든다.

```
~/.koda/
  ├─ .env                     공통 설정과 키
  ├─ AGENTS.md                모든 워크스페이스에 적용할 규칙 (직접 만든다)
  ├─ mcps/                    전역 MCP 서버 (koda mcp add 의 기본 저장 위치)
  ├─ memory/user.md           사용자에 대한 기억. 모든 프로젝트가 함께 쓴다
  ├─ logs/error.log           koda 가 오류로 멈췄을 때의 자세한 기록. 화면에는 한 줄만 나온다. 마지막 것만 남고 키는 가린다
  └─ projects/<이름>-<해시>/   워크스페이스마다 하나
       ├─ sessions/<id>.jsonl   대화. 일어나는 대로 한 줄씩 덧붙는다. 강제로 꺼져도 여기서 이어 간다
       ├─ sessions/<id>.json    제목과 턴마다의 요청·답·판정. 세션 목록과 화면이 쓴다
       ├─ agents/<세션>/         하위 에이전트마다의 대화
       ├─ artifacts/<세션>/      잘린 도구 출력의 원문. 에이전트가 read_artifact 로 다시 읽는다
       ├─ checkpoints/          턴이 바꾸기 전과 뒤의 스냅샷(koda 전용 git 저장소). 검증과 /undo 가 쓰고 일주일 동안 남긴다. 비밀값 파일은 넣지 않는다
       ├─ undone/               /undo 가 밀어낸 파일. 60일 동안 남긴다
       ├─ logs/mcp.log          stdio MCP 서버의 stderr
       └─ memory.md             프로젝트에 대한 기억. 한 저장소의 worktree 가 모두 함께 쓴다
```

워크스페이스 안에 두지 않는 까닭은 셋이다. `grep -r` 이 대화를 에이전트에게 다시 읽어 주고, `git clean` 이 지워 버리고, 받아 온 저장소가 자기 기억을 들여올 수 있기 때문이다. 화면 도구가 만든 렌더와 비교 결과만 워크스페이스의 `.koda/renders/` 에 남고, koda 가 `.koda/` 에 `.gitignore` 를 두어 git 에 잡히지 않게 한다. 도는 명령의 출력은 임시 폴더에 있다가 koda 와 함께 사라진다.

예전 koda 가 워크스페이스의 `.koda/sessions/` 에 남긴 세션은 허용하면 이 폴더로 옮긴다. 프로젝트를 지웠으면 `~/.koda/projects/` 에서 그 폴더도 지워도 된다.

`~/.koda/` 가 없고 예전 위치 `~/.config/koda/` 만 있으면 koda 가 한 번 그 이름으로 옮긴다.

## 9. 안전 모델

네 겹으로 막는다. 계층마다의 한계까지는 [안전 모델](safety.ko.md) 에 있다.

1. **정적 차단.** 명령줄을 셸처럼 읽고 판정한다. `sudo`, 원격 스크립트 파이프 실행, 워크스페이스 밖이나 트리 전체·`.git` 을 지우는 `rm -rf`, `git reset --hard`·`git clean -f`, 디스크 파괴 명령은 어떤 모드에서도 실행되지 않는다. 자격증명(`.ssh`·`.aws`·키 파일)과 `.env` 를 적은 명령, `git push --force`, `git checkout .`, `xargs rm`, 워크스페이스 밖에 쓰거나 지우는 `cp`·`mv`·`rm` 과 `>` 등은 사람이 직접 승인해야 한다. `--yolo` 의 자동 승인으로는 실행되지 않는다. 스크립트나 `make` 가 실행된 뒤에 하는 일은 판정하지 못한다
2. **승인.** 바꿀 수 있는 도구(쓰기·삭제·명령 실행·MCP)는 먼저 묻고, 기본값이 거부다. 워크스페이스 안을 보기만 하는 명령은 묻지 않고, 승인할 때 파일 편집이나 `pytest` 같은 명령을 이번 세션 동안 허용할 수 있다. 1번에서 사람이 승인해야 하는 명령은 매번 묻는다
3. **샌드박스.** 파일 도구는 워크스페이스와 임시 폴더(`/tmp`) 밖으로 나가지 못한다. 묻지 않고 돌리는 명령은 사용자의 파일에 쓸 수 없는 곳에서 돈다(Linux 는 bubblewrap, macOS 는 네트워크까지 막는 `sandbox-exec`). 승인받은 명령은 Linux 에 bubblewrap 이 있을 때만 격리되고, macOS 에서는 격리 없이 돈다
4. **시크릿 가림.** 모든 도구 출력과 verifier 가 읽는 diff 에서 API 키·토큰·개인키처럼 실제 자격증명 형식인 것을 `[REDACTED]-by-koda` 로 바꾼다

탐색 에이전트(`explore`)의 셸은 승인 없이 돈다. 대신 1번의 두 등급을 모두 차단하고, 읽기 말고 다른 일을 하는 명령은 쓰기와 네트워크가 막힌 곳에서 돌린다. 그런 샌드박스가 없는 시스템이면 그 명령을 먼저 묻는다. 사용자의 `PATH`·`HOME`·언어·시간대만 넘겨받고, `PATH` 에서 워크스페이스 안의 폴더는 뺀다.

## 10. 확장하기

- **MCP.** 웹 검색·최신 문서 조회 같은 외부 도구를 붙인다. `koda mcp add <이름> --url …` 한 줄이면 된다. → [mcp/](mcp/README.md)
- **프로젝트 규칙.** 저장소 루트나 워크스페이스에 `AGENTS.md`(없으면 `CLAUDE.md`)를 두면 에이전트와 verifier 가 요청과 함께 지킨다
- **스킬.** `<workspace>/skills/<이름>/SKILL.md` 를 두면 에이전트가 목록을 보고 필요할 때 본문을 읽는다
- **메모리.** 에이전트가 계속 지킬 규칙이나 다시 알아내기 어려운 사실을 적어 두고, 조용할 때 새 턴들을 한 번 더 훑는다. 적을 때마다 화면에 알린다. 직접 넣으려면 `/remember [user|project] <내용>` (범위를 빼면 project)
- **에이전트.** 하는 일은 `src/koda/prompts/koda.md` 에 적혀 있다. 도구는 `src/koda/tools/` 에 두고 `make_all_tools` 에 넣는다
- **provider.** [providers/ 의 "새 provider 추가"](providers/README.md#새-provider-추가)

스킬 파일은 머리말에 `name`·`description` 을 적는다. 에이전트는 이 설명을 보고 스킬을 쓸지 정한다.

```markdown
---
name: release-notes
description: 커밋 로그를 읽어 사용자용 릴리스 노트를 쓴다
---

1. git log 로 지난 태그 이후 커밋을 모은다
2. …
```

## 11. 개발 환경

```bash
uv sync --extra tui                            # .venv 구성. --extra tui 를 빼면 textual 이 지워진다
uv tool install --python 3.13 -e ".[tui]" --force   # 어디서나 저장소 코드로 도는 koda
uv run python -m pytest --ignore=tests/test_live_llm.py -q
```

- `uv run pytest` 는 콘솔 스크립트를 찾지 못해 `Failed to spawn: pytest` 를 내는 경우가 있다. `python -m pytest` 로 부른다
- `tests/test_live_llm.py` 는 실제 LLM 엔드포인트를 호출하므로 평소에는 뺀다
- 테스트는 셸에 export 된 koda 설정 변수(`MODEL`·`PRIMARY`·`OPENAI_*`·`LOCAL_*` 등)를 자동으로 걷어낸다(`tests/conftest.py`). 셸 상태와 무관하게 같은 결과가 나와야 하기 때문이다
- `main` push 와 PR 마다 `.github/workflows/test.yml` 이 빠른 테스트만 돌린다. `tests/slow.txt` 에 있는 것과 페이지 렌더는 자기 컴퓨터에서만 도니, 병합하기 전에 [development.ko.md](development.ko.md) 의 명령으로 모두 돌린다

추적이 필요하면 langfuse 를 띄운다.

```bash
docker compose up -d        # 웹 UI: http://localhost:28900
```

`.env` 에 `LANGFUSE_HOST=http://localhost:28900` 과 `LANGFUSE_PUBLIC_KEY`·`LANGFUSE_SECRET_KEY` 를 넣으면 턴마다 trace 가 남는다. 턴 하나가 trace 하나이고, 같은 세션의 턴은 langfuse Sessions 뷰에서 한 대화로 묶인다. 하나라도 없으면 추적하지 않는다.

## 12. 문제 해결

| 증상 | 원인 → 조치 |
|---|---|
| 코드를 고쳤는데 `koda` 에 반영되지 않는다 | `-e` 없이 설치해 복사본이 돈다 → `uv tool install --python 3.13 -e ".[tui]" --force` (3절) |
| `.env` 를 고쳤는데 값이 바뀌지 않는다 | 셸에 export 된 같은 이름의 변수가 이긴다 → 5절의 `env \| grep` 으로 찾아 `unset` |
| 시작하자마자 "API 키가 없습니다" 로 끝난다 | 쓸 수 있는 엔드포인트가 없다 → `DEEPSEEK_API_KEY`, 또는 `MODEL` 과 그 provider 의 키 |
| 401 · 404 | 다른 provider 의 `OPENAI_BASE_URL` 이 남아 있다 → 5절의 `env \| grep` 과 `.env` 에서 찾아 지운다. 그 밖은 [providers/](providers/README.md) 의 해당 provider 문제 해결 표 |
| `textual 미설치` 로 끝난다 | TUI extra 없이 설치했다 → `uv tool install --python 3.13 ".[tui]" --force` |
| `uv run pytest` → `Failed to spawn: pytest` | `uv run python -m pytest` 로 부른다 |
| 테스트가 `No module named 'textual'` | `uv sync` 가 extra 를 지웠다 → `uv sync --extra tui` |
| `로컬 모델 서버가 응답하지 않습니다` | 서버가 꺼졌거나 주소가 다르다 → 서버를 켜거나 `LOCAL_OPENAI_BASE_URL` 을 고친다. 클라우드 모델을 쓰려면 `PRIMARY` 를 지운다 |
| `서버의 컨텍스트 창이 …토큰뿐이라` 알림 | 로컬 서버의 창이 32,000 토큰보다 작다 → 서버를 더 큰 창으로 띄운다(llama.cpp 는 `-c`) |
| `OS 샌드박스(bubblewrap)가 꺼져 있습니다` 경고 | Linux 에서만 나온다. `run_command` 에 정적 차단과 승인만 적용된다 → `apt install bubblewrap`. `이 시스템이 허용하지 않습니다` 라고 나오면 설치는 됐지만 네임스페이스를 만들 권한이 없는 것이다(컨테이너, Ubuntu 24.04 의 AppArmor 제한 등). 명령은 그대로 돌고 정적 차단과 승인은 적용된다. 지금 어떤 보호가 걸려 있는지는 `/status` 의 `OS 샌드박스` 에 나온다 |
| `세션 … 은(는) 다른 koda 창에서 작업 중입니다` | 같은 세션을 다른 창이 쓰고 있다 → 그쪽이 끝난 뒤에 다시 보내거나 새 세션에서 한다 |
| 설치가 `does not satisfy Python>=3.13` 으로 실패한다 | uv 의 기본 인터프리터가 3.12 이하다 → `uv tool install` 에 `--python 3.13` 을 붙인다(3절) |
| MCP 도구가 안 보이거나 실패한다 | [mcp/ 의 문제 해결](mcp/README.md#문제-해결) |
