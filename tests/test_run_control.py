"""Tests for the GUI pause/stop control used by cli._run."""

import asyncio

from web_crawler.cli import next_proxy, should_clear_cf_cookies, RunControl


def test_initial_state():
    c = RunControl()
    assert c.stopped is False


def test_stop_sets_stopped():
    c = RunControl()
    c.stop()
    assert c.stopped is True


async def test_pause_blocks_until_resume():
    c = RunControl()
    c.pause()
    task = asyncio.create_task(c.wait_while_paused())
    await asyncio.sleep(0.2)
    assert not task.done()  # still blocked while paused
    c.resume()
    await asyncio.wait_for(task, timeout=2)  # released


async def test_stop_releases_paused_loop():
    c = RunControl()
    c.pause()
    task = asyncio.create_task(c.wait_while_paused())
    await asyncio.sleep(0.2)
    assert not task.done()
    c.stop()
    await asyncio.wait_for(task, timeout=2)  # stop un-blocks a paused wait
    assert c.stopped is True


async def test_not_paused_returns_immediately():
    c = RunControl()
    await asyncio.wait_for(c.wait_while_paused(), timeout=1)  # no-op when not paused


# ── next_proxy (rotation on a Cloudflare block) ─────────────
def test_next_proxy_picks_the_first_untried():
    assert next_proxy(["a", "b", "c"], tried=["a"], current="a") == "b"


def test_next_proxy_skips_the_current_even_if_untracked():
    assert next_proxy(["a", "b"], tried=[], current="a") == "b"


def test_next_proxy_returns_none_when_exhausted():
    # Every IP blocked -> the run must stop with progress saved, not spin.
    assert next_proxy(["a", "b"], tried=["a", "b"]) is None


def test_next_proxy_handles_an_empty_list():
    assert next_proxy([], tried=[], current="") is None


# ── should_clear_cf_cookies ─────────────────────────────────
def test_clear_cf_cookies_when_the_ip_changed():
    # A clearance minted for another IP is a bot signal, not a shortcut.
    assert should_clear_cf_cookies("1.1.1.1", "2.2.2.2") is True


def test_keep_cf_cookies_on_the_same_ip():
    assert should_clear_cf_cookies("1.1.1.1", "1.1.1.1") is False


def test_keep_cf_cookies_when_an_ip_is_unknown():
    assert should_clear_cf_cookies("", "2.2.2.2") is False
    assert should_clear_cf_cookies("1.1.1.1", None) is False
