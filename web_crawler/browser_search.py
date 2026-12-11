# ============================================================
# browser_search.py — Async search flow + page-state detection
# ============================================================
"""The Playwright-driven search: navigate, fill the address form, submit, pick
the best-matching result card, and hand the detail page to the extractor.

Page-state helpers (``is_cloudflare_challenge``, ``is_no_results_page``,
``is_blocked``) take only a page object and no settings, so they're easy to
unit-test against a fake page.
"""

import asyncio
import logging

from web_crawler.challenge import (
    BLOCKED, CHALLENGE, OK, UNKNOWN, block_guidance, classify_page,
    has_solvable_widget, is_proxy_error, is_rate_limited, is_site_check, is_soft_block,
)
from web_crawler import notify
from web_crawler.extractor import extract_profile_data
from web_crawler.form_fill import (
    click_button, fill_input, first_visible, read_values, site_error_message,
)
from web_crawler.form_input import (
    address_fields_landed,  # noqa: F401 — re-exported: the flow's boolean view of a good fill
    check_fields_landed, city_state_query, tps_address_url, tps_url_carries_query,
)
from web_crawler.records import (
    STATUS_LOW_CONFIDENCE, STATUS_SUCCESS, has_no_results_marker, score_name_match,
)
from web_crawler.timing import (
    PHASE_CAPTCHA, PHASE_EXTRACT, PHASE_FORM, PHASE_NAVIGATE, PHASE_RESULTS,
    PHASE_SUBMIT, RowTimer,
)

logger = logging.getLogger(__name__)

# Selector that indicates the address search form has loaded and is usable.
FORM_READY_SELECTOR = (
    'input[name="StreetAddress"], input[name="Name"], '
    '#searchTypes, input[placeholder*="Address" i]'
)

# ── The homepage's search widgets (verified against the live markup) ─────────
# The page ships FIVE sibling panels (Name / Phone / Address / Email /
# Neighbors) inside one <form id="searchForm-d">, plus two more complete copies
# for the mobile layouts (#searchForm-m). Address panels are the ones with the
# .search-form-address class — note that the *Neighbors* panel also contains an
# input[name="StreetAddress"], which is why every locator below is scoped to the
# address panel instead of using a page-wide `.first`.
ADDRESS_PANEL_SELECTOR = '.search-form-address'
STREET_INPUT_SELECTOR = 'input[name="StreetAddress"]'
CITY_INPUT_SELECTOR = 'input[name="CityStateZip"]'
# The desktop search-type switcher: <span id="searchTypeAddress-d"
# class="search-type-addr search-type" data-search-type="address">. These are
# spans with jQuery-bound handlers (no onclick attribute), and the selected one
# is marked with .search-type-selected — which is also what the site's
# submitForm() reads to decide it should search by address.
ADDRESS_TAB_SELECTOR = (
    '#searchTypeAddress-d, #searchTypeAddress-m, '
    '[data-search-type="address"], .search-type-addr, '
    'button[onclick*="clickSearchTypeButton(\'address\')"]'
)
ADDRESS_TAB_ACTIVE_SELECTOR = '.search-type-addr.search-type-selected'
# The site's own inline validation message (e.g. "Street address is required").
SITE_ERROR_SELECTOR = '.error-message'
# How long to give a challenge page to produce a solvable widget before
# concluding it's a soft block. Measured: a real challenge shows its widget /
# challenge-platform script within a couple of seconds.
_NO_WIDGET_GRACE = 30
# CAPTCHA wait cadence: poll often enough to resume promptly after the click,
# and re-notify slowly enough not to be maddening.
_CAPTCHA_POLL = 2
_CAPTCHA_RENOTIFY = 20
# Re-issued challenges are NOT a reason to give up any more. Measured live
# 2026-12-08 on a datacenter proxy: Cloudflare set cf_clearance and re-challenged
# twice, then let the page through on the THIRD round (~55s). The old cap of 2
# quit one round before success, called the IP "blocked", rotated proxy and threw
# the clearance away — restarting the whole loop on another datacenter IP. The
# cap now lives in Settings.challenge_max_reissues (0 = no cap, the default); a
# real block page still ends the wait immediately.
# Happy-path waits. These are ceilings, not sleeps — each returns the instant the
# page is ready — but a ceiling that is too generous is what turns a missing
# element into ten idle seconds, so the ones on the fast path are kept tight.
_FORM_READY_WAIT = 8000      # homepage search widget
_PANEL_READY_WAIT = 4000     # address panel after the tab click
_FIELD_WAIT = 2500           # an input that should already be in the DOM
# Selector that indicates a results list or a profile detail page has loaded.
RESULTS_READY_SELECTOR = '.card, .person-detail, .result-item'
# Selector that indicates a profile detail page (the page we extract from) loaded.
# (No `script[type="application/ld+json"]` here: a <script> is never visible, and
# as the first match in document order it used to stall every detail wait 15s.)
DETAIL_READY_SELECTOR = 'h1, .person-detail'
# Ceiling for the fallback clicks on a results entry. Playwright's default (30s)
# turned one unclickable element into half a minute of nothing.
_CLICK_FALLBACK_WAIT = 5000

# Phrases the site shows on a genuinely empty result set. Detection requires a
# marker phrase (not just "0 cards found") so a selector drift can't silently
# turn every row into NOT_FOUND.
NO_RESULTS_MARKERS = (
    "no results found",
    "0 records found",
    "we could not find any records",
    "did not return any results",
    "couldn't find any results",
    "no records were found",
)


# One in-page read instead of several. page.content() serialises the WHOLE DOM
# and ships it over CDP — on a results page that is megabytes, and the old code
# did it three or four times per row (challenge check, block check, no-results
# check). This slices inside the page and transfers a few KB, which is the
# biggest per-row saving available without changing what we look at.
_PROBE_JS = """
() => ({
  title: document.title || '',
  head: (document.documentElement ? document.documentElement.outerHTML : '').slice(0, 6000),
  text: (document.body ? document.body.innerText : '').slice(0, 20000),
  url: location.href,
})
"""


