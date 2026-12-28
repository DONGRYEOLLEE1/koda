뒤에서 도는 명령(작업)을 다룬다.

Args:
    action: list(작업 목록), read(지금까지의 출력), wait(끝날 때까지 기다려 종료코드와 출력을 받는다), stop(멈춘다)
    id: run_command 가 알려 준 작업 번호. 작업이 하나뿐이면 생략할 수 있다
    seconds: wait 가 기다릴 최대 시간(초, {longest} 까지). 다른 할 일이 없으면 sleep 을 되풀이하지 말고 wait 를 쓴다
