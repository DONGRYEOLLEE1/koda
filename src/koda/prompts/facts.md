What koda has to tell both the model and the person, as the model reads it. The person reads the entry of the same name under [fact] in the catalogue of koda/words.

## did_edited
수정한 파일: {files}

## did_ran
실행한 명령 {n}개, 마지막은 `{last}` → {came}

## did_goes_on
뒤에서 계속 돈다

## did_not_finish
끝까지 돌지 못했다

## did_halfway
도중에 멈춘 호출(어디까지 됐는지 모른다): {calls}

## did_looked
읽기·검색 등 {n}번

## did_no_answer
응답 없음

## end_stopped
사용자가 중단함

## end_left
사용자가 일하던 중에 koda 를 껐다

## end_failed
오류로 끝남: {error}

## end_killed
답이 끝나기 전에 koda 가 꺼졌다. '계속해줘'라고 하면 이어서 한다.

## takes_away
{files} 에는 이 요청 전부터 커밋하지 않은 내용이 있고, 이 명령으로 작업 폴더에서 함께 없어진다

## verdict_nothing_done
이 요청에서 바뀌거나 실행된 것이 없다.

## verdict_no_evidence
변경 내용을 확인하지 못했다: {why}

## verdict_not_judged
검증을 실행하지 못했다. {why}

## verdict_no_judge
검증을 실행하지 못했다

## verdict_missing
{reasoning}
미충족: {missing}

## verdict_unseen
{reasoning}
확인되지 않음: {missing}

## verdict_fell_back
답을 고치던 중 모델 호출이 실패해({error}) 그 전의 답을 보인다. 뒤에 나온 결과는 이 답에 들어 있지 않다.

## verdict_no_second_answer
뒤에 나온 결과를 보고 모델이 답하지 않아 그 전의 답을 보인다.

## undone
요청 "{request}" 에서 바뀐 파일을 그 전으로 돌렸다.

## undone_nothing
요청 "{request}" 에서 되돌린 파일이 없다.

## undo_goes
{path} (없앰)

## undo_changes
{path} (이전 상태로)

## undo_comes_back
{path} (복구)

## undo_more
외 {n}개

## undo_stays
그대로 두는 파일: {files}

## few
{names} 외 {n}개

## moved
{path} (원래 {old})

## no_way_back_start
턴을 시작할 때의 파일을 기록하지 못했다. git 이 없거나, 폴더가 너무 크거나, ~/.koda 에 쓸 수 없다

## no_way_back_end
턴이 끝난 뒤의 파일을 기록하지 못했다: {why}

## no_way_back_after
작업 뒤의 상태를 기록하지 못했다

## no_way_back_gone
이 턴의 기록이 더는 남아 있지 않다

## no_way_back_old
되돌릴 기록이 없거나 이전 버전의 koda 가 남긴 것이다

## went_on_elsewhere
그 사이에 다른 창에서 이 세션이 이어졌다. 다시 확인하고 /undo 하라

## git_slow
git {command} 이(가) {seconds}초 안에 끝나지 않았다

## store_busy
다른 koda 가 {folder} 을(를) 쓰고 있다

## files_slow
파일 {n}개를 {seconds}초 안에 읽지 못했다

## session_busy
세션 {session} 은(는) 다른 koda 창에서 작업 중입니다. 그쪽이 끝난 뒤에 다시 보내거나 새 세션에서 하세요

## memory_no_home
홈 폴더가 없거나 쓸 수 없어 저장할 곳이 없다

## memory_secret
비밀값처럼 보이는 것이 들어 있어 저장하지 않는다

## memory_empty
저장할 내용이 비어 있다

## server_off
사용자가 껐다

## server_no_tool
이 도구가 없어졌다

## server_slow
{seconds}초 안에 준비되지 않았다. 설정의 startup_timeout 으로 바꿀 수 있다

## server_not_reached
서버에 연결하지 못했다({why})

## server_unknown
서버가 이 주소나 세션을 모른다(404)

## server_ended
서버가 답하지 않고 끝났다

## server_not_found
{path} 을(를) 찾을 수 없다

## server_no_variables
환경변수 미설정: {names}

## server_not_allowed
허용 필요: 이 폴더가 정한 서버라 묻기 전에는 시작하지 않는다. 터미널에서 `koda trust` 로 보고 허용한다

## server_only_json
형식 오류: .json 파일만 읽는다

## server_bad_file
형식 오류: {why}

## server_bad_name
형식 오류: {file} 의 이 서버 이름에 쓸 수 없는 문자가 있다

## server_bad_entry
형식 오류: {file} 의 이 서버 설정을 읽지 못했다({why})

## server_no_object
{{…}} 꼴이 아니다

## server_bad_value
{name} 의 값은 {example} 꼴이어야 한다

## server_no_target
형식 오류: 시작할 명령(command)도 접속할 주소(url)도 없다

## server_no_file
파일이 아니다

## server_no_servers
mcpServers 항목이 없다

## server_wrong_shape
mcpServers 는 {{"서버 이름": {{…}}}} 꼴이어야 한다
