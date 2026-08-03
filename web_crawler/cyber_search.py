# ============================================================
# cyber_search.py — Cyberbackgroundchecks search flow
# ============================================================
"""Search flow for cyberbackgroundchecks.com.

Mirrors the structure of browser_search.py (TPS) but with site-specific
selectors and extraction logic for cyberbackgroundchecks.com.
"""

import asyncio
import logging

from web_crawler.cyber_extractor import extract_profile_data
from web_crawler.form_fill import (
    click_button, fill_input, first_visible, read_values, site_error_message,
)
from web_crawler.form_input import (
    check_fields_landed, city_state_query, cyber_address_url, cyber_url_carries_query,
)
from web_crawler.records import (
    STATUS_LOW_CONFIDENCE, STATUS_SUCCESS, score_name_match,
)

logger = logging.getLogger(__name__)

# ── Selectors, verified against the live markup ──────────────
# (Re-check with: python tools/dump_search_form.py --source cyber)
#
# The homepage is a Bootstrap pill widget with four panels — Name / Address /
# Phone / Email — and NO <form> element at all: the buttons are wired to an
# inline ``search(criteriaType)`` function that builds a URL and navigates.
# Two consequences drive everything below:
#   1. The Name panel (the default) has its own visible "City & State" box
#      (#SearchByName_AddressLine2), so a placeholder-based selector types the
#      city into the *name* search. The Address panel must be activated first
#      and both fields addressed by their real ids.
#   2. Its ``search('SearchByAddress')`` requires BOTH boxes non-empty and
#      splits the location on a comma (city before, state after) — so the
#      location must be sent as "City, State" or the site rejects the search.
FORM_READY_SELECTOR = (
    '#SearchCriteriaViewModel_AddressLine1, #SearchByAddress_AddressLine2, '
    '#pills-tab, #SearchCriteriaViewModel_LastName'
)
RESULTS_READY_SELECTOR = (
    '.card, .person-card, .identity, [class*="result"], a[href*="/detail/"]'
)
DETAIL_READY_SELECTOR = 'h1, .card, script[type="application/ld+json"]'

# The Address panel and its two inputs. AddressLine2 has NO name attribute —
# the site's JS reads it by id — so id is the only reliable handle.
ADDRESS_PANEL_SELECTOR = '#pills-search-by-address'
STREET_INPUT_SELECTOR = (
    '#SearchCriteriaViewModel_AddressLine1, input[name="SearchCriteriaViewModel.AddressLine1"]'
)
CITY_INPUT_SELECTOR = '#SearchByAddress_AddressLine2'
SUBMIT_BUTTON_SELECTOR = '#button-search-by-address'
# The pills are plain links (href="/address") with no data-toggle, so the tab is
# reached by navigating to /address — which serves the same page with the
# Address panel already active. Kept as a selector for the click fallback.
ADDRESS_TAB_SELECTOR = '#pills-search-by-address-tab, a[href="/address"]'
# The single inline validation box, e.g. "Please supply a valid address".
SITE_ERROR_SELECTOR = '.alert'

# No results markers specific to this site
NO_RESULTS_MARKERS = (
    "no results found",
    "0 records found",
    "we could not find any records",
    "did not return any results",
    "no records were found",
    "no people found",
)


async def is_cloudflare_challenge(page) -> bool:
    """Check if the current page is a Cloudflare challenge page."""
    try:
        url = (getattr(page, "url", "") or "").lower()
        if "__cf_chl" in url or "cf_chl_rt_tk" in url:
            return True
        title = (await page.title()).lower()
        content = (await page.content())[:3000].lower()
        if "just a moment" in title:
            return True
        if "attention required" in title:
            return True
        if "captcha challenge" in title or "captcha" in title:
            return True
        return False
    except Exception:
        return False


async def is_no_results_page(page) -> bool:
    """True on the site's 'no results' page."""
    try:
        content = (await page.content()).lower()
        return any(marker in content for marker in NO_RESULTS_MARKERS)
    except Exception:
        return False


async def is_blocked(page) -> bool:
    """Check if the page returned a 403 or soft block."""
    try:
        title = await page.title()
        content = await page.content()
        indicators = [
            "403" in title,
            "forbidden" in title.lower(),
            "access denied" in content.lower()[:500],
            "blocked" in content.lower()[:500],
        ]
        return any(indicators)
    except Exception:
        return False


async def wait_for_any(page, selector: str, timeout: int) -> bool:
    """Wait until any element matching the CSS selector becomes visible."""
    try:
        await page.wait_for_selector(selector, timeout=timeout, state="visible")
        return True
    except Exception:
        return False


