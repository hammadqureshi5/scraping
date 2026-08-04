"""Tests for web_crawler.challenge — is this a solvable CAPTCHA or an IP block?

Both arrive as HTTP 403 Cloudflare pages (measured live), and the old code
treated them alike: every blocked row sat in the 300s solve-wait, three attempts
deep, which is what "the CAPTCHA keeps reappearing" actually was.
"""

from web_crawler.challenge import (
    BLOCKED, CHALLENGE, OK, UNKNOWN, block_guidance, classify_page,
    has_solvable_widget, is_rate_limited, is_soft_block,
)


# ── blocks (waiting cannot help) ────────────────────────────
def test_cloudflare_waf_block_title():
    # The exact title measured on a blocked exit IP.
    assert classify_page(title="Attention Required! | Cloudflare", status=403) == BLOCKED


def test_cloudflare_block_body():
    assert classify_page(title="x", content="Sorry, you have been blocked") == BLOCKED
    assert classify_page(title="x", content="Error code: 1020") == BLOCKED


def test_block_wins_over_challenge_markers():
    # A block page that still references the challenge platform is a block.
    assert classify_page(title="Attention Required! | Cloudflare",
                         content="challenge-platform", status=403) == BLOCKED


def test_bare_403_with_empty_body_is_a_block():
    assert classify_page(title="", content="", status=403) == BLOCKED


# ── challenges (waiting is the right move) ──────────────────
def test_just_a_moment_is_a_challenge():
    assert classify_page(title="Just a moment...", status=403) == CHALLENGE


def test_tps_captcha_page_is_a_challenge():
    assert classify_page(title="Captcha Challenge - TruePeopleSearch.com",
                         content="<h1>ok</h1>", status=403) == CHALLENGE


def test_challenge_token_in_url_is_a_challenge():
    assert classify_page(
        title="TruePeopleSearch", content="<input name='StreetAddress'>",
        url="https://www.truepeoplesearch.com/?__cf_chl_rt_tk=abc") == CHALLENGE


def test_cyber_interstitial_wording_is_a_challenge():
    assert classify_page(title="Just a moment...",
                         content="Performing security verification") == CHALLENGE


# ── good pages ──────────────────────────────────────────────
def test_real_homepage_is_ok():
    assert classify_page(
        title="100% Free People Search, Free People Finder - TruePeopleSearch.com",
        content="<div id='searchTypes'>", status=200) == OK


def test_results_page_is_ok():
    assert classify_page(title="Info Found for 7793 Oak Drive Mansfield, TEXAS",
                         content="33 results for", status=200) == OK


def test_titled_page_with_real_content_is_ok():
    assert classify_page(title="Some Page", content="x" * 300, status=200) == OK


# ── UNKNOWN: mid-navigation, must never read as "cleared" ────
def test_blank_page_is_unknown_not_ok():
    # The bug this state exists for: the blank instant between a challenge and
    # the page it reloads into was scored OK, logging "Challenge resolved" and
    # then "Still on challenge page after solving" a second later.
    assert classify_page(title="", content="<html></html>") == UNKNOWN


def test_about_blank_is_unknown():
    assert classify_page(title="", content="", url="about:blank") == UNKNOWN


def test_short_bodyless_page_is_unknown():
    assert classify_page(title="", content="   ") == UNKNOWN


# ── soft block: a challenge with nothing to solve ────────────
def test_soft_block_is_a_challenge_with_no_widget():
    assert is_soft_block(CHALLENGE, "<h1>Just a moment...</h1>") is True


def test_a_real_widget_is_not_a_soft_block():
    assert is_soft_block(
        CHALLENGE, '<iframe src="https://challenges.cloudflare.com/x"></iframe>') is False


def test_a_good_page_is_not_a_soft_block():
    assert is_soft_block(OK, "anything") is False


# ── widget detection (can a solver do anything?) ────────────
def test_widget_detected_for_turnstile():
    assert has_solvable_widget('<iframe src="https://challenges.cloudflare.com/..."></iframe>') is True
    assert has_solvable_widget('<input name="cf-turnstile-response">') is True


def test_no_widget_on_a_bare_interstitial():
    # "Just a moment" with no widget = soft block; waiting the full timeout is waste.
    assert has_solvable_widget("<h1>Just a moment...</h1>") is False


# ── guidance ────────────────────────────────────────────────
def test_block_guidance_mentions_the_proxy_and_the_remedy():
    msg = block_guidance("tps", "38.154.185.97:6370")
    assert "38.154.185.97:6370" in msg
    assert "switch" in msg.lower()


def test_block_guidance_without_a_proxy_says_direct():
    assert "direct connection" in block_guidance("cyber")


# ── the SITE's own rate limiter (not Cloudflare) ─────────────
# Measured on fastpeoplesearch: after its Cloudflare challenge was passed, the
# site redirected to /rate-limited. Without this, the run would treat a page with
# no results — and no prospect of any — as a normal search.
def test_rate_limit_url_is_a_block():
    assert classify_page(title="Rate Limited - FastPeopleSearch.com",
                         url="https://www.fastpeoplesearch.com/rate-limited") == BLOCKED


def test_rate_limit_detected_by_url_alone():
    assert classify_page(title="", content="x" * 300,
                         url="https://www.fastpeoplesearch.com/rate-limited") == BLOCKED


def test_rate_limit_detected_by_title_alone():
    assert classify_page(title="Too Many Requests", content="x" * 300) == BLOCKED


def test_rate_limit_wins_over_challenge_scripts():
    # A throttle page can still ship the challenge platform's scripts; waiting
    # for a widget on it waits for nothing.
    assert classify_page(title="Rate Limited", content="challenge-platform",
                         url="https://www.fastpeoplesearch.com/rate-limited") == BLOCKED


def test_is_rate_limited_distinguishes_the_cause():
    assert is_rate_limited(url="https://www.fastpeoplesearch.com/rate-limited") is True
    assert is_rate_limited(title="Rate Limited - FastPeopleSearch.com") is True
    # A Cloudflare block is not a rate limit — different cause, same remedy.
    assert is_rate_limited(title="Attention Required! | Cloudflare") is False
    assert is_rate_limited(title="Just a moment...") is False


def test_block_guidance_names_rate_limiting_when_that_is_the_cause():
    msg = block_guidance("fps", "", rate_limited=True)
    assert "rate-limiting" in msg.lower()
    assert "vpn location" in msg.lower() or "exit ip" in msg.lower()
    # And it must not misattribute it to Cloudflare.
    assert "cloudflare" not in msg.lower()
