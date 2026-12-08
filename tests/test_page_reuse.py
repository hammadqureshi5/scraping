"""Searching each row from the current page's search bar instead of reloading
the homepage — one page load fewer per row, so the IP stays under TPS's
request-count rate limit longer. These pin when it is (and is not) allowed."""

from types import SimpleNamespace

import pytest

from tests.conftest import FakePage
from web_crawler import browser_search
from web_crawler.browser_search import can_search_from, search_property
from web_crawler.config import DEFAULTS, load_settings

RESULTS = "https://www.truepeoplesearch.com/resultaddress?streetaddress=1528+Meadows+Drive"
PROFILE = "https://www.truepeoplesearch.com/find/person/abc123"


# ── can_search_from (pure) ──────────────────────────────────

@pytest.mark.parametrize("url,title", [
    (RESULTS, "1528 Meadows Drive in Plano, Texas - Records Found"),
    (PROFILE, "Elizabeth S Arista, Age 72 - Plano, TX - TruePeopleSearch"),
    ("https://www.truepeoplesearch.com/", "100% Free People Search - TruePeopleSearch.com"),
])
def test_normal_tps_pages_can_be_searched_from(url, title):
    assert can_search_from(url, title)


@pytest.mark.parametrize("url,title", [
    # TPS's own check page, Cloudflare, the rate limiter: never.
    ("https://www.truepeoplesearch.com/more/check?r=%2Fresultaddress", "TruePeopleSearch | One moment"),
    ("https://www.truepeoplesearch.com/", "Just a moment..."),
    ("https://www.truepeoplesearch.com/", "Captcha Challenge - TruePeopleSearch.com"),
    ("https://www.truepeoplesearch.com/ratelimited", "Rate Limited - TruePeopleSearch"),
    ("https://www.truepeoplesearch.com/", "Attention Required! | Cloudflare"),
    # Mid-navigation blank, the IP-check page, another site, garbage.
    (RESULTS, ""),
    ("https://ifconfig.me/ip", "ifconfig.me"),
    ("https://www.cyberbackgroundchecks.com/address", "Address Search"),
    ("https://truepeoplesearch.com.evil.example/", "TruePeopleSearch"),
    ("about:blank", "x"),
    ("", "x"),
])
def test_unusable_pages_are_refused(url, title):
    assert not can_search_from(url, title)


# ── settings ────────────────────────────────────────────────

def test_reuse_is_on_by_default():
    assert DEFAULTS.reuse_search_page is True


def test_no_page_reuse_flag_turns_it_off():
    from web_crawler.cli import parse_args
    assert load_settings(parse_args(["--no-page-reuse"])).reuse_search_page is False
    assert load_settings(parse_args([])).reuse_search_page is True


@pytest.mark.parametrize("raw,expected", [("0", False), ("false", False), ("off", False),
                                          ("1", True), ("yes", True)])
def test_env_var_controls_reuse(monkeypatch, raw, expected):
    monkeypatch.setenv("WEB_CRAWLER_REUSE_SEARCH_PAGE", raw)
    assert load_settings({}).reuse_search_page is expected


def test_malformed_env_value_keeps_the_default(monkeypatch):
    monkeypatch.setenv("WEB_CRAWLER_REUSE_SEARCH_PAGE", "maybe")
    assert load_settings({}).reuse_search_page is True


# ── search_property: when the search-bar path is tried ──────

class _Page(FakePage):
    """FakePage whose homepage load fails, so search_property returns right
    after deciding — enough to see whether the search-bar path was tried."""

    def __init__(self, url, title):
        super().__init__(title=title, url=url)
        self.context = SimpleNamespace(cookies=self._cookies)
        self.gotos = []

    async def _cookies(self):
        return []

    async def goto(self, url, **kw):
        self.gotos.append(url)
        raise RuntimeError("no network in tests")


def _settings(**kw):
    base = dict(page_load_timeout=1000, element_timeout=1000, reuse_search_page=True)
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def spy(monkeypatch):
    calls = []

    async def fake_try(page, *a, **k):
        calls.append(page.url)
        return False          # "can't use it" -> homepage path
    monkeypatch.setattr(browser_search, "_try_search_bar_here", fake_try)
    return calls


@pytest.mark.asyncio
async def test_first_attempt_tries_the_current_page_then_falls_back(spy):
    page = _Page(RESULTS, "Records Found")
    assert await search_property(page, "A B", "1 Main St", "Plano", "TX", _settings()) is None
    assert spy == [RESULTS]
    assert page.gotos == ["https://www.truepeoplesearch.com/"]   # fell back to the homepage


@pytest.mark.asyncio
async def test_retry_attempt_always_loads_the_homepage(spy):
    page = _Page(RESULTS, "Records Found")
    await search_property(page, "A B", "1 Main St", "Plano", "TX", _settings(), fresh=True)
    assert spy == []
    assert page.gotos == ["https://www.truepeoplesearch.com/"]


@pytest.mark.asyncio
async def test_setting_off_skips_the_current_page(spy):
    page = _Page(RESULTS, "Records Found")
    await search_property(page, "A B", "1 Main St", "Plano", "TX",
                          _settings(reuse_search_page=False))
    assert spy == []


@pytest.mark.asyncio
async def test_check_page_is_never_searched_from():
    # The real helper, on a TPS check page: refuses before touching the page.
    page = _Page("https://www.truepeoplesearch.com/more/check?r=x", "TruePeopleSearch | One moment")
    assert await browser_search._try_search_bar_here(page, "1 Main St", "Plano", "TX",
                                                     _settings()) is False
