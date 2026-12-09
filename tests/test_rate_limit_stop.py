"""When TPS's rate limit follows the browser from proxy to proxy.

Measured 2026-12-08 (scraper.log, 23:12-23:17): on every proxy the operator
solved the Cloudflare CAPTCHA, the search was submitted, and TPS answered with
its "too many requests" page within a second — including proxies idle for five
hours. The limit was on the browser (TPS sets a 24-hour httpOnly `_bfp` cookie),
so rotating only cost one CAPTCHA per proxy. And rotation itself revisited
proxies: 38.154.185.97 five times in one row, because the current proxy is held
as "host:port" while list entries carry credentials.
"""

import time

from web_crawler.cli import next_proxy, rate_limit_guidance
from web_crawler.config import DEFAULTS, load_settings

LIST = [
    "user:pw@38.154.185.97:6370",
    "user:pw@198.23.243.226:6361",
    "38.154.185.97:6370:other:creds",      # same host listed twice, other format
    "http://user:pw@191.96.254.138:6185",
]


# ── next_proxy compares by host:port ────────────────────────

def test_current_proxy_in_bare_form_is_not_picked_again():
    # The run started on 198.23.243.226 (held as host:port after parsing).
    assert next_proxy(LIST[1:2], tried=["198.23.243.226:6361"],
                      current="198.23.243.226:6361") is None


def test_the_same_host_listed_twice_counts_once():
    tried = ["198.23.243.226:6361", LIST[0]]
    assert next_proxy(LIST, tried, current="38.154.185.97:6370") == LIST[3]


def test_walks_the_whole_list_without_repeats():
    tried, current, seen = ["198.23.243.226:6361"], "198.23.243.226:6361", []
    while True:
        cand = next_proxy(LIST, tried, current)
        if cand is None:
            break
        seen.append(cand)
        tried.append(cand)
        current = cand.split("@")[-1] if "@" in cand else cand
    assert seen == [LIST[0], LIST[3]]   # 38.154 once, 191.96 once; 198.23 never again


# ── the stop message ────────────────────────────────────────

def test_guidance_names_when_the_marker_expires():
    now = time.mktime((2026, 12, 8, 23, 20, 0, 0, 0, -1))
    expires = now + 15 * 3600 + 42 * 60
    msg = rate_limit_guidance(expires, now=now, proxies_tried=2)
    assert "followed this browser across 2 proxies" in msg
    assert "15h 42m" in msg
    assert time.strftime("%H:%M", time.localtime(expires)) in msg
    assert "won't help" in msg


def test_guidance_without_the_cookie_says_wait():
    msg = rate_limit_guidance(None)
    assert "Wait a few hours" in msg


def test_guidance_suggests_going_slower():
    assert "--delay-min" in rate_limit_guidance(None)


def test_guidance_never_negative_after_expiry():
    now = time.time()
    assert "0h 00m" in rate_limit_guidance(now - 60, now=now)


# ── setting ─────────────────────────────────────────────────

def test_stops_after_two_rate_limited_proxies_by_default():
    assert DEFAULTS.rate_limit_stop_after == 2


def test_stop_threshold_from_env(monkeypatch):
    monkeypatch.setenv("WEB_CRAWLER_RATE_LIMIT_STOP_AFTER", "1")
    assert load_settings({}).rate_limit_stop_after == 1
