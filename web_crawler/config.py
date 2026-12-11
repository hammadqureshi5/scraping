# ============================================================
# config.py — Centralized configuration (Settings dataclass)
# ============================================================
"""All tunables live on a single ``Settings`` dataclass so the same values can
come from built-in defaults, environment variables, or CLI flags — in that
order of increasing precedence (CLI wins).

This replaces the old module-level constants. ``DEFAULTS`` is exposed as a
stable baseline for tests and for callers that want the unmodified values.

Environment variables use the ``WEB_CRAWLER_`` prefix, e.g.
``WEB_CRAWLER_PROXY_SERVER=us.gate.iproyal.com:12321``.
"""

import os
import sys
from dataclasses import dataclass, field, fields, replace
from typing import Optional
from urllib.parse import urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Project root is the directory that contains the package. When packaged as a
# PyInstaller .exe, __file__ lives in a temp extraction dir, so anchor the
# input/output/profile files next to the .exe the client actually launched
# (sys.executable) instead — that way results.csv, .chrome-profile, and the log
# land beside the program, exactly like a source checkout puts them at the root.
if getattr(sys, "frozen", False):
    PROJECT_DIR = os.path.dirname(sys.executable)
else:
    PROJECT_DIR = os.path.dirname(BASE_DIR)

# ── Target Websites ─────────────────────────────────────────
TARGET_URL = "https://www.truepeoplesearch.com/"
CYBER_TARGET_URL = "https://www.cyberbackgroundchecks.com/"
FPS_TARGET_URL = "https://www.fastpeoplesearch.com/"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)


def _default_input() -> str:
    return os.path.join(PROJECT_DIR, "input.csv")


def _default_output() -> str:
    return os.path.join(PROJECT_DIR, "results.csv")


def _default_log() -> str:
    return os.path.join(PROJECT_DIR, "scraper.log")


def _default_baseline() -> str:
    return os.path.join(PROJECT_DIR, ".vpn_baseline")


def _default_proxy_file() -> str:
    """The project's proxies.txt, if the client keeps one there.

    Returns "" when absent, so a missing file is simply "no rotation list"
    rather than an error."""
    path = os.path.join(PROJECT_DIR, "proxies.txt")
    return path if os.path.isfile(path) else ""


def read_proxy_file(path: str) -> list:
    """Read one proxy per line, ignoring blanks and ``#`` comments.

    Kept pure-ish (only reads the given path) so proxy-list parsing is testable;
    unreadable files yield an empty list rather than raising, because a broken
    rotation list must never stop a run that was given an explicit --proxy."""
    if not path:
        return []
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            lines = f.readlines()
    except OSError:
        return []
    proxies = []
    for line in lines:
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if entry not in proxies:
            proxies.append(entry)
    return proxies


def _default_user_data_dir() -> str:
    """A dedicated, project-local Chrome user-data dir.

    Using our own dir (instead of the user's everyday ``Chrome\\User Data``)
    is what lets the scraper kill ONLY its own Chrome on relaunch — your normal
    Chrome windows are never touched. The profile is created on first run; you
    install the NopeCHA extension and log into the site in it once.
    """
    return os.path.join(PROJECT_DIR, ".chrome-profile")


