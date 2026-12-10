# ============================================================
# cyber_search.py — Cyberbackgroundchecks search flow
# ============================================================
"""Search flow for cyberbackgroundchecks.com.

Mirrors the structure of browser_search.py (TPS) but with site-specific
selectors and extraction logic for cyberbackgroundchecks.com.
"""

import asyncio
import logging

from web_crawler.challenge import (
    BLOCKED, CHALLENGE, OK, UNKNOWN, block_guidance, classify_page,
    has_solvable_widget, is_proxy_error, is_rate_limited, is_soft_block,
)
from web_crawler.cyber_extractor import extract_profile_data, strip_age
from web_crawler.form_fill import (
    click_button, fill_input, first_visible, read_values, site_error_message,
)
from web_crawler.form_input import (
    check_fields_landed, city_state_query, cyber_address_url, cyber_url_carries_query,
    has_unit_designator, strip_unit_designator,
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
    'h1.total-records-label, .card.card-hover, a.btn-primary[href*="/detail/"]'
)
DETAIL_READY_SELECTOR = 'script[type="application/ld+json"], h1, .card'

# ── Results page, verified against a live search ──────────────
# A person card is a .card.card-hover that carries a VIEW DETAILS button. The
# filter matters: the first .card.card-hover on the page is the "Current Address
# Property Summary" (bedrooms/year built/…), and each person card ALSO links to
# relatives (a.relative) and associates (a.associate) with /detail/ URLs — so
# only the .btn-primary link is that card's own profile.
PERSON_CARD_SELECTOR = '.card.card-hover:has(a.btn-primary[href*="/detail/"])'
# The card heading is "<span class=name-given>Aaron Gutierrez</span> Age: 28", so
# .name-given is taken directly — reading the whole h2 drags "Age: 28" into the
# name and drops the match score.
CARD_GIVEN_NAME_SELECTOR = '.name-given'
CARD_NAME_SELECTOR = '.card-header h2, h2.mb-0, h2'
CARD_DETAIL_LINK_SELECTOR = 'a.btn-primary[href*="/detail/"]'
TOTAL_RESULTS_SELECTOR = 'h1.total-records-label'

# The Address panel. Since Dec 2026 it has ONE input, #SearchCriteriaViewModel_
# AddressLine1, placeholder "Street Address, City & State" — the separate
# location box (#SearchByAddress_AddressLine2) is gone, which made every row an
# INPUT_ERROR ("city box found: False"). The site's own autocomplete fills it as
# "<street>, <City, ST>" and clicks search; typing "3401 Oak Hill Drive,
# Granbury, Texas" and clicking lands on /address/3401-oak-hill-drive/granbury/
# texas (verified live). The two-box layout is still handled if it comes back.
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
# How long to give a challenge page to produce a solvable widget before
# concluding it is a soft block rather than a challenge.
_NO_WIDGET_GRACE = 30

