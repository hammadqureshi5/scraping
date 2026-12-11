# ============================================================
# chrome.py — Chrome discovery + CDP launch lifecycle
# ============================================================
"""Find the user's Chrome installation and launch it with remote debugging so
Playwright can connect over CDP. Nothing is hardcoded to one machine: the
executable and the user-data dir are auto-detected (with CLI/env overrides via
:class:`~web_crawler.config.Settings`).

The defining design (preserved from the original): we do NOT use Playwright's
bundled Chromium. We kill any running Chrome, relaunch the user's real Chrome
profile (with its extensions, incl. NopeCHA) on a debugging port, and connect
to it. The kill step is mandatory — Chrome ignores the debugging-port flag if
another instance already owns the user-data-dir.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import time

logger = logging.getLogger(__name__)

# Every helper program (PowerShell, taskkill) starts without a window. From a
# terminal they would borrow its console, but a scraper started by the GUI has
# no console, so Windows opened a new PowerShell window for EACH call — and the
# Chrome process check runs up to ten times per relaunch: windows kept popping up.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Common fixed install locations, tried before the registry / PATH.
_COMMON_CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]


def _localappdata_chrome() -> str:
    local = os.environ.get("LOCALAPPDATA", "")
    return os.path.join(local, "Google", "Chrome", "Application", "chrome.exe") if local else ""


def _registry_chrome() -> str | None:
    """Look up chrome.exe via the Windows 'App Paths' registry keys.
    Returns the path string or None (also None on non-Windows)."""
    try:
        import winreg  # noqa: WPS433 (Windows-only import)
    except ImportError:
        return None
    subkey = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(root, subkey) as key:
                value, _ = winreg.QueryValueEx(key, None)
                if value:
                    return value
        except OSError:
            continue
    return None


def find_chrome_executable(explicit: str | None = None) -> str:
    """Resolve the Chrome executable path.

    Order: explicit override → common Program Files paths → %LOCALAPPDATA% →
    Windows registry App Paths → PATH (``where``/``shutil.which``).

    Raises ``FileNotFoundError`` with actionable guidance if none is found, so
    the client knows to pass ``--chrome-path``.
    """
    if explicit:
        if os.path.isfile(explicit):
            return explicit
        raise FileNotFoundError(
            f"--chrome-path was set to '{explicit}' but no file exists there."
        )

    candidates = list(_COMMON_CHROME_PATHS)
    local = _localappdata_chrome()
    if local:
        candidates.append(local)
    reg = _registry_chrome()
    if reg:
        candidates.append(reg)
    which = shutil.which("chrome") or shutil.which("chrome.exe")
    if which:
        candidates.append(which)

    for path in candidates:
        if path and os.path.isfile(path):
            logger.info(f"[CHROME] Found Chrome at: {path}")
            return path

    raise FileNotFoundError(
        "Could not locate chrome.exe automatically. Install Google Chrome, or "
        "pass --chrome-path \"C:\\path\\to\\chrome.exe\"."
    )


def default_user_data_dir() -> str:
    """Default Chrome user-data directory for the current Windows user, derived
    from %LOCALAPPDATA% (never a hardcoded username)."""
    local = os.environ.get("LOCALAPPDATA", "")
    return os.path.join(local, "Google", "Chrome", "User Data") if local else ""


def pick_profile_dir(requested, existing_profiles, last_used=None):
    """Pure: choose which profile directory to launch, given what exists.

    A mismatch here is silent but total: Chrome happily creates a brand-new
    empty profile for a name that doesn't exist, so the NopeCHA extension and
    the site cookies in the *real* profile are simply absent — every CAPTCHA
    then waits out its full timeout and every row fails, with nothing in the log
    pointing at the profile name.

    Preference order: the requested name if it really exists → Chrome's own
    ``last_used`` profile → "Default" → the single existing profile (if there's
    exactly one) → the requested name unchanged (a genuinely fresh profile).
    """
    existing = list(existing_profiles or [])
    if requested and requested in existing:
        return requested
    if last_used and last_used in existing:
        return last_used
    if "Default" in existing:
        return "Default"
    if len(existing) == 1:
        return existing[0]
    return requested


def _existing_profile_dirs(user_data_dir):
    """Sub-directories of *user_data_dir* that are real Chrome profiles.

    A profile is identified by its "Preferences" file — the support directories
    Chrome litters the user-data dir with (ShaderCache, Safe Browsing, …) don't
    have one."""
    try:
        entries = sorted(os.listdir(user_data_dir))
    except OSError:
        return []
    return [name for name in entries
            if os.path.isfile(os.path.join(user_data_dir, name, "Preferences"))]


def _last_used_profile(user_data_dir):
    """The profile Chrome itself last opened, read from ``Local State``."""
    try:
        with open(os.path.join(user_data_dir, "Local State"),
                  encoding="utf-8", errors="replace") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return None
    return (state.get("profile") or {}).get("last_used") or None


def resolve_profile_dir(user_data_dir, requested):
    """Resolve the profile directory to launch, logging any substitution."""
    existing = _existing_profile_dirs(user_data_dir)
    chosen = pick_profile_dir(requested, existing, _last_used_profile(user_data_dir))
    if chosen != requested:
        logger.warning(
            "[CHROME] Profile %r does not exist in %s — using %r instead "
            "(profiles found: %s). Launching a non-existent profile would create "
            "an empty one without the NopeCHA extension, so CAPTCHAs could never "
            "be solved.", requested, user_data_dir, chosen, existing or "none")
    return chosen


# ── CAPTCHA solver (NopeCHA) presence ─────────────────────────
# The whole CAPTCHA strategy rests on this one extension living in the launched
# profile. The dedicated profile (.chrome-profile/) is gitignored, so it does not
# survive a Windows reinstall and does not exist on a new machine — and a profile
# without NopeCHA is exactly "the CAPTCHA keeps appearing and nothing solves it".
NOPECHA_ID = "dknlfmjaanfblgfdfebhijalfmhmjjjo"
NOPECHA_STORE_URL = f"https://chromewebstore.google.com/detail/{NOPECHA_ID}"

SOLVER_ENABLED = "enabled"
SOLVER_DISABLED = "disabled"
SOLVER_MISSING = "missing"


def extension_state(prefs_docs, installed_ids, ext_id=NOPECHA_ID):
    """Pure: is *ext_id* installed and enabled in a profile?

    *prefs_docs* are the parsed JSON of the profile's ``Secure Preferences`` and
    ``Preferences`` (on Windows Chrome keeps extension settings in the former);
    *installed_ids* are the directory names under ``<profile>/Extensions``.

    An extension is disabled when its settings carry a non-empty
    ``disable_reasons`` (an int bitmask in older Chrome, a list in newer) or the
    legacy ``state: 0``. It is missing when neither the settings nor the
    unpacked directory know about it."""
    entry = None
    for doc in prefs_docs or []:
        if not isinstance(doc, dict):
            continue
        settings = ((doc.get("extensions") or {}).get("settings") or {})
        if isinstance(settings, dict) and isinstance(settings.get(ext_id), dict):
            entry = settings[ext_id]
            break
    if entry is not None:
        if entry.get("disable_reasons") or entry.get("state") == 0:
            return SOLVER_DISABLED
        return SOLVER_ENABLED
    if ext_id in set(installed_ids or []):
        return SOLVER_ENABLED
    return SOLVER_MISSING


def _read_json(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def solver_state(user_data_dir, profile_dir, ext_id=NOPECHA_ID):
    """Read the profile's files and report :func:`extension_state` for NopeCHA."""
    profile_path = os.path.join(user_data_dir, profile_dir)
    docs = [_read_json(os.path.join(profile_path, name))
            for name in ("Secure Preferences", "Preferences")]
    try:
        installed = os.listdir(os.path.join(profile_path, "Extensions"))
    except OSError:
        installed = []
    return extension_state(docs, installed, ext_id)