async def probe_page(page) -> dict:
    """Title + first 6KB of HTML + visible text + URL, in one round trip.

    Returns {} when the page cannot be read (navigating, closed); callers treat
    that as "unknown", never as a good page."""
    try:
        return (await page.evaluate(_PROBE_JS)) or {}
    except Exception as e:
        logger.debug(f"[SEARCH] Page probe failed: {e}")
        return {}


async def is_cloudflare_challenge(page) -> bool:
    """Check if the current page is a Cloudflare challenge/block page.

    Detects both the classic interstitials ("Just a moment", "Checking your
    browser") and the interactive CAPTCHA challenge truepeoplesearch serves to
    flagged (e.g. datacenter-proxy) IPs, whose title is "Captcha Challenge" and
    whose URL carries a Cloudflare challenge token (``__cf_chl_rt_tk=…``). That
    CAPTCHA page embeds the real search form in the DOM, so a form-selector
    check alone is NOT enough to tell it apart — the URL token / title are."""
    try:
        # URL challenge token is the most reliable signal: it's present even
        # when the page embeds the normal form behind the challenge overlay.
        url = (getattr(page, "url", "") or "").lower()
        if "__cf_chl" in url or "cf_chl_rt_tk" in url:
            return True
        # truepeoplesearch's own /more/check page is answered the same way: it is
        # something a person solves, and the run must wait for it.
        if is_site_check(url=url):
            return True
        title = (await page.title()).lower()
        content = (await page.content())[:3000].lower()
        if is_site_check(title=title, content=content):
            return True
        if "just a moment" in title:
            return True
        if "attention required" in title:
            return True
        if "captcha challenge" in title or "captcha" in title:
            return True
        if "cf-challenge-running" in content or "challenge-form" in content:
            return True
        if "checking your browser" in content or "verify you are human" in content:
            return True
        return False
    except Exception:
        return False


async def is_no_results_page(page) -> bool:
    """True on the site's 'no results' page. A genuinely empty result set should
    be recorded as NOT_FOUND and not retried."""
    probe = await probe_page(page)
    # Not a plain substring test: "0 records found" is inside "20 records found".
    return has_no_results_marker(probe.get("text") or "", NO_RESULTS_MARKERS)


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
    """Wait until ANY element matching the (comma-separated) CSS selector is
    visible. Returns True if found, False on timeout — never raises.

    Not ``page.wait_for_selector(selector, state="visible")``: that latches onto
    the FIRST match in document order and waits for *that one* to become
    visible. Measured 2026-12-08: on every profile page the first match of
    DETAIL_READY_SELECTOR is the JSON-LD ``<script>`` in <head> (never visible),
    and on every results page the first ``.card`` is the hidden "Search
    Neighbors" modal — so both waits ran their full 15s ceiling on every row
    while the page had been ready for over ten seconds. Filtering to visible
    elements first makes the wait return the moment any of them shows."""
    try:
        await page.locator(selector).filter(visible=True).first.wait_for(
            state="visible", timeout=timeout)
        return True
    except Exception:
        return False


# Results are ready when the page states its count ("23 records found for …") or
# shows an entry's "View Details" — read from the text, so it holds whatever
# markup TPS wraps its result entries in (they are no longer `.card`s; the one
# `.card` left on the page is the hidden "Search Neighbors" modal).
_RESULTS_READY_JS = r"""() => {
  const t = document.body ? document.body.innerText : '';
  return /\brecords? found\b/i.test(t) || /view details/i.test(t)
      || /could not find any records|no records were found|no results found/i.test(t);
}"""


async def wait_for_results(page, timeout: int) -> bool:
    """Wait until the results page has rendered its count / entries (or its
    no-results message). Returns False on timeout — never raises."""
    try:
        await page.wait_for_function(_RESULTS_READY_JS, timeout=timeout)
        return True
    except Exception:
        return await wait_for_any(page, RESULTS_READY_SELECTOR, timeout=500)


def pick_dwell(low: float, high: float, scale: float = 1.0, rng=None) -> float:
    """Pure: how long to linger on a page, in seconds.

    A random value in [low, high] times *scale*, never negative. Lingering
    replaced the accidental 15s dead waits above with a deliberate, randomised
    "reading" pause, so the row is faster but does not jump straight from page
    to page; *scale* (``--dwell-scale``) shrinks or stretches it in one knob."""
    import random
    rng = rng or random
    low, high = (low or 0.0), (high or 0.0)
    if high < low:
        low, high = high, low
    return max(0.0, rng.uniform(low, high) * (scale if scale is not None else 1.0))


async def linger(settings, which: str) -> float:
    """Pause like a reader on the current page. *which* is "results" or
    "detail"; the bounds come from Settings (``results_dwell_*`` /
    ``detail_dwell_*``)."""
    seconds = pick_dwell(getattr(settings, f"{which}_dwell_min", 0.0),
                         getattr(settings, f"{which}_dwell_max", 0.0),
                         getattr(settings, "dwell_scale", 1.0))
    if seconds > 0:
        logger.info(f"[SEARCH] Reading the {which} page for {seconds:.1f}s")
        await asyncio.sleep(seconds)
    return seconds


async def page_state(page, status: int = None) -> str:
    """Classify the current page as OK / CHALLENGE / BLOCKED.

    See :mod:`web_crawler.challenge`: a solvable challenge and an outright IP
    block both arrive as HTTP 403 Cloudflare pages, and only the page's wording
    tells them apart."""
    probe = await probe_page(page)
    if not probe:
        # A page that can't be read (navigating, closed) is NOT a cleared page.
        return UNKNOWN
    return classify_page(title=probe.get("title", ""),
                         content=probe.get("head", "") + probe.get("text", "")[:4000],
                         url=probe.get("url") or getattr(page, "url", "") or "",
                         status=status)


