What the agent reads of a shell command. The line exit_code=N stands first where a command has ended, because the log and the screen read it there.

## ended
exit_code={code}
{output}

## goes_on
아직 실행 중이다(작업 {job}, {seconds:g}초 지남). 멈추지 않았고 뒤에서 계속 돌고 있으니 같은 명령을 다시 실행하지 마라. 끝날 때까지 기다리려면 job(action="wait", id={job}), 필요 없으면 job(action="stop", id={job}). 지금까지의 출력:
{output}

## stopped
시간 초과({seconds:g}s)로 중단했다: {command}
더 큰 timeout 이나 더 작은 범위로 다시 실행하라. 중단 전까지의 출력:
{output}

## flooded
출력이 {megabytes}MB 를 넘어 중단했다: {command}
끝없이 출력하는 명령이면 고치고, 출력이 원래 많으면 파일로 보내거나 줄여서 다시 실행하라. 마지막 출력:
{output}

## cut_by_head
(koda: 141 은 파이프 뒤의 명령(`head` 등)이 먼저 끝나 앞 명령이 끊겼다는 뜻이다. 그 뒤에 `&&` 로 이은 명령은 실행되지 않았다)

## started
뒤에서 실행을 시작했다: 작업 {job} (PID={pid}). {until} 기동은 포트로 확인하라(예: `curl -s -o /dev/null -w '%{{http_code}}' URL`). 출력은 job(action="read", id={job}).

## until_koda_ends
koda 가 끝날 때 함께 정리된다.

## until_answer
koda 는 이번 답을 내면 바로 끝나고 뒤에서 도는 것도 그때 함께 꺼진다. 사용자가 이어서 쓸 서버면 켜 두었다고 하지 말고 직접 띄울 명령을 알려 줘라.

## no_output
(출력 없음)

## empty
command 가 비어 있다. 실행할 명령을 적어라.

## not_started
명령을 실행하지 못했다({error}).

## refused
거부됨(안전 차단): {reason}. 이 명령은 조사 경로에서 실행할 수 없다.

## job_runs
작업 {job} · 실행 중 · {seconds}초 · {command}

## job_ended
작업 {job} · 끝남(exit_code={code}) · {seconds}초 · {command}

## job_output
{job}
지금까지의 출력:
{output}

## job_result
exit_code={code}
[작업 {job}: {command}] {seconds}초
{output}

## job_stopped
멈췄다: {job}
마지막 출력:
{output}

## no_jobs
(뒤에서 도는 작업이 없다)

## no_such_job
그런 작업이 없다(id={job}). 지금 작업:
{jobs}

## too_many
뒤에서 도는 작업이 이미 {most}개다. 필요 없는 것을 job(action="stop") 으로 멈춰라

## not_active
- Python 가상환경: `{folder}` (켜져 있지 않다. `{folder}/bin/python` 으로 부른다)

## writable
- 셸이 쓸 수 있는 곳: 작업 폴더, {places}. 다른 곳은 읽기 전용이니 `Read-only file system` 이 나오면 쓰는 위치를 바꿔라
