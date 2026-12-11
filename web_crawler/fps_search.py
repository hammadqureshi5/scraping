# ============================================================
# fps_search.py — fastpeoplesearch.com search flow (--source fps)
# ============================================================
"""Search fastpeoplesearch.com by address and extract the best-matching person.

Same shape as the truepeoplesearch flow (``browser_search``) and reusing its
proven machinery — the visible-element waits, the CAPTCHA pause + notification,
block / rate-limit detection, the reading pauses and the per-phase timer. Only
the site's own markup lives here, all of it verified against the live site
(2026-12-09, ``tools/dump_search_form.py --source fps`` + a live search):

- Homepage: a tab strip (NAME / PHONE / ADDRESS). ADDRESS is
  ``a#search-nav-link-address`` (Bootstrap ``data-target``), revealing
  ``form#form-search-address`` with ``#search-address-1`` (street, "123 Main
  St") and ``#search-address-2`` (city & state). The form GETs ``/search`` and
  the site redirects to ``/address/<street>_<city>-<state>``.
- Results: "33 FREE public property records found associated with this
  address." (an h2); each person is a ``div.card`` holding ``span.larger``
  (name), ``span.grey`` ("Age 45 • Granbury, TX") and the profile link
  ``a.link-to-details`` ("VIEW FREE DETAILS").
- Profile: see ``fps_extractor``.
"""

import asyncio
import logging
import os
import re
import time

from web_crawler.browser_search import (
    _CLICK_FALLBACK_WAIT, blocked_because_rate_limited, is_cloudflare_challenge,
    is_hard_block, linger, log_public_ip, page_state, probe_page, wait_for_any,
    wait_for_results, wait_for_solve,
)
from web_crawler.challenge import OK, block_guidance, is_proxy_error
from web_crawler.form_fill import fill_input, first_visible, read_values
from web_crawler.form_input import (
    check_fields_landed, city_state_query, fps_address_url, fps_url_carries_query,
)
from web_crawler.fps_extractor import extract_fps_profile
from web_crawler.records import (
    STATUS_LOW_CONFIDENCE, STATUS_SUCCESS, has_contact_data, has_no_results_marker,
    score_name_match,
)
from web_crawler.timing import (
    PHASE_EXTRACT, PHASE_FORM, PHASE_NAVIGATE, PHASE_RESULTS, PHASE_SUBMIT, RowTimer,
)

logger = logging.getLogger(__name__)

SITE = "fastpeoplesearch"

FORM_READY_SELECTOR = '#search-nav-link-address, #search-address-1, #search-name-name'
ADDRESS_TAB_SELECTOR = '#search-nav-link-address'
STREET_INPUT_SELECTOR = '#search-address-1'
CITY_INPUT_SELECTOR = '#search-address-2'
SUBMIT_SELECTOR = '#form-search-address button[type="submit"]'
PERSON_CARD_SELECTOR = '.card:has(a.link-to-details)'
CARD_NAME_SELECTOR = 'span.larger'
CARD_LINK_SELECTOR = 'a.link-to-details'
DETAIL_READY_SELECTOR = 'h1'
# The profile's contact sections; the page is only worth reading once one exists.
DETAIL_CONTENT_SELECTOR = ('#phone_number_section, #email_section, '
                           'script[type="application/ld+json"]')
# Where a profile that could not be read is saved, for diagnosis (gitignored: PII).
DEBUG_DIR = "debug_pages"

# Empty result sets. Matched as stand-alone phrases (records.has_no_results_marker)
# so "10 FREE public property records found" never reads as "0 … found".
NO_RESULTS_MARKERS = (
    "0 free public property records found",
    "0 records found",
    "no records found",
    "we could not find any records",
    "no results found",
)

# Re-exported so cli.py can call search_mod.log_public_ip for every source.
__all__ = ["search_property", "log_public_ip"]


async def _blocked(page, settings) -> bool:
    """Log and report a block / the site's rate-limit page."""
    if await is_hard_block(page):
        logger.error(f"[SEARCH] {block_guidance(SITE, settings.proxy_server, await blocked_because_rate_limited(page))}")
        return True
    return False


async def _solve_if_challenged(page, settings, row_label, timer, where: str):
    """Pause for a CAPTCHA if one is up. Returns None when the page is clear,
    or the sentinel the caller should return."""
    if not await is_cloudflare_challenge(page):
        return None
    logger.info(f"[SEARCH] Check page {where}.")
    if await wait_for_solve(page, settings, row_label, timer, source=SITE):
        return None
    return "IP_BLOCKED" if await is_hard_block(page) else "CHALLENGE_FAILED"