async def light_state(page, status: int = None) -> str:
    """Classify using only the URL and the title — no ``evaluate``.

    Used while a CAPTCHA is on screen. ``probe_page`` runs a JS ``evaluate``,
    which is a ``Runtime`` round trip into the page; doing that every couple of
    seconds *while Cloudflare's Turnstile is measuring the client* is both
    unnecessary and a plausible way to look automated. The URL and the title are
    enough to see a challenge clear (the page reloads into a differently-titled
    document), and the full probe is only used to confirm.
    """
    try:
        title = await page.title()
    except Exception:
        return UNKNOWN
    url = getattr(page, "url", "") or ""
    state = classify_page(title=title, content="", url=url, status=status)
    # With no body to look at, a title-less page tells us nothing either way.
    if state == OK and not (title or "").strip():
        return UNKNOWN
    return state


async def is_hard_block(page, status: int = None) -> bool:
    """True when the IP is being refused (Cloudflare block or the site's own
    rate limiter) rather than challenged."""
    return await page_state(page, status) == BLOCKED


async def blocked_because_rate_limited(page) -> bool:
    """True when the wall is the SITE's throttle rather than Cloudflare's, so the
    log can name the real cause (and the remedy differs in wording only)."""
    probe = await probe_page(page)
    return is_rate_limited(title=probe.get("title", ""), content=probe.get("head", ""),
                           url=probe.get("url") or getattr(page, "url", "") or "")


async def is_blocked_or_soft_blocked(page) -> bool:
    """True for a hard block OR a widget-less challenge that never clears.

    Both mean "this exit IP is not getting through", which the caller answers by
    switching IP — not by spending the row's remaining retries."""
    probe = await probe_page(page)
    if not probe:
        return False
    state = classify_page(title=probe.get("title", ""), content=probe.get("head", ""),
                          url=probe.get("url", ""))
    if state == BLOCKED:
        return True
    return is_soft_block(state, probe.get("head", ""))


def site_check_hint(source: str) -> str:
    """Pure: what the operator has to do on a site's own check page (TPS's
    /more/check, FPS's /bot-check) — named for the site actually being scraped."""
    if (source or "").lower() in ("fps", "fastpeoplesearch"):
        return ("FastPeopleSearch's own check: complete what it asks for in the "
                "Chrome window (NopeCHA may not solve it).")
    return ("TruePeopleSearch's own check: tap the shapes it asks for "
            "(step 2 is a picture puzzle NopeCHA cannot solve).")


async def wait_until_captcha_solved(page, settings, row_label: str = "",
                                    timer=None, source: str = "truepeoplesearch") -> bool:
    """Hold the run until the CAPTCHA is actually solved — notifying the operator.

    This is the truepeoplesearch policy: a CAPTCHA is not a reason to give up on
    a row, it is a reason to *stop and ask*. Skipping ahead wastes the row and
    (worse) risks recording a challenge page as "no results", so the wait is
    unbounded by default (``captcha_solve_timeout <= 0``) and the operator is
    notified — toast, beep, and the Chrome window brought forward — then nudged
    again every ``_CAPTCHA_RENOTIFY`` seconds for as long as it takes.

    A **block** is still not waited on: there is nothing to solve on a WAF block
    or the site's rate-limit page, so those return False immediately and let the
    caller report IP_BLOCKED.

    Time spent here is charged to the CAPTCHA phase, never to work time, so it
    can't distort the speed measurements.
    """
    budget = settings.captcha_solve_timeout
    unlimited = budget is None or budget <= 0
    max_reissues = getattr(settings, "challenge_max_reissues", 0) or 0

    site_check = is_site_check(url=getattr(page, "url", "") or "")
    await notify.captcha_detected(
        page, row_label, source,
        hint=site_check_hint(source) if site_check else "")
    if unlimited:
        logger.warning("[CAPTCHA] Waiting indefinitely — the run will not move on "
                       "until this is solved.")
    else:
        logger.info(f"[CAPTCHA] Waiting up to {budget}s for the solve.")

    start = asyncio.get_event_loop().time()
    last_beep = 0.0
    reissues = 0          # times the challenge came back after appearing to go
    was_clearing = False
    while True:
        elapsed = asyncio.get_event_loop().time() - start
        if not unlimited and elapsed >= budget:
            logger.error(f"[CAPTCHA] Timed out after {budget}s — challenge not solved")
            if timer is not None:
                timer.add(PHASE_CAPTCHA, elapsed)
            return False
        try:
            state = await light_state(page)
            if state == OK:
                # Confirm with the full probe before believing it: the blank
                # moment between the challenge and the page it reloads into also
                # has no challenge markers.
                if await page_state(page) == OK:
                    if timer is not None:
                        timer.add(PHASE_CAPTCHA, elapsed)
                    await notify.captcha_cleared(elapsed)
                    return True
                was_clearing = True
            elif state == BLOCKED:
                logger.error("[CAPTCHA] This is a block page, not a solvable challenge — "
                             "there is nothing here to solve.")
                if timer is not None:
                    timer.add(PHASE_CAPTCHA, elapsed)
                return False
            elif state == CHALLENGE and not site_check and is_site_check(
                    url=getattr(page, "url", "") or ""):
                # Cloudflare passed and TPS's own check took over in the same
                # wait (not a re-issue) — tell the operator what this one needs.
                site_check = True
                was_clearing = False
                logger.warning(f"[CAPTCHA] Now on the site's own check page — "
                               f"{site_check_hint(source)}")
            elif state == CHALLENGE and was_clearing:
                # It looked solved and the challenge is back. On a datacenter IP
                # Cloudflare routinely does this once or twice before passing
                # (measured: through on round 3), so keep waiting — giving up
                # here is what threw away a nearly-earned clearance. Only an
                # explicit cap (challenge_max_reissues > 0) stops the wait.
                was_clearing = False
                reissues += 1
                logger.info(f"[CAPTCHA] The challenge was re-issued ({reissues}x). "
                            "Normal on datacenter IPs — it usually passes within 2-3 "
                            "rounds. Still waiting.")
                if max_reissues and reissues >= max_reissues:
                    logger.error(
                        f"[CAPTCHA] Re-issued {reissues}x, the configured limit "
                        "(challenge_max_reissues) — not waiting any longer.")
                    if timer is not None:
                        timer.add(PHASE_CAPTCHA, elapsed)
                    return False
        except Exception as e:
            logger.debug(f"[CAPTCHA] Check error (normal during navigation): {e}")

        if notify.should_beep_again(elapsed, last_beep, _CAPTCHA_RENOTIFY):
            last_beep = elapsed
            await notify.captcha_still_waiting(page, elapsed, row_label)
        await asyncio.sleep(_CAPTCHA_POLL)


