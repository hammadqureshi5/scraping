# ============================================================
# challenge.py — Telling a solvable CAPTCHA from an IP block
# ============================================================
"""Classify what Cloudflare is actually showing us, because the two cases need
opposite responses and the old code conflated them.

Both look like "a Cloudflare page" and both come back with HTTP 403:

- **A challenge** ("Just a moment...", "Captcha Challenge - …") is *solvable*:
  NopeCHA or the user gets past it and a ``cf_clearance`` cookie is issued.
  Waiting is the right move.
- **A block** ("Attention Required! | Cloudflare", "Sorry, you have been
  blocked") is the WAF refusing this IP outright. There is no widget to solve
  and no amount of waiting helps — measured live: HTTP 403, no Turnstile iframe,
  never clears.

Treating a block as a challenge is what produced the "CAPTCHA keeps
reappearing" behaviour: every row sat in the 300s solve-wait, three attempts
deep (15 minutes per row) and then failed, while the log kept announcing a fresh
CAPTCHA. The fix is to detect the block, stop waiting, and tell the caller the
IP needs to change.

Everything here is pure so the distinction is unit-tested rather than trusted.
"""

# The WAF block page. "attention required" is Cloudflare's own 1020/1006-family
# title; the body phrases are what its block page says.
BLOCK_TITLE_MARKERS = (
    "attention required",
    "access denied",
    "you have been blocked",
)
BLOCK_CONTENT_MARKERS = (
    "sorry, you have been blocked",
    "you are unable to access",
    "why have i been blocked",
    "this website is using a security service to protect itself",
    "error 1020",
    "error code: 1020",
    "access denied",
)
# The SITE's own throttle, which is not Cloudflare at all. FastPeopleSearch
# redirects a too-busy IP to /rate-limited with the title "Rate Limited";
# measured after its Cloudflare challenge had already been passed, so treating
# only Cloudflare as a wall would leave the run cheerfully "searching" a page
# that contains no results and never will. Like a block, the remedy is a
# different IP (or waiting) — never more retries.
RATE_LIMIT_TITLE_MARKERS = (
    "rate limited",
    "too many requests",
    "slow down",
)
RATE_LIMIT_URL_MARKERS = (
    "/rate-limited",
    "/ratelimited",
    "/too-many-requests",
)
RATE_LIMIT_CONTENT_MARKERS = (
    "you have made too many requests",
    "unusual amount of traffic",
    "temporarily limited",
)

# truepeoplesearch's OWN bot check — not Cloudflare's. Measured 2026-12-08: a
# results/detail URL 302s to /more/check?r=<original path> ("TruePeopleSearch |
# One moment"). Step 1 is a Turnstile widget TPS embeds; step 2 is TPS's own
# picture puzzle ("Tap the 2 shapes with a hole in them") that NopeCHA does not
# know, so a person has to tap it. On success TPS 302s back to the original URL.
# The page explains itself: "We ask this when a browser or network sends more
# requests than people usually do." Unrecognised, it read as an ordinary page:
# the scraper waited for result cards, then re-navigated — which minted a fresh
# check every attempt, i.e. the CAPTCHA that "comes back again and again".
SITE_CHECK_URL_MARKERS = (
    "/more/check",
    # FastPeopleSearch's own check: right after an address search it can send
    # the browser to /bot-check?redirect=<results URL> (measured 2026-12-09).
    "/bot-check",
)
SITE_CHECK_TITLE_MARKERS = (
    "| one moment",
)
SITE_CHECK_CONTENT_MARKERS = (
    "one quick check",
    "confirm you are a person to continue",
    "tap the 2 shapes",
    "sends more requests than people usually do",
)

