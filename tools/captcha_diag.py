# ============================================================
# tools/captcha_diag.py — why is the CAPTCHA (re)appearing?
# ============================================================
"""Diagnostic (not a pytest): watch a target site's Cloudflare challenge
lifecycle and report the signals that decide whether we get challenged at all.

A reappearing CAPTCHA has a small number of possible causes, and this prints
evidence for each of them instead of guessing:

1. **Automation fingerprint** — ``navigator.webdriver`` true, or the
   ``AutomationControlled`` blink feature left on, tells Cloudflare a bot is
   driving; then every single navigation gets challenged no matter how many you
   solve.
2. **No cf_clearance cookie** — passing a challenge sets ``cf_clearance`` for the
   site. If it never appears (or is missing on the next load), nothing is being
   remembered and each page starts over. A profile that isn't persisted, or
   cookies being cleared, does this.
3. **The clearance doesn't match the request** — ``cf_clearance`` is bound to the
   IP and the User-Agent it was issued to. A rotating proxy exit IP, or a UA
   override that differs from the real browser UA, invalidates it on the very next
   request.
4. **The solver isn't running** — no NopeCHA extension in the launched profile, or
   it's installed but unlicensed, so an interactive Turnstile widget just sits
   there until the timeout.
5. **Our own detector** — ``is_cloudflare_challenge`` reporting a challenge on a
   page that is actually fine (e.g. a stale ``__cf_chl_rt_tk`` still in the URL)
   looks identical to "the CAPTCHA came back" from the log's point of view.

Usage:
    python tools/captcha_diag.py                       # tps, direct connection
    python tools/captcha_diag.py --source cyber --proxy user:pass@host:port
    python tools/captcha_diag.py --watch 180 --reloads 3
"""

import argparse
import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.async_api import async_playwright  # noqa: E402

from web_crawler import chrome  # noqa: E402
from web_crawler.config import CYBER_TARGET_URL, TARGET_URL, load_settings  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("captcha_diag")

# NopeCHA's extension id — the CAPTCHA solver the whole design depends on.
NOPECHA_ID = "dknlfmjaanfblgfdfebhijalfmhmjjjo"

# Page-side fingerprint + challenge-widget probe.
SIGNALS_JS = r"""
() => {
  const iframes = Array.from(document.querySelectorAll('iframe')).map(f => f.src || '');
  return {
    webdriver: navigator.webdriver,
    userAgent: navigator.userAgent,
    languages: (navigator.languages || []).join(','),
    plugins: navigator.plugins ? navigator.plugins.length : -1,
    // Cloudflare's interactive widget lives in a challenges.cloudflare.com iframe.
    turnstileFrames: iframes.filter(s => s.includes('challenges.cloudflare.com')),
    hasTurnstileInput: !!document.querySelector('input[name="cf-turnstile-response"]'),
    challengeForm: !!document.querySelector('#challenge-form, form#challenge-form'),
    // The real search widget — present means the page is usable.
    realForm: !!document.querySelector('#searchTypes, #pills-tab, input[name="StreetAddress"], #SearchCriteriaViewModel_AddressLine1'),
    checkboxes: document.querySelectorAll('input[type=checkbox]').length,
    title: document.title,
  };
}
"""


def _report_profile(user_data_dir, profile_dir):
    """Is the CAPTCHA solver actually in the profile we launch?"""
    resolved = chrome.resolve_profile_dir(user_data_dir, profile_dir)
    ext_dir = os.path.join(user_data_dir, resolved, "Extensions")
    print("\n--- PROFILE / SOLVER " + "-" * 46)
    print(f"  user-data-dir : {user_data_dir}")
    print(f"  requested     : {profile_dir!r}")
    print(f"  launched      : {resolved!r}")
    try:
        extensions = sorted(os.listdir(ext_dir))
    except OSError:
        extensions = []
    print(f"  extensions    : {extensions or 'NONE'}")
    if NOPECHA_ID in extensions:
        print("  NopeCHA       : present")
        print("    -> If challenges still time out, the extension is installed but "
              "probably has no API key / plan set. Open its options in this profile.")
    else:
        print("  NopeCHA       : *** MISSING from the launched profile ***")
        print("    -> Nothing will solve an interactive CAPTCHA; every challenge "
              "will run to the full timeout. Install it in THIS profile.")