async def wait_for_solve(page, settings, row_label: str = "", timer=None,
                         source: str = "truepeoplesearch") -> bool:
    """Wait for whatever check is on screen, using the run's CAPTCHA policy.

    With ``captcha_block_until_solved`` (the TPS default) that is the notifying,
    pause-the-run wait; otherwise the bounded manual-solve wait. One entry point
    so every place a check can appear — homepage, after submit, the direct-URL
    fallback, in front of a profile page — behaves the same."""
    if getattr(settings, "captcha_block_until_solved", False):
        return await wait_until_captcha_solved(page, settings, row_label, timer, source)
    return await wait_for_manual_captcha_solve(page, settings.captcha_solve_timeout)


async def wait_for_manual_captcha_solve(page, timeout_seconds: int) -> bool:
    """Wait for the CAPTCHA to be solved — by the NopeCHA extension or manually.
    Polls every 3 seconds. Returns True if resolved, False on timeout.

    Bails out early on two states where waiting provably cannot help, instead of
    burning the whole timeout (which, at 300s × 3 attempts, is 15 minutes per
    row and reads in the log as "the CAPTCHA keeps coming back"):

    - the page turns into a WAF **block** page (no widget exists to solve), or
    - after ``_NO_WIDGET_GRACE`` seconds there is still no CAPTCHA widget and no
      challenge-platform script on the page — a soft block wearing a
      "Just a moment..." title.
    """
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
                             f"challenge — giving up after {elapsed:.1f}s instead of "
                             f"waiting {timeout_seconds}s.")
                return False
            if elapsed >= _NO_WIDGET_GRACE:
                content = (await page.content())[:6000]
                if not has_solvable_widget(content):
                    logger.error(
                        f"[CAPTCHA] No CAPTCHA widget appeared in {elapsed:.0f}s — the site "
                        "is soft-blocking this IP rather than offering a challenge to "
                        "solve. Not waiting out the full timeout.")
                    return False
        except Exception as e:
            logger.debug(f"[CAPTCHA] Check error (normal during navigation): {e}")
        await asyncio.sleep(3)

    logger.error(f"[CAPTCHA] Timed out after {timeout_seconds}s — challenge not solved")
    return False


async def wait_for_challenge_to_clear(page, seconds: int = 45) -> bool:
    """Poll until the challenge is *stably* gone, not just momentarily absent.

    Cloudflare's JS challenge passes and then reloads the page, so a single check
    immediately after the solve still sees "Just a moment..." / the CAPTCHA title
    and reports failure — which turned searches that would have succeeded into
    CHALLENGE_FAILED rows. Requiring two clear reads a second apart rides out
    that reload."""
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
    """Fetch and log the current outbound public IP, so you can confirm the
    proxy (if configured) is actually taking effect.

    IMPORTANT: this navigates the *page* (``page.goto``) rather than using
    ``page.request`` — Playwright's ``page.request`` is a Node-side HTTP client
    that bypasses Chrome's ``--proxy-server``, so it always reports the direct
    IP and gives a false reading. A real navigation goes through Chrome's
    network stack, which is the same path the scrape uses, so the IP it reports
    is the one the target site actually sees.
    """
    tag = f"via proxy {proxy_server}" if proxy_server else "direct connection"
    errors = []
    for url in IP_CHECK_URLS:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=15000)
            ip = parse_ip_body(await page.inner_text("body"))
        except Exception as e:
            errors.append(f"{url.split('/')[2]}: {str(e).splitlines()[0][:80]}")
            continue
        if ip:
            logger.info(f"[IP] Outbound IP: {ip} ({tag})")
            return ip
        errors.append(f"{url.split('/')[2]}: no IP in the response")
    # Every service failed. With a proxy that is usually the proxy itself, but
    # not always (they have been seen refusing just one IP-check host).
    logger.warning(f"[IP] Could not determine the outbound IP ({tag}): " + "; ".join(errors))
    return None


# IP-check services, tried in order. NOT api.ipify.org first: measured
# 2026-12-08, every proxy in proxies.txt RESETs a tunnel to that one host while
# tunnelling everything else (truepeoplesearch included) fine — so the run
# logged "the proxy may be down" for working proxies, and with the IP unknown
# the cf_clearance-vs-IP bookkeeping (cli.should_clear_cf_cookies) went blind.
IP_CHECK_URLS = (
    "https://ifconfig.me/ip",
    "https://api.ipify.org?format=json",
    "https://icanhazip.com/",
)


