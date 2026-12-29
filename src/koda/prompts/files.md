What the agent reads when a file cannot be read or changed. The screen tells by the first line of a text which one it was, see widgets.came_of().

## none
파일이 없음: {path}.{similar}

## similar
이름이 비슷한 파일: {files}

## folder
'{path}' 은(는) 폴더다. list_files 로 보라.

## device
'{path}' 은(는) 파일이 아니라 파이프나 장치라 읽지 않는다.

## no_text
{why}. 이 도구로 읽지 마라(텍스트 파일만).

## behind_the_end
offset {offset} 이 파일 총 {total}줄을 넘는다.

## in_git
'{path}' 는 git 저장소 내부라 수정하지 않는다

## in_koda
'{path}' 는 koda 의 세션과 되돌리기 기록이 있는 곳이라 수정하지 않는다

## root
워크스페이스 루트는 지울 수 없다

## no_text_to_change
{path}: {why}. 이 도구로 수정할 수 없다.

## encoding
{path} 는 {encoding} 인코딩이라 {letters} 를 저장할 수 없다 (무변경). 그 문자를 쓰지 않거나, 사용자가 원하면 파일을 UTF-8 로 바꾸는 작업을 따로 하라.

## mark
{mark} 는 koda 가 {what}이지 파일의 내용이 아니다. 그 줄은 빼고 고쳐라.

## not_seen
{path} 는 이미 있는 파일인데 네가 그 내용을 모두 본 기록이 없다 (무변경).{missing} 먼저 read_file 로 모든 줄을 보고(길면 offset 으로 이어서), 그래도 전체를 바꿀 것이면 다시 write_file 하라. 일부만 바꿀 것이면 edit_file 을 써라.

## lines_not_seen
아직 보지 않은 줄: {lines}.

## changed_since
{path} 는 네가 마지막으로 본 뒤에 바뀌었다 (무변경). 사용자나 다른 프로그램이 고쳤을 수 있으니 read_file 로 모든 줄을 다시 보고, 그 변경을 살려서 써라.

## changed_while_asked
{path} 는 사용자가 이 수정을 보고 있는 동안 바뀌었다. 지금 고치면 사용자가 허락한 것과 다른 수정이 된다 (무변경). read_file 로 다시 보고, 그 변경을 살려서 고쳐라.

## old_empty
old 가 비어 있다. 새 파일은 write_file 로 만들고, 삽입은 앞뒤 줄을 old 에 넣어라.

## old_is_new
old 와 new 가 같다. {path} 는 바뀌지 않았다.

## no_match
old 를 {path} 에서 찾지 못했다. 공백과 줄바꿈까지 똑같아야 한다. read_file 로 대상 줄을 확인해 그대로 옮겨라.

## near
가장 비슷한 줄:
{lines}

## matches
old 가 {path} 에서 {total}회 일치한다(기본은 유일해야 함). 시작 줄: {lines}. 더 긴 문맥으로 유일하게 만들거나 replace_all=true 를 써라.

## edits_empty
edits 는 비어있지 않은 [{{old, new}}] 리스트여야 한다.

## edits_shape
edits[{i}] 는 비어 있지 않은 old 와 new 를 가진 {{old, new}} 형태여야 한다 (롤백, 무변경).

## edits_no_match
edits[{i}] 의 old 를 찾지 못함 (롤백, 무변경). read_file 로 확인하라.

## edits_matches
edits[{i}] 의 old 가 {total}회 일치(유일해야 함) (롤백, 무변경). read_file 로 확인하라.

## patch_insert
삽입 위치 start_line={start} 범위 밖(1..{last}).

## patch_range
잘못된 범위 start={start} end={end} (파일 {total}줄; 1<=start<=end<=총줄수, 삽입은 start=end+1).

## patch_anchor
앵커 불일치: {path}:{start} 이 expected_head 와 다르다. 파일이 밀렸을 수 있다(드리프트).
  기대: {wanted}
  실제: {really}
{advice}

## patch_moved
기대한 줄은 지금 {line}번째 줄에 있다. start_line 과 end_line 을 그만큼 옮겨 다시 호출하라.

## patch_look_again
read_file 로 현재 줄번호를 다시 확인하라.