async def _report_cookies(context, host_fragment):
    """cf_clearance is the memory of a passed challenge — report it precisely."""
    try:
        cookies = await context.cookies()
    except Exception as e:
        print(f"  (could not read cookies: {e})")
        return None
    relevant = [c for c in cookies if host_fragment in (c.get("domain") or "")]
    clearance = [c for c in relevant if c.get("name") == "cf_clearance"]
    print(f"  cookies for {host_fragment}: {len(relevant)} "
          f"({', '.join(sorted({c['name'] for c in relevant}))[:120] or 'none'})")
    if clearance:
        c = clearance[0]
        print(f"  cf_clearance : PRESENT (domain={c.get('domain')}, "
              f"expires={c.get('expires')}, len={len(c.get('value') or '')})")
    else:
        print("  cf_clearance : ABSENT — no passed-challenge cookie is being stored, "
              "so the next page load starts the challenge over.")
    return clearance[0] if clearance else None


async def clear_cf_cookies(context, page, host_fragment) -> int:
    """Delete this site's Cloudflare cookies (cf_clearance, cf_chl_*).

    A ``cf_clearance`` is issued *for one IP and User-Agent*. Carry one over to a
    different proxy exit IP and Cloudflare doesn't just ignore it — it re-issues a
    challenge on every navigation, which is precisely what "the CAPTCHA keeps
    coming back" looks like. Deleting it lets a fresh clearance be minted for the
    IP actually in use. Uses CDP because Playwright can only clear cookies
    wholesale, and the profile's login cookies are worth keeping."""
    try:
        cookies = await context.cookies()
    except Exception:
        return 0
    targets = [c for c in cookies
               if host_fragment in (c.get("domain") or "")
               and (c.get("name") == "cf_clearance" or c.get("name", "").startswith("cf_chl"))]
    if not targets:
        return 0
    try:
        session = await context.new_cdp_session(page)
        for cookie in targets:
            await session.send("Network.deleteCookies", {
                "name": cookie["name"],
                "domain": cookie.get("domain"),
                "path": cookie.get("path", "/"),
            })
        await session.detach()
    except Exception as e:
        logger.warning(f"Could not delete Cloudflare cookies: {e}")
        return 0
    return len(targets)


