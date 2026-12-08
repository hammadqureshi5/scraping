"""Per-row speed: the reading pauses that replaced two dead 15s waits, their
settings knob, and the per-phase row timer that measures it all.

Measured 2026-12-08: a clean row spent ~16s after submit and ~16s after clicking
"View Details" with the page already loaded — both waits latched onto a hidden
first match (a JSON-LD <script>, the hidden "Search Neighbors" card) and ran to
their ceiling. Those are fixed in browser_search.wait_for_any/wait_for_results;
what is left is a deliberate, randomised pause (pick_dwell) sized so the row is
faster but not abrupt, tunable with --dwell-scale.
"""

import random

from web_crawler import browser_search
from web_crawler.browser_search import DETAIL_READY_SELECTOR, pick_dwell
from web_crawler.config import DEFAULTS, load_settings
from web_crawler.timing import (
    PHASE_CAPTCHA, PHASE_NAVIGATE, PHASE_RESULTS, PHASE_SUBMIT, RowTimer,
)


# ── pick_dwell (pure) ───────────────────────────────────────

class _FixedRng:
    def __init__(self, value):
        self.value = value

    def uniform(self, low, high):
        return low + (high - low) * self.value


def test_dwell_stays_within_bounds():
    rng = random.Random(7)
    for _ in range(200):
        assert 12.0 <= pick_dwell(12.0, 18.0, 1.0, rng) <= 18.0


def test_dwell_scale_multiplies():
    assert pick_dwell(10.0, 20.0, 0.5, _FixedRng(0.5)) == 7.5


def test_dwell_scale_zero_removes_the_pause():
    assert pick_dwell(12.0, 18.0, 0.0) == 0.0


def test_dwell_bounds_given_backwards_are_swapped():
    assert pick_dwell(18.0, 12.0, 1.0, _FixedRng(0.0)) == 12.0


def test_dwell_never_negative():
    assert pick_dwell(-5.0, -1.0, 1.0) == 0.0


def test_dwell_handles_missing_values():
    assert pick_dwell(None, None, None) == 0.0


# ── defaults: a modest step, ~35s of work for a clean row ───

def test_default_pauses_target_a_modest_speedup():
    avg = ((DEFAULTS.results_dwell_min + DEFAULTS.results_dwell_max) / 2
           + (DEFAULTS.detail_dwell_min + DEFAULTS.detail_dwell_max) / 2)
    # ~8s of real page work + these pauses ~= 35s, down from ~35-50s before.
    # Fails loudly if someone zeroes them by accident or doubles them.
    assert 20.0 <= avg <= 32.0
    assert DEFAULTS.dwell_scale == 1.0


def test_dwell_scale_from_cli():
    assert load_settings({"dwell_scale": 0.5}).dwell_scale == 0.5


def test_dwell_scale_from_env(monkeypatch):
    monkeypatch.setenv("WEB_CRAWLER_DWELL_SCALE", "0.7")
    assert load_settings({}).dwell_scale == 0.7


def test_dwell_bounds_from_env(monkeypatch):
    monkeypatch.setenv("WEB_CRAWLER_RESULTS_DWELL_MIN", "3")
    monkeypatch.setenv("WEB_CRAWLER_RESULTS_DWELL_MAX", "5")
    s = load_settings({})
    assert (s.results_dwell_min, s.results_dwell_max) == (3.0, 5.0)


def test_cli_accepts_dwell_scale():
    from web_crawler.cli import parse_args
    assert parse_args(["--dwell-scale", "0.6"]).dwell_scale == 0.6


# ── the selectors that caused the dead waits ────────────────

def test_detail_ready_selector_has_no_invisible_script():
    # A <script> is never visible; as the first match it stalled every row 15s.
    assert "script" not in DETAIL_READY_SELECTOR


def test_fallback_click_ceiling_is_short():
    assert browser_search._CLICK_FALLBACK_WAIT <= 10000


# ── RowTimer.enter / stop_span ──────────────────────────────

class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_enter_switches_phases():
    clock = _Clock()
    timer = RowTimer(clock=clock)
    timer.enter(PHASE_NAVIGATE)
    clock.t = 2.0
    timer.enter(PHASE_SUBMIT)
    clock.t = 5.0
    timer.finish()
    assert timer.phases[PHASE_NAVIGATE] == 2.0
    assert timer.phases[PHASE_SUBMIT] == 3.0


def test_captcha_inside_a_span_is_not_counted_as_work():
    clock = _Clock()
    timer = RowTimer(clock=clock)
    timer.enter(PHASE_SUBMIT)
    clock.t = 30.0
    timer.add(PHASE_CAPTCHA, 25.0)   # 25s of it was a human solving a CAPTCHA
    timer.enter(PHASE_RESULTS)
    clock.t = 31.0
    timer.finish()
    assert timer.phases[PHASE_SUBMIT] == 5.0
    assert timer.phases[PHASE_RESULTS] == 1.0
    assert timer.work == 6.0


def test_finish_closes_an_open_span_once():
    clock = _Clock()
    timer = RowTimer(clock=clock)
    timer.enter(PHASE_NAVIGATE)
    clock.t = 4.0
    timer.finish()
    timer.finish()
    assert timer.phases[PHASE_NAVIGATE] == 4.0
    assert "navigate=4.0s" in timer.summary_line()