def parse_ip_body(body) -> str | None:
    """Pure: pull a public IP out of an IP-check response (plain text or the
    ``{"ip": ...}`` JSON shape). Returns None unless it really is an address."""
    import ipaddress
    import json

    text = (body or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            text = str(data.get("ip") or "")
    except ValueError:
        pass
    text = text.strip().split()[0] if text.strip() else ""
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None


async def drop_challenge_cookies(page) -> int:
    """Delete this site's in-progress challenge cookies (``cf_chl_*``).

    A challenge that was started and never completed leaves state behind, and
    handing that to the next challenge can make it fail again — one of the ways a
    CAPTCHA appears to "keep coming back". A *passed* clearance
    (``cf_clearance``) is left alone: that is the thing worth keeping."""
    try:
        context = page.context
        cookies = await context.cookies()
    except Exception:
        return 0
    targets = [c for c in cookies
               if (c.get("name") or "").startswith("cf_chl")
               and "truepeoplesearch" in (c.get("domain") or "")]
    if not targets:
        return 0
    try:
        session = await context.new_cdp_session(page)
        for cookie in targets:
            await session.send("Network.deleteCookies", {
                "name": cookie["name"], "domain": cookie.get("domain"),
                "path": cookie.get("path", "/")})
        await session.detach()
        logger.debug(f"[SEARCH] Dropped {len(targets)} stale challenge cookie(s)")
        return len(targets)
    except Exception as e:
        logger.debug(f"[SEARCH] Could not drop challenge cookies: {e}")
        return 0


def can_search_from(url: str, title: str = "") -> bool:
    """Pure: is the current page a normal truepeoplesearch page whose own search
    bar the next row can use, instead of reloading the homepage?

    Every TPS page (results, profile, homepage) carries the same search widget
    as the homepage — the results page even keeps the Address tab selected — so
    typing the next address into it is what a person does, and it saves one of
    the three page loads per row. That matters because TPS rate-limits by
    request count per IP. Never from a check page, a block / rate-limit page, a
    blank (mid-navigation) page, or another site (the IP-check page)."""
    from urllib.parse import urlparse

    try:
        host = (urlparse(url or "").hostname or "").lower()
    except ValueError:
        return False
    if not (host == "truepeoplesearch.com" or host.endswith(".truepeoplesearch.com")):
        return False
    if not (title or "").strip():
        return False
    return classify_page(title=title, url=url) == OK


async def _search_bar_present(page) -> bool:
    """Quick check that the page shows the address search widget (or its tab)."""
    if await _visible_address_panel(page, timeout=500) is not None:
        return True
    return await first_visible(page, ADDRESS_TAB_SELECTOR, timeout=500) is not None


async def _try_search_bar_here(page, address, city, state, settings) -> bool:
    """Fill the current page's search bar for the next row. True when the
    address is in the boxes and ready to submit; False means "use the homepage"."""
    try:
        title = await page.title()
    except Exception:
        return False
    if not can_search_from(getattr(page, "url", "") or "", title):
        return False
    if not await _search_bar_present(page):
        logger.debug("[SEARCH] No search bar on this page — loading the homepage")
        return False
    if not await activate_address_tab(page, _CLICK_FALLBACK_WAIT):
        logger.info("[SEARCH] Could not switch this page's search bar to Address — "
                    "loading the homepage instead")
        return False
    filled = await fill_address_form(page, address, city, state, _CLICK_FALLBACK_WAIT)
    if filled != "OK":
        logger.info(f"[SEARCH] This page's search bar did not take the address ({filled}) "
                    "— loading the homepage instead")
        return False
    logger.info("[SEARCH] Searching from the current page's search bar (no homepage reload)")
    return True


async def search_property(page, target_name, address, city, state, settings,
                          row_label: str = "", timer=None, fresh: bool = False) -> dict | None:
    """Core scraping logic: navigate, fill form, submit, extract data.

    Returns an extracted data dict (with 'Status' and 'Match Score' set), or one
    of the sentinel strings "CHALLENGE_FAILED" / "NO_RESULTS" / "INPUT_ERROR",
    or None on failure. "INPUT_ERROR" specifically means the search data could
    not be placed into the site's address form (or the site rejected it), so the
    row's outcome says nothing about whether the person exists.
    """
    from web_crawler.config import TARGET_URL

    page_timeout = settings.page_load_timeout
    el_timeout = settings.element_timeout
    timer = timer if timer is not None else RowTimer()

    city_state = city_state_query(city, state)
    logger.info(f"[SEARCH] Looking up: {target_name} at {address}, {city_state}")

    # A previous attempt's half-finished challenge leaves cf_chl_* cookies behind.
    # Presenting those to a fresh challenge is a good way to fail it again, so
    # they go before we navigate. cf_clearance is deliberately NOT touched: a
    # valid one is what keeps later rows challenge-free.
    await drop_challenge_cookies(page)

    # Step 0: Search from the page we are already on, when it allows it. Saves a
    # homepage load (a third of the row's requests). Retries (*fresh*) always
    # start from a freshly loaded homepage, as before.
    if not fresh and getattr(settings, "reuse_search_page", True):
        timer.enter(PHASE_FORM)
        if await _try_search_bar_here(page, address, city, state, settings):
            return await _submit_and_finish(page, target_name, address, city, state,
                                            settings, row_label, timer)

    # Step 1: Navigate to the homepage
    timer.enter(PHASE_NAVIGATE)
    status = None
    try:
        response = await page.goto(TARGET_URL, wait_until="domcontentloaded",
                                   timeout=page_timeout)
        status = response.status if response is not None else None
        if not await wait_for_any(page, FORM_READY_SELECTOR, timeout=_FORM_READY_WAIT):
            logger.debug("[SEARCH] Search form not visible yet (possible challenge page)")
    except Exception as e:
        logger.error(f"[SEARCH] Failed to load homepage: {e}")
        # A broken proxy fails every row the same way: switch proxy instead.
        return "PROXY_FAILED" if is_proxy_error(str(e)) else None

    # Step 1b: A Cloudflare *block* is not a CAPTCHA. Report it immediately —
    # retrying or waiting only lengthens the block (see challenge.py).
    if await is_hard_block(page, status):
        logger.error(f"[SEARCH] {block_guidance('truepeoplesearch', settings.proxy_server,
                                     await blocked_because_rate_limited(page))}")
        return "IP_BLOCKED"

    # Step 2: Handle Cloudflare challenge — wait for extension/manual solve
    if await is_cloudflare_challenge(page):
        logger.info("[SEARCH] Cloudflare challenge detected.")
        if settings.captcha_block_until_solved:
            solved = await wait_until_captcha_solved(page, settings, row_label, timer)
        else:
            solved = await wait_for_manual_captcha_solve(page, settings.captcha_solve_timeout)
        if not solved:
            # A challenge still standing after the whole budget is not going to be
            # solved on this IP (NopeCHA solves a real Turnstile in seconds), so
            # report it as blocked and let the caller switch IP rather than spend
            # the row's remaining attempts on the same wall.
            if await is_blocked_or_soft_blocked(page) or await page_state(page) == CHALLENGE:
                logger.error(f"[SEARCH] {block_guidance('truepeoplesearch', settings.proxy_server,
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
                             f"{block_guidance('truepeoplesearch', settings.proxy_server,
                                     await blocked_because_rate_limited(page))}")
                return "IP_BLOCKED"
            logger.error("[SEARCH] Still on challenge page after solving")
            return "CHALLENGE_FAILED"

    # Step 3: Check for blocks
    if await is_blocked(page):
        logger.warning("[SEARCH] Page is blocked (403/Forbidden)")
        return None

    # Step 4: Switch to the Address search type, then fill and submit that panel.
    #
    # Everything about this step is dictated by the live markup (see
    # tools/dump_search_form.py, which prints it): the Address panel starts at
    # display:none, four *other* panels in the same form also contain
    # input[name="StreetAddress"]/[name="CityStateZip"], and the site's
    # submitForm() picks the search type from which .search-type span carries
    # .search-type-selected. So the tab must really be activated, and the fill
    # must be scoped to the visible address panel.
    timer.enter(PHASE_FORM)
    if not await activate_address_tab(page, el_timeout):
        logger.warning(
            "[SEARCH] Could not switch the homepage to Address mode — "
            "falling back to the site's own address-results URL.")
        return await search_by_address_url(page, target_name, address, city, state, settings,
                                           row_label, timer)

    filled = await fill_address_form(page, address, city, state, el_timeout)
    if filled != "OK":
        # Every attempt to type into the right boxes failed. Do NOT submit: an
        # empty/wrong form returns the site's "no results" page, which would be
        # recorded as fact. Report it as an input error instead.
        logger.error(f"[SEARCH] {filled}")
        return "INPUT_ERROR"

    return await _submit_and_finish(page, target_name, address, city, state,
                                    settings, row_label, timer)


