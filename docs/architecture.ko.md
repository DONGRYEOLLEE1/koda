# 아키텍처

[English](architecture.md) · **한국어** · [README](../README.ko.md) 로 돌아가기

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-ko-dark.svg">
    <img src="assets/architecture-ko-light.svg" alt="koda 아키텍처: router 가 요청을 answer·reader·investigator·편집 경로로 보낸다. 편집 경로에서는 쓰기 도구를 가진 coder 하나가 한 대화로 작업하고, 이어서 코드가 빈 답과 도구 미사용을 확인하고, verifier 가 스냅샷 diff 와 도구 실행 기록으로 판정한다. 각 검사는 coder 에게 한 번씩 되돌려 보낼 수 있다. 모든 에이전트 노드는 호출 순서와 도구 호출 상한·차단 목록과 승인·워크스페이스 제한·시크릿 가림 미들웨어를 거친다" width="860">
  </picture>
</p>

[라우팅](#라우팅-권한은-필요한-만큼만) · [Mermaid 로 본 그래프](#mermaid-로-본-그래프) · [구성 요소](#구성-요소) · [편집을 판정하는 방식](#편집을-판정하는-방식)

## 라우팅: 권한은 필요한 만큼만

라우터가 모든 요청을 `answer`·`read`·`inspect`·`edit` 중 하나로 보낸다. 일반 질문에는 파일 도구를 주지 않고, 쓰기 도구와 검증은 `edit` 경로에만 붙는다.

- 라우팅은 [`agents/graph.py`](../src/koda/agents/graph.py) 의 5노드 LangGraph 그래프로 구현돼 있다. router 와 에이전트 넷이고, 어느 에이전트든 끝나면 턴이 끝난다.
- 도구 호출 상한은 에이전트별로 5(answer)~120(coder)이고 [`agents/specs.py`](../src/koda/agents/specs.py) 에 있다. 상한에 닿으면 도구 없이 답을 쓰는 마지막 호출만 하고 실행이 끝난다. 결과가 바뀌지 않는 호출 하나를 고집하는 에이전트도 같은 방식으로 끝낸다.
- 읽기 경로는 검증을 건너뛴다.
- koda @ 6d242f2 에서 같은 모델로 코드 읽기·일반 질문 2개(각 5회)를 잰 결과 런당 입력 토큰 중앙값이 9,969 로, opencode 17,491, Hermes Agent 39,380 보다 적었다([벤치마크](../benchmarks/README.md)).
- 같은 측정에서 일반 질문(f1, 5런 모두 같음)에 답하는 요청의 시스템 프롬프트는 892자·도구 2개로, opencode 는 9,850자·도구 10개, Hermes Agent 는 21,004자·도구 24개였다. 답변 요청만 잰 값이고, koda 는 같은 턴에 router·제목 요청을 더 보내므로 턴 전체로는 3,083자 대 11,946자 대 21,946자다. 도구를 적게 싣는다는 뜻이지 품질 지표가 아니다.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/bench-query-cost-ko-dark.svg">
    <img src="assets/bench-query-cost-ko-light.svg" alt="차트: 코드 읽기·일반 질문(e1·f1, 도구당 10런, 런마다 새 디렉터리에서 단발 실행)의 런당 비용 중앙값. koda $0.0015, opencode $0.0031(짝 비교 2.5배), Hermes Agent $0.0050(4.6배). 입력이 전부 캐시되면 koda 가 opencode 보다 싸지 않고, 편집 과제에서는 opencode 가 더 싸다" width="860">
  </picture>
</p>

이 질문들의 비용 차이는 provider 캐시 조건에 달려 있다. 런마다 이름이 무작위인 새 디렉터리를 썼다. opencode·Hermes 는 프롬프트에 런마다 달라지는 내용(아마도 워크스페이스 경로)을 넣어서 런 사이 캐시가 앞부분 약 1.8k·2.6k 토큰만 재사용했고, 그 커밋에서 경로를 담지 않던 koda 프롬프트는 거의 통째로 캐시됐다. 입력이 전부 캐시됐다고 가정하면 이 질문들에서도 koda 가 opencode 보다 싸지 않다. 편집 과제에서는 opencode 가 더 쌌다. 조건과 전체 표는 [benchmarks/README.md](../benchmarks/README.md#results-run-main-20260930)(영문).

## Mermaid 로 본 그래프

위 다이어그램과 같은 그래프다. 검사와 verifier 는 coder 노드 안에서 돈다.

```mermaid
flowchart TD
    Q([요청]) --> R{router}
    R -- answer --> A[answer<br/>파일 도구 없음]
    R -- read --> RD[reader<br/>파일 + 읽기 전용 셸]
    R -- "inspect<br/>(파싱 실패 시 기본값)" --> I[investigator<br/>읽기 전용 셸]
    R -- edit --> C[coder<br/>쓰기 도구 + 셸]
    C --> K{"코드로 하는 검사<br/>빈 답? 도구 미사용?"}
    K -- "지시 추가, 검사마다 1회" --> C
    K --> V{verifier<br/>스냅샷 diff + 도구 기록}
    V -- "실패: 지시 추가, 1회" --> C
    V -- "통과, unverified, 두 번째 실패" --> D([끝])
    A --> D
    RD --> D
    I --> D
```

## 구성 요소

- **그래프.** 턴마다 새로 만드는 LangGraph `StateGraph` 이고 전 경로가 async 다. 멀티턴 상태는 checkpointer 없이 세션 이력과 앞 턴에서 실제로 실행된 것의 기록을 매 턴 주입해서 잇는다.
- **요청 하나에 대화 하나.** 에이전트는 도구 호출이 없는 응답을 내면 멈춘다. 그러면 [`agents/turn.py`](../src/koda/agents/turn.py) 가 검사를 차례로 돌린다. 모든 에이전트에서 빈 답을 보고, coder 는 도구 미사용과 verifier 까지 본다. 처음으로 문제를 찾은 검사가 같은 대화에 지시를 덧붙이고 에이전트가 거기서 이어 간다. 검사마다 한 번이다. 답이 두 번째에도 비면 도구 없이 보고만 쓰는 호출을 한 번 더 한다.
- **에이전트.** 각 에이전트는 `AgentSpec` 레지스트리로 만든 langchain 1.x `create_agent` 다. answer·reader·investigator·coder 와 `explore` 가 있다. answer 는 파일·셸 도구를 쥐지 않아 개념·용어 질문에 검색 루프를 돌지 않는다. coder 는 편집을 혼자 끝까지 맡는다. 살펴보고, 고치고, 확인하고, 보고한다.
- **보조 에이전트.** reader·investigator·coder 는 턴당 한 번 읽기 전용 `explore` 서브에이전트에 탐색을 맡길 수 있고, 돌아오는 것은 요약뿐이다. 워크스페이스 파일이 2개 이상 바뀌었거나 diff 가 2,000자를 넘으면 판정 전에 별도 reviewer 가 diff 를 읽는다.
- **모델.** provider 와 상관없이 OpenAI 호환 클라이언트 하나를 쓴다. `reasoning_content` 를 보존하고, 로컬 서버와 DeepSeek 에는 같은 턴의 이후 호출에 되돌려 보내도록 `ChatOpenAI` 를 확장한 클래스다. 모델명 접두로 provider 프로필(base_url·reasoning 방식·구조화 출력 방식·API 형태)을 고르고, 같은 이름의 환경변수를 주면 그 값이 이긴다. router·verifier·reviewer·세션 제목은 사고를 끄고 `temperature=0` 으로 돈다. answer·reader·investigator·explore 는 `REASONING_EFFORT` 수준으로 켠다. coder 도 로컬 모델이면 켜고, 그 밖에는 `REASONING_CODER=on` 일 때 켠다. 에이전트 호출은 `KODA_TEMPERATURE` 를 주지 않으면 로컬 서버에는 temperature 를 보내지 않고 다른 provider 에는 0 을 보낸다. 응답 하나의 상한은 `KODA_MAX_OUTPUT_TOKENS`(32,768)이고, 프롬프트가 남긴 자리가 그보다 좁거나 모델이 그만큼 쓰지 못하면 줄여 요청한다.
- **구조화 출력.** router `{route}` 와 verifier `{reasoning, missing, verdict}` 는 `STRUCTURED_METHOD` 방식으로 받는다. DeepSeek 와 프로필이 없는 엔드포인트는 function calling, OpenAI 는 `json_schema` 가 기본이고, llama.cpp 는 `json_schema` 를 지정하면 문법으로 형식을 강제한다. 구조화 출력이 실패하면 둘 다 일반 응답으로 폴백한다. router 는 첫 단어를 보고 애매하면 `inspect` 로 보내고, verifier 는 비어 있지 않은 첫 줄이 정확히 `PASS` 나 `FAIL` 일 때만 그 판정으로 보고, 이유 없는 `FAIL` 과 나머지는 `unverified` 로 둔다.
- **미들웨어(바깥 → 안).** 모델 호출: 끊기거나 과부하인 연결 재시도(그 호출만, 30초쯤에 걸쳐 최대 4번) → 토큰 예산에 맞춘 이력 트림 → 출력 한도에서 잘렸거나 도구 인자가 깨진 응답을 모델에 돌려보내는 처리. 도구 호출: 인자 이름 맞춤 → 호출 순서(읽기는 나란히, 나머지는 적힌 순서대로) → 도구 호출 상한 → 승인 게이트(차단 목록 먼저) → 출력 트림·시크릿 가림 → 도구 오류를 글로 돌려줌.
- **프롬프트.** 에이전트 지시문은 [`src/koda/prompts/`](../src/koda/prompts) 의 마크다운 파일이고, 코드가 컨텍스트 예산 안내, 스킬 목록, 프로젝트 부분(작업 폴더, 플랫폼, git 저장소인지, `AGENTS.md` 나 `CLAUDE.md` 의 규칙), 메모리, 오늘 날짜를 덧붙인다. answer 에는 스킬과 프로젝트 부분을 넣지 않는다. 에이전트를 새로 붙이려면 [`agents/specs.py`](../src/koda/agents/specs.py) 의 `AGENTS` 항목과 `prompts/<이름>.md` 를 추가하고, 그 에이전트를 부르는 노드나 도구를 `graph.py` 에 둔다.

## 편집을 판정하는 방식

verifier 는 coder 가 시작할 때와 멈췄을 때 뜬 워크스페이스 스냅샷 두 개의 diff 와 런타임이 실제로 기록한 도구 호출을 받는다. 스냅샷은 `.koda/checkpoints` 아래 koda 전용 git 저장소의 tree 다. 추적하지 않는 새 파일도 들어가고, git 이 무시하는 파일도 편집 도구가 고쳤으면 들어간다. 비밀값 파일, 10MB 를 넘는 파일, 무시되는 폴더 안의 파일은 빠진다. 그런 파일을 편집 도구가 고쳤으면 verifier 는 내용 없이 이름만 받는다. 프로젝트의 저장소는 건드리지 않는다. 이 턴의 도구가 돌지 않는 동안 바뀐 것은 사용자나 다른 세션의 작업이므로 판정하지 않고, diff 의 시크릿은 가린다. coder 가 쓴 요약은 "증거가 아닌 주장" 이라고 표시해서 넘기고, 프로젝트 규칙도 요청과 함께 넘긴다.

판정은 `pass`·`fail`·`unverified` 셋이다. `fail` 은 충족되지 않은 요구와 그 증거를 대야 한다. 그 내용은 coder 의 대화로 한 번 돌아가고, coder 는 의견이 틀렸으면 고치는 대신 근거를 들어 답할 수 있다. 증거로 가를 수 없거나 판정 자체를 돌리지 못하면 `unverified` 이고, 이 판정은 아무것도 막지 않는다. 도구를 한 번도 안 쓰고 바뀐 것도 없으면 LLM 을 부르지 않고 실패 처리하되, 호출이 거부당했거나 답이 사용자에게 묻기만 한 것이면 `unverified` 로 둔다. 사람이 호출을 거부한 턴에서는 fail 이어도 되돌려 보내지 않는다. 마지막 판정이 fail 이면 `koda run` 은 exit 1, `unverified` 면 exit 3 으로 끝난다.

턴에서 화면 도구를 썼으면 도구 기록 끝에 화면 증거 블록(렌더·파싱·비교 호출과 그 첫 줄, 첫 편집 전에 기준 렌더가 있었는지, 마지막 비교 전문)이 붙고, verifier 는 화면에 대한 coder 의 주장보다 이 블록을 먼저 본다([visual.ko.md](visual.ko.md)).

- 코드: [`checkpoint.py`](../src/koda/checkpoint.py), [`agents/toollog.py`](../src/koda/agents/toollog.py), [`agents/verify.py`](../src/koda/agents/verify.py), [`prompts/verifier.md`](../src/koda/prompts/verifier.md).
- 최종 판정은 이 증거를 받은 모델 호출이라 정답을 보장하지는 않는다.
- `test_claim_without_any_tool_is_sent_back_once_then_fails` 등의 테스트로 이 동작을 고정해 두었다.

편집 턴 하나가 분류부터 판정까지 흘러가는 순서:

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/turn-lifecycle-ko-dark.svg">
    <img src="assets/turn-lifecycle-ko-light.svg" alt="편집 턴 하나의 타임라인: router 가 요청을 분류하고, coder 가 한 대화 안에서 도구를 반복 호출하는 동안 koda 가 모든 호출을 도구 기록에 남긴다. coder 가 시작할 때와 판정 직전에 워크스페이스 스냅샷을 떠서 diff 를 만들고, 도구 기록과 diff 가 증거가 된다. 도구 호출도 변경도 없으면 LLM 없이 실패 처리하고, 그 밖에는 verifier 한 번이 coder 의 답을 주장으로 보고 증거를 pass, fail, unverified 로 판정하며, fail 이면 빠진 점을 들고 같은 대화로 한 번 돌아간다" width="860">
  </picture>
</p>

벤치마크의 편집 과제(koda @ 6d242f2)에서 koda 가 실패한 7런 중 5런은 verifier 가 통과시켜 `koda run` 이 exit 0 으로 끝났다(거짓 성공). 자세한 내용은 [benchmarks/README.md](../benchmarks/README.md#results-run-main-20260930)(영문).
