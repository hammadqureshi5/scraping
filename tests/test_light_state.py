"""Tests for browser_search.light_state — the URL+title-only classifier.

Used while a CAPTCHA is on screen, where the full probe's JS ``evaluate`` is both
unnecessary and a plausible automation signal to whatever is measuring the client.
The subtlety it must get right: with no body text available, a page that merely
*lacks* challenge markers is UNKNOWN, not OK — otherwise the blank moment during a
reload reads as "solved" and the run marches on into a challenge page.
"""

import pytest

from tests.conftest import FakePage
from web_crawler.browser_search import light_state
from web_crawler.challenge import BLOCKED, CHALLENGE, OK, UNKNOWN


@pytest.mark.asyncio
async def test_challenge_recognised_from_the_title_alone():
    page = FakePage(title="Just a moment...",
                    url="https://www.truepeoplesearch.com/")
    assert await light_state(page) == CHALLENGE


@pytest.mark.asyncio
async def test_tps_captcha_title_is_a_challenge():
    page = FakePage(title="Captcha Challenge - TruePeopleSearch.com",
                    url="https://www.truepeoplesearch.com/")
    assert await light_state(page) == CHALLENGE


@pytest.mark.asyncio
async def test_challenge_token_in_url_is_a_challenge():
    page = FakePage(title="TruePeopleSearch",
                    url="https://www.truepeoplesearch.com/?__cf_chl_rt_tk=abc")
    assert await light_state(page) == CHALLENGE


@pytest.mark.asyncio
async def test_block_recognised_from_the_title():
    page = FakePage(title="Attention Required! | Cloudflare",
                    url="https://www.truepeoplesearch.com/")
    assert await light_state(page) == BLOCKED


@pytest.mark.asyncio
async def test_rate_limit_url_is_a_block():
    page = FakePage(title="Rate Limited - FastPeopleSearch.com",
                    url="https://www.fastpeoplesearch.com/rate-limited")
    assert await light_state(page) == BLOCKED


@pytest.mark.asyncio
async def test_a_real_results_title_is_ok():
    page = FakePage(
        title="Katrina McGinnis, Texarkana TX - TruePeopleSearch",
        url="https://www.truepeoplesearch.com/resultaddress?streetaddress=x")
    assert await light_state(page) == OK


@pytest.mark.asyncio
async def test_titleless_page_is_unknown_not_ok():
    # The reload gap between a solved challenge and the real page. Calling this
    # OK is exactly how "resolved" used to be logged a second before "still on
    # the challenge page".
    page = FakePage(title="", url="https://www.truepeoplesearch.com/")
    assert await light_state(page) == UNKNOWN


@pytest.mark.asyncio
async def test_unreadable_page_is_unknown():
    assert await light_state(FakePage(raise_on={"title"})) == UNKNOWN


@pytest.mark.asyncio
async def test_light_state_never_reads_the_body():
    # It must not fall back to evaluate/content: a page whose *body* would say
    # "challenge-platform" but whose title is clean still reads OK here, which is
    # the documented trade-off — the caller confirms with the full probe.
    page = FakePage(title="Some Results Page", content="challenge-platform",
                    url="https://www.truepeoplesearch.com/resultaddress?x=1")
    assert await light_state(page) == OK