async def _submit_and_finish(page, target_name, address, city, state, settings,
                             row_label: str = "", timer=None):
    """Steps 5–8, shared by the homepage path and the search-bar-here path:
    submit the filled address panel, classify what comes back, and process the
    results page."""
    page_timeout = settings.page_load_timeout
    el_timeout = settings.element_timeout
    timer = timer if timer is not None else RowTimer()

    # Step 5: Submit the address panel's own button (#btnSubmit-d-addr). A
    # page-wide button[type=submit] would hit the Name panel's button, which
    # submits the *name* search with an empty name.
    timer.enter(PHASE_SUBMIT)
    if not await submit_address_form(page, el_timeout):
        logger.warning("[SEARCH] Address submit button was unusable — "
                       "navigating to the address-results URL directly.")
        return await search_by_address_url(page, target_name, address, city, state, settings,
                                           row_label, timer)

    # Step 6: Wait for the results page — but classify it first.
    #
    # A challenge or block page has no result cards, so waiting for
    # RESULTS_READY_SELECTOR on one spends the entire ceiling (15s) before any
    # code looks at what the page actually is. One cheap probe first turns that
    # into ~0.1s on exactly the rows that were slowest.
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=page_timeout)
        state_after_submit = await page_state(page)
        if state_after_submit == OK:
            await wait_for_results(page, timeout=el_timeout)
        else:
            logger.debug(f"[SEARCH] Post-submit page is {state_after_submit}; "
                         "skipping the results wait")
    except Exception as e:
        logger.warning(f"[SEARCH] Timeout waiting for results: {e}")

    # Step 7: Post-search Cloudflare or blocks
    if await is_hard_block(page):
        logger.error(f"[SEARCH] {block_guidance('truepeoplesearch', settings.proxy_server, await blocked_because_rate_limited(page))}")
        return "IP_BLOCKED"

    if await is_cloudflare_challenge(page):
        logger.info("[SEARCH] Post-search Cloudflare challenge.")
        if settings.captcha_block_until_solved:
            solved = await wait_until_captcha_solved(page, settings, row_label, timer)
        else:
            solved = await wait_for_manual_captcha_solve(page, settings.captcha_solve_timeout)
        if not solved:
            # Nothing solvable here (block / rate limit) means the IP is the
            # problem: say so instead of burning the row's other attempts on it.
            if await is_blocked_or_soft_blocked(page):
                logger.error(f"[SEARCH] {block_guidance('truepeoplesearch', settings.proxy_server, await blocked_because_rate_limited(page))}")
                return "IP_BLOCKED"
            return None
        await wait_for_results(page, timeout=10000)

    if await is_blocked(page):
        logger.warning("[SEARCH] Blocked after search submission")
        return None

    # Step 8: Prove the page we're on actually searched OUR address. The submit
    # is a GET to /resultaddress?streetaddress=…&citystatezip=…, so the URL is
    # the receipt: if our values aren't in it, the form submitted stale or empty
    # criteria and any "no results" here would be meaningless.
    #
    # The site's own validation message ("Street address is required") is only
    # consulted here, inside the failure branch: a rejected input leaves us on the
    # homepage, and a results page could carry its own banner that would
    # otherwise mark a good row INPUT_ERROR.
    if not tps_url_carries_query(page.url, address, city, state):
        site_error = await site_error_message(page, SITE_ERROR_SELECTOR)
        if site_error:
            logger.error(f"[SEARCH] Site rejected the search input: {site_error}")
            return "INPUT_ERROR"
        logger.warning(f"[SEARCH] Results URL does not carry the searched address "
                       f"({page.url}) — retrying via the direct address URL.")
        return await search_by_address_url(page, target_name, address, city, state, settings,
                                           row_label, timer)

    return await process_results_page(page, target_name, settings, row_label, timer)