# A solvable interstitial.
CHALLENGE_TITLE_MARKERS = (
    "just a moment",
    "captcha challenge",
    "captcha",
    "verifying you are human",
    "security check",
)
CHALLENGE_CONTENT_MARKERS = (
    "cf-challenge-running",
    "challenge-form",
    "challenge-platform",
    "checking your browser",
    "verify you are human",
    "performing security verification",
    "needs to review the security of your connection",
)
# Markers that an interactive widget is on the page — i.e. there is something a
# solver can actually act on, so waiting is worthwhile.
WIDGET_MARKERS = (
    "challenges.cloudflare.com",
    "cf-turnstile",
    "cf-turnstile-response",
    "g-recaptcha",
    "h-captcha",
    # TPS's own check: its step-2 picture puzzle carries no Turnstile marker, but
    # it is still something a person can solve — never a soft block. Its form
    # posts back to /more/check, so that path is in the HTML of both steps.
    "/more/check",
    "one quick check",
)

OK = "OK"
CHALLENGE = "CHALLENGE"
BLOCKED = "BLOCKED"
# A page we cannot judge yet — almost always a document mid-navigation, where the
# title is "" and the body is empty. This state exists because scoring it as OK
# is what produced the phantom "Challenge resolved after 24.7s" immediately
# followed by "Still on challenge page after solving": the blank instant between
# the challenge and the page it reloads into was being read as success.
UNKNOWN = "UNKNOWN"

# Below this much body text (with no markers and no title) a page is treated as
# in-transit rather than good. A real homepage is tens of KB.
_MIN_REAL_CONTENT = 200


def classify_page(title: str = "", content: str = "", url: str = "",
                  status: int = None) -> str:
    """Return ``OK`` / ``CHALLENGE`` / ``BLOCKED`` / ``UNKNOWN`` for a page.

    *status* is the HTTP status of the document navigation when known. It is
    deliberately NOT decisive on its own: a solvable challenge is served with 403
    too (measured), so only the page's own wording separates them.

    Block wins over challenge when both appear — a block page that mentions the
    challenge platform is still a block. A blank, title-less page is ``UNKNOWN``:
    callers must keep waiting rather than treat it as cleared.
    """
    title_l = (title or "").lower()
    content_l = (content or "").lower()
    url_l = (url or "").lower()

    if any(m in title_l for m in BLOCK_TITLE_MARKERS):
        return BLOCKED
    if any(m in content_l for m in BLOCK_CONTENT_MARKERS):
        return BLOCKED

    # The site's own rate limiter (not Cloudflare). Checked before the challenge
    # markers: a throttle page can still ship the challenge platform's scripts,
    # and waiting for a widget on it would be waiting for nothing.
    if any(m in url_l for m in RATE_LIMIT_URL_MARKERS):
        return BLOCKED
    if any(m in title_l for m in RATE_LIMIT_TITLE_MARKERS):
        return BLOCKED
    if any(m in content_l for m in RATE_LIMIT_CONTENT_MARKERS):
        return BLOCKED

    if is_site_check(title=title, content=content, url=url):
        return CHALLENGE
    if "__cf_chl" in url_l or "cf_chl_rt_tk" in url_l:
        return CHALLENGE
    if any(m in title_l for m in CHALLENGE_TITLE_MARKERS):
        return CHALLENGE
    if any(m in content_l for m in CHALLENGE_CONTENT_MARKERS):
        return CHALLENGE

    # A bare 403/429/503 with none of the above wording is not a challenge we can
    # solve — report it as a block so the caller stops instead of waiting for a
    # widget that will never appear.
    if status is not None and status in (403, 429, 503):
        return BLOCKED

    # Nothing to judge: mid-navigation blank, or about:blank.
    if not title_l.strip() and len(content_l.strip()) < _MIN_REAL_CONTENT:
        return UNKNOWN
    if url_l.startswith("about:") or url_l.startswith("data:"):
        return UNKNOWN

    return OK