def is_default_chrome_dir(user_data_dir, default_dir=None):
    """Pure-ish: does *user_data_dir* point at Chrome's everyday ``User Data``?

    Chrome 136+ ignores ``--remote-debugging-port`` for the default user-data
    dir (a security change), so sharing the everyday profile can no longer
    work — the CDP port simply never opens."""
    default_dir = default_user_data_dir() if default_dir is None else default_dir
    if not user_data_dir or not default_dir:
        return False
    norm = lambda p: os.path.normcase(os.path.normpath(p))  # noqa: E731
    return norm(user_data_dir) == norm(default_dir)


def _pids_using_user_data_dir(processes, user_data_dir):
    """Pure: from a list of ``{"ProcessId", "CommandLine"}`` dicts, return the
    PIDs of the chrome.exe processes whose command line uses *user_data_dir*.

    This is how we scope the kill to ONLY the project's own Chrome — your
    everyday Chrome (a different user-data dir) is matched out and left running.
    Matching is path-normalized and case-insensitive (Windows paths)."""
    needle = os.path.normpath(user_data_dir).lower().replace("/", "\\") if user_data_dir else ""
    # The dir must match as a WHOLE path, not as a prefix: ".chrome-profile" is
    # the start of ".chrome-profiles\p1", and "...\p1" the start of "...\p10" —
    # a plain substring test let launching one scraper kill the Chrome of every
    # other scraper profile running at the same time.
    pattern = re.compile(re.escape(needle) + r'(?=["\s]|\\?$|\\?["\s])') if needle else None
    pids = []
    for proc in processes:
        cmd = (proc.get("CommandLine") or "").lower().replace("/", "\\")
        if pattern and pattern.search(cmd):
            pid = proc.get("ProcessId")
            if pid is not None:
                pids.append(int(pid))
    return pids