async def activate_address_tab(page, el_timeout: int) -> bool:
    """Put the homepage's search widget into Address mode.

    The Address panel is ``display:none`` until its search-type control is
    clicked, and its street box is what everything else depends on. Two things
    make this less trivial than one click:

    - The controls are ``<span class="search-type" data-search-type="address">``
      elements with jQuery-bound handlers and NO onclick attribute, so the old
      ``button[onclick*="clickSearchTypeButton('address')"]`` selector matched
      only the mobile-layout buttons — which live in a ``d-sm-none`` container
      and are never visible on a desktop window.
    - ``clickSearchTypeButton('address')`` (the site's own global) is
      *mobile-only*: it calls ``clickSearchType(type, $('#searchTypesMobile'),
      …)``. Calling it on a desktop window switches the hidden mobile form and
      leaves the desktop panel closed — which is exactly how the street field
      ended up "not visible" for 30s and every row failed.

    So: click the visible search-type control, then confirm the address panel's
    street box is actually visible. Falls back to the site's mobile toggle for
    narrow windows. Returns False if Address mode can't be confirmed.
    """
    tab = await first_visible(page, ADDRESS_TAB_SELECTOR, timeout=_FIELD_WAIT)
    if tab is not None:
        try:
            await tab.click(timeout=el_timeout)
            if await _address_panel_ready(page, el_timeout):
                logger.info("[SEARCH] Switched to Address search (tab click)")
                return True
        except Exception as e:
            logger.debug(f"[SEARCH] Address tab click did not take: {e}")

    # Fallback for the mobile layout, where the switcher is a real button wired
    # to the site's own global.
    try:
        await page.evaluate("clickSearchTypeButton('address')")
        if await _address_panel_ready(page, el_timeout):
            logger.info("[SEARCH] Switched to Address search (mobile JS toggle)")
            return True
    except Exception as e:
        logger.debug(f"[SEARCH] Mobile address-toggle fallback failed: {e}")

    return False