# Chrome network errors that mean the PROXY is unusable — bad credentials, the
# proxy refusing or failing to tunnel — as opposed to the target site's answer.
# Measured 2026-12-09: one entry in proxies.txt answered 407 to its credentials,
# every navigation failed with ERR_INVALID_AUTH_CREDENTIALS, and because that was
# treated as an ordinary failed attempt the run marked 92 rows FAILED in a row
# instead of moving to the next proxy.
PROXY_ERROR_MARKERS = (
    "err_invalid_auth_credentials",
    "err_proxy_connection_failed",
    "err_tunnel_connection_failed",
    "err_proxy_auth_unsupported",
    "err_proxy_auth_requested",
    "err_proxy_certificate_invalid",
    "err_no_supported_proxies",
    "err_mandatory_proxy_configuration_failed",
)


def is_proxy_error(message: str) -> bool:
    """Pure: does a navigation error say the proxy itself is broken?"""
    low = (message or "").lower()
    return any(m in low for m in PROXY_ERROR_MARKERS)


def is_site_check(title: str = "", content: str = "", url: str = "") -> bool:
    """True on truepeoplesearch's own "One quick check" page (``/more/check``).

    Separate from :func:`classify_page` so callers can tell the operator what to
    do — tap the shapes — rather than just "solve the CAPTCHA"."""
    title_l = (title or "").lower()
    content_l = (content or "").lower()
    url_l = (url or "").lower()
    return (any(m in url_l for m in SITE_CHECK_URL_MARKERS)
            or any(m in title_l for m in SITE_CHECK_TITLE_MARKERS)
            or any(m in content_l for m in SITE_CHECK_CONTENT_MARKERS))


def is_soft_block(state: str, content: str = "") -> bool:
    """True for a challenge that offers nothing to solve.

    Measured on a flagged datacenter IP: a "Just a moment..." page with no
    Turnstile iframe and no challenge-platform script, which never clears however
    long you wait. It behaves like a block, so callers should treat it as one and
    change IP rather than spend the row's retries on it."""
    return state == CHALLENGE and not has_solvable_widget(content)


def has_solvable_widget(content: str = "") -> bool:
    """True when the page carries a CAPTCHA widget a solver could act on.

    Used to decide whether waiting can possibly help: a "Just a moment" page with
    no widget and no challenge-platform script is a soft block dressed as a
    challenge."""
    content_l = (content or "").lower()
    return any(m in content_l for m in WIDGET_MARKERS)


def is_rate_limited(title: str = "", content: str = "", url: str = "") -> bool:
    """True for the *site's* own throttle page rather than a Cloudflare wall.

    Worth distinguishing in the log because the cause differs — request volume
    from this IP, often someone else's on a shared VPN exit — even though the
    remedy (change IP or wait) is the same."""
    title_l, content_l, url_l = (title or "").lower(), (content or "").lower(), (url or "").lower()
    return (any(m in url_l for m in RATE_LIMIT_URL_MARKERS)
            or any(m in title_l for m in RATE_LIMIT_TITLE_MARKERS)
            or any(m in content_l for m in RATE_LIMIT_CONTENT_MARKERS))


def block_guidance(source: str = "", proxy: str = "", rate_limited: bool = False) -> str:
    """The actionable message for a blocked run — one place, so the CLI, the GUI
    and the logs all say the same thing."""
    where = f" for {source}" if source else ""
    via = f" via proxy {proxy}" if proxy else " on your direct connection"
    if rate_limited:
        return (
            f"The site is RATE-LIMITING this IP{where}{via} — it redirected to its own "
            "'too many requests' page, which is the site throttling by IP, not a CAPTCHA. "
            "On a shared VPN exit this is often someone else's traffic. Switch to a "
            "different exit IP (another VPN location) or wait it out; retrying from the "
            "same IP only extends it."
        )
    return (
        f"Cloudflare is BLOCKING this IP{where}{via} (HTTP 403 with a block page, "
        "not a solvable CAPTCHA). Nothing client-side can get past it: "
        "switch to a different proxy/VPN exit IP, or wait for the block to "
        "expire (usually minutes to a few hours), then re-run. Repeated rapid "
        "retries from the same IP extend the block."
    )