def _chrome_processes():
    """Query running chrome.exe processes with their command lines (Windows,
    via CIM). Returns a list of ``{"ProcessId", "CommandLine"}`` dicts; empty
    on any failure (so callers degrade gracefully)."""
    ps_cmd = (
        "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
        "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True, text=True, timeout=15, creationflags=NO_WINDOW,
        )
    except Exception as e:  # pragma: no cover - subprocess/platform issues
        logger.debug(f"[CHROME] process query failed: {e}")
        return []
    raw = (result.stdout or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):  # ConvertTo-Json emits a bare object for one item
        return [data]
    return data if isinstance(data, list) else []


def kill_project_chrome(user_data_dir):
    """Kill ONLY the Chrome processes that use *user_data_dir* (the project's
    dedicated profile), so a relaunch can bind the debugging port without
    disturbing the user's everyday Chrome windows.

    Chrome ignores --remote-debugging-port if an instance already owns the
    user-data dir, so the matching instance must be closed first — but nothing
    else needs to be."""
    pids = _pids_using_user_data_dir(_chrome_processes(), user_data_dir)
    if not pids:
        logger.info(
            "[CHROME] No project Chrome running — your other Chrome windows are left untouched"
        )
        return

    logger.info(f"[CHROME] Closing {len(pids)} project Chrome process(es) only: {pids}")
    for pid in pids:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW,
            )
        except Exception as e:
            logger.debug(f"[CHROME] taskkill PID {pid} note: {e}")

    # Wait until our instance is truly gone (file locks released).
    for _ in range(10):
        if not _pids_using_user_data_dir(_chrome_processes(), user_data_dir):
            break
        time.sleep(1)
    else:
        logger.warning("[CHROME] A project Chrome process may still be running")

    time.sleep(2)  # Extra wait for file lock release
    logger.info("[CHROME] Project Chrome processes terminated")


# Backwards-compatible alias for the dedicated-profile kill.
def kill_existing_chrome(user_data_dir=None):
    """Deprecated name kept for callers. Scopes to *user_data_dir* when given,
    otherwise the default project profile."""
    from web_crawler.config import DEFAULTS
    kill_project_chrome(user_data_dir or DEFAULTS.user_data_dir)


def wait_for_cdp_ready(port: int, timeout: int = 15) -> bool:
    """Poll http://127.0.0.1:{port}/json/version until Chrome's CDP is ready."""
    import urllib.error
    import urllib.request

    url = f"http://127.0.0.1:{port}/json/version"
    start = time.time()
    while time.time() - start < timeout:
        try:
            urllib.request.urlopen(url, timeout=2)
            return True
        except (urllib.error.URLError, OSError):
            time.sleep(1)
    return False


def _ps_quote(text):
    """Pure: *text* as a PowerShell single-quoted literal."""
    return "'" + str(text).replace("'", "''") + "'"


def ps_argument_list(args):
    """Pure: render *args* for ``Start-Process -ArgumentList``.

    Start-Process joins the array with plain spaces and does NOT quote the
    elements, so ``--profile-directory=Profile 11`` reached Chrome as
    ``--profile-directory=Profile`` plus a stray ``11`` (opened as a URL — the
    ``chrome-error://`` tab). Chrome then made a profile called "Profile", and
    on a machine whose Windows username has a space the --user-data-dir split
    the same way. Any argument with whitespace is therefore wrapped in double
    quotes, which Chrome's command-line parser strips again."""
    rendered = []
    for arg in args:
        arg = str(arg)
        if any(ch.isspace() for ch in arg) and not (arg.startswith('"') and arg.endswith('"')):
            arg = f'"{arg}"'
        rendered.append(_ps_quote(arg))
    return ", ".join(rendered)