async def wait_for_manual_captcha_solve(page, timeout_seconds: int) -> bool:
    """Wait for CAPTCHA to be solved - by NopeCHA extension or manually."""
    logger.info("=" * 50)
    logger.info("[CAPTCHA] CAPTCHA/Challenge detected!")
    logger.info("[CAPTCHA] Waiting for your extension or manual solve...")
    logger.info(f"[CAPTCHA] Timeout: {timeout_seconds}s - solve it in the browser window")
    logger.info("=" * 50)

    start = asyncio.get_event_loop().time()
    while asyncio.get_event_loop().time() - start < timeout_seconds:
        try:
            if not await is_cloudflare_challenge(page):
                elapsed = asyncio.get_event_loop().time() - start
                logger.info(f"[CAPTCHA] Challenge resolved after {elapsed:.1f}s")
                return True
        except Exception as e:
            logger.debug(f"[CAPTCHA] Check error (normal during navigation): {e}")
        await asyncio.sleep(3)

    logger.error(f"[CAPTCHA] Timed out after {timeout_seconds}s — challenge not solved")
    return False


async def log_public_ip(page, proxy_server: str = "") -> str | None:
    """Fetch and log the current outbound public IP."""
    import json

    try:
        await page.goto("https://api.ipify.org?format=json",
                        wait_until="domcontentloaded", timeout=15000)
        body = (await page.inner_text("body")).strip()
        try:
            ip = json.loads(body).get("ip")
        except (ValueError, AttributeError):
            ip = body or None
        tag = f"via proxy {proxy_server}" if proxy_server else "direct connection"
        logger.info(f"[IP] Outbound IP: {ip} ({tag})")
        return ip
    except Exception as e:
        if proxy_server:
            logger.warning(
                f"[IP] Could not reach IP check through proxy {proxy_server} — "
                f"the proxy may be down or your IP is not whitelisted: {e}"
            )
        else:
            logger.warning(f"[IP] Could not determine outbound IP: {e}")
        return None


async def _visible_address_panel(page, timeout: int = 5000):
    """The Address pill panel, but only once its street box is really visible.

    Bootstrap leaves all four panels in the DOM (``.tab-pane fade``) and only
    the active one is shown, so "is the street box visible" is the honest test
    for "are we on the Address tab"."""
    panel = page.locator(ADDRESS_PANEL_SELECTOR).first
    try:
        if await panel.count() == 0:
            return None
    except Exception:
        return None
    if await first_visible(panel, STREET_INPUT_SELECTOR, timeout=timeout) is None:
        return None
    return panel


async def activate_address_tab(page, el_timeout: int) -> bool:
    """Make sure the Address panel is the active pill.

    Normally a no-op — we load /address, which is already on that tab. This is
    the recovery path for when the site serves the Name tab anyway (e.g. after a
    challenge redirect bounced us to /)."""
    if await _visible_address_panel(page, timeout=1000) is not None:
        return True
    tab = await first_visible(page, ADDRESS_TAB_SELECTOR, timeout=el_timeout)
    if tab is None:
        return False
    try:
        await tab.click(timeout=el_timeout)
        await page.wait_for_load_state("domcontentloaded", timeout=el_timeout)
    except Exception as e:
        logger.debug(f"[SEARCH] Address tab click did not take: {e}")
    ready = await _visible_address_panel(page, timeout=el_timeout) is not None
    if ready:
        logger.info("[SEARCH] Switched to the Address tab")
    return ready


async def fill_address_form(page, address, city, state, el_timeout: int) -> str:
    """Type the address into the Address panel; return "OK" or the reason it failed.

    Fills both boxes, reads them back, and compares against what we meant to
    type — re-filling once before giving up. The location box must end up holding
    "City, State": the site's ``search()`` splits it on the comma and treats a
    comma-less value as an invalid address.
    """
    city_state = city_state_query(city, state)
    expected = {"Street Address": address, "City/State": city_state}

    if not await activate_address_tab(page, el_timeout):
        return ("Address tab is not active and could not be opened — refusing to "
                "type the address into the Name search's fields.")

    panel = await _visible_address_panel(page, timeout=el_timeout)
    street_field = await first_visible(panel, STREET_INPUT_SELECTOR, timeout=el_timeout)
    city_field = await first_visible(panel, CITY_INPUT_SELECTOR, timeout=el_timeout)
    if street_field is None or city_field is None:
        return (f"Address panel is missing an input "
                f"(street box found: {street_field is not None}, "
                f"city box found: {city_field is not None}) — selectors may be stale.")

    if "," not in city_state:
        return (f"Location is {city_state!r} but this site needs 'City, State' — "
                f"the input row is missing its city or state.")

    fields = {"Street Address": street_field, "City/State": city_field}
    problems = []
    # Second pass leaves the autocomplete dropdown alone, in case dismissing it
    # is what emptied a box.
    for attempt, dismiss in ((1, "blur"), (2, "none")):
        await fill_input(street_field, address, "Street Address", dismiss=dismiss)
        await fill_input(city_field, city_state, "City/State", dismiss=dismiss)
        actual = await read_values(fields)
        problems = check_fields_landed(expected, actual)
        if not problems:
            logger.info(f"[SEARCH] Filled street box: {address!r}")
            logger.info(f"[SEARCH] Filled city/state box: {city_state!r}")
            return "OK"
        logger.warning(f"[SEARCH] Address form did not fill as expected on attempt "
                       f"{attempt}: {'; '.join(problems)}")

    return "Could not put the search data into the right boxes: " + "; ".join(problems)


