# 화면 증거

[English](visual.md) · **한국어** · [README](../README.ko.md) 로 돌아가기

koda 는 코드를 고치는 동안 화면을 증거로 쓴다. 에이전트가 페이지를 headless 로 렌더하고, 캡처나 렌더를 비전 모델로 파싱하고, 두 화면을 코드로 비교한다. verifier 는 그 결과를 도구 실행 기록에서 증거로 읽고, 에이전트의 답은 주장으로 읽는다. GUI 를 조작하는 에이전트는 없다. 도구 세 개는 워크스페이스를 읽고 `.koda/renders/` 아래에만 쓴다.

[시나리오](#시나리오) · [도구](#도구) · [파일](#파일) · [설치](#설치) · [설정](#설정) · [한계](#한계)

## 시나리오

요청은 평소처럼 TUI, `koda chat`, `koda run` 에 넣는다. "이 캡처에서 뭐가 깨졌어?" 같은 분석만 하는 질문도 되고, 그때는 아무것도 바꾸지 않는다. 페이지를 보통으로 고쳤을 때는 한 번 렌더해 콘솔 에러나 빈 화면이 아닌지 본다. 브라우저가 없으면 할 수 있는 확인만 하고 화면은 보지 못했다고 적으며, 사용자의 브라우저는 건드리지 않는다. 다음 세 가지 요청은 더 꼼꼼히 본다.

| | 요청 예시 | 에이전트가 하는 일 |
|---|---|---|
| 스크린샷 기반 버그 수정 | "bug.png 캡처처럼 제목이 메뉴랑 겹쳐 보여. 원인 찾아서 고치고 다시 렌더해서 확인해줘" | `parse_screen(bug.png)` 으로 요소와 겹침 이슈를 얻는다. 요소의 글자로 소스를 찾아 고친 뒤 `render_page` 와 렌더의 `parse_screen` 으로 이슈가 사라졌는지 확인한다. |
| 화면을 그대로 두는 리팩토링 | "카드 4개가 복붙돼 있어. 데이터 배열과 템플릿 함수 하나로 뽑아서 렌더하게 리팩토링해줘. 화면은 지금과 똑같아야 해" | 편집 전에 `render_page(..., name="before")`, 편집 뒤에 `render_page(..., name="after")`, 그리고 `screen_diff` 가 `Equal`(동등)이어야 한다. 첫 편집 뒤에 찍은 기준은 아무것도 증명하지 못한다. |
| 시안 대비 구현 차이 | "design.png 시안대로 맞춰줘. 빠진 섹션이랑 글자 다른 데 고쳐" | `parse_screen(design.png)` 으로 시안 크기를 읽고 그 viewport 로 렌더한 뒤 `screen_diff(design.png, 렌더)` 로 누락 요소와 글자 불일치 목록을 얻는다. 남은 차이는 숨기지 않고 답변에 적는다. |

verifier 가 이 증거를 읽는 방식: [architecture.ko.md](architecture.ko.md#바꾼-것을-판정하는-방식).

## 도구

본 에이전트와 하위 에이전트가 모두 사용 가능한 화면 도구를 쓴다. localhost URL에서 `script`를 실행할 때만 승인을 묻는다. 실행할 수 없으면 `error` 상태와 이유를 모델에게 영어로 알린다.

로컬 서버의 `/models`에서 선택한 모델의 `input_modalities`나 `architecture.input_modalities`가 `["text"]`이고 별도의 `VISION_MODEL`이 없으면 `analyze_image`와 `parse_screen`은 도구 목록에서 빠진다. 페이지를 렌더하고 `screen_diff`로 DOM 박스, 바이트가 같은 이미지, 저장된 파싱 결과를 비교할 수는 있다. 이때 `render_page`는 에이전트에게 화면을 직접 보지 못했다고 알려서 답변에 그 사실을 적게 한다. 새로 이미지를 파싱해야 하는 비교라면 필요한 설정을 알려 준다. 서버가 입력 형식을 알리지 않으면 기존 이미지 도구를 유지한다.

### `render_page(target, viewport="1280x800", name="", full_page=False, script="")`

- `target` 은 워크스페이스 안 HTML 파일(`file://` 로 연다)이거나 `http://localhost`, `http://127.0.0.1` 로 시작하는 URL 이다. 그 밖은 거부한다.
- headless chromium(없으면 macOS 의 WebKit), device scale factor 1, 애니메이션 비활성, 커서 숨김, `Math.random` 고정, 시계는 그날 정오에서 시작해 페이지의 프레임과 타이머만큼만 간다. 그래서 같은 소스를 같은 날 두 번 렌더하면 바이트까지 같다. `script` 를 주면 진짜 시계가 흐른다. `viewport` 는 `WxH` 로 각 변 200~2000, 면적 2.4MP 이하다. `full_page=True` 면 문서 전체를 4000px 높이까지 찍는다. 5MB 를 넘는 PNG 는 지우고 오류를 낸다.
- 네트워크: 대상이 파일이면 워크스페이스 아래 `file:` 요청(`.koda/` 는 `.koda/renders/` 만)과 `data:` URL 만 통과하고, localhost URL 이면 WebSocket 까지 같은 origin 만 통과하며 리다이렉트도 같은 규칙으로 본다. koda 가 이 세션에서 띄운 다른 서버와, 누가 띄웠든 프로젝트 폴더 안에서 도는 서버에는 페이지가 요청할 수 있어 프런트엔드와 백엔드를 함께 볼 수 있다. 파일로 연 페이지는 `script` 를 주지 않을 때만 그렇다. 나머지는 모두 끊고 차단 건수로 센다. 다만 이 컴퓨터의 주소인데 듣는 서버가 없으면 차단이 아니라 페이지의 오류로 알린다. 팝업은 닫고, worker 도 그 밖으로는 나가지 못한다.
- 산출물: `<name>.png`, `<name>.dom.json`(보이는 DOM 박스의 타입·글자·픽셀 bbox), `<name>.meta.json`. `name` 을 비우면 대상 경로에서 `/` 를 `_` 로 바꾼 값(`site_index`)이고 URL 은 `host_port` 와 경로다(`localhost_3000_app`). 같은 이름으로 다시 렌더하면 파일을 덮어쓰고 이전 일반 분석을 지운다. 메타데이터에는 PNG 와 DOM 의 SHA-256 해시를 함께 기록한다. 저장 중 오류가 나면 이전 캡처를 복구한다. PNG 크기 제한을 넘겨도 이전 캡처는 보존한다.
- `script` 는 찍기 전에 페이지 안에서 실행하는 JavaScript 다. 에이전트가 버튼을 누르고 글자를 넣고 `return` 한 값을 받으므로, 앱을 보기만 하지 않고 써 본다. `await` 를 쓸 수 있고 10초까지 돌며, `confirm` 에는 확인을 누른 것으로 답하고, 뜬 대화 상자와 입력란 안내의 글도 알려 준다. 로그인 뒤의 화면처럼 보인 페이지가 청한 주소와 다르면 그 주소를 알려 준다. 서버가 저장하라고 보내는 파일의 주소도 알려 준다. 렌더마다 저장소는 비어 있다. localhost URL 에서 실행하면 그 서버의 데이터가 바뀔 수 있어 승인을 받는다.
- 첫 줄은 `Rendered · .koda/renders/<name>.png · 1280x800 · console errors: N · outside requests blocked: M · DOM elements: K`(콘솔 에러, 막은 외부 요청, DOM 요소의 수), 그 뒤 파일 URL, DOM 파일 경로, 콘솔 에러 최대 10줄이다.

### `parse_screen(path, focus="")`

- `path` 는 워크스페이스 안 이미지(`png`, `jpg`, `jpeg`, `webp`, 5MB 이하)이거나 `.koda/renders/` 의 렌더다.
- 비전 모델은 장면 요약과 최대 80개 요소를 16종 타입(`BUTTON`, `LINK`, `TEXT`, `HEADING`, `INPUT`, `CHECKBOX`, `RADIO`, `SWITCH`, `DROPDOWN`, `IMAGE`, `ICON`, `CARD`, `LIST_ITEM`, `NAV`, `DIALOG`, `OTHER`)으로 내고, 글자는 보이는 그대로, bbox 는 0~1000 정규화 좌표다. id 매기기, 박스 자르기, 이슈 계산(잎 요소끼리의 `overlap`, `out_of_bounds`)은 코드가 한다. 모델에게 이슈를 묻지 않는다.
- 일반 분석은 `.koda/renders/<name>.parse.json` 에 저장한다. 원본 경로와 바이트, 렌더 메타데이터, 분석 버전, 비전 모델이 모두 같을 때 재사용한다. 텍스트 전용 세션에서도 저장된 일반 분석끼리 비교할 수 있다. `focus` 를 주면 해당 영역이나 주제를 새로 분석하고 `<name>~focus-<hash>.parse.json` 에 따로 저장한다. 분석 중 원본이 바뀌면 응답을 폐기한다.
- 첫 줄은 `Elements: N · issues: M · size WxH · saved in .koda/renders/<name>.parse.json`(요소와 이슈의 수, 크기, 저장한 곳), 그 뒤 장면, 요소마다 한 줄(`e1 HEADING "오늘의 추천" [40,120,420,180]`), 이슈 목록이다.

### `screen_diff(before, after, tolerance=0)`

- 입력은 렌더 PNG, 워크스페이스 이미지, `.parse.json` 경로다.
- 렌더는 비교 전에 한 번에 저장한 자료인지 확인한다. 파일 해시가 일치하지 않거나 필요한 파일이 없으면 새 이름으로 다시 렌더한다. DOM 해시가 없는 이전 캡처도 차이를 확인할 수 있지만, DOM 만으로 동일 판정을 내리지 않는다. 이전 분석은 JSON 경로를 직접 지정해 열 수 있다.
- PNG 바이트가 같으면 바로 `Equal · pixels identical` 로 끝난다. 둘 다 DOM 박스가 있는 렌더면 픽셀 단위로 비교한다(`DOM comparison`, 기본 허용 2px). 하나라도 워크스페이스 이미지면 둘 다 비전 모델로 파싱해 정규화 좌표에서 비교한다(`VLM comparison`, 기본 허용 30). 이때 두 이미지 크기가 같아야 한다.
- DOM 비교는 타입과 글자로 먼저 짝짓고 남은 것은 거리로 짝짓는다. VLM 비교는 정규화한 글자만으로 먼저 짝짓고 남은 것은 거리로 짝지으며, 짝의 타입이 다르면 `type_changed` 로, 글자 없는 컨테이너가 한쪽에만 있으면 `container_diff` 로 따로 센다. 둘 다 `equal` 에는 들어가지 않는다. 둘째 줄에 그 수와, 이동과 type 변경에는 비전 모델의 오차가 섞인다는 말이 적힌다(`Note: type changed t · container differences c · …`). 결과는 `missing`, `added`, `text_changed`, `moved` 목록이고, 넷이 모두 비어야 `equal` 이다. 첫 줄이 결론이다: `Equal · DOM comparison · elements matched N/N · moved 0 · text changed 0 (tolerance 2px)`(동등) 또는 `Differences: K · VLM comparison · missing a · added b · text changed c · moved d (tolerance 30)`(차이 K건: 누락, 추가, 글자 변경, 이동).
- 워크스페이스가 바뀌지 않은 두 렌더에는 `source identical (not evidence for a refactoring)` 표시가 붙는다(소스가 그대로라 리팩토링의 증거가 되지 않는다는 뜻이다). koda 밖에서 바뀐 `.koda/renders/` 파일은 거부하고, 이전 실행이 남긴 파일은 참고 표시와 함께 받는다.
- `.koda/renders/<before>__<after>.diff.json` 에 저장된다.

## 파일

워크스페이스 이미지 경로에서 `/` 는 `_` 로, 파일명 속 `_` 는 `%5F` 로 바꾼다. PNG 외의 형식에는 `src__shots_bug~jpg.parse.json` 처럼 확장자도 표시한다. 도구가 출력하는 경로를 사용한다.

모두 `<workspace>/.koda/renders/` 아래다: `<name>.png`, `<name>.dom.json`, `<name>.meta.json`, `<name>.parse.json`(워크스페이스 이미지는 `src__<경로>.parse.json`), `<before>__<after>.diff.json`. koda 가 그 옆에 `.gitignore` 를 두어 git 에는 보이지 않는다. `.koda` 는 verifier 가 보는 워크스페이스 diff 에서 빠지고, `read_file` 로는 이 파일들을 열 수 없다. 에이전트는 도구가 돌려준 경로를 다음 도구에 그대로 넘긴다.

## 설치

macOS 에서는 아무것도 설치하지 않아도 `render_page` 가 된다. 시스템에 들어 있는 WebKit 으로 1초 안팎에 그리며, 창을 띄우지 않고 사용자의 브라우저도 쓰지 않는다. Chromium 으로 그리려면(설치되어 있으면 이쪽을 쓴다), 그리고 Linux 에서는 `visual` extra(Playwright)와 chromium 이 필요하다:

```sh
uv sync --extra tui --extra visual
.venv/bin/python -m playwright install chromium
```

브라우저가 없으면 `render_page`는 오류를 반환한다. 이미지 입력을 받는 모델은 기존 캡처를 분석하고 비교할 수 있다. uv tool 로 설치했다면 extras 에 `visual` 을 더하고(`"koda[tui,visual] @ git+https://github.com/DONGRYEOLLEE1/koda"`) `"$(uv tool dir)/koda/bin/python" -m playwright install --with-deps chromium` 을 실행한다.

## 설정

별도 비전 모델을 설정하지 않으면 주 모델이 추론을 끄고 이미지를 처리한다.

| 변수 | 기본값 | 의미 |
|---|---|---|
| `VISION_MODEL` | 비움 | 이미지 처리에 별도 모델을 쓸 때 지정한다. |
| `VISION_BASE_URL` | 비움 | 그 모델의 엔드포인트. 비우면 주 모델의 주소를 쓴다. 주 모델처럼 주소가 provider 를 정한다. |
| `VISION_API_KEY` | 비움 | 그 엔드포인트의 키. 비우면 그 주소의 키로 준 것을 쓴다(OpenAI 라면 `OPENAI_API_KEY`). 주 모델을 다른 서버로 전환할 때 기존 비전 키를 계속 사용하려면 해당 서버의 주소를 `VISION_BASE_URL` 에 지정한다. |
| `VISION_STRUCTURED_METHOD` | 비움 | 비전 모델만의 방식(`json_schema`, `function_calling`). 비우면 주 모델과 프로토콜·호스트·포트가 같으면 `STRUCTURED_METHOD` 를, 그 밖에는 그곳 provider 에 맞는 것을 따른다. |

로컬 llama.cpp 서버(Qwen3.6-35B-A3B + mmproj)에서 1280x800 한 장 파싱에 약 43초가 걸렸고 요소 21개와 정확한 한국어 글자가 나왔다.

## 한계

- 색과 폰트는 비교하지 않는다. 비교는 요소 타입, 글자, 위치만 본다.
- `overlap` 이슈는 잎 요소 두 개가 부딪힐 때 난다(IoU 0.2 이상 또는 작은 쪽의 30% 이상이 덮임). 잎 요소끼리는 완전히 품는 경우도 겹침으로 센다. 메뉴 링크를 통째로 덮는 제목이 바로 찾으려는 결함이기 때문이다. 90% 이상 포함을 중첩으로 보는 예외는 중첩이 정상인 경우에만 적용한다. NAV·DIALOG 안의 잎 요소, 다른 잎 요소를 품는 ICON·INPUT, 같은 글자가 두 번 보고된 경우다.
- localhost 서버가 문서를 HTML content-type 없이(없음, `text/plain`, `application/octet-stream`) 보내면 Chromium 은 HTML 로 간주해 렌더하고 WebKit 은 브라우저가 하는 대로 다룬다. 어느 쪽이든 원래 값을 알린다. 파일 경로를 직접 넘기면 이 문제가 없다.
- 비전 모델의 좌표에는 오차가 있고, VLM 비교의 이동(`moved`)과 type 변경에도 그것이 섞인다. 누락과 글자 변경을 먼저 본다. 렌더끼리의 DOM 비교는 정확하다.
- 모델이 픽셀로 답하면 1000 을 넘는 좌표가 하나라도 있을 때 모든 박스를 픽셀로 읽는다. 작은 이미지처럼 하나도 없으면 정규화 좌표로 읽혀 엉뚱한 자리에 놓인다.
- 렌더는 외부 네트워크 요청을 모두 막는다. CDN 에서 CSS·폰트·스크립트를 받는 페이지는 그것 없이 렌더되므로, 그런 파일은 워크스페이스 안으로 vendoring 한다.
- 파일로 연 페이지는 브라우저가 하는 대로 다룬다. 모듈 `import` 와 옆 파일을 읽는 `fetch` 는 실패하고, 콘솔 줄에 그 까닭이 나온다. 그런 페이지는 로컬 서버로 띄워 렌더한다.
- WebKit 은 Safari 처럼 그리므로 글꼴과 입력 요소의 모양이 Chromium 과 조금 다르다. 보이지 않는 창에 그리며, 소리와 음성은 끄고 사용자의 클립보드, 카메라, 키보드는 건드리지 않는다. `mailto:` 처럼 다른 앱이 여는 링크는 열지 않고 주소만 알려 준다.
- 픽셀이 같으면 동등의 증거지만, 픽셀이 다르다고 레이아웃이 다른 것은 아니다. 비교는 `screen_diff` 로 한다.
- viewport 보다 긴 시안은 `full_page` 가 아니라 viewport 높이를 시안 높이로 맞춰 렌더한다. 그래야 두 크기가 같다.
- 에이전트가 그렸거나 들여다본 이미지는 TUI 의 도구 줄 아래에 보인다. Ghostty 와 kitty 에서는 그림으로 나오고 누르면 대화 옆 창에 크게 열린다. 다른 터미널에서는 이름 한 줄로 나오고 누르면 시스템의 이미지 뷰어로 열린다. `koda run` 과 `koda chat` 은 파일이 있는 곳을 적는다.
- `parse_screen` 과 `screen_diff` 는 워크스페이스 안의 이미지만 읽는다. 다른 것은 먼저 안으로 복사한다.