async def _address_panel_ready(page, el_timeout: int) -> bool:
    """True once a *visible* street box exists inside an address panel."""
    # Poll briefly: the panel is revealed by a local CSS change, so it is either
    # there within a few hundred ms or the tab click did not take.
    deadline = max(1, _PANEL_READY_WAIT // 250)
    for _ in range(deadline):
        panel = await _visible_address_panel(page, timeout=250)
        if panel is not None:
            return True
        await asyncio.sleep(0.25)
    return False


async def _visible_address_panel(page, timeout: int = 5000):
    """The address panel the user can actually see, or None.

    Scoping to this panel is the whole point: ``.search-form-address`` excludes
    the Neighbors panel (which also has an ``input[name="StreetAddress"]``) and
    picking the *visible* one excludes the mobile copies."""
    panels = page.locator(ADDRESS_PANEL_SELECTOR)
    try:
        count = await panels.count()
    except Exception:
        return None
    for i in range(count):
        panel = panels.nth(i)
        street = await first_visible(panel, STREET_INPUT_SELECTOR, timeout=timeout)
        if street is not None:
            return panel
    return None


async def fill_address_form(page, address, city, state, el_timeout: int) -> str:
    """Type the address into the visible Address panel; return "OK" or a reason.

    Fills, reads both boxes back, and compares against what we meant to type.
    A mismatch is re-filled once (the typeahead occasionally rewrites a box
    mid-keystroke) and, if it still doesn't match, returned as an error string
    naming the offending field and its actual content — the caller turns that
    into an INPUT_ERROR row rather than submitting a form we know is wrong.
    """
    city_state = city_state_query(city, state)
    expected = {"Street Address": address, "City/State": city_state}

    panel = await _visible_address_panel(page, timeout=el_timeout)
    if panel is None:
        return ("Address panel is not visible — cannot type the address "
                "(the page may have changed or a challenge is showing).")

    street_field = await first_visible(panel, STREET_INPUT_SELECTOR, timeout=_FIELD_WAIT)
    city_field = await first_visible(panel, CITY_INPUT_SELECTOR, timeout=_FIELD_WAIT)
    if street_field is None or city_field is None:
        return (f"Address panel is missing an input "
                f"(street box found: {street_field is not None}, "
                f"city box found: {city_field is not None}) — selectors may be stale.")

    fields = {"Street Address": street_field, "City/State": city_field}
    problems = []
    # Second pass leaves the dropdown alone, in case dismissing it is what
    # emptied a box (the typeahead widgets are touchy about programmatic fills).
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

    return ("Could not put the search data into the right boxes: "
            + "; ".join(problems))


async def submit_address_form(page, el_timeout: int) -> bool:
    """Click the address panel's own submit button (#btnSubmit-d-addr).

    Scoped to the panel on purpose: a page-wide ``button[type=submit]`` resolves
    to the Name panel's button, which submits a name search with an empty name.
    """
    panel = await _visible_address_panel(page, timeout=_FIELD_WAIT)
    if panel is None:
        return False
    button = await first_visible(panel, 'button[type="submit"], input[type="submit"]',
                                timeout=_FIELD_WAIT)
    if button is None:
        return False
    if await click_button(button, el_timeout, "the address submit button"):
        logger.info("[SEARCH] Submitted the address search")
        return True
    return False


async def search_by_address_url(page, target_name, address, city, state,
                                settings, row_label: str = "", timer=None) -> dict | None:
    """Fallback path: go straight to the URL the site's own submit builds.

    ``submitForm()`` turns an address search into a plain GET of
    ``/resultaddress?streetaddress=…&citystatezip=…``, so navigating there is the
    same request the button would have made — just without depending on the
    homepage's tab JS. Used when the Address panel can't be revealed or filled;
    logged as a warning so a permanent markup change is still visible.
    """
    from web_crawler.config import TARGET_URL

    url = tps_address_url(address, city, state, base=TARGET_URL.rstrip("/"))
    logger.info(f"[SEARCH] Searching via direct address URL: {url}")
    try:
        await page.goto(url, wait_until="domcontentloaded",
                        timeout=settings.page_load_timeout)
    except Exception as e:
        logger.error(f"[SEARCH] Direct address URL failed to load: {e}")
        return None

    if await is_cloudflare_challenge(page):
        logger.info("[SEARCH] Check page on the direct address URL.")
        if not await wait_for_solve(page, settings, row_label, timer):
            if await is_hard_block(page):
                logger.error(f"[SEARCH] {block_guidance('truepeoplesearch', settings.proxy_server, await blocked_because_rate_limited(page))}")
                return "IP_BLOCKED"
            return "CHALLENGE_FAILED"
    if await is_blocked(page):
        logger.warning("[SEARCH] Blocked on the direct address URL")
        return None
    if not tps_url_carries_query(page.url, address, city, state):
        logger.error(f"[SEARCH] The site did not accept the address query "
                     f"(landed on {page.url}) — recording an input error.")
        return "INPUT_ERROR"

    await wait_for_results(page, timeout=settings.element_timeout)
    return await process_results_page(page, target_name, settings, row_label, timer)


async def process_results_page(page, target_name, settings, row_label: str = "",
                               timer=None) -> dict | None:
    """Shared tail of both search paths: pick the best result card, open it, and
    extract the profile. Assumes the page already holds address-search results
    for the row being processed."""
    page_timeout = settings.page_load_timeout
    el_timeout = settings.element_timeout
    if timer is not None:
        timer.enter(PHASE_RESULTS)

    # Genuinely empty result set — record NOT_FOUND, never retry.
    if await is_no_results_page(page):
        logger.info("[SEARCH] Site reports no results for this address")
        return "NO_RESULTS"

    # Read the list like a person would before opening one — a deliberate,
    # randomised pause in place of the 15s dead wait that used to sit here.
    await linger(settings, "results")

    # Look for result links and click the best matching name
    # No extra wait_for_selector here: the caller already waited for
    # RESULTS_READY_SELECTOR, and repeating it cost another 10s on exactly the
    # rows that have no cards (a genuine NOT_FOUND) — the empty rows were the
    # slowest ones in the run.
    match_score = None  # stays None when we never scored a card (direct detail page)
    try:
        if await page.locator('.person-detail, h1:has-text("Current Address")').count() > 0:
            logger.info("[SEARCH] Redirected directly to details page")
        else:
            # Visible entries only: the page's one remaining `.card` is the hidden
            # "Search Neighbors" modal, and clicking it (the old "alternate") sat
            # out Playwright's 30s default click timeout.
            result_cards = page.locator(
                '.card, .result-item, div[class*="row mb-3"]').filter(visible=True)
            count = await result_cards.count()

            if count == 0:
                result_link = page.locator(
                    'a[href*="/find/address/"], a[href*="/results?"], a.link-to-details'
                ).first
                if await result_link.is_visible(timeout=el_timeout):
                    await result_link.click()
                    await page.wait_for_load_state("domcontentloaded", timeout=page_timeout)
                    await wait_for_any(page, DETAIL_READY_SELECTOR, timeout=el_timeout)
                    logger.info("[SEARCH] Clicked first result link (fallback)")
            else:
                best_score = -1
                best_link = None
                best_card = None
                best_name = ""
                for i in range(count):
                    card = result_cards.nth(i)
                    name_locator = card.locator('.h4, h4, .title, [class*="name"]')
                    if await name_locator.count() > 0:
                        card_name = await name_locator.first.inner_text()
                    else:
                        card_name = await card.inner_text()
                    card_name = card_name.replace('\n', ' ').strip()

                    final_score = score_name_match(target_name, card_name)
                    if final_score > best_score:
                        best_score = final_score
                        link = card.locator('a.btn, a[href*="/find/person/"]').first
                        if not await link.is_visible():
                            link = card.locator('a').first
                        best_link = link
                        best_card = card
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
                else:
                    logger.warning("[SEARCH] Found best match but no clickable link. Trying alternate.")
                    try:
                        # The best entry itself (not "entry #1", which was the
                        # hidden modal), with a short ceiling instead of 30s.
                        await best_card.click(timeout=_CLICK_FALLBACK_WAIT)
                        await page.wait_for_load_state("domcontentloaded", timeout=page_timeout)
                        await wait_for_any(page, DETAIL_READY_SELECTOR, timeout=el_timeout)
                    except Exception:
                        logger.warning("[SEARCH] Could not click card, trying first link found.")
                        await page.locator('a[href*="/find/person/"]').filter(
                            visible=True).first.click(timeout=_CLICK_FALLBACK_WAIT)
                        await page.wait_for_load_state("domcontentloaded", timeout=page_timeout)
                        await wait_for_any(page, DETAIL_READY_SELECTOR, timeout=el_timeout)
    except Exception:
        logger.info("[SEARCH] No clickable results, extracting from current page")

    # TPS can put its own check (or Cloudflare) in front of the profile page too.
    # Extracting from it would record a check page as the person's profile.
    if await is_cloudflare_challenge(page):
        logger.info("[SEARCH] Check page in front of the profile page.")
        if not await wait_for_solve(page, settings, row_label, timer):
            return "IP_BLOCKED" if await is_hard_block(page) else "CHALLENGE_FAILED"
        await wait_for_any(page, DETAIL_READY_SELECTOR, timeout=el_timeout)

    # A refused profile page (Cloudflare block, or TPS's /ratelimited page) has
    # no person on it. Reading it anyway produced "no person found" -> FAILED ->
    # an immediate retry, i.e. three more requests per row against an IP that
    # was already being throttled. Report the block so the run rotates or stops.
    if await is_hard_block(page):
        logger.error(f"[SEARCH] Profile page refused — {block_guidance('truepeoplesearch', settings.proxy_server, await blocked_because_rate_limited(page))}")
        return "IP_BLOCKED"

    # Glance over the profile before moving on (deliberate, randomised).
    await linger(settings, "detail")

    # Extract profile data
    if timer is not None:
        timer.enter(PHASE_EXTRACT)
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
