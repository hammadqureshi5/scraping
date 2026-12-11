# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Playwright-based scraper that looks up property addresses on truepeoplesearch.com and extracts owner contact info (name, mailing address, phones, emails) into `results.csv` and `results.xlsx`. Windows-only by design — it drives the user's personal Chrome installation and profile (Chrome path/profile are auto-detected, overridable via CLI).

## Commands

```powershell
pip install -r requirements.txt        # runtime deps (playwright, openpyxl)
pip install -r requirements-dev.txt    # + pytest, pytest-asyncio
pip install .                          # installs the `tps-scraper` console command
playwright install chromium

python -m web_crawler --help           # CLI reference
python -m web_crawler --set-baseline   # record real (no-VPN) IP for the VPN check
python -m web_crawler --input input.csv

pytest                                 # run the unit test suite
python tools/test_chrome_diag.py       # diagnostic: can Chrome launch with CDP on 9222?
python tools/proxy_check.py --include-direct          # proxies alive? datacenter or residential?
python tools/captcha_timeline.py --proxy user:pass@host:port --shots DIR
                                       # who reloads the challenge, and does Cloudflare accept the solve?
```

The run is interactive at the **VPN gate only** (prompts to enable the VPN); row
range and resume are now CLI flags, so with `--skip-vpn-check` it can run
unattended.

## Architecture

The code is a package, `web_crawler/`, run via `python -m web_crawler` (zero
install) or the `tps-scraper` entry point (after `pip install .`).

- `config.py` — a `Settings` dataclass holding every tunable. `load_settings(args)` merges **defaults → environment (`WEB_CRAWLER_*`) → CLI args** (CLI wins). `DEFAULTS` is the stable baseline used by tests. `PROXY_SERVER` must be host:port only; Chrome's `--proxy-server` does not accept inline credentials, so providers must use IP-whitelist auth.
- `cli.py` — argparse, run orchestration, logging setup, xlsx export trigger. Entry point: `main()`.
- `chrome.py` — Chrome discovery (`find_chrome_executable`, `default_user_data_dir`) + the kill/launch/CDP-ready lifecycle.
- `vpn.py` — VPN gate (public IP, baseline file, the pure `evaluate_vpn`, and the interactive `ensure_vpn`).
- `browser_search.py` — the async TPS search flow (`search_property`) and page-state detectors (`is_cloudflare_challenge`, `is_no_results_page`, `is_blocked`, `wait_for_*`).
- `fps_search.py` / `fps_extractor.py` — the same two roles for fastpeoplesearch.com (`--source fps`); see "FastPeopleSearch" below. Its profile pages carry the full legal carrier names the client's sheet uses, so it is the best source for that format.
- `cyber_search.py` / `cyber_extractor.py` — the same two roles for cyberbackgroundchecks.com (`--source cyber`). The flows are deliberately parallel, but the selectors and submit semantics are entirely different — see "Filling the search form" below.
- `form_input.py` — pure helpers for search input: `city_state_query`, `check_fields_landed`, `address_fields_landed`, and the per-site URL builders/verifiers (`tps_address_url`, `tps_url_carries_query`, `cyber_address_path`, `cyber_url_carries_query`).
- `form_fill.py` — the async fill primitives shared by both flows (`first_visible`, `fill_input`, `click_button`, `read_values`, `site_error_message`).
- `extractor.py` — profile-page parsing (JSON-LD first, HTML fallback).
- `records.py` — `OUTPUT_FIELDNAMES` (canonical output column order), `STATUS_*`, `make_status_record`, `display_record`, and the pure `score_name_match`.
- `storage.py` — input CSV reading, results CSV read/write (resume), and `export_xlsx`.
- `gui.py` — Tkinter front-end (`tps-scraper-gui`, `run_gui.bat`) that runs **several scraper profiles at once**. Every CLI option is reachable; each scraper it starts is its own process running the exact CLI (see "The GUI" below), so the CLI stays the source of truth.

Tests live in `tests/` (pytest + pytest-asyncio); `tests/conftest.py` has a `FakePage` for the async page helpers. A standalone Chrome diagnostic is `tools/test_chrome_diag.py` (not a pytest).

### Chrome via CDP, not Playwright's bundled browser

The defining design decision: the scraper does **not** use Playwright's own Chromium. Instead it relaunches a real Chrome with `--remote-debugging-port=9222` and connects via `connect_over_cdp`, preserving the profile's cookies and the **NopeCHA extension**, which is how CAPTCHAs get solved — there is no CAPTCHA-solving API. The browser is intentionally never closed at the end of a run.

**Dedicated profile + scoped kill.** `Settings.user_data_dir` defaults to a project-local `.chrome-profile/` dir (config.py `_default_user_data_dir`), *not* the user's everyday `Chrome\User Data`. On launch we must close any Chrome already holding that user-data dir's lock (Chrome ignores the debugging-port flag otherwise), but `kill_project_chrome(user_data_dir)` scopes the kill to **only** the processes whose command line uses that dir — the user's other Chrome windows stay open. The matching is done by the pure, unit-tested `_pids_using_user_data_dir(processes, user_data_dir)` over a CIM process list (`_chrome_processes`). A brand-new `.chrome-profile/` is created on first run, with a one-time-setup warning to install NopeCHA + log in (the profile is empty otherwise). `--user-data-dir` (or `WEB_CRAWLER_USER_DATA_DIR`) can point elsewhere, but **not** at the everyday `Chrome\User Data`: Chrome 136+ refuses `--remote-debugging-port` for the default dir, so the CDP port never opens (`is_default_chrome_dir` warns). `default_user_data_dir()` still resolves that path and is used as a fallback.

