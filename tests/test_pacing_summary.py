"""The start-of-run pacing line. Added because a --delay-max that did or didn't
take effect was only visible by reading every [DELAY] line (2026-12-10: the
00:02 run used the default 3-7s, the 00:12 run used 3-12s)."""

from web_crawler.cli import parse_args, pacing_summary
from web_crawler.config import load_settings


def _summary(*argv):
    return pacing_summary(load_settings(parse_args(list(argv))))


def test_default_range():
    assert "random 3.0-7.0s (average ~5.0s)" in _summary()


def test_delay_max_is_shown():
    assert "random 3.0-12.0s (average ~7.5s)" in _summary("--delay-max", "12")


def test_both_bounds():
    assert "random 8.0-12.0s" in _summary("--delay-min", "8", "--delay-max", "12")


def test_bounds_given_backwards_are_shown_sorted():
    assert "random 5.0-15.0s" in _summary("--delay-min", "15", "--delay-max", "5")


def test_reading_pauses_scale():
    s = _summary("--dwell-scale", "0.5")
    assert "x0.5" in s and "results 6-9s" in s


def test_cyber_has_no_reading_pauses_line():
    assert "reading pauses" not in _summary("--source", "cyber")
