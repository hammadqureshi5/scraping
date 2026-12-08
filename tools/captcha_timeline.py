# ============================================================
# tools/captcha_timeline.py — WHO reloads the CAPTCHA, and does the solve pass?
# ============================================================
"""Diagnostic (not a pytest): navigate ONCE, then only watch, and print a
timestamped timeline of everything the main frame does while a Cloudflare
challenge is up.

It answers the questions "is the CAPTCHA reappearing because of us, because of
the profile, or because of the server?" with network evidence rather than
guesses:

- every main-frame document request: method, URL, and its **initiator** — a
  navigation started by Cloudflare's own script looks different from one we
  started with ``page.goto``;
- every document response: HTTP status and Cloudflare's ``cf-mitigated`` header
  (``challenge`` = the server is challenging *this* request);
- a solve being **submitted** (the POST carrying ``__cf_chl_f_tk``/``cf_chl``
  form data) and what the server answered to it;
- ``cf_clearance`` appearing in ``Set-Cookie`` / the cookie jar (= a solve was
  accepted);
- title changes, with a screenshot of each so the widget's own message
  ("Verification failed", "Success!") is on record.

The script never reloads or evaluates JavaScript in the page during the watch;
the only page interaction is reading ``document.title`` (the scraper does the
same) and screenshots.

Usage:
    python tools/captcha_timeline.py --proxy user:pass@host:port
    python tools/captcha_timeline.py --direct            # control: no proxy
    python tools/captcha_timeline.py --proxy ... --reset-cf --watch 180
"""

import argparse
import asyncio
import os
import sys
import time
from dataclasses import replace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.async_api import async_playwright  # noqa: E402

from web_crawler import cli  # noqa: E402
from web_crawler.challenge import classify_page  # noqa: E402
from web_crawler.config import CYBER_TARGET_URL, TARGET_URL, load_settings  # noqa: E402


class Timeline:
    def __init__(self):
        self.t0 = time.time()
        self.events = []

    def add(self, kind, text):
        t = time.time() - self.t0
        self.events.append((t, kind, text))
        print(f"  [{t:6.1f}s] {kind:<10} {text}", flush=True)


def _short(url, n=110):
    url = url or ""
    return url if len(url) <= n else url[:n] + "…"


def _initiator(init):
    """Who started a request, in one phrase."""
    if not init:
        return "?"
    kind = init.get("type", "?")
    url = init.get("url") or ""
    stack = init.get("stack") or {}
    frames = stack.get("callFrames") or []
    if frames:
        url = frames[0].get("url") or url
    if "challenge-platform" in url or "cdn-cgi" in url:
        who = "Cloudflare script"
    elif "chrome-extension://" in url:
        who = "an EXTENSION"
    elif kind == "other":
        who = "browser/goto (us or the user)"
    elif kind == "parser":
        who = "page HTML"
    elif kind == "script":
        who = "page script"
    else:
        who = kind
    return f"{who} ({kind}{': ' + _short(url, 60) if url else ''})"


