"""Tests for the NopeCHA (CAPTCHA solver) presence check.

A fresh .chrome-profile — new machine, Windows reinstall — has no extensions, so
nothing solves the CAPTCHAs and they "keep reappearing". These pin how the
profile files are read and how the run reacts."""

import json
import os
from types import SimpleNamespace

from web_crawler import chrome, cli
from web_crawler.chrome import (
    NOPECHA_ID, SOLVER_DISABLED, SOLVER_ENABLED, SOLVER_MISSING,
    extension_state, is_default_chrome_dir, solver_state,
)


def _prefs(entry):
    return {"extensions": {"settings": {NOPECHA_ID: entry}}}


# ── extension_state (pure) ──────────────────────────────────

def test_missing_when_nothing_knows_the_extension():
    assert extension_state([None, {}], []) == SOLVER_MISSING


def test_enabled_from_settings_entry():
    assert extension_state([_prefs({"disable_reasons": []})], []) == SOLVER_ENABLED


def test_enabled_from_unpacked_dir_when_prefs_not_written_yet():
    # Chrome unpacks the extension at once but commits Preferences lazily.
    assert extension_state([None, None], [NOPECHA_ID]) == SOLVER_ENABLED


def test_disabled_with_list_disable_reasons():
    assert extension_state([_prefs({"disable_reasons": [1]})], [NOPECHA_ID]) == SOLVER_DISABLED


def test_disabled_with_int_bitmask():
    assert extension_state([_prefs({"disable_reasons": 1})], []) == SOLVER_DISABLED


def test_disabled_with_legacy_state_zero():
    assert extension_state([_prefs({"state": 0})], []) == SOLVER_DISABLED


def test_first_document_with_an_entry_wins():
    # Secure Preferences (read first) is authoritative on Windows.
    docs = [_prefs({"disable_reasons": [1]}), _prefs({})]
    assert extension_state(docs, []) == SOLVER_DISABLED


def test_other_extensions_are_ignored():
    docs = [{"extensions": {"settings": {"someotherid": {}}}}]
    assert extension_state(docs, ["someotherid"]) == SOLVER_MISSING


# ── solver_state (reads the profile files) ──────────────────

def test_solver_state_reads_secure_preferences(tmp_path):
    profile = tmp_path / "Profile 11"
    profile.mkdir()
    (profile / "Secure Preferences").write_text(json.dumps(_prefs({})), encoding="utf-8")
    assert solver_state(str(tmp_path), "Profile 11") == SOLVER_ENABLED


def test_solver_state_missing_for_fresh_profile(tmp_path):
    assert solver_state(str(tmp_path), "Profile 11") == SOLVER_MISSING


def test_solver_state_tolerates_corrupt_json(tmp_path):
    profile = tmp_path / "Default"
    (profile / "Extensions" / NOPECHA_ID).mkdir(parents=True)
    (profile / "Preferences").write_text("{not json", encoding="utf-8")
    assert solver_state(str(tmp_path), "Default") == SOLVER_ENABLED


# ── is_default_chrome_dir ───────────────────────────────────

def test_default_dir_detected_case_insensitively():
    d = r"C:\Users\X\AppData\Local\Google\Chrome\User Data"
    assert is_default_chrome_dir(d.lower() + "\\", default_dir=d) is (os.name == "nt")


def test_project_profile_is_not_default_dir():
    assert not is_default_chrome_dir(r"C:\proj\.chrome-profile",
                                     default_dir=r"C:\Users\X\AppData\Local\Google\Chrome\User Data")


# ── ensure_captcha_solver (async, with fakes) ───────────────

class _FakePage:
    def __init__(self):
        self.visited = []
        self.closed = False

    async def goto(self, url, **kw):
        self.visited.append(url)

    async def close(self):
        self.closed = True

    async def bring_to_front(self):
        pass


class _FakeContext:
    def __init__(self):
        self.pages = []

    async def new_page(self):
        page = _FakePage()
        self.pages.append(page)
        return page


def _settings(**kw):
    base = dict(skip_solver_check=False, solver_setup_timeout=5, notify_on_captcha=False)
    base.update(kw)
    return SimpleNamespace(**base)


async def test_enabled_solver_opens_nothing(monkeypatch):
    monkeypatch.setattr(chrome, "solver_state", lambda *a: SOLVER_ENABLED)
    ctx = _FakeContext()
    state = await cli.ensure_captcha_solver(ctx, _FakePage(), _settings(), "d", "p")
    assert state == SOLVER_ENABLED
    assert ctx.pages == []


async def test_missing_solver_opens_store_and_waits_for_install(monkeypatch):
    states = iter([SOLVER_MISSING, SOLVER_MISSING, SOLVER_ENABLED])
    monkeypatch.setattr(chrome, "solver_state", lambda *a: next(states))
    ctx = _FakeContext()
    state = await cli.ensure_captcha_solver(ctx, _FakePage(), _settings(), "d", "p",
                                            poll_seconds=0)
    assert state == SOLVER_ENABLED
    assert ctx.pages[0].visited == [chrome.NOPECHA_STORE_URL]
    assert ctx.pages[0].closed  # setup tab tidied away once installed


async def test_disabled_solver_opens_extensions_page(monkeypatch):
    states = iter([SOLVER_DISABLED, SOLVER_ENABLED])
    monkeypatch.setattr(chrome, "solver_state", lambda *a: next(states))
    ctx = _FakeContext()
    await cli.ensure_captcha_solver(ctx, _FakePage(), _settings(), "d", "p", poll_seconds=0)
    assert ctx.pages[0].visited == ["chrome://extensions/"]


async def test_gives_up_after_timeout_and_continues(monkeypatch):
    monkeypatch.setattr(chrome, "solver_state", lambda *a: SOLVER_MISSING)
    ctx = _FakeContext()
    state = await cli.ensure_captcha_solver(ctx, _FakePage(), _settings(solver_setup_timeout=0),
                                            "d", "p", poll_seconds=0)
    assert state == SOLVER_MISSING
    assert not ctx.pages[0].closed  # left open so the user can still install it


async def test_skip_flag_bypasses_the_check(monkeypatch):
    def boom(*a):
        raise AssertionError("must not read the profile")
    monkeypatch.setattr(chrome, "solver_state", boom)
    assert await cli.ensure_captcha_solver(_FakeContext(), _FakePage(),
                                           _settings(skip_solver_check=True), "d", "p") is None


async def test_stop_request_ends_the_wait(monkeypatch):
    monkeypatch.setattr(chrome, "solver_state", lambda *a: SOLVER_MISSING)
    control = cli.RunControl()
    control.stop()
    state = await cli.ensure_captcha_solver(_FakeContext(), _FakePage(),
                                            _settings(solver_setup_timeout=600), "d", "p",
                                            control=control, poll_seconds=0)
    assert state == SOLVER_MISSING
