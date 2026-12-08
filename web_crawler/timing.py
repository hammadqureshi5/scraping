# ============================================================
# timing.py — per-row timing, split by phase
# ============================================================
"""Measure where a row's time actually goes, so "make it faster" can be checked
rather than believed.

The key split is **work time vs CAPTCHA time**. A row that took four minutes
because someone took four minutes to click a checkbox says nothing about the
scraper's speed, and averaging the two together hides every real regression. So
:class:`RowTimer` keeps them apart and the run summary reports work time as the
headline number, with CAPTCHA time shown separately.

Everything here is pure (a clock function is injected), so the arithmetic and the
formatting are unit-tested without sleeping.
"""

import time

# Phases a row moves through. Ordered for the log line.
PHASE_NAVIGATE = "navigate"
PHASE_CAPTCHA = "captcha"
PHASE_FORM = "form"
PHASE_SUBMIT = "submit"
PHASE_RESULTS = "results"
PHASE_EXTRACT = "extract"

WORK_PHASES = (PHASE_NAVIGATE, PHASE_FORM, PHASE_SUBMIT, PHASE_RESULTS, PHASE_EXTRACT)


def format_duration(seconds) -> str:
    """Compact, readable duration: "0.8s", "12.4s", "3m 05s"."""
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return "?"
    if seconds < 0:
        seconds = 0.0
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, rest = divmod(int(round(seconds)), 60)
    return f"{minutes}m {rest:02d}s"


class RowTimer:
    """Stopwatch for one row, accumulating time per phase.

    Usage::

        timer = RowTimer()
        with timer.phase(PHASE_NAVIGATE):
            ...
        timer.summary_line()

    Re-entering a phase adds to it (rows retry, and a retry's cost is real).
    """

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._start = clock()
        self.phases = {}
        self._end = None

    def add(self, phase: str, seconds: float):
        """Record *seconds* against *phase* (used directly by async code that
        can't wrap a block in a context manager)."""
        self.phases[phase] = self.phases.get(phase, 0.0) + max(0.0, seconds)

    def phase(self, name: str):
        """Context manager timing a block into *name*."""
        return _PhaseTimer(self, name)

    def enter(self, name: str):
        """Close the running span (if any) and start timing *name*.

        Lets a long async flow mark each step with one line instead of nesting
        everything in ``with`` blocks; whatever span is open when the flow
        returns early is closed by :meth:`finish`."""
        self.stop_span()
        self._current = _PhaseTimer(self, name).start()

    def stop_span(self):
        current = getattr(self, "_current", None)
        if current is not None:
            current.stop()
            self._current = None

    def finish(self):
        """Stop the row clock. Idempotent."""
        self.stop_span()
        if self._end is None:
            self._end = self._clock()
        return self.total

    @property
    def total(self) -> float:
        end = self._end if self._end is not None else self._clock()
        return max(0.0, end - self._start)

    @property
    def captcha(self) -> float:
        """Seconds spent waiting for a human/extension to solve a CAPTCHA."""
        return self.phases.get(PHASE_CAPTCHA, 0.0)

    @property
    def work(self) -> float:
        """Row time excluding the CAPTCHA wait — the number that reflects the
        scraper's own speed and the only fair before/after comparison."""
        return max(0.0, self.total - self.captcha)

    def summary_line(self) -> str:
        """One-line breakdown for the log."""
        parts = [f"{name}={format_duration(self.phases[name])}"
                 for name in WORK_PHASES if self.phases.get(name)]
        line = (f"work={format_duration(self.work)}"
                + (f" (of total {format_duration(self.total)})" if self.captcha else ""))
        if self.captcha:
            line += f", captcha wait={format_duration(self.captcha)}"
        if parts:
            line += " | " + " ".join(parts)
        return line


class _PhaseTimer:
    """Context manager returned by :meth:`RowTimer.phase`."""

    def __init__(self, timer: RowTimer, name: str):
        self._timer = timer
        self._name = name
        self._started = None
        self._captcha_at_start = 0.0

    def __enter__(self):
        self._started = self._timer._clock()
        self._captcha_at_start = self._timer.captcha
        return self

    def __exit__(self, *exc):
        self.stop()
        return False

    # start()/stop() for async code where a `with` block would mean
    # re-indenting a long flow; same semantics as entering/leaving the block.
    def start(self):
        return self.__enter__()

    def stop(self):
        """Record the span. Any CAPTCHA wait that happened inside it is already
        counted under "captcha", so it is subtracted here — otherwise a span
        containing a two-minute solve would masquerade as slow work."""
        if self._started is None:
            return 0.0
        elapsed = self._timer._clock() - self._started
        if self._name != PHASE_CAPTCHA:
            elapsed -= (self._timer.captcha - self._captcha_at_start)
        self._started = None
        self._timer.add(self._name, elapsed)
        return elapsed

    # Same object works for `async with`, so async flows read identically.
    async def __aenter__(self):
        return self.__enter__()

    async def __aexit__(self, *exc):
        return self.__exit__(*exc)


def summarize_rows(timers: list) -> dict:
    """Aggregate finished :class:`RowTimer` objects into run totals.

    Returns ``{rows, work_total, work_avg, captcha_total, slowest_work}``.
    Work-average deliberately excludes CAPTCHA time; a run where every row
    waited on a human would otherwise look arbitrarily slow."""
    timers = [t for t in timers or [] if t is not None]
    if not timers:
        return {"rows": 0, "work_total": 0.0, "work_avg": 0.0,
                "captcha_total": 0.0, "slowest_work": 0.0}
    works = [t.work for t in timers]
    return {
        "rows": len(timers),
        "work_total": sum(works),
        "work_avg": sum(works) / len(works),
        "captcha_total": sum(t.captcha for t in timers),
        "slowest_work": max(works),
    }