@dataclass
class Settings:
    """Every tunable for a scraping run. Build one with :func:`load_settings`."""

    # ── File paths ──────────────────────────────────────────
    input_csv: str = field(default_factory=_default_input)
    output_csv: str = field(default_factory=_default_output)
    log_file: str = field(default_factory=_default_log)
    vpn_baseline_file: str = field(default_factory=_default_baseline)

    # ── Chrome / CDP ────────────────────────────────────────
    # chrome_path defaults to None → auto-detect in chrome.py. user_data_dir
    # defaults to a dedicated project-local profile so the scraper only kills
    # its own Chrome (never your everyday windows); override to share your real
    # profile if you prefer.
    chrome_path: Optional[str] = None
    user_data_dir: str = field(default_factory=_default_user_data_dir)
    profile_dir: str = "Profile 11"
    cdp_port: int = 9222

    # ── Proxy ───────────────────────────────────────────────
    # proxy_server is host:port only — Chrome's --proxy-server cannot carry
    # credentials. When the proxy needs username/password auth, the creds live
    # in proxy_username/proxy_password and are supplied at the CDP layer
    # (see web_crawler.proxy_auth). load_settings() splits a combined
    # "user:pass@host:port" --proxy value into these three fields for you.
    proxy_server: str = ""
    proxy_username: str = ""
    proxy_password: str = ""
    proxy_bypass: str = "localhost,127.0.0.1"
    # A file of one proxy per line (the project's proxies.txt by default, when it
    # exists). Cloudflare blocks a datacenter exit IP outright rather than
    # challenging it, and no client-side solving gets past that — so on a block
    # the run switches to the next proxy in this list instead of retrying into
    # the same wall. See web_crawler.challenge.
    proxy_file: str = field(default_factory=lambda: _default_proxy_file())

    # ── Result matching ─────────────────────────────────────
    min_match_score: float = 0.5

    # ── Timing & retries (ms unless noted) ──────────────────
    request_delay_min: float = 3.0      # seconds between searches
    request_delay_max: float = 7.0      # seconds between searches
    page_load_timeout: int = 30000      # ms
    element_timeout: int = 15000        # ms
    max_retries: int = 3
    captcha_solve_timeout: int = 300    # seconds — budget for a manual solve
    # Shorter budget used when a proxy rotation list is available: a Turnstile
    # that NopeCHA can solve goes in seconds, so a challenge still standing after
    # this long is not going to fall on this IP — switching IP is the productive
    # move. Without a rotation list the full captcha_solve_timeout is honoured so
    # a human can still solve it in the window.
    challenge_stall_timeout: int = 90   # seconds
    # truepeoplesearch policy: a CAPTCHA pauses the run instead of failing the
    # row. 0 means "wait as long as it takes" — the operator is notified (toast +
    # beep + the window brought forward) and the run resumes the moment it
    # clears. Skipping ahead wasted the row and risked recording a challenge page
    # as "no results", which is the opposite of what the data is for.
    captcha_block_until_solved: bool = False
    notify_on_captcha: bool = True
    # How many times Cloudflare may re-issue a challenge (cf_clearance set, then
    # challenged again) before the pause-until-solved wait gives up. 0 = never:
    # measured on a datacenter proxy, it passed on the 3rd round, and the old
    # hard-coded cap of 2 quit one round early and threw the clearance away.
    challenge_max_reissues: int = 0
    # Deliberate, randomised "reading" pauses (seconds) on the results list and
    # on the profile page. They replaced two accidental 15s dead waits (see
    # browser_search.wait_for_any) and are sized so a clean row takes ~35s of
    # work instead of ~50s: a modest step, because TPS rate-limits an IP that
    # searches too fast (/ratelimited). dwell_scale multiplies both — 0.5 halves
    # them (~13s/row faster), 1.5 stretches them; 0 removes them entirely.
    results_dwell_min: float = 12.0
    results_dwell_max: float = 18.0
    detail_dwell_min: float = 9.0
    detail_dwell_max: float = 15.0
    dwell_scale: float = 1.0
    # Search each row from the search bar of the page the previous row left us
    # on (results/profile page) instead of reloading the homepage: one page load
    # fewer per row, so the IP stays under TPS's request-count rate limit for
    # longer. Falls back to the homepage whenever that page isn't usable, and
    # retries always start from the homepage. --no-page-reuse turns it off.
    reuse_search_page: bool = True
    # Don't download images, fonts or video in the scraping tab. Nothing is read
    # from them, and they were most of each row's proxy traffic — the provider
    # bills by the GB, and the plan ran out after ~50-70 rows a day (measured
    # 2026-12-11: every proxy answered 402 "Bandwidth limit reached").
    # Cloudflare's challenge host is never blocked. --load-images turns it off.
    save_bandwidth: bool = True
    # Direct mode: no proxy at all and no rotation — every request leaves from
    # this computer's own connection (or its VPN). Overrides --proxy, the
    # scraper profile's start_proxy and proxies.txt. A block or rate limit
    # then stops the run, since there is nothing to switch to.
    direct_connection: bool = False
    # Stop the run when TPS's rate limit refuses this many proxies in a row: it
    # is then following the browser, not the IP, and each further switch only
    # costs the operator another CAPTCHA. 1 = stop at the first rate limit.
    rate_limit_stop_after: int = 2
    # Before the first row, confirm the CAPTCHA solver (NopeCHA) is installed and
    # enabled in the launched profile; if not, open its Web Store page and wait
    # (up to solver_setup_timeout seconds) for it to be installed. A fresh
    # .chrome-profile has no extensions — the commonest reason the CAPTCHA
    # "keeps reappearing" on a new or reinstalled machine.
    skip_solver_check: bool = False
    solver_setup_timeout: int = 900     # seconds

    # ── Browser ─────────────────────────────────────────────
    headless: bool = False              # keep False — manual CAPTCHA needs a window
    viewport_width: int = 1366
    viewport_height: int = 768

    # ── Row range & resume ──────────────────────────────────
    start_row: Optional[int] = None
    end_row: Optional[int] = None
    resume: bool = True                 # auto-resume is the default
    retry_failed: bool = False

    # ── VPN gate ────────────────────────────────────────────
    require_vpn: bool = False
    skip_vpn_check: bool = False

    # ── Scraper profile (several scrapers at once) ──────────
    # Name from profiles.json; sets user_data_dir, cdp_port, log_file and the
    # starting proxy for this run. "" = the default single scraper.
    scraper_profile: str = ""

    # ── Source site ──────────────────────────────────────────
    source: str = "tps"  # "tps" or "cyber"

    @property
    def viewport(self) -> dict:
        return {"width": self.viewport_width, "height": self.viewport_height}