async def fill_address_form(page, address, city, state, el_timeout: int) -> str:
    """Open the ADDRESS tab, type street and city/state, read both back.
    Returns "OK" or the reason it failed."""
    city_state = city_state_query(city, state)
    tab = await first_visible(page, ADDRESS_TAB_SELECTOR, timeout=el_timeout)
    if tab is None:
        return "The ADDRESS tab is not visible — selectors may be stale."
    try:
        await tab.click(timeout=_CLICK_FALLBACK_WAIT)
    except Exception as e:
        return f"Could not open the ADDRESS tab: {e}"
    street = await first_visible(page, STREET_INPUT_SELECTOR, timeout=4000)
    loc = await first_visible(page, CITY_INPUT_SELECTOR, timeout=2500)
    if street is None or loc is None:
        return (f"Address form is missing an input (street box found: {street is not None}, "
                f"city box found: {loc is not None}) — selectors may be stale.")
    expected = {"Street Address": address, "City/State": city_state}
    problems = []
    for attempt, dismiss in ((1, "blur"), (2, "none")):
        await fill_input(street, address, "Street Address", dismiss=dismiss)
        await fill_input(loc, city_state, "City/State", dismiss=dismiss)
        problems = check_fields_landed(expected, await read_values(
            {"Street Address": street, "City/State": loc}))
        if not problems:
            logger.info(f"[SEARCH] Filled street box: {address!r}")
            logger.info(f"[SEARCH] Filled city/state box: {city_state!r}")
            return "OK"
        logger.warning(f"[SEARCH] Address form did not fill as expected on attempt "
                       f"{attempt}: {'; '.join(problems)}")
    return "Could not put the search data into the right boxes: " + "; ".join(problems)


async def _goto_results_directly(page, address, city, state, settings, row_label, timer):
    """Fallback: open the address-results URL the form would have produced."""
    url = fps_address_url(address, city, state)
    logger.info(f"[SEARCH] Opening the address results URL directly: {url}")
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=settings.page_load_timeout)
    except Exception as e:
        logger.error(f"[SEARCH] Address results URL failed to load: {e}")
        return "PROXY_FAILED" if is_proxy_error(str(e)) else None
    if await _blocked(page, settings):
        return "IP_BLOCKED"
    outcome = await _solve_if_challenged(page, settings, row_label, timer, "on the results URL")
    if outcome:
        return outcome
    return "OK"


async def is_no_results_page(page) -> bool:
    probe = await probe_page(page)
    return has_no_results_marker(probe.get("text") or "", NO_RESULTS_MARKERS)


async def search_property(page, target_name, address, city, state, settings,
                          row_label: str = "", timer=None, fresh: bool = False):
    """Search one address on fastpeoplesearch.com and extract the best match.

    Returns a record dict (with 'Status' and 'Match Score'), or one of the
    sentinels "NO_RESULTS" / "INPUT_ERROR" / "IP_BLOCKED" / "PROXY_FAILED" /
    "CHALLENGE_FAILED", or None on an ordinary failure (the caller retries)."""
    from web_crawler.config import FPS_TARGET_URL

    page_timeout = settings.page_load_timeout
    el_timeout = settings.element_timeout
    timer = timer if timer is not None else RowTimer()
    logger.info(f"[SEARCH] Looking up: {target_name} at {address}, {city_state_query(city, state)}")

    # Step 1: homepage.
    timer.enter(PHASE_NAVIGATE)
    try:
        await page.goto(FPS_TARGET_URL, wait_until="domcontentloaded", timeout=page_timeout)
        await wait_for_any(page, FORM_READY_SELECTOR, timeout=8000)
    except Exception as e:
        logger.error(f"[SEARCH] Failed to load the FastPeopleSearch homepage: {e}")
        return "PROXY_FAILED" if is_proxy_error(str(e)) else None
    if await _blocked(page, settings):
        return "IP_BLOCKED"
    outcome = await _solve_if_challenged(page, settings, row_label, timer, "on the homepage")
    if outcome:
        return outcome
    await wait_for_any(page, FORM_READY_SELECTOR, timeout=10000)

    # Step 2: fill the ADDRESS form.
    timer.enter(PHASE_FORM)
    filled = await fill_address_form(page, address, city, state, el_timeout)
    if filled != "OK":
        logger.error(f"[SEARCH] {filled}")
        return "INPUT_ERROR"

    # Step 3: submit and classify what comes back.
    timer.enter(PHASE_SUBMIT)
    button = await first_visible(page, SUBMIT_SELECTOR, timeout=2500)
    submitted = False
    if button is not None:
        try:
            await button.click(timeout=_CLICK_FALLBACK_WAIT)
            await page.wait_for_load_state("domcontentloaded", timeout=page_timeout)
            submitted = True
            logger.info("[SEARCH] Submitted the address search")
        except Exception as e:
            logger.warning(f"[SEARCH] Submitting the address form failed: {e}")
    if submitted:
        if await _blocked(page, settings):
            return "IP_BLOCKED"
        outcome = await _solve_if_challenged(page, settings, row_label, timer, "after the search")
        if outcome:
            return outcome
        if await page_state(page) == OK:
            await wait_for_results(page, timeout=el_timeout)

    # Step 4: prove the page searched OUR address; otherwise go there directly.
    if not fps_url_carries_query(page.url, address, city, state):
        logger.warning(f"[SEARCH] Results URL does not carry the searched address "
                       f"({page.url}) — opening it directly.")
        landed = await _goto_results_directly(page, address, city, state, settings,
                                              row_label, timer)
        if landed != "OK":
            return landed
        await wait_for_results(page, timeout=el_timeout)
        if not fps_url_carries_query(page.url, address, city, state):
            logger.error(f"[SEARCH] The site did not accept this address "
                         f"(landed on {page.url}) — recording an input error.")
            return "INPUT_ERROR"

    return await process_results_page(page, target_name, settings, row_label, timer)