async def main_async(args):
    settings = load_settings(args)
    url = CYBER_TARGET_URL if args.source == "cyber" else TARGET_URL
    host = "cyberbackgroundchecks" if args.source == "cyber" else "truepeoplesearch"

    if args.source == "cyber":
        from web_crawler import cyber_search as mod
    else:
        from web_crawler import browser_search as mod

    user_data_dir = settings.user_data_dir or chrome.default_user_data_dir()
    _report_profile(user_data_dir, settings.profile_dir)

    proxy_relay = None
    launch_settings = settings
    if settings.proxy_server and settings.proxy_username:
        from dataclasses import replace

        from web_crawler.proxy_auth import start_proxy_relay
        proxy_relay = await start_proxy_relay(
            settings.proxy_server, settings.proxy_username, settings.proxy_password)
        launch_settings = replace(settings, proxy_server=proxy_relay.address,
                                  proxy_username="", proxy_password="")

    chrome.launch_chrome_with_profile(launch_settings)
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{settings.cdp_port}")
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        page = await context.new_page()

        print("\n--- OUTBOUND IP " + "-" * 51)
        ip_first = await mod.log_public_ip(page, settings.proxy_server)
        ip_second = await mod.log_public_ip(page, settings.proxy_server)
        if ip_first and ip_second and ip_first != ip_second:
            print(f"  *** EXIT IP CHANGED between two requests: {ip_first} -> {ip_second}")
            print("      A rotating proxy invalidates cf_clearance on every request, so "
                  "the challenge WILL reappear no matter how often it is solved. Use a "
                  "sticky/session endpoint from the provider.")
        else:
            print(f"  exit IP stable across two requests: {ip_first}")

        print(f"\n--- CHALLENGE WATCH ({args.watch}s) " + "-" * 40)
        print(f"  navigating to {url}")
        await page.goto(url, wait_until="domcontentloaded", timeout=settings.page_load_timeout)

        transitions = []
        last = None
        first_signals = None
        for tick in range(max(1, args.watch // 2)):
            signals = await page.evaluate(SIGNALS_JS)
            if first_signals is None:
                first_signals = signals
                print(f"  navigator.webdriver : {signals['webdriver']}")
                print(f"  user agent          : {signals['userAgent'][:100]}")
                print(f"  plugins             : {signals['plugins']}")
                if signals["webdriver"]:
                    print("    *** navigator.webdriver is TRUE — Cloudflare sees an "
                          "automated browser and will challenge every navigation. "
                          "Launch Chrome with --disable-blink-features=AutomationControlled.")
            verdict = await mod.is_cloudflare_challenge(page)
            state = (verdict, bool(signals["turnstileFrames"]), signals["realForm"])
            if state != last:
                elapsed = tick * 2
                print(f"  [{elapsed:>4}s] challenge={verdict} "
                      f"turnstile_iframe={bool(signals['turnstileFrames'])} "
                      f"real_form={signals['realForm']} "
                      f"title={signals['title'][:52]!r}")
                transitions.append((elapsed, verdict))
                last = state
            if not verdict and signals["realForm"]:
                break
            await asyncio.sleep(2)

        print("\n--- COOKIES AFTER THE WATCH " + "-" * 39)
        await _report_cookies(context, host)

        # The actual "reappearing" test: reload a few times and see whether a
        # passed challenge is remembered. --reset-cf first drops the stored
        # clearance, which is the experiment that separates "stale clearance
        # issued to a different IP" from "this IP is blocked outright".
        if args.reset_cf:
            removed = await clear_cf_cookies(context, page, host)
            print(f"\n  [--reset-cf] deleted {removed} Cloudflare cookie(s) before reloading")

        print(f"\n--- RELOAD TEST ({args.reloads} navigations) " + "-" * 33)
        for i in range(args.reloads):
            response = None
            try:
                response = await page.goto(url, wait_until="domcontentloaded",
                                           timeout=settings.page_load_timeout)
            except Exception as e:
                print(f"  reload {i + 1}: navigation error: {str(e)[:90]}")
            await asyncio.sleep(2)
            challenged = await mod.is_cloudflare_challenge(page)
            signals = await page.evaluate(SIGNALS_JS)
            # The HTTP status separates a challenge (403/503 + interstitial) from
            # an outright WAF block, which no solver can get past.
            print(f"  reload {i + 1}: http={response.status if response else '?'} "
                  f"challenge={challenged} real_form={signals['realForm']} "
                  f"title={signals['title'][:44]!r} "
                  f"token_in_url={'__cf_chl' in page.url.lower()}")
            if challenged:
                cleared = await mod.wait_for_challenge_to_clear(page, args.clear_wait)
                print(f"           waited {args.clear_wait}s for clear -> {cleared}")
                if cleared:
                    await _report_cookies(context, host)

        print("\n--- VERDICT " + "-" * 55)
        if first_signals and first_signals["webdriver"]:
            print("  * navigator.webdriver=True is the most likely cause. Fix the launch "
                  "flags, then re-run this diagnostic.")
        clearance = await _report_cookies(context, host)
        if clearance is None:
            print("  * No cf_clearance cookie was ever stored: passing a challenge is not "
                  "being remembered (profile not persisted, or cookies blocked).")
        else:
            print("  * cf_clearance exists — if challenges still reappear, the clearance is "
                  "being invalidated (exit IP or UA changing between requests).")

    if proxy_relay is not None:
        await proxy_relay.aclose()


def main():
    p = argparse.ArgumentParser(description="Diagnose reappearing CAPTCHAs.")
    p.add_argument("--source", choices=["tps", "cyber"], default="tps")
    p.add_argument("--proxy", help="Proxy as host:port or user:pass@host:port")
    p.add_argument("--proxy-auth", help="Proxy credentials as user:pass")
    p.add_argument("--chrome-path")
    p.add_argument("--user-data-dir")
    p.add_argument("--profile")
    p.add_argument("--cdp-port", type=int)
    p.add_argument("--watch", type=int, default=120,
                   help="Seconds to watch the first page's challenge lifecycle")
    p.add_argument("--reloads", type=int, default=3,
                   help="How many times to re-navigate, testing whether clearance sticks")
    p.add_argument("--clear-wait", type=int, default=60,
                   help="Seconds to wait for a challenge to clear on each reload")
    p.add_argument("--reset-cf", action="store_true",
                   help="Delete cf_clearance/cf_chl_* before the reload test — separates "
                        "a stale clearance (issued to another IP) from an outright IP block")
    asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    main()