async def main_async(args):
    raw = {"proxy": None if args.direct else args.proxy}
    settings = load_settings(raw)
    if args.direct:
        settings = replace(settings, proxy_server="", proxy_username="", proxy_password="")
    settings = replace(settings, skip_solver_check=True)
    url = args.url or (CYBER_TARGET_URL if args.source == "cyber" else TARGET_URL)
    host = "cyberbackgroundchecks" if args.source == "cyber" else "truepeoplesearch"
    shots = args.shots
    if shots:
        os.makedirs(shots, exist_ok=True)

    tl = Timeline()
    stats = {"challenge_docs": 0, "ok_docs": 0, "submits": 0, "submit_results": [],
             "clearance_set": 0, "reloads_by": {}, "statuses": []}
    doc_ids = {}
    submit_ids = set()

    async with async_playwright() as pw:
        browser, context, page, relay = await cli._start_browser(pw, settings, check_solver=False)
        print(f"\nChrome {browser.version} | proxy: {settings.proxy_server or 'DIRECT'} | "
              f"profile: {settings.user_data_dir}")

        if args.reset_cf:
            n = await cli.clear_cf_cookies(context, page, host)
            print(f"  --reset-cf: removed {n} Cloudflare cookie(s) first")
        jar = [c["name"] for c in await context.cookies() if host in (c.get("domain") or "")]
        print(f"  cookies for {host} at start: {jar or 'none'}\n")

        cdp = await context.new_cdp_session(page)
        await cdp.send("Network.enable")
        await cdp.send("Page.enable")
        main_frame = {"id": None}

        def on_request(p):
            if p.get("type") != "Document":
                return
            fid = p.get("frameId")
            if main_frame["id"] and fid != main_frame["id"]:
                return
            req = p.get("request", {})
            u = req.get("url", "")
            doc_ids[p.get("requestId")] = u
            # Cloudflare submits a solved challenge as a form POST back to the
            # page URL (the token travels in the body, not the URL).
            submit = ("__cf_chl_f_tk" in u or "cf_chl" in (req.get("postData") or "")
                      or req.get("method") == "POST")
            if submit:
                stats["submits"] += 1
                submit_ids.add(p.get("requestId"))
                who_note = " (form POST = the solve being submitted)"
            else:
                who_note = ""
            who = _initiator(p.get("initiator"))
            if not submit and ("Cloudflare" in who or "EXTENSION" in who or "browser/goto" in who):
                key = who.split(" (")[0]
                stats["reloads_by"][key] = stats["reloads_by"].get(key, 0) + 1
            tl.add("SUBMIT" if submit else "NAVIGATE",
                   f"{req.get('method')} {_short(u)}  <- started by {who}{who_note}")
            if "User-Agent" in (req.get("headers") or {}) and not stats.get("ua"):
                stats["ua"] = req["headers"]["User-Agent"]

        def on_response(p):
            rid = p.get("requestId")
            resp = p.get("response", {})
            u = resp.get("url", "")
            if rid in doc_ids:
                headers = {k.lower(): v for k, v in (resp.get("headers") or {}).items()}
                mit = headers.get("cf-mitigated", "")
                status = resp.get("status")
                stats["statuses"].append(status)
                if mit == "challenge":
                    stats["challenge_docs"] += 1
                else:
                    stats["ok_docs"] += 1
                if rid in submit_ids:
                    stats["submit_results"].append((status, mit or "none"))
                tl.add("RESPONSE", f"HTTP {status}  cf-mitigated={mit or '-'}  "
                       f"cf-ray={headers.get('cf-ray', '-')}  {_short(u, 70)}")
            elif "/cdn-cgi/challenge-platform/" in u and resp.get("status", 200) >= 400:
                tl.add("CF-API", f"HTTP {resp.get('status')} {_short(u, 90)}")

        def on_extra(p):
            headers = {k.lower(): v for k, v in (p.get("headers") or {}).items()}
            sc = headers.get("set-cookie", "")
            if "cf_clearance" in sc:
                stats["clearance_set"] += 1
                tl.add("COOKIE", "server SET cf_clearance (a solve was ACCEPTED)")

        def on_nav(p):
            fr = p.get("frame", {})
            if not fr.get("parentId"):
                main_frame["id"] = fr.get("id")

        cdp.on("Network.requestWillBeSent", on_request)
        cdp.on("Network.responseReceived", on_response)
        cdp.on("Network.responseReceivedExtraInfo", on_extra)
        cdp.on("Page.frameNavigated", on_nav)

        tl.add("GOTO", f"{url}  (the ONLY navigation this script makes)")
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            tl.add("ERROR", f"goto failed: {e}")

        last_title = None
        had_clearance = False
        ok_since = None
        shot_n = 0
        deadline = time.time() + args.watch
        while time.time() < deadline:
            try:
                title = await page.title()
            except Exception:
                title = "<navigating>"
            state = classify_page(title=title, url=page.url)
            if title != last_title:
                tl.add("TITLE", f"{title!r}  -> {state}")
                last_title = title
                if shots:
                    shot_n += 1
                    path = os.path.join(shots, f"{shot_n:02d}_{int(time.time() - tl.t0):03d}s.png")
                    try:
                        await page.screenshot(path=path)
                        tl.add("SHOT", path)
                    except Exception:
                        pass
            cookies = [c for c in await context.cookies()
                       if host in (c.get("domain") or "") and c["name"] == "cf_clearance"]
            if cookies and not had_clearance:
                tl.add("COOKIE", "cf_clearance now in the cookie jar")
            had_clearance = bool(cookies)
            if state == "OK" and title.strip():
                ok_since = ok_since or time.time()
                if time.time() - ok_since > 8:
                    tl.add("RESULT", "page is the real site and stable for 8s — challenge PASSED")
                    break
            else:
                ok_since = None
            await asyncio.sleep(1)
        else:
            tl.add("RESULT", f"still not through after {args.watch}s")

        print("\n================ SUMMARY ================")
        print(f"  user agent            : {stats.get('ua', '?')}")
        print(f"  document responses    : {len(stats['statuses'])}  statuses={stats['statuses']}")
        print(f"  challenged by server  : {stats['challenge_docs']} (cf-mitigated: challenge)")
        print(f"  solves submitted      : {stats['submits']}")
        print(f"  answers to submits    : {stats['submit_results'] or '-'}")
        print(f"  cf_clearance issued   : {'YES' if stats['clearance_set'] or had_clearance else 'NO'}")
        print(f"  navigations started by: {stats['reloads_by']}")
        print("\n  How to read this:")
        print("   * submits > 0 and every answer is another 'challenge' with no cf_clearance")
        print("     -> the SOLVE IS BEING REJECTED by Cloudflare (IP/fingerprint reputation): server side.")
        print("   * submits == 0 -> nothing ever solved the widget: solver/extension side.")
        print("   * navigations started by 'browser/goto' beyond the first GOTO -> something on")
        print("     OUR side is reloading the page.")
        print("   * cf_clearance issued and the page stays OK -> this IP + profile can pass.")

    await cli._stop_relay(relay)


def main():
    p = argparse.ArgumentParser(description="Timeline of a Cloudflare challenge.")
    p.add_argument("--proxy", help="user:pass@host:port (as you pass to the scraper)")
    p.add_argument("--direct", action="store_true", help="No proxy (control run)")
    p.add_argument("--source", choices=["tps", "cyber"], default="tps")
    p.add_argument("--url", help="Navigate here instead of the homepage (e.g. a results URL)")
    p.add_argument("--watch", type=int, default=150, help="Seconds to watch")
    p.add_argument("--reset-cf", action="store_true", help="Drop cf_clearance/cf_chl_* first")
    p.add_argument("--shots", help="Folder for a screenshot at every title change")
    asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    main()
