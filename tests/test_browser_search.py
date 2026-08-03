"""Tests for the page-state detection helpers (no real browser needed)."""

import pytest

from tests.conftest import FakePage
from web_crawler.browser_search import (
    address_fields_landed, is_blocked, is_cloudflare_challenge, is_no_results_page,
)


# ── is_cloudflare_challenge ─────────────────────────────────
@pytest.mark.asyncio
async def test_cloudflare_by_title():
    assert await is_cloudflare_challenge(FakePage(title="Just a moment...")) is True
    assert await is_cloudflare_challenge(FakePage(title="Attention Required! | Cloudflare")) is True


@pytest.mark.asyncio
async def test_cloudflare_by_content():
    assert await is_cloudflare_challenge(
        FakePage(title="x", content="<div>Checking your browser before access</div>")) is True
    assert await is_cloudflare_challenge(
        FakePage(title="x", content="<form class='challenge-form'>")) is True


@pytest.mark.asyncio
async def test_cloudflare_by_captcha_title():
    assert await is_cloudflare_challenge(
        FakePage(title="Captcha Challenge - TruePeopleSearch.com",
                 content="<h1>ok</h1>")) is True


@pytest.mark.asyncio
async def test_cloudflare_by_url_token():
    # The real search form is embedded in the DOM, but the URL token gives the
    # challenge away even when the form selector is present.
    assert await is_cloudflare_challenge(FakePage(
        title="TruePeopleSearch", content="<input id='StreetAddress'>",
        url="https://www.truepeoplesearch.com/?__cf_chl_rt_tk=5p2DAX_g7Q")) is True


@pytest.mark.asyncio
async def test_cloudflare_negative():
    assert await is_cloudflare_challenge(
        FakePage(title="TruePeopleSearch", content="<h1>Results</h1>",
                 url="https://www.truepeoplesearch.com/")) is False


@pytest.mark.asyncio
async def test_cloudflare_swallows_errors():
    assert await is_cloudflare_challenge(FakePage(raise_on={"title"})) is False


# ── is_no_results_page ──────────────────────────────────────
@pytest.mark.asyncio
async def test_no_results_positive():
    assert await is_no_results_page(
        FakePage(content="<p>No Results Found for that address</p>")) is True
    assert await is_no_results_page(
        FakePage(content="We could not find any records")) is True


@pytest.mark.asyncio
async def test_no_results_negative():
    assert await is_no_results_page(
        FakePage(content="<div class='card'>John Adams</div>")) is False


# ── is_blocked ──────────────────────────────────────────────
@pytest.mark.asyncio
async def test_blocked_by_title():
    assert await is_blocked(FakePage(title="403 Forbidden", content="")) is True


@pytest.mark.asyncio
async def test_blocked_by_content():
    assert await is_blocked(FakePage(title="x", content="Access Denied")) is True


@pytest.mark.asyncio
async def test_not_blocked():
    assert await is_blocked(FakePage(title="TruePeopleSearch", content="<h1>ok</h1>")) is False


# ── address_fields_landed ───────────────────────────────────
def test_address_fields_landed_ok():
    # Address in the street box, city + state in the city box → good fill.
    assert address_fields_landed(
        "123 Main St", "Austin", "TX",
        street_val="123 Main St", city_val="Austin, TX") is True


def test_address_fields_landed_case_and_whitespace_insensitive():
    assert address_fields_landed(
        " 123 Main St ", "Austin", "tx",
        street_val="123 MAIN ST", city_val="  austin, TX  ") is True


def test_address_fields_landed_city_spilled_into_name_form():
    # The reported bug: city/state went to the (wrong) Name form, so the
    # Address form's street box is empty → must be rejected.
    assert address_fields_landed(
        "123 Main St", "Austin", "TX",
        street_val="", city_val="Austin, TX") is False


def test_address_fields_landed_missing_state():
    # Only the city landed; the state didn't → incomplete, reject.
    assert address_fields_landed(
        "123 Main St", "Austin", "TX",
        street_val="123 Main St", city_val="Austin") is False


def test_address_fields_landed_empty_inputs():
    assert address_fields_landed(
        "123 Main St", "Austin", "TX", street_val="", city_val="") is False
