from __future__ import annotations

from koda.diffscan import fair_share


def test_small_diffs_stay_whole_and_large_ones_share_the_rest():
    small, large, larger = "s" * 100, "L" * 5000 + "end of L", "M" * 9000 + "end of M"
    text = fair_share([large, small, larger], 4100)
    assert small in text and "end of L" in text and "end of M" in text and 1900 < text.count("L") < 2100 and 1900 < text.count("M") < 2100 and len(text) <= 4100
    assert fair_share([large, small], 10_000) == large + small
    assert len(fair_share(["x" * 1000] * 5000, 10_000)) <= 10_000