async def submit_address_form(page, el_timeout: int) -> bool:
    """Click the Address panel's search button (#button-search-by-address)."""
    button = await first_visible(page, SUBMIT_BUTTON_SELECTOR, timeout=el_timeout)
    if button is None:
        logger.warning("[SEARCH] Address search button not found/visible")
        return False
    if await click_button(button, el_timeout, "the address search button"):
        logger.info("[SEARCH] Submitted the address search")
        return True
    return False


async def search_property(page, target_name, address, city, state, settings) -> dict | None:
    """Core scraping logic for cyberbackgroundchecks: navigate, fill form, extract data.

    Returns an extracted data dict (with 'Status' and 'Match Score' set), or one
    of the sentinel strings "CHALLENGE_FAILED" / "NO_RESULTS" / "INPUT_ERROR",
    or None on failure. "INPUT_ERROR" means the address could not be typed into
    the Address panel (or the site rejected it), so the row says nothing about
    whether the person exists.
    """
    from web_crawler.config import CYBER_TARGET_URL

    page_timeout = settings.page_load_timeout
    el_timeout = settings.element_timeout

    city_state = city_state_query(city, state)
    logger.info(f"[SEARCH] Looking up: {target_name} at {address}, {city_state}")

    # Step 1: Open the homepage *on the Address tab*.
    #
    # The pills are ordinary links (href="/address", no data-toggle), so /address
    # serves the same page with the Address panel already active — one navigation
    # instead of a load-then-click, and it can't leave us on the Name panel (the
    # bug that had the city typed into the name search's "City & State" box).
    address_url = CYBER_TARGET_URL.rstrip("/") + "/address"
    try:
        await page.goto(address_url, wait_until="domcontentloaded", timeout=page_timeout)
        if not await wait_for_any(page, FORM_READY_SELECTOR, timeout=10000):
            logger.debug("[SEARCH] Search form not visible yet (possible challenge page)")
    except Exception as e:
        logger.error(f"[SEARCH] Failed to load the address search page: {e}")
        return None

    # Step 2: Handle Cloudflare challenge
    if await is_cloudflare_challenge(page):
        logger.info("[SEARCH] Cloudflare challenge detected, waiting for solve...")
        solved = await wait_for_manual_captcha_solve(page, settings.captcha_solve_timeout)
        if not solved:
            logger.error("[SEARCH] Could not solve Cloudflare challenge (timed out)")
            return "CHALLENGE_FAILED"
        logger.info("[SEARCH] Waiting for page to settle after CAPTCHA solve...")
        await wait_for_any(page, FORM_READY_SELECTOR, timeout=15000)
        if await is_cloudflare_challenge(page):
            logger.error("[SEARCH] Still on challenge page after solving")
            return "CHALLENGE_FAILED"

    # Step 3: Check for blocks
    if await is_blocked(page):
        logger.warning("[SEARCH] Page is blocked (403/Forbidden)")
        return None

    # Step 4: Fill the Address panel's two boxes, verifying each landed.
    filled = await fill_address_form(page, address, city, state, el_timeout)
    if filled != "OK":
        # Do not submit a form we know is wrong: the site would either reject it
        # ("Please supply a valid address") or search something else, and a
        # resulting "no results" would be recorded as fact.
        logger.error(f"[SEARCH] {filled}")
        return "INPUT_ERROR"

    # Step 5: Submit via the Address panel's own button. The other three panels
    # have identically-styled submit buttons wired to different search types.
    submitted = await submit_address_form(page, el_timeout)

    # Step 6: Wait for results page
    if submitted:
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=page_timeout)
            await wait_for_any(page, RESULTS_READY_SELECTOR, timeout=el_timeout)
        except Exception as e:
            logger.warning(f"[SEARCH] Timeout waiting for results: {e}")

    # Step 7: Post-search Cloudflare or blocks
    if await is_cloudflare_challenge(page):
        logger.info("[SEARCH] Post-search Cloudflare challenge — waiting for solve...")
        solved = await wait_for_manual_captcha_solve(page, settings.captcha_solve_timeout)
        if not solved:
            return None
        await wait_for_any(page, RESULTS_READY_SELECTOR, timeout=10000)

    if await is_blocked(page):
        logger.warning("[SEARCH] Blocked after search submission")
        return None

    # Step 7b: The site's own validation rejected the input.
    site_error = await site_error_message(page, SITE_ERROR_SELECTOR)
    if site_error:
        logger.error(f"[SEARCH] Site rejected the search input: {site_error} "
                     f"(street={address!r}, city/state={city_state!r})")
        return "INPUT_ERROR"

    # Step 7c: Confirm we actually landed on the results page for OUR address.
    # search('SearchByAddress') navigates to /address/<street>/<city>/<state>, so
    # the URL is the receipt that our data was what got searched. If the click
    # never navigated (or went somewhere else), go there directly.
    if not cyber_url_carries_query(page.url, address, city, state):
        target_url = cyber_address_url(address, city, state,
                                       base=CYBER_TARGET_URL.rstrip("/"))
        logger.warning(f"[SEARCH] Search did not land on the address results page "
                       f"(at {page.url}) — navigating to {target_url}")
        try:
            await page.goto(target_url, wait_until="domcontentloaded", timeout=page_timeout)
        except Exception as e:
            logger.error(f"[SEARCH] Direct address URL failed to load: {e}")
            return None
        if await is_cloudflare_challenge(page):
            if not await wait_for_manual_captcha_solve(page, settings.captcha_solve_timeout):
                return "CHALLENGE_FAILED"
        if not cyber_url_carries_query(page.url, address, city, state):
            logger.error(f"[SEARCH] The site would not accept this address "
                         f"(landed on {page.url}) — recording an input error.")
            return "INPUT_ERROR"
        await wait_for_any(page, RESULTS_READY_SELECTOR, timeout=el_timeout)

    # Step 7d: Genuinely empty result set
    if await is_no_results_page(page):
        logger.info("[SEARCH] Site reports no results for this address")
        return "NO_RESULTS"

    # Step 8: Look for result links and click the best matching name
    match_score = None
    try:
        await page.wait_for_selector('.result-card, .person-card, .search-result, article.result',
                                    timeout=10000)
    except Exception:
        logger.warning("[SEARCH] No clear result cards found, proceeding anyway.")

    # Try to find and click a result
    try:
        result_cards = page.locator('.result-card, .person-card, .search-result, article.result')
        count = await result_cards.count()

        if count == 0:
            # Try alternate selectors for links
            result_link = page.locator(
                'a[href*="/person/"], a[href*="/results?"], a.search-result-link'
            ).first
            if await result_link.is_visible(timeout=el_timeout):
                await result_link.click()
                await page.wait_for_load_state("domcontentloaded", timeout=page_timeout)
                await wait_for_any(page, DETAIL_READY_SELECTOR, timeout=el_timeout)
                logger.info("[SEARCH] Clicked first result link (fallback)")
        else:
            best_score = -1
            best_link = None
            best_name = ""
            for i in range(count):
                card = result_cards.nth(i)
                # Try to find name in card
                name_locator = card.locator('h3, h4, .name, .person-name, [class*="name"]')
                if await name_locator.count() > 0:
                    card_name = await name_locator.first.inner_text()
                else:
                    card_name = await card.inner_text()
                card_name = card_name.replace('\n', ' ').strip()

                final_score = score_name_match(target_name, card_name)
                if final_score > best_score:
                    best_score = final_score
                    link = card.locator('a').first
                    best_link = link
                    best_name = card_name

            logger.info(f"[SEARCH] Best match: '{best_name}' with score {best_score:.2f} "
                        f"(Target: '{target_name}')")
            match_score = best_score
            if match_score < settings.min_match_score:
                logger.warning(f"[SEARCH] Score {match_score:.2f} is below min_match_score "
                               f"({settings.min_match_score}) — result flagged LOW_CONFIDENCE")

            if best_link and await best_link.is_visible():
                await best_link.click()
                await page.wait_for_load_state("domcontentloaded", timeout=page_timeout)
                await wait_for_any(page, DETAIL_READY_SELECTOR, timeout=el_timeout)
                logger.info(f"[SEARCH] Clicked best matching link for '{best_name}'")
    except Exception as e:
        logger.warning(f"[SEARCH] Error finding/clicking results: {e}")

    # Step 9: Extract profile data
    data = await extract_profile_data(page)
    if isinstance(data, dict):
        if match_score is not None:
            data["Match Score"] = f"{match_score:.2f}"
            data["Status"] = (STATUS_SUCCESS if match_score >= settings.min_match_score
                              else STATUS_LOW_CONFIDENCE)
        else:
            data["Match Score"] = ""
            data["Status"] = STATUS_SUCCESS
    return data