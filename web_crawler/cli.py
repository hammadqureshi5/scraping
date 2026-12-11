# ============================================================
# cli.py — Command-line entry point & run orchestration
# ============================================================
"""Parse CLI args, build Settings, gate on the VPN, launch Chrome over CDP,
process the selected rows (auto-resuming by default), and export results.xlsx.

Usage:
    python -m web_crawler [options]      # zero-install
    tps-scraper [options]                # after `pip install .`

See README.md for the full flag reference and examples.
"""

import argparse
import asyncio
import getpass
import logging
import os
import random
import sys
import threading
from dataclasses import replace

from playwright.async_api import async_playwright

from web_crawler import chrome, vpn
from web_crawler.browser_search import (
    blocked_because_rate_limited, is_blocked, log_public_ip as tps_log_public_ip,
)
from web_crawler.challenge import block_guidance
from web_crawler.config import load_settings, parse_proxy, read_proxy_file
from web_crawler.proxy_auth import start_proxy_relay
from web_crawler.records import (
    STATUS_FAILED, STATUS_INPUT_ERROR, STATUS_LOW_CONFIDENCE, STATUS_NOT_FOUND,
    STATUS_SUCCESS, display_record, has_contact_data, make_status_record,
)
from web_crawler.storage import (
    dedupe_results_file, export_xlsx, load_completed_rows, merge_backup_files, read_input_csv,
    save_single_result,
)
from web_crawler.timing import RowTimer, format_duration, summarize_rows

logger = logging.getLogger(__name__)


# Sources that pause the run on a CAPTCHA (notify, wait until solved) and whose
# search_property takes row_label/timer/fresh. Both have their own rate limiter.
PAUSING_SOURCES = ("tps", "fps")
SITE_NAMES = {"tps": "TruePeopleSearch", "fps": "FastPeopleSearch",
              "cyber": "CyberBackgroundChecks"}


def _get_search_module(source: str):
    """Import and return the appropriate search module based on source."""
    if source == "cyber":
        from web_crawler import cyber_search
        return cyber_search
    if source == "fps":
        from web_crawler import fps_search
        return fps_search
    else:
        from web_crawler import browser_search as tps_search
        return tps_search


class RunControl:
    """Cooperative pause/stop signal for a run, driven from another thread
    (e.g. the GUI). The run loop checks it between rows, so pausing or stopping
    takes effect after the current address finishes — progress is already saved
    per row, so this is always a clean boundary."""

    def __init__(self):
        self._paused = threading.Event()   # set => paused
        self._stopped = threading.Event()  # set => stop after current row

    def pause(self):
        self._paused.set()

    def resume(self):
        self._paused.clear()

    def stop(self):
        self._stopped.set()
        self._paused.clear()  # un-block a paused loop so it can see the stop

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    async def wait_while_paused(self):
        """Block (without busy-spinning the CPU) while paused, unless stopped."""
        while self._paused.is_set() and not self._stopped.is_set():
            await asyncio.sleep(0.2)


class FileRunControl:
    """RunControl for a scraper running as its own process (the GUI starts one
    process per scraper profile). The GUI writes one word into *path* —
    ``pause``, ``stop`` or ``run`` — and the run loop reads it at each row
    boundary, the same clean point the in-process RunControl uses. A missing or
    unreadable file means "run"."""

    def __init__(self, path: str):
        self.path = path

    def _word(self) -> str:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return f.read().strip().lower()
        except OSError:
            return ""

    @property
    def stopped(self) -> bool:
        return self._word() == "stop"

    @property
    def paused(self) -> bool:
        return self._word() == "pause"

    async def wait_while_paused(self):
        announced = False
        while self.paused:
            if not announced:
                logger.info("[PAUSE] Paused from the GUI — waiting before the next row "
                            "(progress is saved).")
                announced = True
            await asyncio.sleep(0.5)
        if announced and not self.stopped:
            logger.info("[PAUSE] Resumed.")


def _setup_logging(log_file: str, tag: str = ""):
    """Configure logging to stdout + the run log file (UTF-8). *tag* (the scraper
    profile name) is put on every line, so several scrapers' windows and logs
    can't be confused."""
    # Fix Windows console encoding so emoji/box-drawing chars don't crash.
    try:
        if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
            import codecs
            sys.stdout = codecs.getwriter("utf-8")(sys.stdout.detach())
    except Exception:
        pass

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s " + (f"[{tag}] " if tag else "") + "[%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_file, encoding="utf-8"),
        ],
    )