async def process_results_page(page, target_name, settings, row_label: str = "", timer=None):
    """Pick the best-matching person card, open it, extract the profile."""
    page_timeout = settings.page_load_timeout
    el_timeout = settings.element_timeout
    if timer is not None:
        timer.enter(PHASE_RESULTS)

    cards = page.locator(PERSON_CARD_SELECTOR).filter(visible=True)
    count = await cards.count()
    if count == 0 or await is_no_results_page(page):
        logger.info("[SEARCH] Site reports no results for this address")
        return "NO_RESULTS"

    await linger(settings, "results")

    best_score, best_card, best_name = -1.0, None, ""
    for i in range(count):
        card = cards.nth(i)
        name_el = card.locator(CARD_NAME_SELECTOR)
        try:
            name = (await name_el.first.inner_text()) if await name_el.count() else \
                (await card.inner_text()).split("\n")[0]
        except Exception:
            continue
        name = " ".join(name.split())
        score = score_name_match(target_name, name)
        if score > best_score:
            best_score, best_card, best_name = score, card, name
    if best_card is None:
        return None
    logger.info(f"[SEARCH] Best match: '{best_name}' with score {best_score:.2f} "
                f"(Target: '{target_name}')")
    if best_score < settings.min_match_score:
        logger.warning(f"[SEARCH] Score {best_score:.2f} is below min_match_score "
                       f"({settings.min_match_score}) — result flagged LOW_CONFIDENCE")

    try:
        await best_card.locator(CARD_LINK_SELECTOR).first.click(timeout=_CLICK_FALLBACK_WAIT)
        await page.wait_for_load_state("domcontentloaded", timeout=page_timeout)
        logger.info(f"[SEARCH] Opened the profile for '{best_name}'")
    except Exception as e:
        logger.warning(f"[SEARCH] Could not open the profile for '{best_name}': {e}")
        return None

    if await _blocked(page, settings):
        return "IP_BLOCKED"
    outcome = await _solve_if_challenged(page, settings, row_label, timer, "in front of the profile")
    if outcome:
        return outcome
    await wait_for_any(page, DETAIL_READY_SELECTOR, timeout=el_timeout)
    await linger(settings, "detail")

    if timer is not None:
        timer.enter(PHASE_EXTRACT)
    data = await extract_fps_profile(page)
    if isinstance(data, dict) and not has_contact_data(data):
        # Only a name came back: the contact sections had not rendered yet, or
        # this is not the profile itself. Give it a moment and read again.
        logger.info("[EXTRACT] Profile shows a name only — waiting for its contact "
                    "sections and reading it again")
        await wait_for_any(page, DETAIL_CONTENT_SELECTOR, timeout=8000)
        await asyncio.sleep(2)
        data = await extract_fps_profile(page)
        if isinstance(data, dict) and not has_contact_data(data):
            await save_debug_page(page, row_label or target_name)
    if isinstance(data, dict):
        data["Match Score"] = f"{best_score:.2f}"
        data["Status"] = (STATUS_SUCCESS if best_score >= settings.min_match_score
                          else STATUS_LOW_CONFIDENCE)
    return data


def debug_file_stem(label: str, when: float = None) -> str:
    """Pure: a filesystem-safe name for a saved debug page."""
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(when or time.time()))
    safe = re.sub(r"[^A-Za-z0-9]+", "_", label or "page").strip("_")[:60] or "page"
    return f"{stamp}_{safe}"


async def save_debug_page(page, label: str) -> None:
    """Keep the page that could not be read (URL, title, text and HTML), so the
    cause can be seen afterwards instead of guessed."""
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        stem = os.path.join(DEBUG_DIR, debug_file_stem(label))
        text = await page.evaluate("() => document.body ? document.body.innerText : ''")
        with open(stem + ".txt", "w", encoding="utf-8") as fh:
            fh.write(f"URL: {page.url}\nTitle: {await page.title()}\n\n{text}")
        with open(stem + ".html", "w", encoding="utf-8") as fh:
            fh.write(await page.content())
        logger.warning(f"[EXTRACT] The profile page had no phones, emails or address — "
                       f"saved it as {stem}.html/.txt ({page.url})")
    except Exception as e:
        logger.warning(f"[EXTRACT] Could not save the unreadable profile page: {e}")