# Stable baseline for tests / callers that want untouched defaults.
DEFAULTS = Settings()


# Maps Settings field -> (env var name, converter). Only fields that make sense
# to override via the environment are listed.
_ENV_MAP = {
    "input_csv": ("WEB_CRAWLER_INPUT_CSV", str),
    "output_csv": ("WEB_CRAWLER_OUTPUT_CSV", str),
    "log_file": ("WEB_CRAWLER_LOG_FILE", str),
    "vpn_baseline_file": ("WEB_CRAWLER_VPN_BASELINE", str),
    "chrome_path": ("WEB_CRAWLER_CHROME_PATH", str),
    "user_data_dir": ("WEB_CRAWLER_USER_DATA_DIR", str),
    "profile_dir": ("WEB_CRAWLER_PROFILE", str),
    "cdp_port": ("WEB_CRAWLER_CDP_PORT", int),
    "proxy_server": ("WEB_CRAWLER_PROXY_SERVER", str),
    "proxy_username": ("WEB_CRAWLER_PROXY_USERNAME", str),
    "proxy_password": ("WEB_CRAWLER_PROXY_PASSWORD", str),
    "proxy_bypass": ("WEB_CRAWLER_PROXY_BYPASS", str),
    "proxy_file": ("WEB_CRAWLER_PROXY_FILE", str),
    "min_match_score": ("WEB_CRAWLER_MIN_MATCH_SCORE", float),
    "max_retries": ("WEB_CRAWLER_MAX_RETRIES", int),
    "captcha_solve_timeout": ("WEB_CRAWLER_CAPTCHA_TIMEOUT", int),
    "request_delay_min": ("WEB_CRAWLER_DELAY_MIN", float),
    "request_delay_max": ("WEB_CRAWLER_DELAY_MAX", float),
    "challenge_stall_timeout": ("WEB_CRAWLER_CHALLENGE_STALL", int),
    "solver_setup_timeout": ("WEB_CRAWLER_SOLVER_SETUP_TIMEOUT", int),
    "challenge_max_reissues": ("WEB_CRAWLER_CHALLENGE_MAX_REISSUES", int),
    "results_dwell_min": ("WEB_CRAWLER_RESULTS_DWELL_MIN", float),
    "results_dwell_max": ("WEB_CRAWLER_RESULTS_DWELL_MAX", float),
    "detail_dwell_min": ("WEB_CRAWLER_DETAIL_DWELL_MIN", float),
    "detail_dwell_max": ("WEB_CRAWLER_DETAIL_DWELL_MAX", float),
    "dwell_scale": ("WEB_CRAWLER_DWELL_SCALE", float),
    "reuse_search_page": ("WEB_CRAWLER_REUSE_SEARCH_PAGE", lambda v: _parse_bool(v)),
    "save_bandwidth": ("WEB_CRAWLER_SAVE_BANDWIDTH", lambda v: _parse_bool(v)),
    "direct_connection": ("WEB_CRAWLER_DIRECT", lambda v: _parse_bool(v)),
    "rate_limit_stop_after": ("WEB_CRAWLER_RATE_LIMIT_STOP_AFTER", int),
    "scraper_profile": ("WEB_CRAWLER_SCRAPER_PROFILE", str),
}