**Start-Process does not quote.** Chrome is launched via PowerShell `Start-Process -ArgumentList`, which joins the array with bare spaces. Before `ps_argument_list` wrapped whitespace-containing args in double quotes, `--profile-directory=Profile 11` arrived as `--profile-directory=Profile` + a stray `11` (opened as a URL → a `chrome-error://` tab), so Chrome created a profile literally named `Profile` — and a user-data dir under a username with a space split the same way. If a launch ever shows a `chrome-error` tab or a profile name you didn't ask for, look here first.

### Solver preflight (why the CAPTCHA "kept reappearing" on other PCs)

`.chrome-profile/` is gitignored, so it is empty on every new machine and after a Windows reinstall — no NopeCHA, nothing solves the CAPTCHAs. The one machine where the profile had been set up by hand was the one where runs "just worked". `cli.ensure_captcha_solver` now runs once per run (not on proxy-rotation relaunches): it reads the launched profile's `Secure Preferences`/`Preferences` + `Extensions/` (`chrome.solver_state`, pure core `extension_state` → `enabled/disabled/missing`), and if NopeCHA isn't enabled it opens the Web Store page (or `chrome://extensions` when disabled), toasts/beeps, and polls the profile files — not stdin, so the GUI works — until it is enabled or `solver_setup_timeout` (900s, `WEB_CRAWLER_SOLVER_SETUP_TIMEOUT`) runs out; the run then continues in manual-solve mode. `--skip-solver-check` disables it. `--load-extension` is not an option: branded Chrome 137+ ignores it.

**Python 3.14:** the old `playwright==1.49.1` pin pulled `greenlet==3.1.1`, which has no 3.14 wheel and needs MSVC to build — the reason setup.bat used to refuse 3.14. The pin is now `playwright>=1.55,<2`.

### Filling the search form (the #1 source of bogus "no results")

Both homepages keep **several copies of their search form in one page** — a
desktop set and mobile set, plus sibling Name/Phone/Address/Email tabs whose
inputs share names and placeholders. A page-wide `.first` locator therefore
resolves to a *hidden* box (fill hangs until timeout) or to *another tab's* box
(the search runs on the wrong criteria and the site answers "no results"). Rules
that follow from that, and from each site's own submit JS:

- **Always scope to the visible address panel**, never `.first`. Use
  `form_fill.first_visible`, which scans for the copy the user can actually see.
- **Never press Escape to close a typeahead.** The widget's Escape handler
  restores the value it remembers from before the programmatic `fill()` — i.e.
  the empty string — which silently emptied TPS's city box on every row.
  `form_fill.fill_input` blurs instead.
- **Read the boxes back and compare** (`form_input.check_fields_landed`) before
  submitting, and **verify the resulting URL** carries the searched address
  (`tps_url_carries_query` / `cyber_url_carries_query`). If either check fails
  the flow returns the `"INPUT_ERROR"` sentinel instead of submitting or
  believing a "no results" page.
- Re-derive selectors with `python tools/dump_search_form.py --source {tps,cyber}`
  when a site changes: it drives the project Chrome (both sites 403 plain HTTP
  clients) and prints every input with its visibility, enclosing form, and the
  tab that reveals it.

Site specifics, verified live:

| | truepeoplesearch | cyberbackgroundchecks |
|---|---|---|
| Address tab | `#searchTypeAddress-d` (a `<span class="search-type" data-search-type="address">`, jQuery-bound, no onclick) | navigate to `/address` (the pills are plain links, no `data-toggle`) |
| Street / location inputs | `input[name="StreetAddress"]` / `input[name="CityStateZip"]`, scoped to `.search-form-address` | `#SearchCriteriaViewModel_AddressLine1` / `#SearchByAddress_AddressLine2` (the latter has **no** name attribute) |
| Submit | the panel's own `#btnSubmit-d-addr` | `#button-search-by-address` (there is **no `<form>`** on the page at all) |
| Results URL | `/resultaddress?streetaddress=…&citystatezip=…` | `/address/<street>/<city>/<state>` |
| Inline error | `.error-message` | `.alert` |

`clickSearchTypeButton('address')` — the global the old code called — only
switches the **mobile** form (`clickSearchType(type, $('#searchTypesMobile'), …)`),
so on a desktop window it left the address panel closed. Cyber's
`search('SearchByAddress')` splits the location field on a comma, so it **must**
be sent as "City, State" (`form_input.city_state_query`) or the site rejects the
search as invalid.

