"""TPS's own /more/check page, the re-issued-challenge wait, and cookie keeping.

All three were measured live on 2026-12-08 through a datacenter proxy:

- /resultaddress 302s to /more/check ("TruePeopleSearch | One moment"): step 1 a
  Turnstile, step 2 a "Tap the 2 shapes with a hole in them" picture puzzle. It
  was classified OK, so the scraper re-navigated and got a fresh check each time.
- Cloudflare set cf_clearance, re-challenged twice, and passed on round 3. The
  old hard cap of 2 re-issues quit one round early.
"""

from types import SimpleNamespace

import pytest

from tests.conftest import FakePage
from web_crawler import browser_search, cli, notify
from web_crawler.browser_search import (
    is_cloudflare_challenge, light_state, parse_ip_body, wait_until_captcha_solved,
)
from web_crawler.challenge import (
    CHALLENGE, OK, classify_page, has_solvable_widget, is_site_check, is_soft_block,
)

CHECK_URL = ("https://www.truepeoplesearch.com/more/check?r=%2Fresultaddress%3F"
             "streetaddress%3D209%2BW%2BDow%2BStreet")
STEP1_HTML = ('<form method="post" action="/more/check?r=x"><div class="cf-turnstile" '
              'data-sitekey="0x4AAAAAAAmywfqBst8n7ro5"></div></form>'
              "One quick check Confirm you are a person to continue. Step 1 of 2")
STEP2_HTML = ('<form method="post" action="/more/check?r=x"><input name="pts">'
              "</form>One quick check Tap the 2 shapes with a hole in them. "
              "Start over Step 2 of 2 We ask this when a browser or network sends "
              "more requests than people usually do.")
RESULTS_URL = ("https://www.truepeoplesearch.com/resultaddress?streetaddress="
               "209+W+Dow+Street&citystatezip=Tipp+City%2C+OH")


# ── classification (pure) ───────────────────────────────────

def test_check_url_alone_is_a_challenge():
    assert classify_page(title="", url=CHECK_URL) == CHALLENGE


def test_check_title_alone_is_a_challenge():
    assert classify_page(title="TruePeopleSearch | One moment",
                         content="x" * 300, url="") == CHALLENGE


def test_step2_puzzle_text_is_a_challenge():
    assert classify_page(title="", content=STEP2_HTML, url="") == CHALLENGE


def test_step2_puzzle_is_not_a_soft_block():
    # No Turnstile marker on step 2 — it must still count as solvable, or the
    # run would call the IP blocked and rotate away from a solvable page.
    assert has_solvable_widget(STEP2_HTML)
    assert not is_soft_block(CHALLENGE, STEP2_HTML)


def test_step1_is_recognised_as_the_site_check():
    assert is_site_check(content=STEP1_HTML)


def test_results_page_after_the_check_is_ok():
    assert classify_page(title="209 W Dow Street in Tipp City, OH - Records Found",
                         content="20 records found " * 30, url=RESULTS_URL) == OK


def test_homepage_is_not_the_site_check():
    assert not is_site_check(
        title="100% Free People Search, Free People Finder - TruePeopleSearch.com",
        url="https://www.truepeoplesearch.com/")


# ── page-level detectors ────────────────────────────────────

@pytest.mark.asyncio
async def test_light_state_sees_the_check_page():
    page = FakePage(title="TruePeopleSearch | One moment", url=CHECK_URL)
    assert await light_state(page) == CHALLENGE


@pytest.mark.asyncio
async def test_is_cloudflare_challenge_covers_the_check_page():
    # This is the detector the search flow consults after submit; before the fix
    # it said False here and the run treated the check page as results.
    page = FakePage(title="TruePeopleSearch | One moment", content=STEP1_HTML, url=CHECK_URL)
    assert await is_cloudflare_challenge(page)


@pytest.mark.asyncio
async def test_is_cloudflare_challenge_by_content_when_url_is_unknown():
    page = FakePage(title="TruePeopleSearch | One moment", content=STEP2_HTML, url="")
    assert await is_cloudflare_challenge(page)


# ── the wait: re-issues no longer end it ────────────────────

class ScriptedPage(FakePage):
    """A page that moves to its next state on every poll (sleep)."""

    def __init__(self, steps):
        super().__init__()
        self.steps = steps
        self.i = -1
        self.advance()

    def advance(self):
        self.i = min(self.i + 1, len(self.steps) - 1)
        title, url, content = self.steps[self.i]
        self._title, self.url, self._content = title, url, content
        self._text = content

    async def bring_to_front(self):
        pass


CF = ("Just a moment...", "https://www.truepeoplesearch.com/", "challenge-platform")
# The reload gap measured live: a non-challenge title over a body still carrying
# the challenge scripts — light_state says OK, the full probe says CHALLENGE.
LOADING = ("Loading https://www.truepeoplesearch.com/", "https://www.truepeoplesearch.com/",
           "challenge-platform")
PASSED = ("100% Free People Search - TruePeopleSearch.com",
          "https://www.truepeoplesearch.com/", "Find people fast " * 40)
CHECK1 = ("TruePeopleSearch | One moment", CHECK_URL, STEP1_HTML)
CHECK2 = ("TruePeopleSearch | One moment", CHECK_URL, STEP2_HTML)
RESULTS = ("209 W Dow Street in Tipp City, OH - Records Found", RESULTS_URL,
           "20 records found " * 40)