# Maps Settings field -> argparse attribute name (when they differ / to be
# explicit about which CLI flags feed which setting).
_CLI_MAP = {
    "input_csv": "input",
    "output_csv": "output",
    "chrome_path": "chrome_path",
    "user_data_dir": "user_data_dir",
    "profile_dir": "profile",
    "cdp_port": "cdp_port",
    "proxy_server": "proxy",
    "proxy_file": "proxy_file",
    "start_row": "start",
    "end_row": "end",
    "retry_failed": "retry_failed",
    "require_vpn": "require_vpn",
    "skip_vpn_check": "skip_vpn_check",
    "skip_solver_check": "skip_solver_check",
    "source": "source",
    "captcha_solve_timeout": "captcha_timeout",
    "request_delay_min": "delay_min",
    "request_delay_max": "delay_max",
    "dwell_scale": "dwell_scale",
    "scraper_profile": "scraper_profile",
}

_FIELD_NAMES = {f.name for f in fields(Settings)}


def parse_proxy(raw: str):
    """Pure: split a proxy string into ``(server, username, password)``.

    Chrome's ``--proxy-server`` wants a bare ``host:port`` (default scheme
    ``http``); credentials, if any, are returned separately to be supplied over
    CDP. Accepts every shape we see in the wild::

        "host:port"                      -> ("host:port", "",     "")
        "user:pass@host:port"            -> ("host:port", "user", "pass")
        "http://user:pass@host:port"     -> ("host:port", "user", "pass")
        "http://host:port"               -> ("host:port", "",     "")
        "host:port:user:pass"            -> ("host:port", "user", "pass")

    Empty/falsy input returns ``("", "", "")``. The scheme is always dropped.
    """
    if not raw or not raw.strip():
        return "", "", ""
    raw = raw.strip()
    # Provider list format: host:port:user:pass (no scheme, no '@'). Recognised
    # by a numeric 2nd field and 4+ colon-separated parts (password may contain
    # colons, so it takes the remainder).
    if "://" not in raw and "@" not in raw:
        parts = raw.split(":")
        if len(parts) >= 4 and parts[1].isdigit():
            return f"{parts[0]}:{parts[1]}", parts[2], ":".join(parts[3:])
    # urlparse only populates userinfo/host/port when a scheme is present.
    parsed = urlparse(raw if "://" in raw else f"http://{raw}")
    username = parsed.username or ""
    password = parsed.password or ""
    host = parsed.hostname or ""
    server = f"{host}:{parsed.port}" if parsed.port else host
    return server, username, password


def _normalize_proxy(settings: Settings, proxy_auth: Optional[str]) -> Settings:
    """Fold a combined ``--proxy`` value (and optional ``--proxy-auth``) into the
    three proxy fields. Credentials already set explicitly (env / fields) are
    not overwritten; an explicit ``--proxy-auth`` 'user:pass' wins over creds
    embedded in the proxy URL."""
    server, user, pw = parse_proxy(settings.proxy_server)
    if proxy_auth and ":" in proxy_auth:
        u, _, p = proxy_auth.partition(":")
        user, pw = u, p

    updates = {}
    if server != settings.proxy_server:
        updates["proxy_server"] = server
    if user and not settings.proxy_username:
        updates["proxy_username"] = user
    if pw and not settings.proxy_password:
        updates["proxy_password"] = pw
    return replace(settings, **updates) if updates else settings