Cyber cannot search a **unit number** at all: its handler drops the street into a
URL *path* unescaped, so "624 W University Drive #260" makes everything after the
`#` a fragment and only the prefix reaches the server. `cyber_address_url`
percent-encodes it (so our own navigation isn't a no-op same-document jump), and
after a genuine "no results" the flow retries at building level via
`strip_unit_designator`, logging that it did so.

**Cyber, Dec 2026:** the Address panel now has ONE box,
`#SearchCriteriaViewModel_AddressLine1` ("Street Address, City & State"); the
separate location box is gone, which made every row an INPUT_ERROR ("city box
found: False"). `fill_address_form` types `single_address_query()` —
"3401 Oak Hill Drive, Granbury, Texas", what the site's own autocomplete writes —
and still handles the two-box layout if it returns. Submitting lands on
`/address/3401-oak-hill-drive/granbury/texas` (verified live), but Cloudflare
blocks that results URL on most datacenter IPs: a block after submit (or on the
direct-URL fallback) is now `IP_BLOCKED` → rotate, instead of a "CAPTCHA" wait
and three retries on the same IP.

### Broken proxies rotate, they don't fail rows

`challenge.is_proxy_error` recognises Chrome's proxy errors
(`ERR_INVALID_AUTH_CREDENTIALS`, `ERR_TUNNEL_CONNECTION_FAILED`,
`ERR_PROXY_CONNECTION_FAILED`, …). All three flows return `"PROXY_FAILED"` for
them and `cli` rotates exactly as for a block (not counted as a rate limit).
Measured 2026-12-09: one `proxies.txt` entry (191.96.254.138:6185) answered 407 to
its credentials, and the run marked 92 rows FAILED in a row instead of moving on.
`tools/proxy_check.py` finds such entries without touching a target site.

### Proxy bandwidth, refusal reasons, and the popping PowerShell windows (2026-12-11)

- **"FPS unreachable after 60–70 rows" was the proxy plan, not the site.** Every
  proxy answered `402 Payment Required`, `X-Webshare-Reason: bandwidthlimit`,
  "Bandwidth limit reached" — the provider bills by the GB and the plan was used
  up. Chrome only shows that as `ERR_TUNNEL_CONNECTION_FAILED` ("This site can't
  be reached"), which the log called "bad login or refused connection". The relay
  now reads the upstream's first answer (`proxy_auth.describe_proxy_refusal`,
  pure) and keeps it as `relay.last_refusal`; `cli` logs it, and after 2
  bandwidth refusals stops with `proxy_quota_guidance` (all proxies share one
  account, so rotating through the rest is pointless).
- **Bandwidth saver** (`Settings.save_bandwidth`, default on, `--load-images` /
  `WEB_CRAWLER_SAVE_BANDWIDTH=0` off; GUI "Save proxy bandwidth"):
  `install_bandwidth_saver` aborts image/media/font requests in the scraping tab
  (`should_skip_request`, pure), never on CAPTCHA hosts. The relay counts bytes
  (`relay.bytes_relayed`) and the run summary prints "Proxy traffic: … MB per row".
- **PowerShell windows popping up**: a scraper started by the GUI has no console,
  so every `subprocess` call to PowerShell/taskkill (Chrome process scan — up to
  ten per relaunch —, launch, toast) opened its own window. All of them pass
  `CREATE_NO_WINDOW` now (`chrome.NO_WINDOW`); a test fails if one doesn't.
- **Direct mode** (`--direct`, `WEB_CRAWLER_DIRECT=1`, GUI "Use my own IP"):
  `load_settings` blanks the proxy *after* the scraper profile's start_proxy is
  applied, and `_run` loads no rotation list, so every request uses the
  machine's own IP/VPN; a block or rate limit stops the run (nothing to switch
  to). Measured 2026-12-11: Cloudflare hard-blocks the home IP on FPS.
- **The connection in use is shown on screen**, in both modes: every Chrome
  start logs `[CONNECTION] Trying <route> — checking its IP…`, then
  `[CONNECTION] Using IP <ip> — <route>` (`cli.connection_route` /
  `connection_line`, pure). The GUI parses those lines
  (`gui.connection_from_line`) into a bold line on the scraper's tab and the
  profiles table's "Connection now" column; a console run also gets it in the
  window title. Verified with the real window driving a real p3 run.
- **Cyber**: Cloudflare answers its results pages with a hard 403 block on every
  datacenter proxy in proxies.txt (measured 2026-12-09, all of them). No code
  change gets past an IP block; it needs residential IPs.

### FastPeopleSearch (`--source fps`)

Verified live 2026-12-09 (`tools/dump_search_form.py --source fps` + live
searches). Reuses the TPS machinery (`wait_for_solve` CAPTCHA pause +
notification, `is_hard_block`, `wait_for_any`/`wait_for_results`, `linger`,
phase timer); `cli.PAUSING_SOURCES = ("tps", "fps")` gives it the TPS
pause-on-CAPTCHA policy and the rate-limit stop.

- **Search**: homepage → `a#search-nav-link-address` (Bootstrap tab) →
  `form#form-search-address` with `#search-address-1` (street) and
  `#search-address-2` (city & state) → its submit button. The site redirects to
  `/address/<street>_<city>-<state>` (`form_input.fps_address_url` builds it for
  the direct fallback). It may detour through **its own check,
  `/bot-check?redirect=…`** — in `SITE_CHECK_URL_MARKERS`, so it is a CHALLENGE.
- **URL proof**: `fps_url_carries_query` compares the street as a *word set*
  (with "Drive"→"dr" etc.), because the site rewrites some addresses —
  "810552 PO Box" came back as `/address/po-box-810552_dallas-texas`, and a
  prefix test made that correct page an INPUT_ERROR.
- **Results**: "33 FREE public property records found…" (h2); person cards are
  `div.card` with `span.larger` (name), `span.grey` (age • city) and
  `a.link-to-details` ("VIEW FREE DETAILS").
- **Profile** (`fps_extractor.fps_person_record`, pure): `Person` JSON-LD has
  `name`, `telephone[]` and `homeLocation.address` but no email; emails come from
  the "Email Addresses" text section (`parse_email_section`). The phone section is
  already the client's format with full legal carriers ("New Cingular Wireless
  PCS LLC - GA"), plus a "First Reported" line per phone that
  `parse_phone_details` skips (it used to be taken as the carrier).
- **Emails** are read from `#email_section h3` in the DOM *and* from the text
  (`merge_emails`); `parse_email_section` honours every "Email Addresses"
  heading, not only the first.
- **A name-only profile is never SUCCESS** (2026-12-11: three rows had been
  saved with a name and nothing else). `records.has_contact_data` (phone, email
  or address) gates the save in `cli` for every source; FPS first waits for
  `#phone_number_section`/`#email_section` and reads again, then saves the page
  to `debug_pages/` (gitignored, PII) and the attempt counts as failed.

### Cyber results & detail pages

**Dec 2026 (verified live, direct IP):** each `a.phone` sits in an `h3` followed
by a `<p>` with `span.phone-type`, `span.carrier` (full legal name) and
`span.last-reported` ("Last reported in November of 2026") — the client's
block format, built by the pure `cyber_phone_entries` (link `title` as
fallback). Emails are **no longer `a.email` links**: plain `span.d-inline`
items after the "Email Addresses" h2, read by `_EMAILS_JS` + `cyber_emails`
(before this every cyber row saved phones only). Agent Address is now the
current address only, like the other sites. The home IP is not blocked on
cyber (2 rows, no CAPTCHA), unlike FPS.

- **Person card**: `.card.card-hover` that contains a VIEW DETAILS button. Both
  halves of that filter matter — the *first* `.card.card-hover` on the page is the
  "Current Address Property Summary" (bedrooms, year built…), and every person
  card also links to relatives (`a.relative`) and associates (`a.associate`) with
  `/detail/` URLs, so the card's own profile is only `a.btn-primary[href*="/detail/"]`.
- **Card/detail name**: `.name-given` — the heading is
  `<span class="name-given">Aaron Gutierrez</span> <span class="age">28</span>`, so
  reading the whole `h2`/`h1` drags "Age: 28" into the name and wrecks the match score.
- **No Person JSON-LD anywhere on this site** (only BreadcrumbList / Organization /
  SiteNavigationElement), so `cyber_extractor` is HTML-first — the opposite of
  `extractor.py`. Phones are `a.phone` and emails `a.email` (`/phone/…`, `/email/…`
  hrefs); there are **no** `tel:`/`mailto:` links, which is why the original
  `a[href^="tel:"]` probe always returned empty. The current address is
  `a.address-current` with two `span.d-block` lines (street, then "City, ST ZIP +4");
  read those spans rather than the anchor's `inner_text`, which relies on the
  site's CSS to separate the lines.

### "The CAPTCHA keeps reappearing" — what it actually was

Four separate causes, all measured with `tools/captcha_diag.py` (which prints the
evidence for each: automation fingerprint, `cf_clearance` state, exit-IP
stability, whether a solvable widget exists, and the HTTP status):

1. **A block was being treated as a CAPTCHA.** Cloudflare serves both a solvable
   challenge ("Just a moment...", "Captcha Challenge - …") *and* an outright WAF
   block ("Attention Required! | Cloudflare") with **HTTP 403**. The block has no
   widget and never clears, but the code waited `captcha_solve_timeout` (300s) on
   it, three attempts per row — 15 minutes per row, each announcing a fresh
   CAPTCHA. `challenge.classify_page` now separates them; a block returns the
   `"IP_BLOCKED"` sentinel immediately.
2. **A blank page read as "solved".** Mid-navigation the document has no title and
   no body, and `not is_cloudflare_challenge(page)` is true for it — so the wait
   logged "Challenge resolved after 24.7s" and the next check logged "Still on
   challenge page after solving". That is the reappearing CAPTCHA in the logs.
   Hence `challenge.UNKNOWN`: only a positively-good page (`page_state() == OK`)
   counts as cleared, and an unreadable page is never OK.
3. **Soft blocks.** A "Just a moment" page with no Turnstile iframe and no
   challenge-platform script never clears no matter how long you wait
   (`challenge.is_soft_block`). Treated as a blocked IP, so the run rotates away
   after ~30s instead of burning the row's retries.
4. **A stale `cf_clearance`.** The cookie is bound to the exit IP and UA that
   earned it; presenting one from a different IP is itself a bot signal. The run
   now records the outbound IP (`.last_outbound_ip` in the profile dir) and drops
   `cf_clearance`/`cf_chl_*` whenever the IP changed (`cli.should_clear_cf_cookies`).

**Proxy rotation.** Because a blocked IP cannot be fixed client-side, an
`"IP_BLOCKED"` row rotates to the next proxy in `proxies.txt` (or `--proxy-file`),
relaunches Chrome, drops the old clearance, and retries the same row — the switch
doesn't count against `max_retries`. When every proxy is exhausted the run stops
cleanly with `challenge.block_guidance` rather than failing every remaining row;
progress is saved and resume picks up where it left off.

Also: the launched Chrome now passes `--disable-blink-features=AutomationControlled`.
`navigator.webdriver` already measured False (a manually launched Chrome + CDP
attach doesn't set it), but the flag keeps it that way.

### TPS policy: a CAPTCHA pauses the run; everything else is fast

For `--source tps` only (`cli._run` sets it), a CAPTCHA **stops the run instead of
failing the row**: `captcha_block_until_solved=True` and `captcha_solve_timeout=0`
(wait indefinitely). `browser_search.wait_until_captcha_solved` notifies the
operator — Windows toast + beep + Chrome brought to the front (`notify.py`) — and
re-notifies every 20s until it clears. Skipping ahead wasted the row and risked
recording a challenge page as "no results". A **block** is still never waited on:
there is nothing to solve, so it returns `IP_BLOCKED` at once.

Everything *except* the CAPTCHA wait is kept tight. What made rows slow, and what
replaced it:

- `page.content()` serialises the whole DOM over CDP and was called 3–4× per row
  (challenge, block, no-results checks). `browser_search.probe_page` does one
  `evaluate` returning title + first 6KB of HTML + visible text + URL.
- The results wait ran even on a challenge/block page, which has no `.card` — a
  full 15s ceiling on exactly the rows that were already lost. `page_state` is
  checked first now, and the wait is skipped unless the page is `OK`.
- `process_results_page` re-waited for `.card` for another 10s after the caller
  had already waited for it — hit on every genuine NOT_FOUND row.
- Fast-path ceilings (`_FORM_READY_WAIT`, `_PANEL_READY_WAIT`, `_FIELD_WAIT`) are
  seconds, not the 15s `element_timeout`; they are ceilings, not sleeps.

`timing.py` measures it: `RowTimer` keeps **work time and CAPTCHA time apart**, so
a row where someone took two minutes to click a checkbox cannot flatter or spoil
the speed numbers. Each row logs `[TIME] Row n: work=…`, and the run summary
reports the average work time per row plus CAPTCHA waiting separately. Measured
after these changes: ~2s from homepage to submitted search, ~2.2s to identify a
blocked IP (it was ~15 min/row when a block was treated as a CAPTCHA).
`--delay-min/--delay-max` tune the inter-row pause (default 3–7s), which for a
long run dominates everything above — lower it only as far as the site's own rate
limiter tolerates.

### The 2026-12 CAPTCHA loop: TPS's own check, early give-up, false NOT_FOUND

Measured live with `tools/captcha_timeline.py` (navigates once, then only
watches: every main-frame request's initiator, `cf-mitigated`, `Set-Cookie:
cf_clearance`) through a datacenter proxy. Every proxy in `proxies.txt` is a
datacenter IP (`tools/proxy_check.py`), which is why Cloudflare is so persistent.

- **Cloudflare re-issues, then passes.** The invisible challenge solves itself
  and `cf_clearance` is set, then Cloudflare's *own* script reloads and
  re-challenges — twice — and lets the page through on round 3 (~55s). Our code
  never reloads during the wait. The old hard cap (`_MAX_CHALLENGE_REISSUES = 2`)
  quit one round before success, returned IP_BLOCKED, rotated proxy and dropped
  the clearance: a self-made restart loop. Now `Settings.challenge_max_reissues`
  (default 0 = no cap, `WEB_CRAWLER_CHALLENGE_MAX_REISSUES`); a real block page
  still ends the wait at once. Once earned, the clearance sticks (next run:
  HTTP 200, no challenge).
- **TPS's own check page, `/more/check`.** Results/detail URLs 302 to
  `/more/check?r=<path>` ("TruePeopleSearch | One moment"): step 1 is a Turnstile
  TPS embeds, step 2 is TPS's picture puzzle ("Tap the 2 shapes with a hole in
  them") that NopeCHA can't do — a person taps it; TPS then 302s back. It used to
  classify as OK, so the flow waited for cards and re-navigated, minting a fresh
  check each attempt. `challenge.is_site_check` (URL / title / text markers) now
  makes it a CHALLENGE everywhere (`classify_page`, `is_cloudflare_challenge`),
  it counts as a solvable widget (never a soft block), and
  `browser_search.wait_for_solve` is used at all four places a check can appear
  — homepage, after submit, the direct-URL fallback, in front of a profile page.
  The notification says to tap the shapes.
- **"0 records found" matched "20 records found".** A plain substring test
  recorded every address with 10/20/30… results as NOT_FOUND (cyber had the same
  trap with "0 results for"). `records.has_no_results_marker` requires the marker
  to stand alone.
- **api.ipify.org is refused by the proxies** (tunnels to it are RESET while
  everything else works), which logged "proxy may be down" for working proxies
  and left the cf_clearance-vs-IP bookkeeping blind. `IP_CHECK_URLS` tries
  ifconfig.me first; `parse_ip_body` validates the answer. On rotation,
  `cli.rotation_should_drop_clearance` keeps the clearance if the new proxy exits
  from the same IP.

Never run two scraper processes at once: they share one Chrome (port 9222, one
profile), and each run's launch kills the other's browser mid-row.

**TPS's rate limit can follow the browser, not just the IP.** Measured in the
23:12–23:17 run on 2026-12-08: on every proxy the operator solved the
homepage CAPTCHA, the search was submitted, and TPS answered `/ratelimited`
within a second — including proxies idle for five hours. TPS sets a 24-hour
httpOnly `_bfp` cookie (alongside its year-long `bfjs` browser ID) around when
throttling starts, and it travels with the profile to every proxy. So after
`rate_limit_stop_after` (default 2) proxies in a row refused by the *site's*
rate limit (`blocked_because_rate_limited`, as opposed to a Cloudflare block),
the run stops with `cli.rate_limit_guidance` — naming when `_bfp` expires and
advising a slower restart — instead of costing the operator one CAPTCHA per
proxy. We deliberately respect the limit (stop and wait) rather than clearing
the site's cookies to dodge it. `next_proxy` also compared raw list lines
against the bare `host:port` of the current proxy, so it went back to proxies
it had just tried (one IP five times in one row); it now compares by
`host:port`, and a host listed twice counts once.

### Per-row speed: dead waits out, deliberate pauses in (2026-12)

The `[TIME]` line now has a per-phase breakdown (`timer.enter(PHASE_…)` marks
each step of `search_property`; a CAPTCHA wait inside a span is subtracted, so
`work=` stays honest). It showed a clean row spending ~16s after submit and ~16s
after "View Details" with the page long since loaded:

- `page.wait_for_selector("a, b", state="visible")` latches onto the **first
  match in document order**. The first match of the old `DETAIL_READY_SELECTOR`
  was the JSON-LD `<script>` in `<head>` (never visible) and the first `.card`
  on a results page is the hidden "Search Neighbors" modal — so both waits ran
  their full 15s ceiling every row. `wait_for_any` now filters to visible
  elements first; `wait_for_results` reads the page text ("N records found",
  "View Details", a no-results message) because result entries are **no longer
  `.card`s**. Never wait on a comma list with `wait_for_selector` again.
- The "no clickable link → alternate" path clicked `.card` #1 (that hidden modal)
  and sat out Playwright's 30s default click timeout; it now clicks the best
  visible entry with `_CLICK_FALLBACK_WAIT` (5s).
- In place of the dead time, `linger()` pauses a random `results_dwell_*`
  (12–18s) on the list and `detail_dwell_*` (9–15s) on the profile, scaled by
  `--dwell-scale` / `WEB_CRAWLER_DWELL_SCALE`. Deliberately modest (a clean row
  ~35s of work instead of ~50s): TPS rate-limits an IP that searches fast
  (`/ratelimited`, "This IP address has been temporarily rate-limited"), and the
  user tunes downward step by step. `--delay-min/--delay-max` were left alone.
- A refused profile page (block or `/ratelimited`) is now `IP_BLOCKED` — it used
  to be read as "no person found" → FAILED → two immediate retries, i.e. more
  requests against an IP that was already throttled.
- **Search from the page you're on.** The real ceiling is TPS's per-IP
  *request-count* limiter, not timing. Every TPS page (results, profile,
  homepage) carries the same header search widget as the homepage, so a row's
  first attempt types the address into the current page's search bar
  (`_try_search_bar_here`, guarded by the pure `can_search_from`: TPS host, a
  real title, `classify_page == OK`) and submits — one page load fewer per row
  (homepage → results → profile became results → profile). Falls back to the
  homepage when the bar isn't there; retries (`fresh=attempt > 1`) always start
  from the homepage. `--no-page-reuse` / `WEB_CRAWLER_REUSE_SEARCH_PAGE=0` turn
  it off. Steps 5–8 live in `_submit_and_finish`, shared by both paths.
  Verified live (rows logged "Searching from the current page's search bar").

### Cloudflare challenges clear *after* a reload

`wait_for_manual_captcha_solve` returning True is not enough: the challenge passes
and *then* reloads the page, so an immediate `is_cloudflare_challenge` check still
sees the interstitial and the row was recorded as CHALLENGE_FAILED even though the
search would have worked. Both flows now call `wait_for_challenge_to_clear`, which
requires two clear reads a second apart. Note also that deep result URLs get
challenged far more aggressively than form submissions — the form path (with its
referer) is the primary route on purpose, and the direct-URL builders are the
fallback.

### Several scrapers at once: scraper profiles (`--scraper-profile`)

`profiles.json` (tracked, no secrets) defines named scraper profiles — p1, p2,
p3 to start. `--scraper-profile p1` (or `WEB_CRAWLER_SCRAPER_PROFILE`; a defined
name given as `--profile` is taken the same way) makes the run use that
profile's **own Chrome user-data dir** (`.chrome-profiles/p1`, gitignored), **own
CDP port** (9231…; 9222 stays the default scraper's), **own log**
(`scraper_p1.log`, every line tagged `[p1]`) and, when no `--proxy` is given, its
`start_proxy` — a bare host:port whose credentials `profiles.proxy_line_for`
takes from proxies.txt. Explicit `--user-data-dir/--cdp-port/--proxy` win
(`config._apply_scraper_profile`). An unknown name is added with the next free
port (`profiles.ensure_profile`). `--setup-profile` opens that profile's Chrome,
runs the NopeCHA preflight with a 30-minute window, and exits. The user starts
each worker with its own `--start/--end`; all share proxies.txt for rotation.

Profiles are fresh on purpose: copying `.chrome-profile` would carry TPS's
`bfjs` browser ID and its 24-hour `_bfp` throttle marker into every profile.

Two things had to change for them to coexist:

- `_pids_using_user_data_dir` matched the user-data dir as a *substring*, and
  `.chrome-profile` is the start of `.chrome-profiles\p1` (and `p1` of `p10`), so
  launching one scraper killed the others' Chrome. It now matches the whole
  path (followed by a quote, whitespace or the end). Verified live: p2's
  browser PID survives a p1 relaunch.
- `results.csv` is read-modify-written on every save. All writers now hold an
  OS lock on `results.csv.lock` (`storage.results_lock`: `msvcrt.locking`,
  released if the process dies) — `save_single_result`, `dedupe_results_file`,
  `load_completed_rows` and the CSV read in `export_xlsx`. A save that can't get
  the lock in 60s goes to the timestamped backup copy rather than being lost.
  Tested with three processes saving 75 rows concurrently.

### The GUI: one process per scraper (Dec 2026)

`gui.py` shows a profiles table (default + profiles.json: port, start proxy,
NopeCHA installed?, live status) with Add / Edit / Remove (`profiles.save_profile`
/ `remove_profile`; remove keeps the browser folder) and Install NopeCHA
(`--setup-profile`); a Run-settings form covering every CLI flag, remembered
per profile in `.gui_prefs.json`; Tools (Export xlsx, Open results, Set VPN
baseline, Check proxies); and one tab per running scraper with its live output
and Pause / Stop after this row / Force stop / Open log.

- **Each scraper is a subprocess** (`gui.Worker`): `worker_command()` is
  `python -u -m web_crawler` from source, or `TPS-Scraper.exe --cli` when
  frozen (`run_scraper.py` dispatches `--cli` to `cli.main`). Flags come from the
  pure `build_cli_args(form, profile, control_file)` — unit-tested by feeding a
  fully-filled form through the real `cli.parse_args`.
- **Pause / stop** go through a control file (`.gui_control/*.ctl`, gitignored)
  passed as the hidden `--control-file`; `cli.FileRunControl` reads `pause` /
  `stop` / `run` at each row boundary, exactly where the in-process RunControl
  did. Force stop = `taskkill /T` on the process + `kill_project_chrome` for
  that profile (Chrome is launched detached, so it isn't in the process tree).
- **VPN**: the CLI's VPN gate and `--set-baseline` wait for Enter on a terminal,
  so the GUI checks the VPN itself (and refuses to start with "Require VPN" if
  it isn't on) and always passes `--skip-vpn-check`; Set baseline uses
  `vpn.get_public_ip/write_baseline` after a dialog.
- **Before starting**, the pure `validate_form` refuses bad numbers, a missing
  input file, a profile that is already running, and a row range that overlaps
  a running scraper on the same input + results files (`ranges_overlap`).
- **Look** (Dec 2026 redesign): `apply_theme` puts a flat light palette (`gui.C`)
  on ttk's `clam` engine — dark header with live counts (running / saved / found,
  from `results_summary`) and the tools as buttons; white "cards" (`_card`); the
  run settings as tabs (Rows & files / Connection / Speed / Advanced — `self.adv`
  is the Advanced tab, `_toggle_advanced` selects it); each scraper's tab has a
  state pill (`state_style`), the connection line, a progress bar and found /
  not-found / failed counts parsed from the CLI's own log wording
  (`update_run_stats`, pure), and a dark log with colour by line (`log_tag`).
  `main()` sets per-monitor DPI awareness so text is crisp at 125–150%.
  Screenshots of a hidden/locked desktop come out black with ImageGrab; capture
  the window with `PrintWindow` instead.
- Tested end to end with the real window driving dummy worker processes (25
  checks: two at once, refusals, pause/resume, stop, force stop, per-profile
  memory, add/edit/remove, setup, export), and a real CLI run for p3 that
  stopped via the control file ("Stopped by user after 0 row(s)").

### Chrome profile resolution

`Settings.profile_dir` names a profile *inside* `user_data_dir`. Chrome silently
creates an empty profile for a name that doesn't exist — which drops the NopeCHA
extension and every cookie, so CAPTCHAs can never be solved and every row fails
with nothing in the log naming the cause. `chrome.resolve_profile_dir` therefore
substitutes an existing profile (Chrome's own `last_used` → `Default` → the only
one present) and logs the swap; `pick_profile_dir` is its pure, unit-tested core.

### VPN gate (baseline-IP method)

`vpn.py` records the user's real (no-VPN) public IP once via `--set-baseline`, then before each run `ensure_vpn` prompts to enable the VPN and requires the live IP to differ from the baseline. `evaluate_vpn(live, baseline)` is the pure, unit-tested core returning `VPN_ON/VPN_OFF/NO_BASELINE/NO_INTERNET`. `--require-vpn` makes a failed check abort; `--skip-vpn-check` bypasses it.

### CAPTCHA / block handling

`is_cloudflare_challenge()` detects challenge pages by title/content markers; `wait_for_manual_captcha_solve()` then polls every 3s for up to `captcha_solve_timeout` (default 5 min) while NopeCHA or the user solves it. `search_property()` returns the sentinel `"CHALLENGE_FAILED"` (vs. a dict on success, `"NO_RESULTS"` on an empty result set, or `None` on failure) to drive the retry loop in `cli.py`. Keep `headless=False` — the manual-solve path needs a visible window.

### Input CSV parsing is positional, on purpose

`read_input_csv()` (storage.py) uses `csv.reader` with `_find_column()` header matching, **not** `csv.DictReader`, because real input files have blank and duplicated headers that DictReader silently merges/drops. It prefers "property" columns over "mailing" ones and avoids "Agent Name" as the target-name column. Every row carries `"Input Row #"` (1-based, header excluded) so it matches what the user sees in Excel.

### Incremental output, resume, and xlsx

Each successful row is appended to `results.csv` immediately (`save_single_result`), so a crash loses nothing. `results.xlsx` is a **derived** formatted export (`export_xlsx`) produced at the end of a run and via `--export-xlsx` — the CSV stays the crash-safe source of truth. On startup, `load_completed_rows()` reads existing `Input Row #` values; **resume is the default** (`Settings.resume=True`), so completed rows are skipped silently. `--no-resume` re-scrapes; `--retry-failed` re-runs `FAILED` rows. If `results.csv`/`results.xlsx` is locked (open in Excel), writers fall back to a timestamped copy.

### Output in the client's own sheet layout (2026-12)

The client keeps one sheet — their input columns with **PH NO** and **Email**
filled — and fills it by hand otherwise. `export_xlsx(csv, xlsx, input_csv=…)`
(the CLI passes `settings.input_csv`) makes that the first sheet, "Results":
every input row in input order (`storage.build_client_rows`), PH NO / Email /
Agent Name / Agent Address filled for SUCCESS and LOW_CONFIDENCE (LOW_CONFIDENCE
contact cells tinted for review), `not found` in PH NO for NOT_FOUND, and
FAILED / unscraped rows left exactly as the input has them. A result is only
written into a row whose name still matches its `Target Name` — results are
keyed by row number and the input file gets edited. The old detailed table
follows as "Run details", then "Summary". Without an input file, the old
single-table export is unchanged.

PH NO is one block per phone, blank line between — the text TPS shows in a
profile's "Phone Numbers" section:

    (573) 214-0875
    LandLine/Services
    Level 3 Communications LLC
    Last reported in November of 2026

That is the client's (older-TPS) layout. The **live** profile page (Dec 2026)
shows `(817) 924-2856 - Landline` / [`Possible Primary Phone`] /
`Last reported Jul 2021` / `AT&T` — type on the number's line, date *before* a
short carrier name (markup: `a.link-to-more[data-link-to-more=phone]`,
`span.smaller` type, `span.dt-sb` lines). The parser accepts both orders (a
block ends at the next number, the section at a heading such as "Full
Background Report" / "Email Addresses"), and `normalize_last_reported` rewrites
"Last reported Jul 2021" as "Last reported in July of 2021", and
`normalize_phone_type` writes the type in the client's wording ("Landline" →
"LandLine/Services"). The carrier stays as the site shows it ("AT&T"): the live
profile no longer carries the legal carrier name the client's older rows have
("New Cingular Wireless PCS LLC - GA"), and a brand maps to several regional
legal entities, so it cannot be converted. When the sheet is written, saved
blocks are re-parsed and rebuilt (`_as_phone_blocks`), so older rows read the
same as new ones. The "Results" header is bold on cyan, like the client's sheet;
Agent Name / Agent Address are filled on purpose (the client chose that, to
spot wrong-person matches). Email is one address per line in the cell, as
in the client's own cells (`storage.as_email_lines`); results.csv keeps " | ".

`records.parse_phone_details` reads it from the profile's visible text (it
stops at the first line no phone block can hold, so the next section is never
taken as a carrier), `merge_phone_details` keeps any number JSON-LD found that
the text missed, and `format_phone_blocks` writes the cell. Verified against
all 178 of the client's hand-filled cells (760 phones): parse + rebuild
reproduced every one. `results.csv` stores the same blocks in "Phone Numbers"
(quoted multi-line); older pipe-joined rows are shown as bare blocks.

### Extraction strategy

`extract_profile_data()` (extractor.py) tries JSON-LD (`script[type="application/ld+json"]` Person objects) first, then falls back to HTML selectors. When the site changes, JSON-LD parsing is the first place to look; selector constants for page-readiness live at the top of `browser_search.py` (`FORM_READY_SELECTOR`, `RESULTS_READY_SELECTOR`, `DETAIL_READY_SELECTOR`).

## Notes

- `results.csv`, `results.xlsx`, `scraper.log`, and `.vpn_baseline` contain PII / your real IP and are gitignored — never commit them or weaken those ignore rules.
- Result matching against the target name uses `records.score_name_match` (blended `difflib` similarity + word-overlap), called in `search_property()` Step 9.
- Waits are selector-based (`wait_for_any`), not fixed sleeps — keep it that way when adding steps. The only intentional sleeps are `linger()` (tunable reading pauses), the inter-row delay, and CAPTCHA polling.
- Every pure function has unit tests; when adding logic, prefer extracting a pure helper (like `score_name_match` / `evaluate_vpn`) so it can be tested without a browser or network.
