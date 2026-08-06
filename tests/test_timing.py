"""Tests for web_crawler.timing and the CAPTCHA re-notify cadence.

The point of these is that "it's faster now" must be checkable. The crucial rule
is that CAPTCHA waiting is never counted as scraper speed — a row where someone
took four minutes to click a checkbox says nothing about the code, and averaging
it in would hide any real regression.
"""

from web_crawler.notify import should_beep_again
from web_crawler.timing import (
    PHASE_CAPTCHA, PHASE_EXTRACT, PHASE_NAVIGATE, RowTimer, format_duration,
    summarize_rows,
)


class FakeClock:
    """Injectable monotonic clock, so timing is tested without sleeping."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


# ── format_duration ─────────────────────────────────────────
def test_format_duration_seconds():
    assert format_duration(0) == "0.0s"
    assert format_duration(0.84) == "0.8s"
    assert format_duration(12.44) == "12.4s"


def test_format_duration_minutes():
    assert format_duration(60) == "1m 00s"
    assert format_duration(185) == "3m 05s"


def test_format_duration_handles_junk():
    assert format_duration(None) == "?"
    assert format_duration(-5) == "0.0s"


# ── RowTimer ────────────────────────────────────────────────
def test_total_is_wall_clock_for_the_row():
    clock = FakeClock()
    timer = RowTimer(clock=clock)
    clock.advance(7.5)
    assert timer.finish() == 7.5


def test_work_excludes_captcha_wait():
    # The whole reason this class exists.
    clock = FakeClock()
    timer = RowTimer(clock=clock)
    with timer.phase(PHASE_NAVIGATE):
        clock.advance(2.0)
    timer.add(PHASE_CAPTCHA, 240.0)
    clock.advance(240.0)
    with timer.phase(PHASE_EXTRACT):
        clock.advance(1.0)
    timer.finish()
    assert timer.total == 243.0
    assert timer.captcha == 240.0
    assert timer.work == 3.0


def test_phases_accumulate_across_retries():
    clock = FakeClock()
    timer = RowTimer(clock=clock)
    for _ in range(3):
        with timer.phase(PHASE_NAVIGATE):
            clock.advance(1.5)
    assert timer.phases[PHASE_NAVIGATE] == 4.5


def test_finish_is_idempotent():
    clock = FakeClock()
    timer = RowTimer(clock=clock)
    clock.advance(3.0)
    first = timer.finish()
    clock.advance(10.0)
    assert timer.finish() == first


def test_summary_line_reports_work_and_captcha_separately():
    clock = FakeClock()
    timer = RowTimer(clock=clock)
    with timer.phase(PHASE_NAVIGATE):
        clock.advance(2.0)
    timer.add(PHASE_CAPTCHA, 30.0)
    clock.advance(30.0)
    timer.finish()
    line = timer.summary_line()
    assert "work=2.0s" in line
    assert "captcha wait=30.0s" in line
    assert "navigate=2.0s" in line


def test_summary_line_omits_captcha_when_there_was_none():
    clock = FakeClock()
    timer = RowTimer(clock=clock)
    clock.advance(4.0)
    timer.finish()
    assert "captcha" not in timer.summary_line()


# ── summarize_rows ──────────────────────────────────────────
def test_summarize_averages_work_only():
    clock = FakeClock()
    fast = RowTimer(clock=clock)
    clock.advance(2.0)
    fast.finish()
    slow = RowTimer(clock=clock)
    slow.add(PHASE_CAPTCHA, 100.0)
    clock.advance(104.0)
    slow.finish()

    stats = summarize_rows([fast, slow])
    assert stats["rows"] == 2
    # 2s + 4s of real work; the 100s of human clicking is reported apart.
    assert stats["work_total"] == 6.0
    assert stats["work_avg"] == 3.0
    assert stats["captcha_total"] == 100.0
    assert stats["slowest_work"] == 4.0


def test_summarize_handles_no_rows():
    assert summarize_rows([])["rows"] == 0
    assert summarize_rows(None)["work_avg"] == 0.0


def test_summarize_ignores_none_entries():
    clock = FakeClock()
    timer = RowTimer(clock=clock)
    clock.advance(1.0)
    timer.finish()
    assert summarize_rows([timer, None])["rows"] == 1


# ── CAPTCHA re-notify cadence ───────────────────────────────
def test_beeps_again_after_the_interval():
    # One beep at t=0 is missed by anyone not at the desk.
    assert should_beep_again(elapsed=25.0, last_beep=0.0, interval=20.0) is True


def test_does_not_beep_every_poll():
    assert should_beep_again(elapsed=6.0, last_beep=0.0, interval=20.0) is False


def test_interval_zero_disables_renotification():
    assert should_beep_again(elapsed=999.0, last_beep=0.0, interval=0) is False