def launch_chrome_with_profile(settings):
    """Launch Chrome with the user's profile and remote debugging enabled.
    Preserves all extensions, cookies, and saved sessions.

    Reads paths/port/proxy from *settings*; auto-detects the executable and
    user-data dir when those are left unset.
    """
    chrome_exe = find_chrome_executable(settings.chrome_path)
    user_data_dir = settings.user_data_dir or default_user_data_dir()
    if not user_data_dir:
        raise RuntimeError(
            "Could not determine the Chrome user-data dir. Pass --user-data-dir."
        )

    # Use the profile that actually exists in this user-data dir. Chrome silently
    # creates an empty profile for an unknown name, which loses the NopeCHA
    # extension (and every cookie) without any visible error.
    profile_dir = resolve_profile_dir(user_data_dir, settings.profile_dir)

    # A brand-new dedicated profile has no extensions/logins yet — tell the user
    # to do the one-time setup so CAPTCHAs solve automatically afterwards.
    profile_path = os.path.join(user_data_dir, profile_dir)
    if not os.path.isdir(profile_path):
        os.makedirs(user_data_dir, exist_ok=True)
        logger.warning(
            "[CHROME] First run with a fresh dedicated profile at %s (new machine, "
            "Windows reinstall, or the folder was deleted). The run will open the "
            "NopeCHA page so you can install the CAPTCHA solver once — future runs "
            "reuse this profile.", user_data_dir,
        )

    if is_default_chrome_dir(user_data_dir):
        logger.warning(
            "[CHROME] --user-data-dir points at Chrome's everyday 'User Data' folder. "
            "Chrome 136+ refuses remote debugging for that folder, so the CDP port "
            "will not open. Leave --user-data-dir unset to use the project's own "
            ".chrome-profile instead.")

    # MUST close any Chrome already using THIS profile first — otherwise the new
    # process just signals the running one and exits, so the debugging port never
    # opens. Scoped to our user-data dir, so other Chrome windows stay open.
    kill_project_chrome(user_data_dir)

    logger.info(f"[CHROME] Launching Chrome with profile: {profile_dir}")
    logger.info(f"[CHROME] User data dir: {user_data_dir}")

    chrome_args_list = [
        f'--remote-debugging-port={settings.cdp_port}',
        f'--user-data-dir={user_data_dir}',
        f'--profile-directory={profile_dir}',
        '--no-first-run',
        '--no-default-browser-check',
        '--start-maximized',
        # Keep the page's JS (Cloudflare challenge + NopeCHA solver) running at
        # full speed even when the Chrome window is occluded/behind another
        # window — e.g. the Tkinter GUI. Without these, background-tab timer
        # throttling stalls the solver and the CAPTCHA reloads ("reappears").
        '--disable-background-timer-throttling',
        '--disable-backgrounding-occluded-windows',
        '--disable-renderer-backgrounding',
        # Remove the "controlled by automation" blink signal. Cloudflare reads it
        # (via navigator.webdriver and friends) and hands automated browsers a
        # challenge on every navigation, no matter how many get solved. Measured
        # navigator.webdriver=False here already, but the flag keeps it that way
        # if a future Chrome starts flipping it for CDP clients.
        '--disable-blink-features=AutomationControlled',
    ]

    # Route through a proxy if configured. Chrome's --proxy-server takes only
    # host:port (no inline credentials); when the proxy needs username/password
    # auth, those creds are supplied separately over CDP (see proxy_auth.py).
    if settings.proxy_server:
        chrome_args_list.append(f'--proxy-server={settings.proxy_server}')
        if settings.proxy_bypass:
            chrome_args_list.append(f'--proxy-bypass-list={settings.proxy_bypass}')
        auth_note = " (auth via CDP)" if settings.proxy_username else ""
        logger.info(f"[CHROME] Using proxy: {settings.proxy_server}{auth_note}")
    else:
        logger.info("[CHROME] No proxy configured — using your direct connection")

    # Launch via PowerShell Start-Process so Chrome runs fully DETACHED (its own
    # process, not a child of this script). This is what reliably binds the
    # debugging port — launching as a child process tends to hand off to any
    # surviving Chrome instance instead, leaving 9222 unbound. It also means
    # Chrome stays open after the scrape (intentional — it's the user's browser).
    ps_cmd = (f"Start-Process -FilePath {_ps_quote(chrome_exe)} "
              f"-ArgumentList {ps_argument_list(chrome_args_list)}")
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_cmd],
        capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW,
    )
    logger.info("[CHROME] Chrome launch command sent, waiting for CDP ready...")

    if wait_for_cdp_ready(settings.cdp_port, timeout=20):
        logger.info(f"[CHROME] CDP port {settings.cdp_port} is ready")
        return user_data_dir, profile_dir
    else:
        logger.error(f"[CHROME] CDP port {settings.cdp_port} not responding after 20s")
        raise RuntimeError(
            "Chrome debugging port never became available. Is Chrome installed "
            "correctly? Try passing --chrome-path / --user-data-dir."
        )