@pytest.fixture
def fast_wait(monkeypatch):
    """No real sleeping or notifications; each poll advances the scripted page."""
    holder = {}

    async def fake_sleep(_seconds):
        holder["page"].advance()

    async def noop(*a, **k):
        return None

    import asyncio
    monkeypatch.setattr(browser_search, "asyncio",
                        SimpleNamespace(sleep=fake_sleep, get_event_loop=asyncio.get_event_loop))
    monkeypatch.setattr(notify, "captcha_detected", noop)
    monkeypatch.setattr(notify, "captcha_still_waiting", noop)
    monkeypatch.setattr(notify, "captcha_cleared", noop)
    monkeypatch.setattr(notify, "should_beep_again", lambda *a, **k: False)

    def make(steps):
        holder["page"] = ScriptedPage(steps)
        return holder["page"]
    return make


def _settings(**kw):
    base = dict(captcha_solve_timeout=0, challenge_max_reissues=0)
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_two_reissues_then_pass_is_waited_out(fast_wait):
    # Exactly the live sequence: re-issued twice, through on round 3.
    page = fast_wait([CF, LOADING, CF, LOADING, CF, LOADING, PASSED])
    assert await wait_until_captcha_solved(page, _settings()) is True


@pytest.mark.asyncio
async def test_many_reissues_still_waited_out_by_default(fast_wait):
    page = fast_wait([CF] + [LOADING, CF] * 6 + [PASSED])
    assert await wait_until_captcha_solved(page, _settings()) is True


@pytest.mark.asyncio
async def test_explicit_reissue_cap_still_works(fast_wait):
    page = fast_wait([CF, LOADING, CF, LOADING, CF, LOADING, PASSED])
    assert await wait_until_captcha_solved(page, _settings(challenge_max_reissues=2)) is False


@pytest.mark.asyncio
async def test_block_page_still_ends_the_wait_at_once(fast_wait):
    blocked = ("Attention Required! | Cloudflare", "https://www.truepeoplesearch.com/", "")
    page = fast_wait([CF, blocked, PASSED])
    assert await wait_until_captcha_solved(page, _settings()) is False


@pytest.mark.asyncio
async def test_site_check_both_steps_then_results(fast_wait, caplog):
    page = fast_wait([CHECK1, CHECK1, CHECK2, CHECK2, RESULTS])
    caplog.set_level("INFO")
    assert await wait_until_captcha_solved(page, _settings()) is True


@pytest.mark.asyncio
async def test_cloudflare_handing_over_to_site_check_is_not_a_reissue(fast_wait, caplog):
    # Cloudflare passes, TPS's check takes over: with a cap of 1 this would have
    # aborted if it were counted as a re-issue.
    page = fast_wait([CF, LOADING, CHECK1, CHECK2, RESULTS])
    caplog.set_level("INFO")
    assert await wait_until_captcha_solved(page, _settings(challenge_max_reissues=1)) is True
    assert "tap the shapes" in caplog.text


# ── "no results" detection: 20 records is not 0 records ─────

from web_crawler.browser_search import NO_RESULTS_MARKERS as TPS_MARKERS  # noqa: E402
from web_crawler.cyber_search import NO_RESULTS_MARKERS as CYBER_MARKERS  # noqa: E402
from web_crawler.records import has_no_results_marker  # noqa: E402


@pytest.mark.parametrize("text,expected", [
    ("20 records found for 209 w dow street in tipp city, ohio", False),  # the live case
    ("10 records found", False),
    ("100 records found", False),
    ("1,000 records found", False),
    ("0 records found for 1 nowhere lane", True),
    ("Sorry. 0 records found.", True),
    ("We could not find any records for that address", True),
])
def test_tps_no_results_marker(text, expected):
    assert has_no_results_marker(text, TPS_MARKERS) is expected


@pytest.mark.parametrize("text,expected", [
    ("30 results for 7793 Oak Drive Mansfield, TEXAS", False),
    ("33 results for 7793 Oak Drive Mansfield, TEXAS", False),
    ("<h1 class='total-records-label'>0 results for 1 Nowhere Ln</h1>", True),
    ("No results found", True),
])
def test_cyber_no_results_marker(text, expected):
    assert has_no_results_marker(text, CYBER_MARKERS) is expected


@pytest.mark.asyncio
async def test_results_page_with_20_records_is_not_no_results():
    from web_crawler.browser_search import is_no_results_page
    page = FakePage(title="209 W Dow Street in Tipp City, Ohio - Records Found",
                    content="20 records found for 209 W Dow Street in Tipp City, Ohio Ada Milby",
                    url=RESULTS_URL)
    assert not await is_no_results_page(page)


# ── IP check parsing ────────────────────────────────────────

@pytest.mark.parametrize("body,expected", [
    ("23.27.208.120", "23.27.208.120"),
    ("23.27.208.120\n", "23.27.208.120"),
    ('{"ip":"23.27.208.120"}', "23.27.208.120"),
    ("2001:db8::1", "2001:db8::1"),
    ("<html>Access denied</html>", None),
    ("", None),
    (None, None),
])
def test_parse_ip_body(body, expected):
    assert parse_ip_body(body) == expected


def test_ipify_is_not_the_first_ip_service():
    # Every proxy in proxies.txt resets tunnels to api.ipify.org.
    assert "ipify" not in browser_search.IP_CHECK_URLS[0]


# ── cookie keeping on rotation ──────────────────────────────

def test_same_exit_ip_keeps_the_clearance():
    assert not cli.rotation_should_drop_clearance("23.27.208.120", "23.27.208.120")


def test_new_exit_ip_drops_it():
    assert cli.rotation_should_drop_clearance("23.27.208.120", "38.154.185.97")


def test_unknown_ip_drops_it():
    assert cli.rotation_should_drop_clearance("23.27.208.120", None)
    assert cli.rotation_should_drop_clearance("", "23.27.208.120")
