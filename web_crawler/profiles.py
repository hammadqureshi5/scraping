# ============================================================
# profiles.py — named scraper profiles, so several scrapers can run at once
# ============================================================
"""Each scraper profile is a fully separate browser: its own Chrome user-data
dir, its own debugging port and its own log file — and, optionally, the proxy it
starts on. Run one scraper per profile, e.g.::

    python -m web_crawler --scraper-profile p1 --source fps --start 1 --end 50
    python -m web_crawler --scraper-profile p2 --source fps --start 51 --end 100

Why every part must differ:

- **user-data dir** — Chrome allows one running instance per user-data dir; a
  second launch on the same dir just hands its URL to the first and exits.
- **debugging port** — each scraper attaches to *its* Chrome over CDP.
- **log file** — so each scraper's log can be read on its own.

Profiles live in ``profiles.json`` at the project root. ``start_proxy`` holds a
bare ``host:port``; the credentials are looked up in proxies.txt, so the
profiles file never holds a password. A name that is not defined yet is added
with the next free port (``ensure_profile``).

Profiles are deliberately created **fresh**, never copied from the main
``.chrome-profile``: a copy would carry truepeoplesearch's browser ID (``bfjs``)
and its 24-hour throttle marker (``_bfp``) into every profile, so the site
would see one flagged browser three times. Each profile needs NopeCHA installed
once (``--setup-profile`` opens the page).
"""

import json
import os
import re

PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
FIRST_PROFILE_PORT = 9231          # the default scraper keeps 9222
RESERVED_PORTS = {9222}
PROFILES_DIRNAME = ".chrome-profiles"


def profiles_path(project_dir: str) -> str:
    return os.path.join(project_dir, "profiles.json")


def load_profiles(path: str) -> dict:
    """``{name: {...}}`` from *path*; {} when the file is missing or unreadable."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    profiles = data.get("profiles") if isinstance(data, dict) else None
    return profiles if isinstance(profiles, dict) else {}


def validate_profiles(profiles: dict) -> list:
    """Pure: the problems with a profiles mapping (empty list = fine)."""
    problems, seen_ports = [], {}
    for name, spec in (profiles or {}).items():
        if not PROFILE_NAME_RE.match(str(name)):
            problems.append(f"profile name {name!r} may only use letters, digits, - and _")
        spec = spec if isinstance(spec, dict) else {}
        port = spec.get("cdp_port")
        if not isinstance(port, int) or not (1024 <= port <= 65535):
            problems.append(f"profile {name!r}: cdp_port must be a number 1024-65535")
            continue
        if port in RESERVED_PORTS:
            problems.append(f"profile {name!r}: port {port} is the default scraper's port")
        if port in seen_ports:
            problems.append(f"profiles {seen_ports[port]!r} and {name!r} share port {port}")
        seen_ports[port] = name
    return problems


def next_free_port(profiles: dict) -> int:
    used = {s.get("cdp_port") for s in (profiles or {}).values() if isinstance(s, dict)}
    port = FIRST_PROFILE_PORT
    while port in used or port in RESERVED_PORTS:
        port += 1
    return port


def resolve_profile(name: str, profiles: dict, project_dir: str) -> dict:
    """Pure: everything a run needs for profile *name*.

    Returns ``{name, user_data_dir, cdp_port, log_file, start_proxy}``. Raises
    ValueError for an unknown or invalid profile."""
    if not PROFILE_NAME_RE.match(name or ""):
        raise ValueError(f"profile name {name!r} may only use letters, digits, - and _")
    spec = (profiles or {}).get(name)
    if not isinstance(spec, dict):
        known = ", ".join(sorted(profiles or {})) or "none"
        raise ValueError(f"unknown scraper profile {name!r} (defined: {known})")
    problems = validate_profiles({name: spec})
    if problems:
        raise ValueError("; ".join(problems))
    user_data_dir = spec.get("user_data_dir") or os.path.join(PROFILES_DIRNAME, name)
    if not os.path.isabs(user_data_dir):
        user_data_dir = os.path.join(project_dir, user_data_dir)
    return {
        "name": name,
        "user_data_dir": os.path.normpath(user_data_dir),
        "cdp_port": spec["cdp_port"],
        "log_file": os.path.join(project_dir, f"scraper_{name}.log"),
        "start_proxy": (spec.get("start_proxy") or "").strip(),
    }


def ensure_profile(name: str, path: str) -> tuple:
    """Add profile *name* to the file at *path* if it is not defined yet.

    Returns ``(profiles, created)``. A new profile gets the next free port and
    no start proxy (the run's --proxy, or none, is used)."""
    if not PROFILE_NAME_RE.match(name or ""):
        raise ValueError(f"profile name {name!r} may only use letters, digits, - and _")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    profiles = data.setdefault("profiles", {})
    if name in profiles:
        return profiles, False
    profiles[name] = {"cdp_port": next_free_port(profiles)}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    return profiles, True


def _read_file(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def _write_file(path: str, data: dict):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def save_profile(path: str, name: str, cdp_port: int, start_proxy: str = "") -> dict:
    """Add or update profile *name* (the GUI's Add / Edit). Validates the whole
    set before writing, so a clash with another profile's port is refused.
    *start_proxy* is reduced to its bare host:port — never a password."""
    from web_crawler.config import parse_proxy

    data = _read_file(path)
    profiles = dict(data.get("profiles") or {})
    spec = dict(profiles.get(name) or {})
    spec["cdp_port"] = int(cdp_port)
    host = parse_proxy(start_proxy)[0] if (start_proxy or "").strip() else ""
    if host:
        spec["start_proxy"] = host
    else:
        spec.pop("start_proxy", None)
    profiles[name] = spec
    if not PROFILE_NAME_RE.match(name or ""):
        raise ValueError(f"profile name {name!r} may only use letters, digits, - and _")
    problems = validate_profiles(profiles)
    if problems:
        raise ValueError("; ".join(problems))
    data["profiles"] = profiles
    _write_file(path, data)
    return profiles


def remove_profile(path: str, name: str) -> dict:
    """Take *name* out of profiles.json. Its browser folder is left on disk
    (NopeCHA, cookies), so re-adding the same name picks it up again."""
    data = _read_file(path)
    profiles = dict(data.get("profiles") or {})
    profiles.pop(name, None)
    data["profiles"] = profiles
    _write_file(path, data)
    return profiles


def proxy_line_for(host_port: str, proxy_lines) -> str:
    """Pure: the full proxies.txt line (with credentials) for *host_port*, or
    *host_port* itself when the list has no such entry."""
    from web_crawler.config import parse_proxy

    want = parse_proxy(host_port)[0] if host_port else ""
    for line in proxy_lines or []:
        if want and parse_proxy(line)[0] == want:
            return line
    return host_port or ""
