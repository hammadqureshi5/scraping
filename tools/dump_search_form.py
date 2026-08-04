# ============================================================
# tools/dump_search_form.py — dump a site's search-form markup
# ============================================================
"""Diagnostic (not a pytest): print the live search-form structure of a target
site so selectors can be written against what the page actually serves.

Both target sites block plain HTTP clients (403), so the only way to see the
real markup is through the same Chrome-over-CDP path the scraper itself uses.
This launches the project Chrome, opens the site (pausing for a CAPTCHA if one
appears), and dumps, for every text input on the page:

    id / name / type / placeholder / aria-label / class
    whether it is VISIBLE, and if not, which ancestor is hiding it
    the enclosing <form> action + method
    the tab control (if any) that reveals its container

plus every element whose onclick/href/text looks like a search-type tab.

Usage:
    python tools/dump_search_form.py --source tps
    python tools/dump_search_form.py --source cyber --proxy user:pass@host:port
    python tools/dump_search_form.py --source cyber --out form.json
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.async_api import async_playwright  # noqa: E402

from web_crawler import chrome  # noqa: E402
from web_crawler.config import (  # noqa: E402
    CYBER_TARGET_URL, FPS_TARGET_URL, TARGET_URL, load_settings,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("dump_search_form")

# Runs in the page: describe every text-ish input and every search-type tab.
PROBE_JS = r"""
() => {
  const desc = (el) => {
    if (!el) return null;
    let s = el.tagName.toLowerCase();
    if (el.id) s += '#' + el.id;
    const cls = (el.getAttribute('class') || '').trim();
    if (cls) s += '.' + cls.split(/\s+/).slice(0, 4).join('.');
    return s;
  };

  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) return false;
    const st = getComputedStyle(el);
    return st.visibility !== 'hidden' && st.display !== 'none' && st.opacity !== '0';
  };

  // Walk up to find what is actually hiding a non-visible element.
  const hiddenBy = (el) => {
    let node = el;
    for (let i = 0; i < 12 && node && node.nodeType === 1; i++) {
      const st = getComputedStyle(node);
      const r = node.getBoundingClientRect();
      if (st.display === 'none' || st.visibility === 'hidden'
          || (r.width === 0 && r.height === 0)) {
        return {
          element: desc(node),
          display: st.display,
          visibility: st.visibility,
          classes: node.getAttribute('class') || '',
          hidden_attr: node.hasAttribute('hidden'),
          aria_hidden: node.getAttribute('aria-hidden'),
        };
      }
      node = node.parentElement;
    }
    return null;
  };

  // The tab/button that toggles a given container into view, if we can spot it.
  const tabFor = (el) => {
    let node = el;
    for (let i = 0; i < 12 && node && node.nodeType === 1; i++) {
      if (node.id) {
        const sel = [
          `[href="#${node.id}"]`, `[data-target="#${node.id}"]`,
          `[data-bs-target="#${node.id}"]`, `[aria-controls="${node.id}"]`,
        ].join(',');
        const ctrl = document.querySelector(sel);
        if (ctrl) {
          return {
            control: desc(ctrl),
            text: (ctrl.textContent || '').trim().slice(0, 40),
            onclick: ctrl.getAttribute('onclick') || '',
          };
        }
      }
      node = node.parentElement;
    }
    return null;
  };

  const inputs = Array.from(
    document.querySelectorAll('input:not([type=hidden]), textarea')
  ).map((el, i) => {
    const form = el.closest('form');
    const ancestors = [];
    let node = el.parentElement;
    for (let k = 0; k < 6 && node; k++) { ancestors.push(desc(node)); node = node.parentElement; }
    return {
      index: i,
      id: el.id || '',
      name: el.getAttribute('name') || '',
      type: el.getAttribute('type') || '',
      placeholder: el.getAttribute('placeholder') || '',
      aria_label: el.getAttribute('aria-label') || '',
      classes: el.getAttribute('class') || '',
      value: el.value || '',
      visible: visible(el),
      disabled: el.disabled,
      readonly: el.readOnly,
      form: form ? { id: form.id || '', action: form.getAttribute('action') || '',
                     method: form.getAttribute('method') || '', classes: form.getAttribute('class') || '' }
                 : null,
      hidden_by: visible(el) ? null : hiddenBy(el),
      revealed_by: visible(el) ? null : tabFor(el),
      ancestors: ancestors,
    };
  });

  // Anything that smells like a search-type switcher.
  const tabWords = /(address|name|phone|email)/i;
  const tabs = Array.from(document.querySelectorAll('a, button, li, div[role=tab], span[role=tab]'))
    .filter((el) => {
      const txt = (el.textContent || '').trim();
      const oc = el.getAttribute('onclick') || '';
      const href = el.getAttribute('href') || '';
      const role = el.getAttribute('role') || '';
      if (txt.length > 24) return false;
      return (oc && tabWords.test(oc)) || (role === 'tab' && tabWords.test(txt))
          || (tabWords.test(txt) && (tabWords.test(href) || /tab|nav-link|search/i.test(el.getAttribute('class') || '')));
    })
    .slice(0, 40)
    .map((el) => ({
      element: desc(el),
      text: (el.textContent || '').trim().slice(0, 40),
      onclick: el.getAttribute('onclick') || '',
      href: el.getAttribute('href') || '',
      role: el.getAttribute('role') || '',
      aria_selected: el.getAttribute('aria-selected'),
      aria_controls: el.getAttribute('aria-controls') || '',
      data_target: el.getAttribute('data-target') || el.getAttribute('data-bs-target') || '',
      visible: visible(el),
    }));

  // Global JS functions the page exposes for switching search type.
  const fns = Object.getOwnPropertyNames(window)
    .filter((k) => /search|tab/i.test(k) && typeof window[k] === 'function')
    .slice(0, 40);

  const submits = Array.from(document.querySelectorAll(
    'button[type=submit], input[type=submit], button'
  )).slice(0, 40).map((el) => ({
    element: desc(el),
    text: (el.textContent || el.value || '').trim().slice(0, 30),
    type: el.getAttribute('type') || '',
    visible: visible(el),
    form: el.closest('form') ? (el.closest('form').getAttribute('action') || '') : null,
  })).filter((b) => /search|submit/i.test(b.text) || b.type === 'submit');

  return { url: location.href, title: document.title, inputs, tabs, search_functions: fns, submits };
}
"""


async def _wait_past_challenge(page, seconds: int = 180) -> bool:
    """Poll until the page is no longer a Cloudflare/CAPTCHA interstitial."""
    from web_crawler.browser_search import is_cloudflare_challenge

    for _ in range(max(1, seconds // 3)):
        if not await is_cloudflare_challenge(page):
            return True
        logger.info("[DUMP] Challenge page — waiting for NopeCHA/manual solve...")
        await asyncio.sleep(3)
    return False


def _report(probe: dict):
    """Human-readable summary of the probe result."""
    print("\n" + "=" * 78)
    print(f"URL:   {probe['url']}")
    print(f"TITLE: {probe['title']}")
    print("=" * 78)

    print(f"\n--- TEXT INPUTS ({len(probe['inputs'])}) " + "-" * 40)
    for f in probe["inputs"]:
        flag = "VISIBLE" if f["visible"] else "hidden "
        print(f"\n [{f['index']:>2}] {flag}  id={f['id']!r} name={f['name']!r} type={f['type']!r}")
        print(f"      placeholder={f['placeholder']!r} aria-label={f['aria_label']!r}")
        print(f"      class={f['classes'][:100]!r}")
        if f["form"]:
            print(f"      form: id={f['form']['id']!r} action={f['form']['action']!r} "
                  f"method={f['form']['method']!r}")
        else:
            print("      form: (none — input is not inside a <form>)")
        if f["hidden_by"]:
            h = f["hidden_by"]
            print(f"      hidden by: {h['element']} (display={h['display']} "
                  f"visibility={h['visibility']} classes={h['classes'][:60]!r})")
        if f["revealed_by"]:
            r = f["revealed_by"]
            print(f"      revealed by: {r['control']} text={r['text']!r} onclick={r['onclick']!r}")
        print(f"      ancestors: {' < '.join(a for a in f['ancestors'] if a)}")

    print(f"\n--- SEARCH-TYPE TABS ({len(probe['tabs'])}) " + "-" * 36)
    for t in probe["tabs"]:
        print(f"  {'VIS' if t['visible'] else 'hid'}  {t['element']}  text={t['text']!r}")
        if t["onclick"]:
            print(f"        onclick={t['onclick']!r}")
        if t["href"] or t["data_target"] or t["aria_controls"]:
            print(f"        href={t['href']!r} data-target={t['data_target']!r} "
                  f"aria-controls={t['aria_controls']!r} aria-selected={t['aria_selected']!r}")

    print(f"\n--- SUBMIT BUTTONS ({len(probe['submits'])}) " + "-" * 38)
    for b in probe["submits"]:
        print(f"  {'VIS' if b['visible'] else 'hid'}  {b['element']} text={b['text']!r} "
              f"type={b['type']!r} form_action={b['form']!r}")

    print(f"\n--- window.* search/tab functions " + "-" * 30)
    print("  " + (", ".join(probe["search_functions"]) or "(none found)"))
    print()


async def main_async(args):
    settings = load_settings(args)
    url = {"cyber": CYBER_TARGET_URL, "fps": FPS_TARGET_URL}.get(args.source, TARGET_URL)

    # Authenticated proxies go through the same localhost relay the CLI uses —
    # Chrome's --proxy-server cannot carry credentials (see proxy_auth.py).
    proxy_relay = None
    launch_settings = settings
    if settings.proxy_server and settings.proxy_username:
        from dataclasses import replace

        from web_crawler.proxy_auth import start_proxy_relay
        proxy_relay = await start_proxy_relay(
            settings.proxy_server, settings.proxy_username, settings.proxy_password)
        launch_settings = replace(settings, proxy_server=proxy_relay.address,
                                  proxy_username="", proxy_password="")
        logger.info(f"[PROXY] Authenticating to {settings.proxy_server} via local relay "
                    f"{proxy_relay.address}")

    # --attach reuses the Chrome that is already running on the debugging port.
    # This matters when a challenge has just been solved by hand: relaunching
    # would throw that session away, and re-navigating re-triggers the challenge.
    if args.attach:
        logger.info("[DUMP] Attaching to the Chrome already on port %s (no relaunch)",
                    settings.cdp_port)
    else:
        chrome.launch_chrome_with_profile(launch_settings)

    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{settings.cdp_port}")
        context = browser.contexts[0] if browser.contexts else await browser.new_context()

        page = None
        if args.attach:
            # Prefer a tab already showing the target site — it may hold a
            # solved challenge, which a fresh navigation would forfeit.
            host = urlsplit(url).netloc.replace("www.", "")
            for candidate in context.pages:
                if host in (candidate.url or ""):
                    page = candidate
                    logger.info(f"[DUMP] Reusing the open tab at {candidate.url[:80]}")
                    break
        if page is None:
            page = await context.new_page()

        already_there = urlsplit(url).netloc.replace("www.", "") in (page.url or "")
        if already_there:
            logger.info(f"[DUMP] Already on {page.url[:80]} — not re-navigating "
                        "(a fresh navigation would re-trigger the challenge)")
        else:
            logger.info(f"[DUMP] Opening {url}")
            # Retry a slow first load rather than throwing away the attempt (and
            # the user's attention, if they are standing by to click a challenge).
            for attempt in (1, 2, 3):
                try:
                    await page.goto(url, wait_until="domcontentloaded",
                                    timeout=settings.page_load_timeout)
                    break
                except Exception as e:
                    logger.warning(f"[DUMP] Load attempt {attempt} failed: {str(e)[:120]}")
                    if attempt == 3:
                        raise
        await _wait_past_challenge(page, args.captcha_wait)
        await asyncio.sleep(2)  # let the page's own JS finish wiring the tabs

        probe = await page.evaluate(PROBE_JS)
        _report(probe)

        if args.out:
            with open(args.out, "w", encoding="utf-8") as f:
                json.dump(probe, f, indent=2)
            logger.info(f"[DUMP] Raw probe written to {args.out}")

        if args.html:
            with open(args.html, "w", encoding="utf-8") as f:
                f.write(await page.content())
            logger.info(f"[DUMP] Full page HTML written to {args.html}")

    if proxy_relay is not None:
        await proxy_relay.aclose()


def main():
    p = argparse.ArgumentParser(description="Dump a target site's search-form structure.")
    p.add_argument("--source", choices=["tps", "cyber", "fps"], default="tps")
    p.add_argument("--proxy", help="Proxy as host:port or user:pass@host:port")
    p.add_argument("--proxy-auth", help="Proxy credentials as user:pass")
    p.add_argument("--chrome-path")
    p.add_argument("--user-data-dir")
    p.add_argument("--profile")
    p.add_argument("--cdp-port", type=int)
    p.add_argument("--attach", action="store_true",
                   help="Attach to the Chrome already on the debugging port instead of "
                        "relaunching — use after solving a challenge by hand, so the "
                        "solved session is not thrown away")
    p.add_argument("--captcha-wait", type=int, default=180,
                   help="Seconds to wait for a CAPTCHA to be solved")
    p.add_argument("--out", help="Write the raw probe JSON here")
    p.add_argument("--html", help="Write the full page HTML here")
    asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    main()
