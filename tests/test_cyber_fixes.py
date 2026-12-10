"""Fixes from the 2026-12-09 cyber runs (scraper.log 00:13, 00:18, 23:37).

- The cyber site's Address panel now has ONE box ("Street Address, City &
  State"); the old city box is gone, so every row was an INPUT_ERROR
  ("city box found: False"). Verified live: typing "3401 Oak Hill Drive,
  Granbury, Texas" and clicking search lands on
  /address/3401-oak-hill-drive/granbury/texas.
- One proxy answered 407 to its credentials; every navigation failed with
  ERR_INVALID_AUTH_CREDENTIALS and the run marked 92 rows FAILED instead of
  switching proxy.
"""

from types import SimpleNamespace

import pytest

from tests.conftest import FakePage
from web_crawler.challenge import is_proxy_error
from web_crawler.cyber_search import single_address_query
from web_crawler.form_input import cyber_url_carries_query


# ── the single address box ──────────────────────────────────

def test_single_box_text_is_street_then_city_state():
    assert single_address_query("3401 Oak Hill Drive", "Granbury, Texas") == \
        "3401 Oak Hill Drive, Granbury, Texas"


def test_single_box_text_trims():
    assert single_address_query("  12 Elm St ", " Dallas, TX ") == "12 Elm St, Dallas, TX"


def test_live_results_url_is_accepted_as_our_search():
    url = "https://www.cyberbackgroundchecks.com/address/3401-oak-hill-drive/granbury/texas"
    assert cyber_url_carries_query(url, "3401 Oak Hill Drive", "Granbury", "Texas")


# ── proxy errors ────────────────────────────────────────────

@pytest.mark.parametrize("msg", [
    "Page.goto: net::ERR_INVALID_AUTH_CREDENTIALS at https://www.cyberbackgroundchecks.com/address",
    "Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED at https://www.truepeoplesearch.com/",
    "net::ERR_PROXY_CONNECTION_FAILED",
])
def test_proxy_errors_are_recognised(msg):
    assert is_proxy_error(msg)


@pytest.mark.parametrize("msg", [
    "Page.goto: net::ERR_EMPTY_RESPONSE at https://www.cyberbackgroundchecks.com/address",  # transient
    "Page.goto: Timeout 30000ms exceeded.",
    "Target page, context or browser has been closed",
    "",
    None,
])
def test_other_failures_are_not_proxy_errors(msg):
    assert not is_proxy_error(msg)


class _BrokenProxyPage(FakePage):
    """Every navigation fails the way a proxy with a wrong login does."""

    def __init__(self, error="Page.goto: net::ERR_INVALID_AUTH_CREDENTIALS at x"):
        super().__init__(url="about:blank")
        self.context = SimpleNamespace(cookies=self._cookies)
        self._error = error

    async def _cookies(self):
        return []

    async def goto(self, url, **kw):
        raise RuntimeError(self._error)


def _settings(**kw):
    base = dict(page_load_timeout=1000, element_timeout=1000, reuse_search_page=False,
                captcha_solve_timeout=5, proxy_server="191.96.254.138:6185")
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_cyber_reports_a_broken_proxy():
    from web_crawler.cyber_search import search_property
    out = await search_property(_BrokenProxyPage(), "A B", "1 Main St", "Dallas", "TX", _settings())
    assert out == "PROXY_FAILED"


@pytest.mark.asyncio
async def test_tps_reports_a_broken_proxy():
    from web_crawler.browser_search import search_property
    out = await search_property(_BrokenProxyPage(), "A B", "1 Main St", "Dallas", "TX", _settings())
    assert out == "PROXY_FAILED"


@pytest.mark.asyncio
async def test_a_transient_network_error_is_still_an_ordinary_failure():
    from web_crawler.cyber_search import search_property
    page = _BrokenProxyPage("Page.goto: net::ERR_EMPTY_RESPONSE at x")
    assert await search_property(page, "A B", "1 Main St", "Dallas", "TX", _settings()) is None