# No results markers specific to this site. "0 results for" is the real one: a
# populated page says "33 results for 7793 Oak Drive Mansfield, TEXAS" in
# h1.total-records-label, so the zero case reads "0 results for …".
NO_RESULTS_MARKERS = (
    "0 results for",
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
        content = await page.content()
        # Not a plain substring test: "0 results for" is inside "30 results for".
        from web_crawler.records import has_no_results_marker
        return has_no_results_marker(content, NO_RESULTS_MARKERS)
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


async def page_state(page, status: int = None) -> str:
    """Classify the current page as OK / CHALLENGE / BLOCKED (see challenge.py)."""
    try:
        title = await page.title()
        content = (await page.content())[:6000]
        url = getattr(page, "url", "") or ""
    except Exception:
        # A page that can't be read (navigating, closed) is NOT a cleared page.
        return UNKNOWN
    return classify_page(title=title, content=content, url=url, status=status)


async def is_hard_block(page, status: int = None) -> bool:
    """True when the IP is being refused (Cloudflare block or the site's own
    rate limiter) rather than challenged."""
    return await page_state(page, status) == BLOCKED


async def blocked_because_rate_limited(page) -> bool:
    """True when the wall is the SITE's throttle rather than Cloudflare's, so the
    log can name the real cause (and the remedy differs in wording only)."""
    try:
        return is_rate_limited(title=await page.title(),
                               content=(await page.content())[:6000],
                               url=getattr(page, "url", "") or "")
    except Exception:
        return False


async def is_blocked_or_soft_blocked(page) -> bool:
    """True for a hard block OR a widget-less challenge that never clears.

    Both mean "this exit IP is not getting through", which the caller answers by
    switching IP — not by spending the row's remaining retries."""
    state = await page_state(page)
    if state == BLOCKED:
        return True
    try:
        content = (await page.content())[:6000]
    except Exception:
        return False
    return is_soft_block(state, content)


async def wait_for_manual_captcha_solve(page, timeout_seconds: int) -> bool:
    """Wait for CAPTCHA to be solved - by NopeCHA extension or manually.

    Gives up early when the page is a WAF block, or when no CAPTCHA widget has
    appeared within ``_NO_WIDGET_GRACE`` seconds — in both cases waiting out the
    full timeout only burns minutes per row and makes the log look like an endless
    stream of fresh CAPTCHAs."""
    logger.info("=" * 50)
    logger.info("[CAPTCHA] CAPTCHA/Challenge detected!")
    logger.info("[CAPTCHA] Waiting for your extension or manual solve...")
    logger.info(f"[CAPTCHA] Timeout: {timeout_seconds}s - solve it in the browser window")
    logger.info("=" * 50)

    start = asyncio.get_event_loop().time()
    while asyncio.get_event_loop().time() - start < timeout_seconds:
        elapsed = asyncio.get_event_loop().time() - start
        try:
            state = await page_state(page)
            if state == OK:
                logger.info(f"[CAPTCHA] Challenge resolved after {elapsed:.1f}s")
                return True
            if state == BLOCKED:
                logger.error(f"[CAPTCHA] This is a Cloudflare BLOCK page, not a solvable "
                             f"challenge — giving up after {elapsed:.1f}s.")
                return False
            if elapsed >= _NO_WIDGET_GRACE:
                content = (await page.content())[:6000]
                if not has_solvable_widget(content):
                    logger.error(
                        f"[CAPTCHA] No CAPTCHA widget appeared in {elapsed:.0f}s — the site "
                        "is soft-blocking this IP rather than offering a solvable challenge.")
                    return False
        except Exception as e:
            logger.debug(f"[CAPTCHA] Check error (normal during navigation): {e}")
        await asyncio.sleep(3)

    logger.error(f"[CAPTCHA] Timed out after {timeout_seconds}s — challenge not solved")
    return False


async def wait_for_challenge_to_clear(page, seconds: int = 45) -> bool:
    """Poll until the challenge is *stably* gone, not just momentarily absent.

    Cloudflare's JS challenge passes and then reloads the page, so a single check
    right after the solve still sees "Just a moment..." and reports failure —
    which is how a search that would have succeeded got recorded as
    CHALLENGE_FAILED. Requiring two clear reads a second apart rides out that
    reload."""
    for _ in range(max(1, seconds // 3)):
        # page_state (not `not is_cloudflare_challenge`) because a blank page
        # mid-navigation is UNKNOWN, not cleared — mistaking it for cleared is
        # what produced "resolved" immediately followed by "still on challenge".
        if await page_state(page) == OK:
            await asyncio.sleep(1)
            if await page_state(page) == OK:
                return True
        await asyncio.sleep(3)
    return False


async def log_public_ip(page, proxy_server: str = "") -> str | None:
    """Fetch and log the current outbound public IP (same services and fallback
    order as the TPS flow — see browser_search.IP_CHECK_URLS)."""
    from web_crawler.browser_search import log_public_ip as _log_public_ip
    return await _log_public_ip(page, proxy_server)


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
    if street_field is None:
        return ("Address panel has no visible address box — selectors may be stale "
                "(re-check with tools/dump_search_form.py --source cyber).")

    if "," not in city_state:
        return (f"Location is {city_state!r} but this site needs 'City, State' — "
                f"the input row is missing its city or state.")

    # Current layout: one box for the whole address. Short ceiling — the box
    # either exists in the visible panel or this is the single-field page.
    city_field = await first_visible(panel, CITY_INPUT_SELECTOR, timeout=500)
    if city_field is None:
        return await _fill_single_address_box(street_field, address, city_state)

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


def single_address_query(address: str, city_state: str) -> str:
    """Pure: the text for the site's single address box — "<street>, <City, ST>",
    exactly what its own autocomplete writes there."""
    return f"{(address or '').strip()}, {(city_state or '').strip()}"


async def _fill_single_address_box(field, address, city_state) -> str:
    """Type the whole address into the single box and read it back."""
    expected = single_address_query(address, city_state)
    problems = []
    for attempt, dismiss in ((1, "blur"), (2, "none")):
        await fill_input(field, expected, "Address", dismiss=dismiss)
        actual = await read_values({"Address": field})
        problems = check_fields_landed({"Address": expected}, actual)
        if not problems:
            logger.info(f"[SEARCH] Filled address box: {expected!r}")
            return "OK"
        logger.warning(f"[SEARCH] Address box did not fill as expected on attempt "
                       f"{attempt}: {'; '.join(problems)}")
    return "Could not put the address into the search box: " + "; ".join(problems)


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


async def _goto_address_results(page, street, city, state, settings) -> str:
    """Navigate straight to the address-results URL for *street*.

    Returns "OK", or a sentinel string the caller should return as-is
    ("CHALLENGE_FAILED" / "INPUT_ERROR" / None-equivalent "FAILED" handling).
    """
    from web_crawler.config import CYBER_TARGET_URL

    target_url = cyber_address_url(street, city, state, base=CYBER_TARGET_URL.rstrip("/"))
    logger.info(f"[SEARCH] Navigating to the address results URL: {target_url}")
    try:
        await page.goto(target_url, wait_until="domcontentloaded",
                        timeout=settings.page_load_timeout)
    except Exception as e:
        logger.error(f"[SEARCH] Address results URL failed to load: {e}")
        return "PROXY_FAILED" if is_proxy_error(str(e)) else "FAILED"
    if await is_hard_block(page):
        logger.error(f"[SEARCH] Results page blocked — "
                     f"{block_guidance('cyberbackgroundchecks', settings.proxy_server, await blocked_because_rate_limited(page))}")
        return "IP_BLOCKED"
    if await is_cloudflare_challenge(page):
        if not await wait_for_manual_captcha_solve(page, settings.captcha_solve_timeout):
            return "IP_BLOCKED" if await is_hard_block(page) else "CHALLENGE_FAILED"
    if await is_blocked(page):
        logger.warning("[SEARCH] Blocked on the address results URL")
        return "FAILED"
    if not cyber_url_carries_query(page.url, street, city, state):
        logger.error(f"[SEARCH] The site would not accept this address "
                     f"(landed on {page.url}) — recording an input error.")
        return "INPUT_ERROR"
    return "OK"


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
    status = None
    try:
        response = await page.goto(address_url, wait_until="domcontentloaded",
                                   timeout=page_timeout)
        status = response.status if response is not None else None
        if not await wait_for_any(page, FORM_READY_SELECTOR, timeout=10000):
            logger.debug("[SEARCH] Search form not visible yet (possible challenge page)")
    except Exception as e:
        logger.error(f"[SEARCH] Failed to load the address search page: {e}")
        # A broken proxy (bad login, refused tunnel) fails every row the same
        # way — say so, so the run switches proxy instead of failing them all.
        return "PROXY_FAILED" if is_proxy_error(str(e)) else None

    # A Cloudflare *block* is not a CAPTCHA: report it at once rather than
    # waiting for a widget that will never appear.
    if await is_hard_block(page, status):
        logger.error(f"[SEARCH] {block_guidance('cyberbackgroundchecks', settings.proxy_server,
                                     await blocked_because_rate_limited(page))}")
        return "IP_BLOCKED"

    # Step 2: Handle Cloudflare challenge
    if await is_cloudflare_challenge(page):
        logger.info("[SEARCH] Cloudflare challenge detected, waiting for solve...")
        solved = await wait_for_manual_captcha_solve(page, settings.captcha_solve_timeout)
        if not solved:
            # A challenge still standing after the whole budget is not going to be
            # solved on this IP (NopeCHA solves a real Turnstile in seconds), so
            # report it as blocked and let the caller switch IP rather than spend
            # the row's remaining attempts on the same wall.
            if await is_blocked_or_soft_blocked(page) or await page_state(page) == CHALLENGE:
                logger.error(
                    f"[SEARCH] {block_guidance('cyberbackgroundchecks', settings.proxy_server,
                                     await blocked_because_rate_limited(page))}")
                return "IP_BLOCKED"
            logger.error("[SEARCH] Could not solve Cloudflare challenge (timed out)")
            return "CHALLENGE_FAILED"
        logger.info("[SEARCH] Waiting for page to settle after CAPTCHA solve...")
        await wait_for_any(page, FORM_READY_SELECTOR, timeout=15000)
        # Poll rather than check once: the challenge reloads the page as it
        # passes, so an immediate check still sees the interstitial.
        if not await wait_for_challenge_to_clear(page, 45):
            if await is_blocked_or_soft_blocked(page):
                logger.error(f"[SEARCH] The challenge will not clear for this IP — "
                             f"{block_guidance('cyberbackgroundchecks', settings.proxy_server,
                                     await blocked_because_rate_limited(page))}")
                return "IP_BLOCKED"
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

    # Step 7: Post-search Cloudflare or blocks.
    # A block first: Cloudflare blocks this site's results URLs on IPs it let
    # through to the search page (measured: "Attention Required! | Cloudflare"
    # right after a good submit). is_cloudflare_challenge() also matches that
    # title, so without this the row waited on a "CAPTCHA" with nothing to solve
    # and retried the same blocked IP three times instead of rotating.
    if await is_hard_block(page):
        logger.error(f"[SEARCH] Results page blocked — "
                     f"{block_guidance('cyberbackgroundchecks', settings.proxy_server, await blocked_because_rate_limited(page))}")
        return "IP_BLOCKED"
    if await is_cloudflare_challenge(page):
        logger.info("[SEARCH] Post-search Cloudflare challenge — waiting for solve...")
        solved = await wait_for_manual_captcha_solve(page, settings.captcha_solve_timeout)
        if not solved:
            return None
        await wait_for_any(page, RESULTS_READY_SELECTOR, timeout=10000)

    if await is_blocked(page):
        logger.warning("[SEARCH] Blocked after search submission")
        return None

    # Step 7b: Confirm we actually landed on the results page for OUR address.
    # search('SearchByAddress') navigates to /address/<street>/<city>/<state>, so
    # the URL is the receipt that our data was what got searched.
    #
    # The site-error check lives *inside* this branch on purpose: results pages
    # can carry their own visible .alert banners, and treating one of those as a
    # rejected input would mark a perfectly good row INPUT_ERROR. An input
    # rejection keeps us on the search page — i.e. exactly the case where the URL
    # does not carry our query.
    if not cyber_url_carries_query(page.url, address, city, state):
        site_error = await site_error_message(page, SITE_ERROR_SELECTOR)
        if site_error:
            logger.error(f"[SEARCH] Site rejected the search input: {site_error} "
                         f"(street={address!r}, city/state={city_state!r})")
            return "INPUT_ERROR"
        landed = await _goto_address_results(page, address, city, state, settings)
        if landed == "FAILED":
            return None
        if landed != "OK":
            return landed
        await wait_for_any(page, RESULTS_READY_SELECTOR, timeout=el_timeout)

    # Step 7c-ii: A unit number ("… #260") cannot survive this site's URL scheme
    # — its own handler puts the street in the path unescaped, so everything from
    # the "#" onward becomes a fragment and the server only ever sees the prefix.
    # Retry at building level rather than reporting a failure we know is
    # structural; the row is still scored against the target name.
    if (await is_no_results_page(page)) and has_unit_designator(address):
        building = strip_unit_designator(address)
        logger.warning(f"[SEARCH] No results for {address!r} — this site cannot search a "
                       f"unit number, retrying at building level: {building!r}")
        landed = await _goto_address_results(page, building, city, state, settings)
        if landed in ("IP_BLOCKED", "PROXY_FAILED"):
            return landed
        if landed == "OK":
            await wait_for_any(page, RESULTS_READY_SELECTOR, timeout=el_timeout)

    # Step 7d: Genuinely empty result set
    if await is_no_results_page(page):
        logger.info("[SEARCH] Site reports no results for this address")
        return "NO_RESULTS"

    # Step 8: Score the person cards and open the best-matching one.
    #
    # Two traps in this page, both verified against the live results HTML:
    #   - The FIRST .card.card-hover is the "Current Address Property Summary"
    #     (bedrooms, year built, …), not a person — so cards are filtered to
    #     those that actually carry a VIEW DETAILS button.
    #   - Each person card also links to their relatives and associates, all
    #     /detail/ URLs (classes "relative"/"associate"). Taking the card's first
    #     <a> would open a relative's profile, so only the .btn-primary VIEW
    #     DETAILS link counts as that card's own profile.
    match_score = None
    card_best_name = ""
    try:
        cards = page.locator(PERSON_CARD_SELECTOR)
        count = await cards.count()
        total = ""
        try:
            label = page.locator(TOTAL_RESULTS_SELECTOR).first
            if await label.count() > 0:
                total = " ".join((await label.inner_text()).split())
        except Exception:
            pass
        logger.info(f"[SEARCH] Results page: {count} person card(s)"
                    + (f" — {total}" if total else ""))

        if count == 0:
            logger.warning("[SEARCH] No person cards on the results page — "
                           "extracting from the current page instead.")
        else:
            best_score, best_link, best_name = -1, None, ""
            for i in range(count):
                card = cards.nth(i)
                # .name-given is queried on its own, NOT as part of a comma union:
                # a union locator resolves in DOM order and the h2 precedes its
                # own .name-given child, so `.first` picked the h2 and dragged
                # "Age: 45" into the name — which drags the match score down.
                card_name = ""
                given = card.locator(CARD_GIVEN_NAME_SELECTOR)
                if await given.count() > 0:
                    card_name = await given.first.inner_text()
                if not card_name.strip():
                    fallback = card.locator(CARD_NAME_SELECTOR)
                    if await fallback.count() > 0:
                        card_name = await fallback.first.inner_text()
                    else:
                        card_name = await card.inner_text()
                card_name = strip_age(card_name.split("\n")[0])

                final_score = score_name_match(target_name, card_name)
                if final_score > best_score:
                    best_score = final_score
                    best_link = card.locator(CARD_DETAIL_LINK_SELECTOR).first
                    best_name = card_name

            logger.info(f"[SEARCH] Best match: '{best_name}' with score {best_score:.2f} "
                        f"(Target: '{target_name}')")
            match_score = best_score
            card_best_name = best_name
            if match_score < settings.min_match_score:
                logger.warning(f"[SEARCH] Score {match_score:.2f} is below min_match_score "
                               f"({settings.min_match_score}) — result flagged LOW_CONFIDENCE")

            if best_link is not None and await best_link.count() > 0:
                await click_button(best_link, el_timeout, f"VIEW DETAILS for {best_name!r}")
                await page.wait_for_load_state("domcontentloaded", timeout=page_timeout)
                await wait_for_any(page, DETAIL_READY_SELECTOR, timeout=el_timeout)
                logger.info(f"[SEARCH] Opened the profile for '{best_name}'")
                if await is_cloudflare_challenge(page):
                    if not await wait_for_manual_captcha_solve(
                            page, settings.captcha_solve_timeout):
                        return "CHALLENGE_FAILED"
            else:
                logger.warning(f"[SEARCH] Card for '{best_name}' has no VIEW DETAILS link — "
                               "extracting from the results page instead.")
    except Exception as e:
        logger.warning(f"[SEARCH] Error finding/clicking results: {e}")

    # Step 9: Extract the profile, then score the person we ACTUALLY landed on.
    #
    # Re-scoring here rather than trusting the card's score is what keeps a row
    # honest: the two can disagree — a results page whose best card read
    # "Adela Sorto" opened a profile for "Adela Aleman" — and it is the extracted
    # name whose phones and addresses get written to the row, so that is the name
    # the score must describe.
    data = await extract_profile_data(page)
    if isinstance(data, dict):
        extracted_name = (data.get("Agent Name") or "").strip()
        if extracted_name:
            profile_score = score_name_match(target_name, extracted_name)
            if match_score is not None and abs(profile_score - match_score) >= 0.15:
                logger.warning(
                    f"[SEARCH] The opened profile is {extracted_name!r} but the chosen card "
                    f"read {card_best_name!r} — scoring the profile actually extracted "
                    f"({profile_score:.2f} instead of {match_score:.2f}).")
            match_score = profile_score
        if match_score is not None:
            data["Match Score"] = f"{match_score:.2f}"
            data["Status"] = (STATUS_SUCCESS if match_score >= settings.min_match_score
                              else STATUS_LOW_CONFIDENCE)
        else:
            data["Match Score"] = ""
            data["Status"] = STATUS_SUCCESS
    return data