def _apply_env(settings: Settings) -> Settings:
    """Return a copy of *settings* with any present env vars applied."""
    updates = {}
    for attr, (env_name, conv) in _ENV_MAP.items():
        raw = os.environ.get(env_name)
        if raw is None or raw == "":
            continue
        try:
            updates[attr] = conv(raw)
        except (ValueError, TypeError):
            # Ignore malformed env values rather than crash the run.
            pass
    return replace(settings, **updates) if updates else settings


def _parse_bool(value) -> bool:
    """Env-var boolean: 1/true/yes/on → True, 0/false/no/off → False."""
    v = str(value).strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"not a boolean: {value!r}")


def load_settings(args=None) -> Settings:
    """Build a :class:`Settings` from defaults → environment → CLI args.

    *args* is the ``argparse.Namespace`` from :func:`web_crawler.cli.parse_args`
    (or any object/dict with the same attribute names); pass ``None`` for the
    pure defaults+env result. CLI values that are ``None`` are treated as
    "not provided" and do not override.
    """
    settings = _apply_env(Settings())

    if args is None:
        return _normalize_proxy(settings, None)

    get = (args.get if isinstance(args, dict) else lambda k, d=None: getattr(args, k, d))

    updates = {}
    for attr, cli_name in _CLI_MAP.items():
        val = get(cli_name, None)
        if val is not None:
            updates[attr] = val

    # resume is a tri-state from two mutually-exclusive flags.
    no_resume = get("no_resume", False)
    resume_flag = get("resume", False)
    if no_resume:
        updates["resume"] = False
    elif resume_flag:
        updates["resume"] = True
    # else: keep the default (True)

    if get("no_page_reuse", False):
        updates["reuse_search_page"] = False
    if get("load_images", False):
        updates["save_bandwidth"] = False
    if get("direct", False):
        updates["direct_connection"] = True

    final = replace(settings, **updates) if updates else settings
    final = _apply_scraper_profile(final, get)
    # Split a combined user:pass@host:port --proxy (and any --proxy-auth) into
    # proxy_server + proxy_username/password so Chrome gets a bare host:port.
    final = _normalize_proxy(final, get("proxy_auth", None))
    if final.direct_connection:
        final = replace(final, proxy_server="", proxy_username="", proxy_password="")
    return final


def _apply_scraper_profile(settings: Settings, get) -> Settings:
    """Point the run at its scraper profile (see web_crawler.profiles): its own
    Chrome user-data dir, debugging port, log file and starting proxy. Explicit
    --user-data-dir / --cdp-port / --proxy on the command line still win.

    A profile name passed as --profile (which otherwise names a Chrome profile
    folder *inside* one user-data dir) is taken as the scraper profile: that
    is almost certainly what was meant, and the other reading would put two
    scrapers in one Chrome."""
    from web_crawler import profiles as _profiles

    defined = _profiles.load_profiles(_profiles.profiles_path(PROJECT_DIR))
    name = settings.scraper_profile
    if not name:
        cli_profile = get("profile", None)
        if cli_profile and cli_profile in defined:
            name = cli_profile
            settings = replace(settings, profile_dir=DEFAULTS.profile_dir)
    if not name:
        return settings
    prof = _profiles.resolve_profile(name, defined, PROJECT_DIR)   # ValueError if unknown
    updates = {"scraper_profile": name, "log_file": prof["log_file"]}
    if get("user_data_dir", None) is None:
        updates["user_data_dir"] = prof["user_data_dir"]
    if get("cdp_port", None) is None:
        updates["cdp_port"] = prof["cdp_port"]
    if not get("proxy", None) and prof["start_proxy"]:
        updates["proxy_server"] = _profiles.proxy_line_for(
            prof["start_proxy"], read_proxy_file(settings.proxy_file))
        updates["proxy_username"] = ""
        updates["proxy_password"] = ""
    return replace(settings, **updates)
