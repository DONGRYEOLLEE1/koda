from __future__ import annotations

import random

import pytest

from koda.credentials import redact
from koda.diffs import Row, _differs, counts, fair_share, in_plain_text, rows, shortened, unified


def test_small_diffs_stay_whole_and_large_ones_share_the_rest():
    small, large, larger = "s" * 100, ("L" * 24 + "\n") * 200 + "end of L", ("M" * 24 + "\n") * 360 + "end of M"
    text = fair_share([large, small, larger], 4100)
    assert small in text and "end of L" in text and "end of M" in text and 1750 < text.count("L") < 2100 and 1750 < text.count("M") < 2100 and len(text) <= 4100
    assert fair_share([large, small], 10_000) == large + small
    assert len(fair_share(["x" * 1000] * 5000, 10_000)) <= 10_000


_KEY = "sk-ant-api03-" + "Zq7Xw2Lp9" * 12


@pytest.mark.parametrize("before, behind", [("+line of code\n" * 9, "\n" + "+line of code\n" * 9), ('{"a": 1, "b": [2, 3], ' * 20, '", "c": 4}' + ', {"d": 5}' * 20)])
def test_a_cut_leaves_no_half_of_a_key(before, behind):
    # Masking comes after the cut, and 160 of 164 characters of a key were no key for it.
    text = f'{before}+API_KEY="{_KEY}"{behind}'
    for room in range(90, len(text)):
        seen, _ = redact(fair_share([text], room))
        assert not any(_KEY[i:i + 12] in seen for i in range(len(_KEY) - 12)), room


def test_a_cut_costs_a_text_without_spaces_nothing():
    text = "변경된내용을한줄로길게이어서적은문서" * 400
    assert len(fair_share([text], 2000)) > 1950


def test_a_diff_leads_from_one_text_to_the_other():
    random.seed(7)
    for _ in range(500):
        old = [random.choice("abcd") for _ in range(random.randrange(30))]
        new = old[:]
        for _ in range(random.randrange(4)):
            at = random.randrange(len(new) + 1)
            new[at:at + random.randrange(3)] = [random.choice("abcde") for _ in range(random.randrange(3))]
        lines = rows(unified("\n".join(old), "\n".join(new)))
        assert all((old if row.sign == "-" else new)[row.number - 1] == row.text for row in lines if row.sign != "…")
        gone, come = ({row.number for row in lines if row.sign == sign} for sign in "-+")
        assert [t for n, t in enumerate(old, 1) if n not in gone] == [t for n, t in enumerate(new, 1) if n not in come]


def test_a_shortened_diff_still_shows_what_has_changed_and_counts_all_of_it():
    # A value in a file of one long line was gone from the screen, with its numbers, and 900 new lines were 441.
    line = "[" + ", ".join(f'{{"id": {n}, "price": {n * 3}}}' for n in range(900)) + "]"
    long = shortened(unified(f"{line}\n", line.replace('"id": 450, "price": 1350', '"id": 450, "price": 7') + "\n"), 10_000)
    assert len(long) < 2_000 and '"id": 450, "price": 1350' in long and '"id": 450, "price": 7}' in long and counts(long) == (1, 1)
    page = "<body>\n<img src='data:" + "A" * 9_000 + "'>\n<p>old</p>\n<img src='data:" + "B" * 9_000 + "'>\n</body>\n"
    assert {"-<p>old</p>", "+<p>new</p>"} <= {*shortened(unified(page, page.replace("old", "new")), 10_000).splitlines()}
    many = unified("", "\n".join(f"line {n} of a file that is new" for n in range(900)))
    assert len(shortened(many, 10_000)) < 10_100 and counts(shortened(many, 10_000)) == (900, 0) == counts(many)
    both = unified("\n".join(f"old {n} " + "x" * 30 for n in range(700)), "\n".join(f"new {n} " + "x" * 30 for n in range(700)))
    assert counts(shortened(both, 10_000)) == (700, 700) and [row.text for row in rows(shortened(both, 10_000)) if row.sign == "…"]
    assert counts(shortened(shortened(both, 10_000), 5_000)) == (700, 700)


def test_a_diff_that_was_cut_keeps_its_signs():
    diff = unified("", "\n".join(f"line {n}" for n in range(3000)))
    cut = shortened(diff, 2000)
    lines = rows(cut)
    at = next(n for n, row in enumerate(lines) if row.sign == "…")
    assert len(cut) < 2100 and lines[0] == Row(1, "+", "line 0") and lines[-1] == Row(None, "+", "line 2999") and {row.sign for row in lines[:at] + lines[at + 1:]} == {"+"}
    assert shortened("@@ -1 +1 @@\n-a\n+b", 2000) == "@@ -1 +1 @@\n-a\n+b" and counts("@@ -1 +1,2 @@\n-a\n+b\n+c") == (2, 1)


def test_a_change_in_plain_text_has_the_numbers_of_the_lines():
    assert in_plain_text(unified("a\nb\nc", "a\nB\nc\nd")) == ["1   a", "2 - b", "2 + B", "3   c", "4 + d"] and unified("a\r\nb", "a\nb") == ""


@pytest.mark.parametrize("before, after, gone, come", [
    ("  items.push({ title: title, done: false })", "  items.push({ title: title, due: due || null, done: false })", "", "due: due || null, "),
    ("int(r['금액'])))", "int(r['금액'].replace(',', ''))))", "", ".replace(',', '')"), ("total = 100", "total = 200", "100", "200"),
    ("same words here", "other thing", "", ""), ("", "x", "", "x"), ("    x", "  x", "  ", "")])
def test_what_differs_in_a_line_is_whole_words(before, after, gone, come):
    (a, b), (c, d) = _differs(before, after)
    assert (before[a:b], after[c:d]) == (gone, come)
