import time

import pytest

from koda.agent.passages import passages_about

SPEC = "# 쇼핑몰\n\n1. 쿠폰은 한 주문에 하나만 쓴다.\n2. 배송비는 3만원 이상이면 무료다. 제주는 3천원을 더한다.\n3. 결제가 실패하면 재고를 되돌린다.\n" + "\n".join(f"{i}. 그 밖의 항목은 나중에 정한다." for i in range(4, 40))


def test_lines_that_speak_of_the_work_with_their_heading():
    assert passages_about(SPEC, "배송비 계산을 추가했습니다. 제주는 더 받습니다", 2000) == "# 쇼핑몰\n…\n2. 배송비는 3만원 이상이면 무료다. 제주는 3천원을 더한다."
    assert passages_about(SPEC, "쿠폰과 배송비, 제주를 만들었습니다", 2000) == SPEC[:SPEC.index("\n3.")]
    two = "\n".join(f"## {name}\n- 명령은 `{name}` 다.\n- 없으면 `없음` 이라고 찍는다." for name in ("low", "expiry", "audit", "locks"))
    assert passages_about(two, "`expiry` 를 만들었습니다", 2000) == "## expiry\n- 명령은 `expiry` 다."


FILL = "\n".join(f"- 그 밖의 화면 {i} 은 나중에 정한다." for i in range(40))
TWICE = "쿠폰을 두 장까지 겹쳐 쓰기"


@pytest.mark.parametrize("text, above", [
    (f"## 주문서\n{FILL}\n\n이번에 하지 않을 것:\n- 배송비를 따로 보여 주기\n- {TWICE}\n\n{FILL}", "이번에 하지 않을 것:"), (f"[1차에서 뺄 것]\n{TWICE}\n[1차]\n{FILL}", "[1차에서 뺄 것]"),
    (f"**하지 말 것**\n\n- {TWICE}\n\n**할 것**\n{FILL}", "**하지 말 것**"), (f"## 하지 말 것\n### 주문서\n- {TWICE}\n## 할 것\n{FILL}", "## 하지 말 것"), (f"다음은 빼 주세요\n- {TWICE}\n\n이건 해 주세요\n{FILL}", "다음은 빼 주세요"),
    (f"- 하지 않을 것\n  - {TWICE}\n- 할 것\n{FILL}", "- 하지 않을 것"), (f"1. 할 것\n{FILL}\n2. 하지 않을 것\n- {TWICE}", "2. 하지 않을 것"), (f"| 기능 | 이번에 뺌 |\n|---|---|\n| {TWICE} | O |\n\n{FILL}", "| 기능 | 이번에 뺌 |"),
    (f"하지 않을 것: 포인트 / {TWICE} / " + " / ".join(f"그 밖의 {i}번 화면은 나중에" for i in range(60)), "하지 않을 것: 포인트")])
def test_what_was_ruled_out_does_not_read_like_a_wish(text, above):
    shown = passages_about(text, "주문서를 만들었습니다. 쿠폰은 한 장만 받습니다", 2000)
    assert above in shown and shown.index(above) < shown.index(TWICE) and "할 것\n-" not in shown.replace(above, "")


def test_a_value_that_was_changed_comes_with_its_change():
    talk = "유나: 배송비부터 하죠. 3만원 이상 주문하면 무료\n도현: 네 만원 단위로\n" + "서아: 점심 먹고 하죠\n" * 30 + "서아: 5만원으로 올릴게요. 아까 말한 건 잊어 주세요\n유나: 만원 짜리도요"
    assert "5만원으로 올릴게요" in passages_about(talk, "배송비는 5만원부터 무료로 했습니다", 2000)


def test_a_form_the_user_wants_stays_in_one_piece():
    form = "low 보고의 한 줄은 `품목 / 수량 / 최소수량` 모양이다. 로그는 `시각 / 사용자` 다."
    assert passages_about(f"{SPEC}\n{form}\n{SPEC}", "low 보고를 만들었습니다", 2000).endswith(form)


def test_nothing_stands_out():
    assert passages_about(SPEC, "README 의 오타를 고쳤습니다", 2000) == ""
    assert passages_about(SPEC, "그 밖의 항목은 나중에", 2000) == ""        # words that stand in every other line
    assert passages_about("", "아무 말", 2000) == "" == passages_about(SPEC, "", 2000) == passages_about(SPEC, "배송비", 5) == passages_about(SPEC, "배송비", -9)


def test_a_long_line_goes_piece_by_piece():
    line = "오늘은 날씨가 좋네요. " * 80 + "로그인은 메일 주소로 한다. " + "점심은 김밥이었다. " * 80
    assert passages_about(line, "로그인 화면을 만들었습니다", 2000) == "오늘은 날씨가 좋네요. \n…\n로그인은 메일 주소로 한다."          # its beginning can say what the rest of it is
    chat = " / ".join(["유나: 점심 먹고 하죠. 비가 오네요"] * 60 + ["서아: status는 JSON으로 내요. 키는 id 하나예요"] + ["도현: 프린터가 느려요. 정말요"] * 60)
    assert "\n서아: status는 JSON으로 내요. 키는 id 하나예요" in passages_about(chat, "`status` 명령을 만들었습니다", 2000)


def test_huge_texts_take_no_time():
    began = time.monotonic()
    for text in (" " * 10**6, "가" * 10**6, "x " * 10**6, " / " * 10**6, ". " * 10**6, "\n" * 10**6, "QUJD" * 10**6, "1." * 10**5, "**" * 10**5, "[" * 10**5, "a:\n" * 10**5, "# a\n" * 10**5, "".join(" " * i + "- x\n" for i in range(600))):
        passages_about(text, "로그인 화면 x", 3000)
    assert time.monotonic() - began < 5
