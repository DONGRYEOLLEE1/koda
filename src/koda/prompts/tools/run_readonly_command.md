조사용 셸 명령을 실행한다(`bash -c`, 파이프·글롭·순차 조합 가능).

**파일을 하나씩 반복해서 읽지 마라. 파이프와 글롭으로 한 콜에 훑어라.** 예:
  - 구조: `find tests -type f | sort` / `ls -al tests` / `find src -maxdepth 2`
  - 일괄 발췌: `head -n 40 tests/*.py`
  - 검색: `grep -rn "def test_" tests | head -50`
**파일을 바꾸거나 테스트를 실행하는 명령은 넣지 마라**(그건 편집 경로가 필요하다). 재앙적 명령(rm -rf·sudo·자격증명 접근 등)은 자동 차단된다. 읽기만 하는 명령이 아니면 쓰기, 네트워크, 다른 프로세스가 막힌 곳에서 돈다.

Args:
    command: 한 줄 셸 명령(파이프·글롭 허용). 예 `grep -rn TODO src | head`
    timeout: 초 단위 실행 상한
    description: 이 명령이 하는 일을 사용자가 알아볼 한 구절. 사용자가 요청에 쓴 언어로 적는다