def parse_args(argv=None):
    """Define and parse CLI flags. All are optional; sensible defaults let the
    client run with just an input file."""
    p = argparse.ArgumentParser(
        prog="web_crawler",
        description="TruePeopleSearch address scraper - see README.md.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    # Input / output
    p.add_argument("--input", help="Path to the input CSV of addresses")
    p.add_argument("--output", help="Path to the results CSV (xlsx is written alongside it)")
    p.add_argument("--start", type=int, help="First input row to process (1-based)")
    p.add_argument("--end", type=int, help="Last input row to process (inclusive)")

    # Resume
    resume = p.add_mutually_exclusive_group()
    resume.add_argument("--resume", action="store_true",
                        help="Skip rows already in results.csv (this is the default)")
    resume.add_argument("--no-resume", action="store_true",
                        help="Re-scrape rows even if already in results.csv")
    p.add_argument("--retry-failed", action="store_true",
                   help="Re-process rows whose saved status is FAILED or INPUT_ERROR")

    # Chrome / CDP
    p.add_argument("--chrome-path", help="Path to chrome.exe (auto-detected if omitted)")
    p.add_argument("--user-data-dir", help="Chrome user-data dir (auto-detected if omitted)")
    p.add_argument("--profile", help="Chrome profile directory name (e.g. 'Profile 11')")
    p.add_argument("--cdp-port", type=int, help="Chrome remote debugging port")
    p.add_argument("--scraper-profile",
                   help="Run in this scraper profile from profiles.json (p1, p2, p3 ...): its own "
                        "Chrome, port, log file and starting proxy, so several scrapers can "
                        "run at once. A new name is added to profiles.json automatically.")
    p.add_argument("--setup-profile", action="store_true",
                   help="Open the scraper profile's Chrome, make sure the NopeCHA solver is "
                        "installed in it, then exit (do this once per new profile)")
    p.add_argument("--proxy", help="Proxy as host:port, or user:pass@host:port for authenticated proxies")
    p.add_argument("--proxy-auth", help="Proxy credentials as user:pass (alternative to embedding them in --proxy)")
    p.add_argument("--delay-min", type=float,
                   help="Minimum seconds to pause between rows (default 3.0). Lower it to "
                        "go faster; too low risks the site's own rate limiter.")
    p.add_argument("--delay-max", type=float,
                   help="Maximum seconds to pause between rows (default 7.0)")
    p.add_argument("--no-page-reuse", action="store_true",
                   help="Load the homepage for every row instead of searching from the "
                        "search bar of the page the previous row ended on")
    p.add_argument("--load-images", action="store_true",
                   help="Download images, fonts and video too (by default they are skipped "
                        "to save proxy bandwidth, which the provider bills by the GB)")
    p.add_argument("--dwell-scale", type=float,
                   help="Multiply the 'reading' pauses on the results and profile pages "
                        "(default 1.0 = 12-18s and 9-15s). 0.5 = about 13s faster per row; "
                        "raise it again if the site starts rate-limiting.")
    p.add_argument("--captcha-timeout", type=int,
                   help="Seconds to wait for a CAPTCHA solve. 0 = wait indefinitely "
                        "(the default for --source tps, which pauses rather than skip a row)")
    p.add_argument("--direct", action="store_true",
                   help="Use this computer's own IP (or its VPN): no proxy and no proxy "
                        "rotation, even if --proxy, the profile or proxies.txt names one")
    p.add_argument("--proxy-file",
                   help="File of proxies (one per line) to rotate through when Cloudflare "
                        "blocks an exit IP. Defaults to proxies.txt if present.")
    p.add_argument("--skip-solver-check", action="store_true",
                   help="Do not check that the NopeCHA CAPTCHA solver is installed in the "
                        "scraper's Chrome profile (CAPTCHAs then need solving by hand)")

    # VPN
    p.add_argument("--set-baseline", action="store_true",
                   help="Record your real (no-VPN) public IP as the VPN baseline, then exit")
    p.add_argument("--require-vpn", action="store_true",
                   help="Abort the run unless the VPN is verified active")
    p.add_argument("--skip-vpn-check", action="store_true",
                   help="Do not prompt for / verify the VPN")

    # Maintenance
    p.add_argument("--control-file", help=argparse.SUPPRESS)   # GUI pause/stop (FileRunControl)
    p.add_argument("--export-xlsx", action="store_true",
                   help="Regenerate results.xlsx from results.csv and exit")

    # Source site
    p.add_argument("--source", choices=["tps", "fps", "cyber"], default="tps",
                  help="Data source: tps (truepeoplesearch.com), fps (fastpeoplesearch.com) "
                       "or cyber (cyberbackgroundchecks.com)")

    return p.parse_args(argv)


def prompt_proxy_credentials(settings):
    """Interactively ask for the proxy username/password once, just before the
    run starts. Only called for the CLI (not the GUI) and only when a proxy
    host is configured without credentials. Returns a (possibly updated) copy of
    *settings*; a blank username leaves it credential-free.

    These proxies answer an unauthenticated CONNECT with 402 (not a 407
    challenge), so Chrome can't pop its own sign-in dialog — we collect the
    credentials here and inject them via the local relay (see proxy_auth.py)."""
    if not settings.proxy_server or settings.proxy_username:
        return settings
    print(f"\nProxy {settings.proxy_server} needs credentials to authenticate.")
    try:
        user = input("  Proxy username (blank = no auth): ").strip()
        if not user:
            print("  No username entered — continuing without proxy auth.\n")
            return settings
        password = getpass.getpass("  Proxy password (hidden): ").strip()
    except (EOFError, KeyboardInterrupt):
        print("  Skipped credential prompt — continuing without proxy auth.\n")
        return settings
    return replace(settings, proxy_username=user, proxy_password=password)


def should_clear_cf_cookies(last_ip, current_ip) -> bool:
    """Pure: does the stored Cloudflare clearance belong to a different IP?

    ``cf_clearance`` is issued *for one exit IP and User-Agent*. Presenting one
    from a different IP doesn't just fail to help — Cloudflare treats the
    mismatch as a bot signal, which is one way a run ends up permanently
    challenged. So when the outbound IP changes between runs (a new proxy, VPN
    on/off), the old clearance must go. Unknown IPs are left alone rather than
    clearing cookies we can't reason about."""
    if not last_ip or not current_ip:
        return False
    return last_ip != current_ip


def rotation_should_drop_clearance(old_ip, new_ip) -> bool:
    """Pure: after switching proxy, is the stored cf_clearance now stale?

    Yes when the exit IP changed or can't be confirmed (a different proxy is
    almost always a different IP, and a clearance from another IP is a bot
    signal). No when the new proxy turns out to exit from the SAME IP — that
    clearance was earned by this very IP, and throwing it away just means
    solving the whole challenge again."""
    if old_ip and new_ip and old_ip == new_ip:
        return False
    return True


def _ip_state_file(settings) -> str:
    return os.path.join(settings.user_data_dir or ".", ".last_outbound_ip")


def _read_last_ip(settings) -> str:
    try:
        with open(_ip_state_file(settings), "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _write_last_ip(settings, ip: str):
    if not ip:
        return
    try:
        os.makedirs(settings.user_data_dir, exist_ok=True)
        with open(_ip_state_file(settings), "w", encoding="utf-8") as f:
            f.write(ip)
    except OSError as e:
        logger.debug(f"[CF] Could not record the outbound IP: {e}")


async def clear_cf_cookies(context, page, host_fragment: str) -> int:
    """Delete cf_clearance / cf_chl_* for *host_fragment*. Returns how many.

    Uses CDP because Playwright can only clear cookies wholesale, and the
    profile's site logins are worth keeping."""
    try:
        cookies = await context.cookies()
    except Exception:
        return 0
    targets = [c for c in cookies
               if host_fragment in (c.get("domain") or "")
               and (c.get("name") == "cf_clearance"
                    or (c.get("name") or "").startswith("cf_chl"))]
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
        logger.debug(f"[CF] Could not delete Cloudflare cookies: {e}")
        return 0
    return len(targets)


def _target_host(source: str) -> str:
    return {"cyber": "cyberbackgroundchecks", "fps": "fastpeoplesearch"}.get(source, "truepeoplesearch")


def next_proxy(candidates, tried, current=""):
    """Pure: pick the next proxy to try, or None when the list is exhausted.

    Cloudflare answers a blocked datacenter IP with a 403 block page, not a
    solvable CAPTCHA, so the only real remedy is a different exit IP. This walks
    the rotation list in order, skipping anything already tried (and the proxy in
    use), so a run can recover instead of failing every remaining row.
    """
    # Compare by host:port, not by the raw line: the current proxy is held as a
    # bare "host:port" while list entries carry credentials ("user:pass@host:port"
    # or "host:port:user:pass"), so the old string test never matched — the run
    # went back to proxies it had just tried (38.154.185.97 five times in one row,
    # each costing the operator another CAPTCHA). A proxy listed twice counts once.
    def key(p):
        return parse_proxy(p)[0] if p else ""

    used = {key(p) for p in tried if p}
    if current:
        used.add(key(current))
    for candidate in candidates or []:
        if candidate and key(candidate) not in used:
            return candidate
    return None


def pacing_summary(settings) -> str:
    """Pure: one line naming the pauses this run will use."""
    lo, hi = sorted((float(settings.request_delay_min), float(settings.request_delay_max)))
    scale = getattr(settings, "dwell_scale", 1.0)
    parts = [f"Pause between rows: random {lo:.1f}-{hi:.1f}s (average ~{(lo + hi) / 2:.1f}s)"]
    if getattr(settings, "source", "tps") in PAUSING_SOURCES:
        r_lo, r_hi = settings.results_dwell_min * scale, settings.results_dwell_max * scale
        d_lo, d_hi = settings.detail_dwell_min * scale, settings.detail_dwell_max * scale
        parts.append(f"reading pauses x{scale:g}: results {r_lo:.0f}-{r_hi:.0f}s, "
                     f"profile {d_lo:.0f}-{d_hi:.0f}s")
    return "; ".join(parts)


def proxy_quota_guidance() -> str:
    """Pure: what to tell the operator when the proxy provider refuses for quota."""
    return ("The proxy provider is refusing every connection because the plan's "
            "bandwidth is used up (HTTP 402 \"Bandwidth limit reached\"). This is not "
            "the target site and not a bad login: all proxies in proxies.txt share "
            "that account, so switching between them cannot help. Top up or upgrade "
            "the plan in the provider's dashboard (or put another provider's proxies "
            "in proxies.txt), then run again — resume skips finished rows.")


def rate_limit_guidance(expires_at=None, now=None, proxies_tried: int = 0,
                        site: str = "TruePeopleSearch") -> str:
    """Pure: what to tell the operator when TPS's rate limit follows the browser
    from proxy to proxy.

    Measured 2026-12-08: proxies idle for five hours were refused on their very
    first search, right after the operator had solved the CAPTCHA — so the limit
    is on this browser, not only the IP. TPS sets an httpOnly, 24-hour `_bfp`
    cookie when it starts throttling; *expires_at* is its expiry (epoch seconds)
    when known. Switching IPs cannot help and every switch costs a CAPTCHA, so
    the honest advice is to stop and come back later — slower."""
    import time as _time

    where = (f" — it followed this browser across {proxies_tried} proxies"
             if proxies_tried > 1 else "")
    msg = (f"{site} is rate-limiting this browser, not just the IP{where}. "
           "Switching proxies won't help and every switch costs a CAPTCHA, so the run "
           "stops here (progress is saved).")
    if expires_at:
        now = _time.time() if now is None else now
        left = max(0, int(expires_at - now))
        when = _time.strftime("%H:%M on %b %d", _time.localtime(expires_at))
        msg += (f" Its 24-hour marker expires at {when} (in {left // 3600}h "
                f"{(left % 3600) // 60:02d}m) — the restriction most likely lifts then.")
    else:
        msg += " Wait a few hours before trying again."
    msg += (" When you resume, go slower: one run at a time, smaller batches, and "
            "longer pauses (e.g. --dwell-scale 1.3 --delay-min 10 --delay-max 20).")
    return msg


async def _browser_flag_expiry(context):
    """Expiry (epoch seconds) of TPS's `_bfp` throttle cookie, or None."""
    try:
        for c in await context.cookies():
            if c.get("name") == "_bfp" and "truepeoplesearch" in (c.get("domain") or ""):
                exp = c.get("expires")
                return exp if exp and exp > 0 else None
    except Exception:
        pass
    return None


def _select_rows(rows, settings):
    """Apply the --start/--end range, then resume/retry filtering. Returns the
    final list of rows to process (may be empty)."""
    total = len(rows)
    start_idx = settings.start_row if settings.start_row is not None else 1
    end_idx = settings.end_row if settings.end_row is not None else total
    selected = rows[max(0, start_idx - 1):end_idx]
    logger.info(f"[INIT] Selected rows {start_idx}-{end_idx} ({len(selected)} of {total})")

    completed = load_completed_rows(settings.output_csv)  # {Input Row #: Status}
    if settings.retry_failed:
        # INPUT_ERROR counts as retryable: it means the search data never reached
        # the site's form, so — unlike NOT_FOUND — the row carries no finding
        # about the address and is exactly what a re-run should pick up.
        retry_statuses = (STATUS_FAILED, STATUS_INPUT_ERROR)
        retryable = [n for n, s in completed.items() if s in retry_statuses]
        if retryable:
            by_status = {s: sum(1 for n, v in completed.items() if v == s)
                         for s in retry_statuses}
            detail = ", ".join(f"{count} {status}" for status, count in by_status.items()
                               if count)
            logger.info(f"[RESUME] --retry-failed: {len(retryable)} row(s) will be "
                        f"re-processed ({detail})")
        completed = {n: s for n, s in completed.items() if s not in retry_statuses}

    if completed and settings.resume:
        before = len(selected)
        selected = [r for r in selected if r["Input Row #"] not in completed]
        skipped = before - len(selected)
        if skipped:
            logger.info(f"[RESUME] Auto-resume: skipped {skipped} already-completed row(s); "
                        f"{len(selected)} remaining")
    elif completed and not settings.resume:
        logger.info("[RESUME] --no-resume: re-scraping all selected rows (duplicates may append)")

    return selected


async def _start_browser(pw, settings, control=None, check_solver=True):
    """Start the auth relay (if needed), launch Chrome, and connect over CDP.

    Returns ``(browser, context, page, proxy_relay)``. Extracted from ``_run`` so
    the whole browser+proxy stack can be torn down and restarted mid-run when
    Cloudflare blocks an exit IP — the proxy is a Chrome *launch* flag, so
    switching it means relaunching."""
    proxy_relay = None
    launch_settings = settings
    logger.info(f"[CONNECTION] Trying {connection_route(settings)} — checking its IP…")
    _set_console_title(settings, connection_route(settings))
    if settings.proxy_server and settings.proxy_username:
        proxy_relay = await start_proxy_relay(
            settings.proxy_server, settings.proxy_username, settings.proxy_password)
        launch_settings = replace(settings, proxy_server=proxy_relay.address,
                                  proxy_username="", proxy_password="")
        logger.info(f"[PROXY] Authenticating to {settings.proxy_server} via local relay "
                    f"{proxy_relay.address}")

    launched = chrome.launch_chrome_with_profile(launch_settings)

    logger.info(f"[INIT] Connecting to Chrome via CDP on port {settings.cdp_port}...")
    browser = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{settings.cdp_port}")

    contexts = browser.contexts
    if contexts:
        context = contexts[0]
        logger.info(f"[INIT] Connected to existing context ({len(context.pages)} open tabs)")
    else:
        context = await browser.new_context()
        logger.info("[INIT] Created new browser context")

    page = await context.new_page()
    logger.info("[INIT] Opened new tab for scraping")
    if settings.save_bandwidth:
        await install_bandwidth_saver(page)
    for p in context.pages:
        if p != page and (p.url == "about:blank" or p.url.startswith("data:")):
            try:
                await p.close()
            except Exception:
                pass
    if launched and check_solver:
        await ensure_captcha_solver(context, page, settings, *launched, control=control)
    return browser, context, page, proxy_relay


def connection_route(settings) -> str:
    """Pure: which way requests leave, in words."""
    if settings.proxy_server:
        return f"proxy {settings.proxy_server}"
    if settings.direct_connection:
        return "your own IP (direct mode, no proxies)"
    return "your own IP (no proxy set)"


def connection_line(settings, ip) -> str:
    """Pure: the '[CONNECTION]' text the GUI shows on screen."""
    return f"Using IP {ip or 'unknown (IP check failed)'} — {connection_route(settings)}"


def announce_connection(settings, ip):
    """Log the connection in use (the GUI shows these lines on screen) and put it
    in the console window's title, so it is visible without reading the log."""
    text = connection_line(settings, ip)
    logger.info(f"[CONNECTION] {text}")
    _set_console_title(settings, text)


def _set_console_title(settings, text):
    """Show *text* in the console's title bar (no-op without a console, e.g. GUI)."""
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        if k32.GetConsoleWindow():
            tag = f"[{settings.scraper_profile}] " if settings.scraper_profile else ""
            k32.SetConsoleTitleW(f"{tag}Scraper — {text}")
    except Exception:
        pass


# Resource types nothing is read from. Scripts, stylesheets, documents and XHR
# all still load, so pages and challenges behave exactly as before.
SKIPPED_RESOURCE_TYPES = frozenset({"image", "media", "font"})
# Never touched, whatever the type: the CAPTCHA widgets must render as normal.
NEVER_SKIP_HOSTS = ("challenges.cloudflare.com", "hcaptcha.com", "recaptcha.net",
                    "google.com/recaptcha", "gstatic.com/recaptcha", "nopecha")


def should_skip_request(resource_type: str, url: str) -> bool:
    """Pure: is this request one the bandwidth saver drops?"""
    if resource_type not in SKIPPED_RESOURCE_TYPES:
        return False
    low = (url or "").lower()
    return not low.startswith("data:") and not any(h in low for h in NEVER_SKIP_HOSTS)


async def install_bandwidth_saver(page):
    """Abort image/font/video requests in the scraping tab (see Settings.save_bandwidth)."""
    async def _route(route):
        req = route.request
        try:
            if should_skip_request(req.resource_type, req.url):
                await route.abort()
            else:
                await route.continue_()
        except Exception:
            pass  # the page navigated away mid-request — nothing to do
    try:
        await page.route("**/*", _route)
        logger.info("[INIT] Bandwidth saver on: images, fonts and video are not "
                    "downloaded (--load-images to turn off)")
    except Exception as e:
        logger.warning(f"[INIT] Could not turn on the bandwidth saver: {e}")


def format_traffic(total_bytes: int, rows: int = 0) -> str:
    """Pure: '84.2 MB (1.7 MB per row)'."""
    mb = total_bytes / 1_048_576
    text = f"{mb:.1f} MB"
    if rows:
        text += f" ({mb / rows:.2f} MB per row)"
    return text


async def ensure_captcha_solver(context, page, settings, user_data_dir, profile_dir,
                                control=None, poll_seconds=2.0):
    """Make sure NopeCHA is installed and enabled in the profile Chrome opened.

    Every CAPTCHA is solved by that extension; without it a challenge just sits
    on screen until someone clicks it, and on truepeoplesearch Cloudflare tends
    to re-issue it on the next page anyway. The project's .chrome-profile is
    gitignored, so it is empty on any new machine or after a Windows reinstall —
    which is why the run "worked on one PC" and kept showing CAPTCHAs elsewhere.

    When the solver is missing or disabled this opens the right page (the Web
    Store listing, or chrome://extensions to switch it on), alerts the operator,
    and waits — reading the profile files, not stdin, so the GUI works too —
    until it is enabled or ``solver_setup_timeout`` runs out. Returns the final
    state; the run continues either way (CAPTCHAs then need a manual solve)."""
    if settings.skip_solver_check:
        return None
    state = chrome.solver_state(user_data_dir, profile_dir)
    if state == chrome.SOLVER_ENABLED:
        logger.info("[SOLVER] NopeCHA CAPTCHA solver is installed and enabled in profile "
                    f"{profile_dir!r}")
        return state

    from web_crawler import notify

    if state == chrome.SOLVER_MISSING:
        target = chrome.NOPECHA_STORE_URL
        action = "click 'Add to Chrome' on the NopeCHA page that just opened"
    else:
        target = "chrome://extensions/"
        action = "switch NopeCHA ON in the chrome://extensions page that just opened"

    logger.warning("!" * 60)
    logger.warning(f"[SOLVER] The NopeCHA CAPTCHA solver is {state.upper()} in the scraper's "
                   f"Chrome profile ({os.path.join(user_data_dir, profile_dir)}).")
    logger.warning("[SOLVER] Without it every CAPTCHA has to be solved by hand, and it "
                   "will keep coming back.")
    logger.warning(f"[SOLVER] ONE-TIME SETUP: {action}. The run continues by itself once "
                   "it is enabled.")
    logger.warning("!" * 60)

    setup_page = None
    try:
        setup_page = await context.new_page()
        await setup_page.goto(target, wait_until="domcontentloaded", timeout=30000)
    except Exception as e:
        logger.warning(f"[SOLVER] Could not open {target} automatically ({e}); "
                       "open it yourself in the scraper's Chrome window.")
    if settings.notify_on_captcha:
        notify.toast("CAPTCHA solver needs installing",
                     "Install / enable NopeCHA in the scraper's Chrome window.")
        notify.beep(3)
        if setup_page is not None:
            await notify.focus_page(setup_page)

    loop = asyncio.get_event_loop()
    start = loop.time()
    timeout = max(0, settings.solver_setup_timeout)
    while loop.time() - start < timeout:
        if control is not None and control.stopped:
            break
        await asyncio.sleep(poll_seconds)
        state = chrome.solver_state(user_data_dir, profile_dir)
        if state == chrome.SOLVER_ENABLED:
            logger.info("[SOLVER] NopeCHA is installed and enabled — continuing. Future "
                        "runs on this machine will not ask again.")
            break
    else:
        logger.error(f"[SOLVER] NopeCHA is still {state} after {timeout}s — continuing "
                     "without it. CAPTCHAs will need to be solved by hand. "
                     "(--skip-solver-check silences this check.)")

    if setup_page is not None and state == chrome.SOLVER_ENABLED:
        try:
            await setup_page.close()
        except Exception:
            pass
    try:
        await page.bring_to_front()
    except Exception:
        pass
    return state


async def _stop_relay(proxy_relay):
    """Close the localhost auth relay, if one is running."""
    if proxy_relay is not None:
        try:
            await proxy_relay.aclose()
        except Exception as e:
            logger.debug(f"[PROXY] Relay close note: {e}")


async def _run(settings, control=None):
    """Async core: launch Chrome, connect over CDP, process rows.

    *control* is an optional :class:`RunControl` used by the GUI to pause/stop
    between rows; the CLI passes None and runs straight through."""
    try:
        rows = read_input_csv(settings.input_csv)
    except FileNotFoundError:
        logger.error(f"[INIT] Input CSV not found: {settings.input_csv}")
        logger.error("  -> Place your CSV at the path above or pass --input.")
        return
    except Exception as e:
        logger.error(f"[INIT] Error reading CSV: {e}")
        return

    if not rows:
        logger.error("[INIT] No rows found in CSV file")
        return

    # truepeoplesearch pauses on a CAPTCHA rather than failing the row: the
    # operator is notified and the run continues the moment it is solved. Waiting
    # is only wasteful when something else could be tried, which is why this is
    # not the policy for the other sources.
    if settings.source in PAUSING_SOURCES and not settings.captcha_block_until_solved:
        # An explicit --captcha-timeout wins; only the untouched default (300) is
        # replaced by "wait as long as it takes".
        from web_crawler.config import DEFAULTS
        timeout = (0 if settings.captcha_solve_timeout == DEFAULTS.captcha_solve_timeout
                   else settings.captcha_solve_timeout)
        settings = replace(settings, captcha_block_until_solved=True,
                           captcha_solve_timeout=timeout)
        logger.info(f"[INIT] {SITE_NAMES.get(settings.source, settings.source)}: a CAPTCHA "
                    "will PAUSE the run (with a notification) until solved, instead of "
                    "failing the row.")
    # Say which pacing this run uses: a --delay-max (or dwell) that didn't take
    # effect was otherwise only visible by reading every [DELAY] line.
    logger.info(f"[INIT] {pacing_summary(settings)}")

    logger.info(f"[INIT] CSV loaded: {len(rows)} total records")
    # Rows a previous run could only save to backup copies (results.csv was open
    # in Excel) go back into results.csv first, so resume doesn't redo them.
    try:
        merge_backup_files(settings.output_csv)
    except (PermissionError, TimeoutError) as e:
        logger.warning(f"[OUTPUT] Could not merge backup copies yet ({e}) — close results.csv in Excel")
    rows = _select_rows(rows, settings)
    if not rows:
        logger.info("[INIT] Nothing left to process — all selected rows are already done.")
        return

    results, failed, not_found, input_errors = [], [], [], []
    row_timers = []   # per-row RowTimer, so the run can report real speed
    # Proxy rotation list: used only when Cloudflare *blocks* an exit IP, which
    # no amount of CAPTCHA solving can fix.
    proxy_candidates = [] if settings.direct_connection else read_proxy_file(settings.proxy_file)
    if settings.direct_connection:
        logger.info("[PROXY] Direct mode: proxies and proxy rotation are OFF — every "
                    "request uses this computer's own IP (or its VPN).")
    tried_proxies = [settings.proxy_server] if settings.proxy_server else []
    if proxy_candidates:
        logger.info(f"[PROXY] {len(proxy_candidates)} proxy/proxies available for rotation "
                    f"from {settings.proxy_file}")
        # With somewhere to rotate to, don't spend the full manual-solve budget on
        # a challenge nothing is solving — switch IP instead.
        if settings.captcha_solve_timeout > settings.challenge_stall_timeout:
            logger.info(f"[CAPTCHA] Challenge budget reduced to "
                        f"{settings.challenge_stall_timeout}s per attempt because other "
                        f"proxies are available (set WEB_CRAWLER_CHALLENGE_STALL to change)")
            settings = replace(settings,
                               captcha_solve_timeout=settings.challenge_stall_timeout)

    async with async_playwright() as pw:
        browser, context, page, proxy_relay = await _start_browser(pw, settings, control)

        search_mod = _get_search_module(settings.source)
        current_ip = await search_mod.log_public_ip(page, settings.proxy_server)
        announce_connection(settings, current_ip)

        # A cf_clearance minted for a different exit IP is worse than none: the
        # mismatch reads as a bot signal and every navigation gets challenged.
        # Drop it whenever the outbound IP has changed since the last run.
        if should_clear_cf_cookies(_read_last_ip(settings), current_ip):
            dropped = await clear_cf_cookies(context, page, _target_host(settings.source))
            logger.info(f"[CF] Outbound IP changed since the last run — dropped {dropped} "
                        f"stale Cloudflare cookie(s) so a fresh clearance can be issued")
        _write_last_ip(settings, current_ip)

        stopped_early = False
        blocked_abort = False   # set when every proxy is blocked; ends the run cleanly
        rate_limit_abort = False        # ...because TPS's rate limit follows the browser
        consecutive_rate_limits = 0     # proxies in a row refused by TPS's rate limit
        traffic_before = 0              # proxy bytes from relays already replaced
        proxy_quota_abort = False       # ...because the proxy plan's bandwidth ran out
        bandwidth_refusals = 0          # proxies refused for the plan's bandwidth
        for idx, row in enumerate(rows, 1):
            # Honor GUI pause/stop at the (crash-safe) row boundary.
            if control is not None:
                await control.wait_while_paused()
                if control.stopped:
                    logger.info(f"[STOP] Stopped by user after {idx - 1} row(s) — progress saved.")
                    stopped_early = True
                    break

            csv_row_num = row["Input Row #"]
            target_name = row["Target Name"]

            # Search by the MAILING address (both TPS and cyber), falling back to
            # the property address only for rows that have no mailing data.
            address = row.get("Mailing Address", "") or row["Property Address"]
            city = row.get("Mailing City", "") or row["Property City"]
            state = row.get("Mailing State", "") or row["Property State"]

            logger.info(f"\n{'-' * 50}")
            logger.info(f"[ROW {idx}/{len(rows)}] (Input CSV Row #{csv_row_num}) "
                        f"{target_name} | {address}, {city}, {state}")
            logger.info(f"{'-' * 50}")

            row_timer = RowTimer()
            row_label = f"row {idx}/{len(rows)} (CSV #{csv_row_num}) {target_name}"
            success = False
            no_results = False
            input_error = False
            try:
                attempt = 0
                while attempt < settings.max_retries:
                    attempt += 1
                    logger.info(f"[ROW {idx}] Attempt {attempt}/{settings.max_retries}")
                    data = await search_mod.search_property(
                        page, target_name, address, city, state, settings,
                        # Retries start from a freshly loaded homepage; a first
                        # attempt may use the search bar of the page it is on.
                        **({"row_label": row_label, "timer": row_timer,
                            "fresh": attempt > 1}
                           if settings.source in PAUSING_SOURCES else {}))

                    if data not in ("IP_BLOCKED", "PROXY_FAILED"):
                        consecutive_rate_limits = 0
                    if data in ("IP_BLOCKED", "PROXY_FAILED"):
                        # PROXY_FAILED: the proxy itself is broken (bad login,
                        # refused tunnel) — every row would fail the same way, so
                        # switch proxy exactly as for a block.
                        proxy_broken = data == "PROXY_FAILED"
                        # TPS's own rate limit (not a Cloudflare block)? If it
                        # follows us to the next proxy too, it is on the browser:
                        # stop instead of making the operator solve a CAPTCHA per
                        # proxy for searches that will be refused anyway.
                        rate_limited = (not proxy_broken and settings.source in PAUSING_SOURCES
                                        and await blocked_because_rate_limited(page))
                        if not proxy_broken:
                            consecutive_rate_limits = consecutive_rate_limits + 1 if rate_limited else 0
                        if rate_limited and consecutive_rate_limits >= settings.rate_limit_stop_after:
                            guidance = rate_limit_guidance(await _browser_flag_expiry(context),
                                                           proxies_tried=consecutive_rate_limits,
                                                           site=SITE_NAMES.get(settings.source, settings.source))
                            logger.error(f"[ROW {idx}] {guidance}")
                            if settings.notify_on_captcha:
                                from web_crawler import notify
                                notify.toast(f"Run stopped: {SITE_NAMES.get(settings.source, settings.source)} rate limit",
                                             "Switching proxies won't help. See the log for "
                                             "when to try again.")
                            rate_limit_abort = True
                            blocked_abort = True
                            break
                        # Cloudflare is refusing this exit IP outright (403 block
                        # page, no solvable widget) or TPS throttled it. Retrying
                        # from the same IP is pointless and prolongs it — switch IP.
                        refusal = (proxy_relay.last_refusal
                                   if proxy_broken and proxy_relay is not None else None)
                        if refusal:
                            logger.error(f"[ROW {idx}] Proxy {settings.proxy_server}: {refusal}")
                            if "bandwidth is used up" in refusal:
                                bandwidth_refusals += 1
                        if bandwidth_refusals >= 2:
                            # Same provider account behind every proxy: switching
                            # through the rest only repeats the refusal.
                            logger.error(f"[ROW {idx}] {proxy_quota_guidance()}")
                            if settings.notify_on_captcha:
                                from web_crawler import notify
                                notify.toast("Run stopped: proxy bandwidth used up",
                                             "Top up the proxy plan, then run again.")
                            proxy_quota_abort = True
                            blocked_abort = True
                            break
                        candidate = next_proxy(proxy_candidates, tried_proxies,
                                               settings.proxy_server)
                        if candidate is None and settings.direct_connection:
                            logger.error(f"[ROW {idx}] Your own IP was refused "
                                         f"({'rate limit' if rate_limited else 'block'}) and direct "
                                         f"mode never switches to a proxy — stopping the run so "
                                         f"progress is kept. Turn direct mode off to rotate "
                                         f"through proxies.txt, or wait and try later.")
                        elif candidate is None:
                            logger.error(f"[ROW {idx}] {'This proxy is broken' if proxy_broken else 'IP is blocked'} "
                                         f"and no untried proxy is left — stopping the run so progress is kept.")
                        if candidate is None:
                            logger.error(f"[ROW {idx}] {block_guidance(settings.source, settings.proxy_server, rate_limited)}")
                            rate_limit_abort = rate_limited
                            blocked_abort = True
                            break
                        site_name = SITE_NAMES.get(settings.source, settings.source)
                        why = (refusal.split(' (')[0] if refusal else 'proxy error: bad login or refused connection') if proxy_broken \
                            else f'{site_name} rate limit' if rate_limited else 'Cloudflare block'
                        logger.warning(f"[ROW {idx}] This IP was refused "
                                       f"({why}) "
                                       f"— rotating to the next proxy and relaunching Chrome.")
                        tried_proxies.append(candidate)
                        server, user, password = parse_proxy(candidate)
                        settings = replace(settings, proxy_server=server,
                                           proxy_username=user, proxy_password=password)
                        # Relaunch Chrome first, THEN drop the old relay: the
                        # relaunch kills the browser holding the old relay's
                        # tunnels open, so its shutdown can finish promptly.
                        old_relay = proxy_relay
                        traffic_before += old_relay.bytes_relayed if old_relay is not None else 0
                        browser, context, page, proxy_relay = await _start_browser(
                            pw, settings, control, check_solver=False)
                        await _stop_relay(old_relay)
                        new_ip = await search_mod.log_public_ip(page, settings.proxy_server)
                        announce_connection(settings, new_ip)
                        # The stored clearance belongs to the blocked IP — unless
                        # the new proxy exits from that same IP, in which case it
                        # was earned here and is kept.
                        if rotation_should_drop_clearance(_read_last_ip(settings), new_ip):
                            dropped = await clear_cf_cookies(context, page,
                                                             _target_host(settings.source))
                            if dropped:
                                logger.info(f"[CF] Dropped {dropped} Cloudflare cookie(s) "
                                            f"from the previous IP")
                        else:
                            logger.info("[CF] New proxy exits from the same IP — keeping "
                                        "the Cloudflare clearance already earned")
                        _write_last_ip(settings, new_ip)
                        attempt -= 1  # a proxy switch is not one of the row's retries
                        continue
                    if data == "CHALLENGE_FAILED":
                        logger.warning(f"[ROW {idx}] Challenge failed, retrying after backoff...")
                        await asyncio.sleep(10)
                    elif data == "INPUT_ERROR":
                        # The search data never reached the site's form. Retry
                        # (a fresh page load often fixes a half-rendered form),
                        # but remember it so the row is recorded as an input
                        # error rather than a plain failure if it never takes.
                        input_error = True
                        logger.error(f"[ROW {idx}] Search data was not accepted by the "
                                     f"site's form — see the [SEARCH] error above.")
                        await asyncio.sleep(3)
                    elif data == "NO_RESULTS":
                        logger.info(f"[ROW {idx}] No results on the site — recording NOT_FOUND")
                        no_results = True
                        break
                    elif data and isinstance(data, dict) and not has_contact_data(data):
                        input_error = False
                        logger.warning(f"[ROW {idx}] The profile for '{data.get('Agent Name', '')}' "
                                       f"showed no phones, emails or address — the page was not "
                                       f"read properly. Not saving it; retrying...")
                        await asyncio.sleep(2)
                    elif data and isinstance(data, dict):
                        data["Input Row #"] = csv_row_num
                        data["Target Name"] = target_name
                        data["Source"] = settings.source
                        data["Property Address"] = row["Property Address"]
                        data["Property City"] = row["Property City"]
                        data["Property State"] = row["Property State"]
                        data.setdefault("Property Zip", "")
                        display_record(data)
                        save_single_result(data, settings.output_csv)
                        results.append(data)
                        logger.info(f"[ROW {idx}] {data.get('Status', STATUS_SUCCESS)} - "
                                    f"{data.get('Agent Name', 'N/A')}")
                        success = True
                        break
                    elif await is_blocked(page):
                        input_error = False
                        logger.warning(f"[ROW {idx}] Blocked (403), retrying after backoff...")
                        await asyncio.sleep(10)
                    else:
                        input_error = False
                        logger.warning(f"[ROW {idx}] Attempt {attempt} failed, retrying...")
                        await asyncio.sleep(2)
            except Exception as e:
                logger.error(f"[ROW {idx}] Unexpected error: {e}")
                # If the user pressed Stop (which closes Chrome), exit cleanly.
                if control is not None and control.stopped:
                    stopped_early = True
                    break
                if page.is_closed():
                    logger.warning(f"[ROW {idx}] Tab was closed — opening a fresh one")
                    try:
                        page = await context.new_page()
                    except Exception:
                        logger.warning(f"[ROW {idx}] Browser is gone — ending run.")
                        stopped_early = True
                        break

            row_timer.finish()
            row_timers.append(row_timer)
            logger.info(f"[TIME] Row {idx}: {row_timer.summary_line()}")

            if blocked_abort:
                stopped_early = True
                if rate_limit_abort:
                    logger.error(f"[STOP] Run stopped at row {idx} — {SITE_NAMES.get(settings.source, settings.source)}'s rate "
                                 f"limit is on this browser (see above for when it should "
                                 f"lift). Progress up to here is saved; resume skips finished rows.")
                elif proxy_quota_abort:
                    logger.error(f"[STOP] Run stopped at row {idx} — the proxy plan's bandwidth "
                                 f"is used up. Progress up to here is saved; resume skips "
                                 f"finished rows once the plan is topped up.")
                else:
                    logger.error(f"[STOP] Run stopped at row {idx} — Cloudflare is blocking every "
                                 f"available IP. Progress up to here is saved; re-run with a "
                                 f"working proxy/VPN to continue (resume skips finished rows).")
                break

            if no_results:
                not_found.append(row)
                save_single_result(make_status_record(row, STATUS_NOT_FOUND, settings.source), settings.output_csv)
            elif not success and input_error:
                # Distinct from FAILED: the site never got our search data, so
                # this row is a form/input problem to fix — not evidence that
                # the address has no owner on record.
                logger.error(f"[ROW {idx}] INPUT ERROR after {settings.max_retries} attempts — "
                             f"the search data could not be entered on the site "
                             f"({address}, {city}, {state})")
                input_errors.append(row)
                save_single_result(make_status_record(row, STATUS_INPUT_ERROR, settings.source),
                                   settings.output_csv)
            elif not success:
                logger.error(f"[ROW {idx}] FAILED after {settings.max_retries} attempts — skipping")
                failed.append(row)
                save_single_result(make_status_record(row, STATUS_FAILED, settings.source), settings.output_csv)

            if idx < len(rows):
                delay = random.uniform(settings.request_delay_min, settings.request_delay_max)
                logger.info(f"[DELAY] Waiting {delay:.1f}s before next search...")
                await asyncio.sleep(delay)

        # Do NOT close the browser — it's the user's personal Chrome.
        logger.info("[CLEANUP] Disconnecting from Chrome (browser stays open)")

    proxy_bytes = traffic_before + (proxy_relay.bytes_relayed if proxy_relay is not None else 0)
    await _stop_relay(proxy_relay)

    # Export xlsx from the crash-safe CSV.
    _export(settings)

    low_confidence = [r for r in results if r.get("Status") == STATUS_LOW_CONFIDENCE]
    processed = len(results) + len(failed) + len(not_found) + len(input_errors)
    logger.info("\n" + "=" * 60)
    logger.info("SCRAPING STOPPED EARLY" if stopped_early else "SCRAPING COMPLETE")
    logger.info(f"  Total processed:  {processed} of {len(rows)} selected")
    logger.info(f"  Successful:       {len(results)}")
    if low_confidence:
        logger.info(f"    (low confidence: {len(low_confidence)} — check 'Status' column)")
    logger.info(f"  Not found:        {len(not_found)}")
    if input_errors:
        logger.info(f"  Input errors:     {len(input_errors)}")
        logger.info("    (the site never received the search data — check the input "
                    "columns for those rows, then re-run)")
    logger.info(f"  Failed:           {len(failed)}")
    if failed:
        logger.info("    (re-run with --retry-failed to try these again)")
    stats = summarize_rows(row_timers)
    if stats["rows"]:
        logger.info(f"  Time per row:     {format_duration(stats['work_avg'])} average "
                    f"(excluding CAPTCHA waits), slowest "
                    f"{format_duration(stats['slowest_work'])}")
        logger.info(f"  Total work time:  {format_duration(stats['work_total'])}")
        if stats["captcha_total"]:
            logger.info(f"  CAPTCHA waiting:  {format_duration(stats['captcha_total'])} "
                        f"(time spent waiting for a human — not scraper speed)")
    if proxy_bytes:
        logger.info(f"  Proxy traffic:    {format_traffic(proxy_bytes, processed)} — "
                    f"what the proxy plan is billed")
    logger.info(f"  Output saved to:  {settings.output_csv}")
    logger.info("=" * 60)


def _export(settings):
    """Export results.xlsx next to results.csv, reporting a locked file cleanly.
    Dedupes the CSV first so the workbook has one row per input location."""
    try:
        # Rows saved to backup copies while results.csv was open in Excel.
        merge_backup_files(settings.output_csv)
        dedupe_results_file(settings.output_csv)
    except PermissionError:
        logger.warning("[OUTPUT] Could not dedupe results.csv (locked) — exporting as-is.")
    except Exception as e:
        logger.warning(f"[OUTPUT] Dedupe skipped: {e}")

    xlsx_path = settings.output_csv.replace(".csv", ".xlsx")
    try:
        # The input CSV gives the "Results" sheet the client's own layout
        # (PH NO / Email filled in); the detailed table follows as "Run details".
        export_xlsx(settings.output_csv, xlsx_path, input_csv=settings.input_csv)
    except PermissionError:
        logger.error(f"[XLSX] Could not write {xlsx_path} — it is open in Excel. "
                     "Close it and re-run with --export-xlsx.")
    except Exception as e:
        logger.error(f"[XLSX] Export failed: {e}")


async def _setup_profile(settings):
    """Launch the profile's Chrome and run the solver preflight with a long
    window, so NopeCHA can be installed before the first real run."""
    settings = replace(settings, skip_solver_check=False,
                       solver_setup_timeout=max(settings.solver_setup_timeout, 1800))
    async with async_playwright() as pw:
        browser, context, page, relay = await _start_browser(pw, settings, check_solver=False)
        user_data_dir = settings.user_data_dir or chrome.default_user_data_dir()
        profile_dir = chrome.resolve_profile_dir(user_data_dir, settings.profile_dir)
        state = await ensure_captcha_solver(context, page, settings, user_data_dir, profile_dir)
        if state == chrome.SOLVER_ENABLED:
            logger.info("[PROFILE] Ready: NopeCHA is installed in this profile. Start scraping "
                        "with the same --scraper-profile.")
        else:
            logger.error("[PROFILE] NopeCHA is still not enabled in this profile — run "
                         "--setup-profile again and click 'Add to Chrome'.")
        await _stop_relay(relay)


def main(argv=None):
    """Console entry point."""
    args = parse_args(argv)
    created_profile = False
    if args.scraper_profile:
        from web_crawler import profiles as _profiles
        from web_crawler.config import PROJECT_DIR
        try:
            _, created_profile = _profiles.ensure_profile(
                args.scraper_profile, _profiles.profiles_path(PROJECT_DIR))
        except (ValueError, OSError) as e:
            print(f"[ERROR] Scraper profile: {e}")
            sys.exit(2)
    try:
        settings = load_settings(args)
    except ValueError as e:
        print(f"[ERROR] {e}")
        sys.exit(2)
    _setup_logging(settings.log_file, settings.scraper_profile)
    if settings.scraper_profile:
        if created_profile:
            logger.info(f"[PROFILE] Created new scraper profile {settings.scraper_profile!r} "
                        f"in profiles.json")
        logger.info(f"[PROFILE] Scraper profile {settings.scraper_profile!r}: Chrome port "
                    f"{settings.cdp_port}, browser data {settings.user_data_dir}, "
                    f"log {os.path.basename(settings.log_file)}")

    # --setup-profile: open this profile's Chrome, install/enable NopeCHA, exit.
    if args.setup_profile:
        asyncio.run(_setup_profile(settings))
        return

    # --export-xlsx: regenerate the workbook from the CSV and exit.
    if args.export_xlsx:
        _export(settings)
        return

    # --set-baseline: record the real IP and exit.
    if args.set_baseline:
        vpn.set_baseline_interactive(settings)
        return

    # Ask for proxy credentials once at startup (host comes from --proxy). No-op
    # if creds were already supplied (embedded in --proxy, --proxy-auth, or env).
    settings = prompt_proxy_credentials(settings)

    if settings.proxy_server:
        auth_note = " (authenticated)" if settings.proxy_username else ""
        logger.info(f"[INIT] IP rotation via proxy: {settings.proxy_server}{auth_note}")
    else:
        logger.info("[INIT] No proxy configured — running on your direct/VPN IP")

    # VPN gate before doing anything heavy.
    if not vpn.ensure_vpn(settings):
        logger.error("[INIT] VPN check failed — aborting. "
                     "Use --skip-vpn-check to bypass, or --set-baseline first.")
        return

    control = FileRunControl(args.control_file) if args.control_file else None
    try:
        asyncio.run(_run(settings, control))
    except KeyboardInterrupt:
        logger.warning("\n[INIT] Interrupted by user. Progress is saved in results.csv — "
                       "re-run to auto-resume.")
    except Exception as e:
        logger.error(f"[ERROR] Fatal error: {e}")
        raise


if __name__ == "__main__":
    main()
