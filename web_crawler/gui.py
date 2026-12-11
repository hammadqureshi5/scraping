# ============================================================
# gui.py — desktop window: run several scraper profiles at once
# ============================================================
"""Tkinter front-end for non-technical users. Everything the command line can
do is reachable here, and several scrapers (one per scraper profile) can run at
the same time, each in its own tab.

Each scraper the GUI starts is its own process running the exact CLI
(``python -m web_crawler <flags>``, or ``TPS-Scraper.exe --cli <flags>`` when
packaged). So the command line stays the single source of truth, every profile
gets a fully separate Chrome, and one scraper crashing can't take down the
window or the others. Pause / Stop go through a small control file the scraper
reads at each row boundary (``cli.FileRunControl``); Force stop ends the process
and closes that profile's Chrome.

The VPN check and "set baseline" are done here with dialogs (the CLI versions
wait for Enter in a terminal); a worker is then started with --skip-vpn-check.

Launch with:  python -m web_crawler.gui   (or run_gui.bat / tps-scraper-gui)
"""

import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from web_crawler import chrome, profiles, vpn
from web_crawler.config import DEFAULTS, PROJECT_DIR, parse_proxy, read_proxy_file

logger = logging.getLogger(__name__)

DEFAULT_PROFILE = "default"          # the single scraper with no --scraper-profile
SOURCES = (("tps", "TruePeopleSearch"), ("fps", "FastPeopleSearch"),
           ("cyber", "CyberBackgroundChecks"))
_PREFS_FILE = os.path.join(PROJECT_DIR, ".gui_prefs.json")
_CONTROL_DIR = os.path.join(PROJECT_DIR, ".gui_control")
_MAX_LOG_LINES = 4000

# Every run option the GUI offers, with its default. Blank strings mean "use the
# scraper's own default" and are left off the command line.
FORM_DEFAULTS = {
    "source": "tps",
    "input_csv": "",
    "output_csv": "",
    "start": "",
    "end": "",
    "proxy": "",
    "proxy_auth": "",
    "proxy_file": "",
    "delay_min": "",
    "delay_max": "",
    "dwell_scale": "",
    "captcha_timeout": "",
    "skip_vpn_check": True,
    "require_vpn": False,
    "resume": True,
    "retry_failed": False,
    "page_reuse": True,
    "save_bandwidth": True,
    "direct": False,
    "solver_check": True,
    "chrome_path": "",
    "cdp_port": "",
    "chrome_profile_dir": "",
    "user_data_dir": "",
}


# ── Pure helpers (unit-tested) ──────────────────────────────

def _int(value):
    value = str(value or "").strip()
    return int(value) if value.isdigit() else None


def build_cli_args(form: dict, profile: str = DEFAULT_PROFILE, control_file: str = "") -> list:
    """Pure: the exact command-line flags for one scraper run.

    --skip-vpn-check is always passed: the GUI has already done the VPN check
    itself (the CLI's version waits for Enter in a terminal)."""
    f = {**FORM_DEFAULTS, **(form or {})}
    args = []
    if profile and profile != DEFAULT_PROFILE:
        args += ["--scraper-profile", profile]
    args += ["--source", f["source"] or "tps"]
    for key, flag in (("input_csv", "--input"), ("output_csv", "--output"),
                      ("start", "--start"), ("end", "--end"),
                      ("proxy", "--proxy"), ("proxy_auth", "--proxy-auth"),
                      ("proxy_file", "--proxy-file"),
                      ("delay_min", "--delay-min"), ("delay_max", "--delay-max"),
                      ("dwell_scale", "--dwell-scale"),
                      ("captcha_timeout", "--captcha-timeout"),
                      ("chrome_path", "--chrome-path"), ("cdp_port", "--cdp-port")):
        value = str(f.get(key) or "").strip()
        if value:
            args += [flag, value]
    if profile in ("", DEFAULT_PROFILE, None):
        # Only meaningful for the default scraper; a scraper profile has its own.
        for key, flag in (("chrome_profile_dir", "--profile"),
                          ("user_data_dir", "--user-data-dir")):
            value = str(f.get(key) or "").strip()
            if value:
                args += [flag, value]
    args.append("--skip-vpn-check")
    if f["require_vpn"]:
        args.append("--require-vpn")
    if not f["resume"]:
        args.append("--no-resume")
    if f["retry_failed"]:
        args.append("--retry-failed")
    if not f["page_reuse"]:
        args.append("--no-page-reuse")
    if not f["save_bandwidth"]:
        args.append("--load-images")
    if f["direct"]:
        args.append("--direct")
    if not f["solver_check"]:
        args.append("--skip-solver-check")
    if control_file:
        args += ["--control-file", control_file]
    return args


def ranges_overlap(a_start, a_end, b_start, b_end) -> bool:
    """Pure: do two row ranges overlap? None = open-ended (all rows)."""
    lo_a = a_start if a_start is not None else 1
    lo_b = b_start if b_start is not None else 1
    hi_a = a_end if a_end is not None else float("inf")
    hi_b = b_end if b_end is not None else float("inf")
    return lo_a <= hi_b and lo_b <= hi_a


def _norm_path(p, default):
    return os.path.normcase(os.path.abspath(p or default))


def validate_form(form: dict, profile: str, running: list) -> list:
    """Pure: reasons not to start this scraper (empty list = OK).

    *running* lists the scrapers already running, each a dict with ``profile``,
    ``input_csv``, ``output_csv``, ``start`` and ``end``."""
    f = {**FORM_DEFAULTS, **(form or {})}
    errors = []

    def number(key, label, kind=float, low=None):
        raw = str(f.get(key) or "").strip()
        if not raw:
            return None
        try:
            val = kind(raw)
        except ValueError:
            errors.append(f"{label} must be a number (got {raw!r}).")
            return None
        if low is not None and val < low:
            errors.append(f"{label} must be at least {low}.")
        return val

    start = number("start", "Start row", int, 1)
    end = number("end", "End row", int, 1)
    if start is not None and end is not None and start > end:
        errors.append("Start row is after End row.")
    dmin = number("delay_min", "Pause min", float, 0)
    dmax = number("delay_max", "Pause max", float, 0)
    if dmin is not None and dmax is not None and dmin > dmax:
        errors.append("Pause min is larger than Pause max.")
    number("dwell_scale", "Reading-pause scale", float, 0)
    number("captcha_timeout", "CAPTCHA timeout", int, 0)
    port = number("cdp_port", "Chrome port", int, 1024)
    if port is not None and port > 65535:
        errors.append("Chrome port must be 65535 or lower.")
    if f["source"] not in {s for s, _ in SOURCES}:
        errors.append(f"Unknown site {f['source']!r}.")
    input_csv = f.get("input_csv") or DEFAULTS.input_csv
    if not os.path.isfile(input_csv):
        errors.append(f"Input file not found: {input_csv}")

    for r in running or []:
        if r.get("profile") == profile:
            errors.append(f"Profile {profile!r} is already running — each profile can run "
                          "one scraper at a time.")
            continue
        same_files = (_norm_path(r.get("input_csv"), DEFAULTS.input_csv) == _norm_path(input_csv, DEFAULTS.input_csv)
                      and _norm_path(r.get("output_csv"), DEFAULTS.output_csv)
                      == _norm_path(f.get("output_csv"), DEFAULTS.output_csv))
        if same_files and ranges_overlap(start, end, _int(r.get("start")), _int(r.get("end"))):
            rs, re_ = r.get("start") or "1", r.get("end") or "end"
            errors.append(f"Rows overlap with {r.get('profile')!r}, which is doing rows "
                          f"{rs}-{re_} of the same file. Give each scraper different rows.")
    return errors


def worker_command() -> list:
    """How to start one scraper as its own process."""
    if getattr(sys, "frozen", False):          # packaged TPS-Scraper.exe
        return [sys.executable, "--cli"]
    python = sys.executable
    if python.lower().endswith("pythonw.exe"):  # need a console-capable python
        candidate = python[:-len("pythonw.exe")] + "python.exe"
        if os.path.isfile(candidate):
            python = candidate
    return [python, "-u", "-m", "web_crawler"]


def profile_user_data_dir(name: str) -> str:
    if name == DEFAULT_PROFILE:
        return DEFAULTS.user_data_dir
    try:
        return profiles.resolve_profile(name, profiles.load_profiles(
            profiles.profiles_path(PROJECT_DIR)), PROJECT_DIR)["user_data_dir"]
    except ValueError:
        return os.path.join(PROJECT_DIR, profiles.PROFILES_DIRNAME, name)


def nopecha_status(user_data_dir: str) -> str:
    """'installed' / 'disabled' / 'not installed' for a profile's browser folder."""
    quiet = logging.getLogger("web_crawler.chrome")
    level = quiet.level
    quiet.setLevel(logging.ERROR)              # resolve_profile_dir warns on substitution
    try:
        prof = chrome.resolve_profile_dir(user_data_dir, DEFAULTS.profile_dir)
        state = chrome.solver_state(user_data_dir, prof)
    finally:
        quiet.setLevel(level)
    return {chrome.SOLVER_ENABLED: "installed", chrome.SOLVER_DISABLED: "disabled"}.get(
        state, "not installed")


def profile_table() -> list:
    """Rows for the profiles table: default scraper first, then profiles.json."""
    rows = [{"name": DEFAULT_PROFILE, "port": DEFAULTS.cdp_port, "start_proxy": "(your --proxy)",
             "dir": DEFAULTS.user_data_dir}]
    defined = profiles.load_profiles(profiles.profiles_path(PROJECT_DIR))
    for name in sorted(defined):
        spec = defined[name] if isinstance(defined[name], dict) else {}
        rows.append({"name": name, "port": spec.get("cdp_port", "?"),
                     "start_proxy": spec.get("start_proxy", "") or "(none)",
                     "dir": profile_user_data_dir(name)})
    for r in rows:
        r["nopecha"] = nopecha_status(r["dir"])
    return rows


# ── One scraper process ─────────────────────────────────────

_CONNECTION_MARK = "[CONNECTION] "


def connection_from_line(line: str):
    """Pure: the connection text from a scraper's '[CONNECTION] …' output line
    ('Trying proxy 1.2.3.4:80 — checking its IP…', 'Using IP 5.6.7.8 — proxy …'),
    or None for any other line."""
    i = (line or "").find(_CONNECTION_MARK)
    if i < 0:
        return None
    return line[i + len(_CONNECTION_MARK):].strip() or None


class Worker:
    """A scraper (or tool) running as its own process, its output streamed back
    line by line, and pause/stop sent through a control file."""

    def __init__(self, label, profile, args, kind="scrape", user_data_dir=None,
                 cmd=None, cwd=PROJECT_DIR, form=None):
        self.label = label
        self.connection = ""                  # latest '[CONNECTION]' text, shown on screen
        self.profile = profile
        self.args = list(args)
        self.kind = kind                      # "scrape" | "setup" | "tool"
        self.user_data_dir = user_data_dir
        self.cmd = list(cmd) if cmd else worker_command()
        self.cwd = cwd
        self.form = dict(form or {})
        self.control_path = ""
        self.proc = None
        self.started_at = None
        self._q = queue.Queue()
        self._requested = ""                  # last control word sent

    def start(self, control_path=""):
        self.control_path = control_path
        if control_path:
            os.makedirs(os.path.dirname(control_path), exist_ok=True)
            self._write("run")
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            self.cmd + self.args, cwd=self.cwd, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1, creationflags=flags)
        self.started_at = time.time()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            for line in self.proc.stdout:
                self._q.put(line.rstrip("\r\n"))
        except Exception:
            pass

    def new_lines(self) -> list:
        out = []
        while True:
            try:
                out.append(self._q.get_nowait())
            except queue.Empty:
                return out

    def _write(self, word):
        self._requested = word
        if not self.control_path:
            return
        try:
            with open(self.control_path, "w", encoding="utf-8") as f:
                f.write(word)
        except OSError:
            pass

    def pause(self):
        self._write("pause")

    def resume(self):
        self._write("run")

    def stop(self):
        self._write("stop")

    def force_stop(self):
        """End the process now and close this profile's Chrome."""
        if self.proc and self.proc.poll() is None:
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                               capture_output=True, timeout=15,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        if self.user_data_dir:
            threading.Thread(target=chrome.kill_project_chrome,
                             args=(self.user_data_dir,), daemon=True).start()

    @property
    def returncode(self):
        return self.proc.poll() if self.proc else None

    @property
    def running(self) -> bool:
        return bool(self.proc) and self.proc.poll() is None

    @property
    def state(self) -> str:
        if self.proc is None:
            return "not started"
        code = self.proc.poll()
        if code is None:
            return {"pause": "paused", "stop": "stopping after this row"}.get(self._requested, "running")
        return "finished" if code == 0 else f"ended (code {code})"

    def cleanup(self):
        if self.control_path:
            try:
                os.remove(self.control_path)
            except OSError:
                pass


# ── Look & feel ─────────────────────────────────────────────

APP_NAME = "Property Owner Scraper"
FONT = "Segoe UI"
MONO = "Consolas"
C = {
    "bg": "#eef2f7", "card": "#ffffff", "border": "#dbe2ea", "text": "#0f172a",
    "muted": "#64748b", "faint": "#94a3b8", "field": "#ffffff", "stripe": "#f8fafc",
    "accent": "#2563eb", "accent_dark": "#1d4ed8", "accent_soft": "#dbeafe",
    "header": "#0f172a", "header2": "#1e293b", "header_line": "#334155",
    "header_text": "#f8fafc", "header_muted": "#94a3b8",
    "ok": "#15803d", "ok_soft": "#dcfce7", "warn": "#b45309", "warn_soft": "#fef3c7",
    "bad": "#b91c1c", "bad_soft": "#fee2e2", "idle_soft": "#f1f5f9",
    "log_bg": "#0b1220", "log_fg": "#cbd5e1",
}
# state → (pill text, foreground, background)
_STATE_STYLE = {
    "running": ("●  Running", C["ok"], C["ok_soft"]),
    "paused": ("❚❚  Paused", C["warn"], C["warn_soft"]),
    "stopping after this row": ("■  Stopping…", C["warn"], C["warn_soft"]),
    "finished": ("✓  Finished", C["accent_dark"], C["accent_soft"]),
    "not started": ("○  Starting", C["muted"], C["idle_soft"]),
}


def state_style(state: str):
    """Pure: the pill (text, fg, bg) for a worker state."""
    if state in _STATE_STYLE:
        return _STATE_STYLE[state]
    if state.startswith("ended"):
        return (f"✕  {state.capitalize()}", C["bad"], C["bad_soft"])
    return (state, C["muted"], C["idle_soft"])


def new_run_stats() -> dict:
    return {"row": 0, "total": 0, "found": 0, "not_found": 0, "failed": 0}


_ROW_RE = None


def update_run_stats(stats: dict, line: str) -> bool:
    """Pure: fold one scraper output line into *stats*; True when it changed.

    Reads the CLI's own log wording: '[ROW 3/50] (Input CSV Row #…' (progress),
    '[ROW n] SUCCESS - …' / 'LOW_CONFIDENCE - …' (found), 'No results on the
    site' (not found), 'FAILED after' / 'INPUT ERROR after' (failed)."""
    global _ROW_RE
    if _ROW_RE is None:
        import re
        _ROW_RE = re.compile(r"\[ROW (\d+)/(\d+)\]")
    m = _ROW_RE.search(line or "")
    if m:
        stats["row"], stats["total"] = int(m.group(1)), int(m.group(2))
        return True
    if "[ROW " not in (line or ""):
        return False
    if "] SUCCESS - " in line or "] LOW_CONFIDENCE - " in line:
        stats["found"] += 1
    elif "No results on the site" in line:
        stats["not_found"] += 1
    elif "FAILED after" in line or "INPUT ERROR after" in line:
        stats["failed"] += 1
    else:
        return False
    return True


def results_summary(path: str) -> dict:
    """Pure-ish: status counts in a results CSV ({} when it can't be read)."""
    import csv
    counts = {"total": 0, "found": 0}
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                counts["total"] += 1
                if (row.get("Status") or "").upper() in ("SUCCESS", "LOW_CONFIDENCE"):
                    counts["found"] += 1
    except (OSError, csv.Error, UnicodeDecodeError):
        return {}
    return counts


def log_tag(line: str) -> str:
    """Pure: colour class for a log line."""
    if "[ERROR]" in line or "Traceback" in line:
        return "error"
    if "[WARNING]" in line:
        return "warn"
    if "] SUCCESS - " in line or "] LOW_CONFIDENCE - " in line or "SCRAPING COMPLETE" in line:
        return "ok"
    if _CONNECTION_MARK in line:
        return "conn"
    if line.startswith(">"):
        return "cmd"
    return ""


def apply_theme(root):
    """A clean, flat light theme on top of ttk's 'clam' engine."""
    try:
        scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
    except tk.TclError:
        scale = 1.0
    root.configure(bg=C["bg"])
    root.option_add("*TCombobox*Listbox.font", (FONT, 10))
    root.option_add("*TCombobox*Listbox.selectBackground", C["accent_soft"])
    root.option_add("*TCombobox*Listbox.selectForeground", C["text"])
    s = ttk.Style(root)
    s.theme_use("clam")
    s.configure(".", background=C["bg"], foreground=C["text"], font=(FONT, 10),
                bordercolor=C["border"], lightcolor=C["card"], darkcolor=C["border"],
                troughcolor=C["bg"], focuscolor=C["accent"], selectbackground=C["accent_soft"],
                selectforeground=C["text"], insertcolor=C["text"])
    for name, bg in (("TFrame", C["bg"]), ("Card.TFrame", C["card"])):
        s.configure(name, background=bg)
    s.configure("TLabel", background=C["card"])
    s.configure("Muted.TLabel", background=C["card"], foreground=C["muted"], font=(FONT, 9))
    s.configure("Field.TLabel", background=C["card"], foreground="#334155")
    s.configure("Title.TLabel", background=C["card"], font=(FONT, 12, "bold"))
    s.configure("Sub.TLabel", background=C["card"], foreground=C["muted"], font=(FONT, 9))
    s.configure("Big.TLabel", background=C["card"], font=(FONT, 11, "bold"))
    # inputs
    for w in ("TEntry", "TCombobox"):
        s.configure(w, fieldbackground=C["field"], bordercolor=C["border"],
                    lightcolor=C["field"], darkcolor=C["field"], padding=(6, 5))
        s.map(w, bordercolor=[("focus", C["accent"])], lightcolor=[("focus", C["accent"])])
    s.map("TCombobox", fieldbackground=[("readonly", C["field"])],
          foreground=[("readonly", C["text"])], selectbackground=[("readonly", C["field"])],
          selectforeground=[("readonly", C["text"])])
    s.configure("TCheckbutton", background=C["card"], padding=(0, 3), indicatorbackground=C["field"],
                indicatorforeground=C["field"], indicatormargin=(0, 0, 6, 0))
    s.map("TCheckbutton", indicatorbackground=[("selected", C["accent"]), ("active", C["accent_soft"])],
          background=[("active", C["card"])])
    # buttons
    s.configure("TButton", background="#f6f8fb", bordercolor="#cdd5df", lightcolor="#f6f8fb",
                darkcolor="#f6f8fb", foreground="#1e293b", padding=(12, 5), relief="flat")
    s.map("TButton", background=[("disabled", C["stripe"]), ("pressed", "#dfe5ec"),
                                 ("active", "#e9eef4")],
          lightcolor=[("active", "#e9eef4")], darkcolor=[("active", "#e9eef4")],
          foreground=[("disabled", C["faint"])], bordercolor=[("active", "#b6c1ce")])
    s.configure("Accent.TButton", background=C["accent"], foreground="#ffffff",
                bordercolor=C["accent"], lightcolor=C["accent"], darkcolor=C["accent"],
                font=(FONT, 11, "bold"), padding=(18, 9))
    s.map("Accent.TButton", background=[("disabled", "#93c5fd"), ("pressed", C["accent_dark"]),
                                        ("active", C["accent_dark"])],
          foreground=[("disabled", "#eff6ff")], bordercolor=[("active", C["accent_dark"])])
    s.configure("Danger.TButton", background="#fff5f5", foreground=C["bad"], bordercolor="#f1aeae",
                lightcolor="#fff5f5", darkcolor="#fff5f5", padding=(9, 3), font=(FONT, 9))
    s.map("Danger.TButton", background=[("active", C["bad_soft"])],
          lightcolor=[("active", C["bad_soft"])], darkcolor=[("active", C["bad_soft"])],
          foreground=[("disabled", C["faint"])])
    s.configure("Small.TButton", padding=(9, 3), font=(FONT, 9))
    s.configure("Header.TButton", background=C["header2"], foreground=C["header_text"],
                bordercolor=C["header_line"], lightcolor=C["header2"], darkcolor=C["header2"],
                padding=(9, 6), font=(FONT, 9))
    s.map("Header.TButton", background=[("pressed", C["header"]), ("active", C["header_line"])],
          bordercolor=[("active", "#475569")])
    # tables
    s.configure("Treeview", background=C["card"], fieldbackground=C["card"], foreground=C["text"],
                bordercolor=C["border"], lightcolor=C["card"], darkcolor=C["card"],
                rowheight=int(30 * scale), font=(FONT, 10))
    s.configure("Treeview.Heading", background=C["stripe"], foreground=C["muted"],
                font=(FONT, 9, "bold"), bordercolor=C["border"], lightcolor=C["stripe"],
                darkcolor=C["border"], relief="flat", padding=(8, 6))
    s.map("Treeview.Heading", background=[("active", C["bg"])])
    s.map("Treeview", background=[("selected", C["accent_soft"])],
          foreground=[("selected", C["text"])])
    s.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    # tabs
    s.configure("TNotebook", background=C["card"], bordercolor=C["border"], tabmargins=(0, 0, 0, 0),
                lightcolor=C["card"], darkcolor=C["border"])
    s.configure("TNotebook.Tab", background=C["stripe"], foreground=C["muted"], padding=(14, 6),
                bordercolor=C["border"], lightcolor=C["stripe"], darkcolor=C["border"],
                font=(FONT, 9, "bold"))
    s.map("TNotebook.Tab", background=[("selected", C["card"]), ("active", C["bg"])],
          foreground=[("selected", C["accent"])], lightcolor=[("selected", C["card"])],
          expand=[("selected", (0, 2, 0, 0))])
    s.configure("Horizontal.TProgressbar", troughcolor="#e2e8f0", background=C["accent"],
                bordercolor="#e2e8f0", lightcolor=C["accent"], darkcolor=C["accent"],
                thickness=int(8 * scale))
    s.configure("Vertical.TScrollbar", background=C["stripe"], troughcolor=C["card"],
                bordercolor=C["card"], arrowcolor=C["muted"], lightcolor=C["stripe"],
                darkcolor=C["stripe"])
    s.configure("Log.Vertical.TScrollbar", background="#1e293b", troughcolor=C["log_bg"],
                bordercolor=C["log_bg"], arrowcolor=C["faint"], lightcolor="#1e293b",
                darkcolor="#1e293b")
    s.configure("TPanedwindow", background=C["bg"])
    # a small window icon: the accent square
    try:
        icon = tk.PhotoImage(width=32, height=32)
        icon.put(C["accent"], to=(0, 0, 32, 32))
        icon.put("#ffffff", to=(9, 9, 23, 13))
        icon.put("#ffffff", to=(9, 15, 23, 19))
        icon.put("#ffffff", to=(9, 21, 18, 25))
        root.iconphoto(True, icon)
        root._app_icon = icon
    except tk.TclError:
        pass
    return scale


# ── The window ──────────────────────────────────────────────

class ScraperGUI:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.workers = []                     # list of (Worker, tab widgets dict)
        self.prefs = self._load_prefs()
        self.vars = {}
        self._ticks = 0
        if not getattr(root, "_themed", False):
            apply_theme(root)
            root._themed = True
        root.title(APP_NAME)
        root.geometry("1320x880")
        root.minsize(1120, 740)

        self._build_header(root)
        self._build_statusbar(root)
        body = ttk.Frame(root, padding=(16, 14, 16, 10))
        body.pack(fill="both", expand=True)
        self._build_profiles(body)
        lower = ttk.Frame(body)
        lower.pack(fill="both", expand=True, pady=(14, 0))
        lower.columnconfigure(1, weight=1)
        lower.rowconfigure(0, weight=1)
        left = self._card(lower, "New run", "Settings are remembered for each profile")
        left[0].grid(row=0, column=0, sticky="nsew", padx=(0, 14))
        self._build_settings(left[1])
        right = self._card(lower, "Activity", "Live progress of every scraper you start")
        right[0].grid(row=0, column=1, sticky="nsew")
        self._build_workers(right[1], right[2])

        self.refresh_profiles(select=self.prefs.get("last_profile") or DEFAULT_PROFILE)
        self._refresh_counts()
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.after(200, self._tick)

    # ── Building blocks ─────────────────────────────────────
    def _card(self, parent, title, subtitle=""):
        """A white panel with a title row. Returns (outer, body, actions)."""
        outer = tk.Frame(parent, bg=C["card"], highlightthickness=1,
                         highlightbackground=C["border"], highlightcolor=C["border"])
        head = ttk.Frame(outer, style="Card.TFrame", padding=(16, 12, 12, 0))
        head.pack(fill="x")
        ttk.Label(head, text=title, style="Title.TLabel").pack(side="left")
        if subtitle:
            ttk.Label(head, text=f"   {subtitle}", style="Sub.TLabel").pack(side="left", pady=(3, 0))
        actions = ttk.Frame(head, style="Card.TFrame")
        actions.pack(side="right")
        body = ttk.Frame(outer, style="Card.TFrame", padding=(16, 10, 16, 14))
        body.pack(fill="both", expand=True)
        return outer, body, actions

    def _build_header(self, root):
        bar = tk.Frame(root, bg=C["header"], height=64)
        bar.pack(fill="x")
        bar.pack_propagate(False)
        logo = tk.Frame(bar, bg=C["accent"], width=36, height=36)
        logo.pack(side="left", padx=(18, 12), pady=14)
        logo.pack_propagate(False)
        tk.Label(logo, text="≡", bg=C["accent"], fg="#ffffff",
                 font=(FONT, 16, "bold")).pack(expand=True)
        names = tk.Frame(bar, bg=C["header"])
        names.pack(side="left")
        tk.Label(names, text=APP_NAME, bg=C["header"], fg=C["header_text"],
                 font=(FONT, 14, "bold")).pack(anchor="w")
        tk.Label(names, text="Owner contacts from people-search sites",
                 bg=C["header"], fg=C["header_muted"], font=(FONT, 9)).pack(anchor="w")

        tools = tk.Frame(bar, bg=C["header"])
        tools.pack(side="right", padx=(0, 14))
        items = [("Export to Excel", self.export_xlsx), ("Open results", self.open_results),
                 ("Project folder", lambda: self._open_path(PROJECT_DIR)),
                 ("VPN baseline…", self.set_baseline)]
        if not getattr(sys, "frozen", False):
            items.append(("Check proxies", self.check_proxies))
        for text, cmd in items:
            ttk.Button(tools, text=text, style="Header.TButton", command=cmd).pack(side="left", padx=2)

        stats = tk.Frame(bar, bg=C["header"])
        stats.pack(side="right", padx=(0, 10))
        self.stat_running = self._stat(stats, "0", "running")
        self.stat_results = self._stat(stats, "–", "saved")
        self.stat_found = self._stat(stats, "–", "found")

    def _stat(self, parent, value, caption):
        box = tk.Frame(parent, bg=C["header2"], highlightthickness=1,
                       highlightbackground=C["header_line"])
        box.pack(side="left", padx=3, pady=12)
        num = tk.Label(box, text=value, bg=C["header2"], fg=C["header_text"], font=(FONT, 12, "bold"))
        num.pack(side="left", padx=(8, 3))
        tk.Label(box, text=caption, bg=C["header2"], fg=C["header_muted"],
                 font=(FONT, 9)).pack(side="left", padx=(0, 8))
        return num

    def _build_statusbar(self, root):
        bar = tk.Frame(root, bg="#e2e8f0", height=26)
        bar.pack(side="bottom", fill="x")
        bar.pack_propagate(False)
        self.status_left = tk.Label(bar, text="Ready", bg="#e2e8f0", fg="#475569", font=(FONT, 9))
        self.status_left.pack(side="left", padx=12)
        self.status_right = tk.Label(bar, text="", bg="#e2e8f0", fg="#475569", font=(FONT, 9))
        self.status_right.pack(side="right", padx=12)

    def _say(self, text):
        self.status_left.config(text=text)

    # ── Profiles ────────────────────────────────────────────
    def _build_profiles(self, parent):
        outer, body, actions = self._card(parent, "Scraper profiles",
                                          "Each profile has its own Chrome, cookies and log")
        outer.pack(fill="x")
        for text, cmd, style in (("＋ Add", self.add_profile, "Small.TButton"),
                                 ("Edit", self.edit_profile, "Small.TButton"),
                                 ("Remove", self.remove_profile, "Small.TButton"),
                                 ("Install NopeCHA", self.setup_profile, "Small.TButton"),
                                 ("⟳ Refresh", lambda: self.refresh_profiles(), "Small.TButton")):
            ttk.Button(actions, text=text, command=cmd, style=style).pack(side="left", padx=(6, 0))
        cols = ("status", "connection", "port", "proxy", "nopecha")
        wrap = tk.Frame(body, bg=C["border"], padx=1, pady=1)
        wrap.pack(fill="x")
        self.tree = ttk.Treeview(wrap, columns=cols, show="tree headings", height=4,
                                 selectmode="browse")
        self.tree.heading("#0", text="PROFILE", anchor="w")
        self.tree.column("#0", width=120, stretch=False)
        for col, title, width, stretch in (("status", "STATUS", 150, False),
                                           ("connection", "CONNECTION NOW", 380, True),
                                           ("port", "CHROME PORT", 115, False),
                                           ("proxy", "STARTS ON PROXY", 180, False),
                                           ("nopecha", "CAPTCHA SOLVER", 130, False)):
            self.tree.heading(col, text=title, anchor="w")
            self.tree.column(col, width=width, stretch=stretch, anchor="w")
        for tag, fg in (("running", C["ok"]), ("paused", C["warn"]), ("idle", C["text"]),
                        ("missing", C["bad"])):
            self.tree.tag_configure(tag, foreground=fg)
        self.tree.tag_configure("odd", background=C["stripe"])
        self.tree.pack(fill="x")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._on_select_profile())
        self.tree.bind("<Double-1>", lambda e: self.edit_profile())

    def selected_profile(self) -> str:
        sel = self.tree.selection()
        return sel[0] if sel else DEFAULT_PROFILE

    def refresh_profiles(self, select=None):
        keep = select or self.selected_profile()
        self.tree.delete(*self.tree.get_children())
        rows = profile_table()
        for i, row in enumerate(rows):
            nopecha = row["nopecha"]
            solver = "✓ " + nopecha if nopecha == "installed" else "✕ " + nopecha
            tags = ("odd",) if i % 2 else ()
            if nopecha != "installed":
                tags += ("missing",)
            self.tree.insert("", "end", iid=row["name"], text=f"  {row['name']}",
                             values=("○  Idle", "", row["port"], row["start_proxy"] or "—",
                                     solver), tags=tags)
        self.tree.configure(height=max(3, min(len(rows), 7)))
        if keep not in self.tree.get_children():
            keep = DEFAULT_PROFILE
        self.tree.selection_set(keep)
        self.tree.focus(keep)
        self._update_profile_statuses()

    def _update_profile_statuses(self):
        live = {w.profile: w for w, _ in self.workers if w.running}
        for i, iid in enumerate(self.tree.get_children()):
            w = live.get(iid)
            base = [t for t in self.tree.item(iid, "tags") if t in ("odd", "missing")]
            if w:
                pill = state_style(w.state)[0]
                kind = "paused" if w.state != "running" else "running"
                self.tree.set(iid, "status", pill if w.kind == "scrape" else f"●  {w.label}")
                self.tree.item(iid, tags=tuple(base) + (kind,))
            else:
                self.tree.set(iid, "status", "○  Idle")
                self.tree.item(iid, tags=tuple(base) or ())
            self.tree.set(iid, "connection", w.connection if w else "")
        n = len([w for w, _ in self.workers if w.running and w.kind == "scrape"])
        self.stat_running.config(text=str(n))

    def _proxy_choices(self):
        lines = read_proxy_file(self.form().get("proxy_file") or DEFAULTS.proxy_file)
        hosts = []
        for line in lines:
            host = parse_proxy(line)[0]
            if host and host not in hosts:
                hosts.append(host)
        return [""] + hosts

    def _profile_dialog(self, title, name="", port=None, start_proxy="", rename=True):
        """Small modal dialog; returns (name, port, start_proxy) or None."""
        dlg = tk.Toplevel(self.root)
        dlg.title(title)
        dlg.configure(bg=C["card"])
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(False, False)
        frm = ttk.Frame(dlg, style="Card.TFrame", padding=20)
        frm.pack(fill="both")
        ttk.Label(frm, text=title, style="Title.TLabel").grid(row=0, column=0, columnspan=2,
                                                              sticky="w", pady=(0, 12))
        v_name = tk.StringVar(value=name)
        v_port = tk.StringVar(value=str(port or ""))
        v_proxy = tk.StringVar(value=start_proxy)
        ttk.Label(frm, text="Profile name", style="Field.TLabel").grid(row=1, column=0, sticky="w", pady=4)
        e_name = ttk.Entry(frm, textvariable=v_name, width=26)
        e_name.grid(row=1, column=1, sticky="w", padx=(12, 0))
        if not rename:
            e_name.state(["disabled"])
        ttk.Label(frm, text="Chrome port", style="Field.TLabel").grid(row=2, column=0, sticky="w", pady=4)
        ttk.Entry(frm, textvariable=v_port, width=10).grid(row=2, column=1, sticky="w", padx=(12, 0))
        ttk.Label(frm, text="Starts on proxy", style="Field.TLabel").grid(row=3, column=0, sticky="w", pady=4)
        ttk.Combobox(frm, textvariable=v_proxy, values=self._proxy_choices(),
                     width=28).grid(row=3, column=1, sticky="w", padx=(12, 0))
        ttk.Label(frm, text="Pick a host:port from proxies.txt — its login is taken from there. "
                            "Leave blank for no proxy unless one is set in the run settings.",
                  wraplength=380, style="Muted.TLabel").grid(row=4, column=0, columnspan=2,
                                                             sticky="w", pady=(8, 0))
        result = {}

        def ok():
            result["v"] = (v_name.get().strip(), v_port.get().strip(), v_proxy.get().strip())
            dlg.destroy()
        bar = ttk.Frame(frm, style="Card.TFrame")
        bar.grid(row=5, column=0, columnspan=2, pady=(16, 0), sticky="e")
        ttk.Button(bar, text="Save", style="Accent.TButton", command=ok).pack(side="right")
        ttk.Button(bar, text="Cancel", command=dlg.destroy).pack(side="right", padx=8)
        dlg.bind("<Return>", lambda e: ok())
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        e_name.focus_set()
        self.root.wait_window(dlg)
        return result.get("v")

    def add_profile(self):
        path = profiles.profiles_path(PROJECT_DIR)
        existing = profiles.load_profiles(path)
        n = len(existing) + 1
        while f"p{n}" in existing:
            n += 1
        got = self._profile_dialog("Add scraper profile", name=f"p{n}",
                                   port=profiles.next_free_port(existing))
        if not got:
            return
        name, port, proxy = got
        if name in existing or name == DEFAULT_PROFILE:
            messagebox.showerror("Add profile", f"A profile called {name!r} already exists.")
            return
        self._save_profile(name, port, proxy)

    def edit_profile(self):
        name = self.selected_profile()
        if name == DEFAULT_PROFILE:
            messagebox.showinfo("Edit profile", "The default scraper has no profile entry: set "
                                "its proxy and Chrome options in the run settings.")
            return
        spec = profiles.load_profiles(profiles.profiles_path(PROJECT_DIR)).get(name, {})
        got = self._profile_dialog(f"Edit profile {name}", name=name, port=spec.get("cdp_port"),
                                   start_proxy=spec.get("start_proxy", ""), rename=False)
        if got:
            self._save_profile(name, got[1], got[2])

    def _save_profile(self, name, port, proxy):
        try:
            profiles.save_profile(profiles.profiles_path(PROJECT_DIR), name, int(port), proxy)
        except (ValueError, TypeError) as e:
            messagebox.showerror("Profile", f"Not saved: {e}")
            return
        self.refresh_profiles(select=name)
        self._say(f"Profile {name} saved.")

    def remove_profile(self):
        name = self.selected_profile()
        if name == DEFAULT_PROFILE:
            messagebox.showinfo("Remove profile", "The default scraper can't be removed.")
            return
        if any(w.running and w.profile == name for w, _ in self.workers):
            messagebox.showerror("Remove profile", f"{name!r} is running — stop it first.")
            return
        if not messagebox.askyesno("Remove profile",
                                   f"Remove {name!r} from the profile list?\n\nIts browser folder "
                                   f"(NopeCHA, cookies) stays on disk, so adding the same name "
                                   f"again picks it up."):
            return
        profiles.remove_profile(profiles.profiles_path(PROJECT_DIR), name)
        self.refresh_profiles(select=DEFAULT_PROFILE)
        self._say(f"Profile {name} removed (its browser folder was kept).")

    def setup_profile(self):
        name = self.selected_profile()
        if any(w.running and w.profile == name for w, _ in self.workers):
            messagebox.showerror("Install NopeCHA", f"{name!r} is running — stop it first.")
            return
        args = ([] if name == DEFAULT_PROFILE else ["--scraper-profile", name]) + ["--setup-profile"]
        self._launch(Worker(f"setup {name}", name, args, kind="setup",
                            user_data_dir=profile_user_data_dir(name)))
        messagebox.showinfo("Install NopeCHA", f"A Chrome window opens for {name!r} on the NopeCHA "
                            "page. Click 'Add to Chrome'; the Activity panel says when it's done.")

    # ── Run settings ────────────────────────────────────────
    def _var(self, key, kind="str"):
        v = tk.BooleanVar() if kind == "bool" else tk.StringVar()
        self.vars[key] = v
        return v

    def _page(self, title):
        page = ttk.Frame(self.settings_nb, style="Card.TFrame", padding=(14, 12, 14, 8))
        page.columnconfigure(1, weight=1)
        self.settings_nb.add(page, text=f"  {title}  ")
        return page

    def _field(self, page, row, label, key, hint="", browse=None, width=None):
        ttk.Label(page, text=label, style="Field.TLabel").grid(row=row, column=0, sticky="w",
                                                               pady=(6, 0), padx=(0, 12))
        cell = ttk.Frame(page, style="Card.TFrame")
        cell.grid(row=row, column=1, sticky="ew", pady=(6, 0))
        e = ttk.Entry(cell, textvariable=self._var(key), width=width or 10)
        e.pack(side="left", fill="x" if not width else None, expand=not width)
        if browse:
            ttk.Button(cell, text="Browse…", style="Small.TButton", command=browse).pack(
                side="left", padx=(6, 0))
        if hint:
            ttk.Label(page, text=hint, style="Muted.TLabel").grid(row=row + 1, column=1, sticky="w")
        return e

    def _check(self, page, row, text, key, hint=""):
        box = ttk.Frame(page, style="Card.TFrame")
        box.grid(row=row, column=0, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Checkbutton(box, text=text, variable=self._var(key, "bool")).pack(side="left")
        if hint:
            ttk.Label(box, text=f"  {hint}", style="Muted.TLabel").pack(side="left")

    def _build_settings(self, box):
        top = ttk.Frame(box, style="Card.TFrame")
        top.pack(fill="x")
        ttk.Label(top, text="Profile", style="Muted.TLabel").pack(side="left")
        self.profile_chip = tk.Label(top, text="default", bg=C["accent_soft"], fg=C["accent_dark"],
                                     font=(FONT, 10, "bold"), padx=10, pady=2)
        self.profile_chip.pack(side="left", padx=(8, 16))
        ttk.Label(top, text="Site", style="Muted.TLabel").pack(side="left")
        self.site_box = ttk.Combobox(top, state="readonly", width=30,
                                     values=[f"{label} ({code})" for code, label in SOURCES])
        self.site_box.pack(side="left", padx=(8, 0))
        self._var("source")

        self.settings_nb = ttk.Notebook(box)
        self.settings_nb.pack(fill="both", expand=True, pady=(12, 0))

        p = self._page("Rows & files")
        self._field(p, 0, "Input CSV", "input_csv", browse=lambda: self._browse("input_csv", open_=True))
        self._field(p, 2, "Results CSV", "output_csv", "Blank = results.csv in the project folder",
                    browse=lambda: self._browse("output_csv", open_=False))
        ttk.Label(p, text="Rows", style="Field.TLabel").grid(row=4, column=0, sticky="w", pady=(10, 0))
        rows = ttk.Frame(p, style="Card.TFrame")
        rows.grid(row=4, column=1, sticky="w", pady=(10, 0))
        ttk.Label(rows, text="from", style="Muted.TLabel").pack(side="left")
        ttk.Entry(rows, textvariable=self._var("start"), width=8).pack(side="left", padx=(6, 10))
        ttk.Label(rows, text="to", style="Muted.TLabel").pack(side="left")
        ttk.Entry(rows, textvariable=self._var("end"), width=8).pack(side="left", padx=6)
        ttk.Label(p, text="Blank = every row. Two scrapers must not share rows.",
                  style="Muted.TLabel").grid(row=5, column=1, sticky="w")
        self._check(p, 6, "Resume", "resume", "skip rows already in the results")
        self._check(p, 7, "Retry failed rows", "retry_failed")

        p = self._page("Connection")
        self._field(p, 0, "Proxy", "proxy", "Blank = the profile's starting proxy")
        self._field(p, 2, "Proxy list", "proxy_file", "Blank = proxies.txt (used for switching)",
                    browse=lambda: self._browse("proxy_file", open_=True))
        self._field(p, 4, "Proxy login", "proxy_auth", "user:pass — only if not inside the proxy")
        self._check(p, 6, "Use my own IP", "direct", "no proxies, no switching")
        self._check(p, 7, "Save proxy bandwidth", "save_bandwidth", "skip images and fonts")
        self._check(p, 8, "Skip VPN check", "skip_vpn_check")
        self._check(p, 9, "Require VPN", "require_vpn", "refuse to start without it")

        p = self._page("Speed")
        ttk.Label(p, text="Pause between rows", style="Field.TLabel").grid(
            row=0, column=0, sticky="w", pady=(6, 0), padx=(0, 12))
        pace = ttk.Frame(p, style="Card.TFrame")
        pace.grid(row=0, column=1, sticky="w", pady=(6, 0))
        ttk.Entry(pace, textvariable=self._var("delay_min"), width=7).pack(side="left")
        ttk.Label(pace, text="to", style="Muted.TLabel").pack(side="left", padx=8)
        ttk.Entry(pace, textvariable=self._var("delay_max"), width=7).pack(side="left")
        ttk.Label(pace, text="seconds", style="Muted.TLabel").pack(side="left", padx=8)
        ttk.Label(p, text="A random pause in this range (default 3 to 7)",
                  style="Muted.TLabel").grid(row=1, column=1, sticky="w")
        self._field(p, 4, "Reading pauses ×", "dwell_scale",
                    "1.0 = 12-18s on results, 9-15s on profiles. Lower is faster.", width=8)
        self._field(p, 6, "CAPTCHA timeout", "captcha_timeout", "Seconds; blank = wait for you",
                    width=8)
        self._check(p, 8, "Search from the current page", "page_reuse", "one page load fewer per row")

        p = self._page("Advanced")
        self.adv = p
        self._field(p, 0, "Chrome path", "chrome_path", "Blank = found automatically")
        self._field(p, 2, "Chrome port", "cdp_port", "Blank = the profile's port", width=8)
        self._field(p, 4, "Chrome profile", "chrome_profile_dir", "Default scraper only, e.g. Profile 11")
        self._field(p, 6, "Browser data", "user_data_dir", "Default scraper only")
        self._check(p, 8, "Check NopeCHA at start", "solver_check")
        self.adv_open = tk.BooleanVar(value=False)

        go = ttk.Frame(box, style="Card.TFrame")
        go.pack(fill="x", pady=(14, 0))
        self.start_btn = ttk.Button(go, text="▶   Start scraper", style="Accent.TButton",
                                    command=self.start_scraper)
        self.start_btn.pack(fill="x")
        self.hint = ttk.Label(go, text="", style="Muted.TLabel", anchor="center")
        self.hint.pack(fill="x", pady=(6, 0))

    def _toggle_advanced(self):
        self.settings_nb.select(self.adv if self.adv_open.get() else 0)

    def _browse(self, key, open_=True):
        types = [("CSV files", "*.csv"), ("Text files", "*.txt"), ("All files", "*.*")]
        path = (filedialog.askopenfilename(filetypes=types) if open_
                else filedialog.asksaveasfilename(defaultextension=".csv", filetypes=types))
        if path:
            self.vars[key].set(path)

    def form(self) -> dict:
        out = {}
        for key, default in FORM_DEFAULTS.items():
            if key == "source":
                continue
            v = self.vars.get(key)
            out[key] = (bool(v.get()) if isinstance(default, bool) else v.get().strip()) if v else default
        label = self.site_box.get()
        out["source"] = next((code for code, name in SOURCES if label.endswith(f"({code})")), "tps")
        return out

    def set_form(self, values: dict):
        f = {**FORM_DEFAULTS, **(values or {})}
        for key, v in self.vars.items():
            if key == "source":
                continue
            v.set(f.get(key, FORM_DEFAULTS.get(key)))
        code = f.get("source") or "tps"
        self.site_box.set(next(f"{name} ({c})" for c, name in SOURCES if c == code))

    def _on_select_profile(self):
        name = self.selected_profile()
        saved = (self.prefs.get("profiles") or {}).get(name) or self.prefs.get("last_form") or {}
        self.set_form(saved)
        self.profile_chip.config(text=name)
        self.start_btn.config(text=f"▶   Start scraper  ·  {name}")
        self.hint.config(text="")

    # ── Tools ───────────────────────────────────────────────
    def _results_paths(self):
        out = self.form().get("output_csv") or DEFAULTS.output_csv
        return out, os.path.splitext(out)[0] + ".xlsx"

    def export_xlsx(self):
        f = self.form()
        args = ["--export-xlsx"]
        if f.get("input_csv"):
            args += ["--input", f["input_csv"]]
        if f.get("output_csv"):
            args += ["--output", f["output_csv"]]
        self._launch(Worker("export results.xlsx", None, args, kind="tool"))
        self._say("Exporting results.xlsx…")

    def open_results(self):
        xlsx = self._results_paths()[1]
        if os.path.exists(xlsx):
            self._open_path(xlsx)
        else:
            messagebox.showinfo("Results", f"{xlsx} doesn't exist yet — press Export to Excel first.")

    def _open_path(self, path):
        try:
            os.startfile(path)  # noqa: S606 (Windows, intended)
        except Exception as e:
            messagebox.showerror("Open", f"Could not open {path}:\n{e}")

    def check_proxies(self):
        script = os.path.join(PROJECT_DIR, "tools", "proxy_check.py")
        python = worker_command()[0]
        self._launch(Worker("check proxies", None, ["-u", script, "--include-direct"],
                            kind="tool", cmd=[python]))

    def set_baseline(self):
        if not messagebox.askokcancel("VPN baseline", "Turn your VPN OFF, then press OK.\n\nYour "
                                      "real public IP is saved so later runs can confirm the VPN "
                                      "is on."):
            return

        def work():
            ip = vpn.get_public_ip()
            if ip:
                vpn.write_baseline(DEFAULTS.vpn_baseline_file, ip)
            self.root.after(0, lambda: (messagebox.showinfo("VPN baseline", f"Saved: {ip}") if ip
                                        else messagebox.showerror("VPN baseline",
                                                                  "Could not reach the internet.")))
        threading.Thread(target=work, daemon=True).start()

    # ── Starting scrapers ───────────────────────────────────
    def _running_specs(self):
        return [{"profile": w.profile, **w.form} for w, _ in self.workers
                if w.running and w.kind == "scrape"]

    def start_scraper(self):
        profile = self.selected_profile()
        form = self.form()
        busy = [w for w, _ in self.workers if w.running and w.profile == profile and w.kind != "scrape"]
        errors = validate_form(form, profile, self._running_specs())
        if busy:
            errors.append(f"{profile!r} is busy with '{busy[0].label}'.")
        if errors:
            messagebox.showerror("Can't start", "\n\n".join(errors))
            return
        self._remember(profile, form)
        if form["skip_vpn_check"]:
            self._start_now(profile, form)
            return
        self.hint.config(text="Checking the VPN…")
        threading.Thread(target=self._vpn_then_start, args=(profile, form), daemon=True).start()

    def _vpn_then_start(self, profile, form):
        status = vpn.evaluate_vpn(vpn.get_public_ip(), vpn.read_baseline(DEFAULTS.vpn_baseline_file))
        self.root.after(0, lambda: self._after_vpn(profile, form, status))

    def _after_vpn(self, profile, form, status):
        self.hint.config(text="")
        text = {vpn.VPN_ON: "VPN is on (your IP differs from the baseline).",
                vpn.VPN_OFF: "VPN looks OFF — your IP matches the baseline.",
                vpn.VPN_NO_BASELINE: "No VPN baseline recorded (VPN baseline… in the toolbar).",
                }.get(status, "Could not reach the internet to check the VPN.")
        if status != vpn.VPN_ON:
            if form["require_vpn"]:
                messagebox.showerror("VPN check", text + "\n\n'Require VPN' is on, so the scraper "
                                     "was not started.")
                return
            if not messagebox.askyesno("VPN check", text + "\n\nStart anyway?"):
                return
        self._start_now(profile, form)

    def _start_now(self, profile, form):
        safe = profile.replace(os.sep, "_")
        control = os.path.join(_CONTROL_DIR, f"{safe}_{int(time.time())}.ctl")
        rows = f"rows {form['start'] or '1'}-{form['end'] or 'end'}"
        site = dict(SOURCES).get(form["source"], form["source"])
        w = Worker(f"{profile}: {site} {rows}", profile, build_cli_args(form, profile, control),
                   kind="scrape", user_data_dir=profile_user_data_dir(profile), form=form)
        self._launch(w, control)
        self._say(f"Started {profile} on {site}, {rows}.")

    # ── Activity (one tab per scraper) ──────────────────────
    def _build_workers(self, parent, actions):
        ttk.Button(actions, text="Close finished", style="Small.TButton",
                   command=self.close_finished).pack(side="left")
        self.nb = ttk.Notebook(parent)
        self.nb.pack(fill="both", expand=True)
        self.empty = ttk.Frame(self.nb, style="Card.TFrame")
        inner = ttk.Frame(self.empty, style="Card.TFrame")
        inner.place(relx=0.5, rely=0.45, anchor="center")
        tk.Label(inner, text="▶", bg=C["accent_soft"], fg=C["accent"], font=(FONT, 20),
                 width=3).pack(pady=(0, 12))
        ttk.Label(inner, text="No scrapers running", style="Big.TLabel").pack()
        ttk.Label(inner, text="Pick a profile, check the run settings, then press Start.\n"
                              "Start more profiles on different rows to run them side by side.",
                  style="Muted.TLabel", justify="center").pack(pady=(4, 0))
        self.nb.add(self.empty, text="  Overview  ")

    def _launch(self, worker, control=""):
        try:
            worker.start(control)
        except Exception as e:
            messagebox.showerror("Start", f"Could not start {worker.label}:\n{e}")
            return
        if str(self.empty) in self.nb.tabs():
            self.nb.forget(self.empty)
        tab = ttk.Frame(self.nb, style="Card.TFrame", padding=(4, 10, 4, 4))
        top = ttk.Frame(tab, style="Card.TFrame")
        top.pack(fill="x")
        pill_text, fg, bg = state_style("not started")
        status = tk.Label(top, text=pill_text, bg=bg, fg=fg, font=(FONT, 9, "bold"), padx=10, pady=3)
        status.pack(side="left")
        ttk.Label(top, text=f"  {worker.label}", style="Big.TLabel").pack(side="left")
        widgets = {"tab": tab, "status": status, "state": None, "buttons": {},
                   "stats": new_run_stats()}
        buttons = ((("Open log", lambda w=worker: self._open_log(w), "Small.TButton"),
                    ("Force stop", lambda w=worker: self._force(w), "Danger.TButton"),
                    ("Stop after this row", worker.stop, "Small.TButton"),
                    ("Pause", lambda w=worker: self._toggle_pause(w), "Small.TButton"))
                   if worker.kind == "scrape" else
                   (("Force stop", lambda w=worker: self._force(w), "Danger.TButton"),))
        for text, fn, style in buttons:
            b = ttk.Button(top, text=text, command=fn, style=style)
            b.pack(side="right", padx=(6, 0))
            widgets["buttons"][text] = b

        conn = tk.Label(tab, text="⇄  Connection: waiting for the scraper…", anchor="w",
                        bg=C["stripe"], fg=C["muted"], font=(FONT, 10, "bold"), padx=10, pady=6)
        if worker.kind == "scrape":
            conn.pack(fill="x", pady=(10, 0))
            prog = ttk.Frame(tab, style="Card.TFrame")
            prog.pack(fill="x", pady=(10, 0))
            bar = ttk.Progressbar(prog, mode="determinate", maximum=1, value=0)
            bar.pack(side="left", fill="x", expand=True)
            counts = ttk.Label(prog, text="", style="Muted.TLabel")
            counts.pack(side="right", padx=(12, 0))
            widgets["progress"], widgets["counts"] = bar, counts
            self._show_stats(widgets)
        widgets["conn"] = conn

        logbox = tk.Frame(tab, bg=C["log_bg"])
        logbox.pack(fill="both", expand=True, pady=(10, 0))
        text = tk.Text(logbox, wrap="word", font=(MONO, 9), bg=C["log_bg"], fg=C["log_fg"],
                       insertbackground=C["log_fg"], relief="flat", borderwidth=0,
                       padx=10, pady=8, height=10, selectbackground="#334155")
        sb = ttk.Scrollbar(logbox, orient="vertical", command=text.yview,
                           style="Log.Vertical.TScrollbar")
        text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)
        for tag, color in (("error", "#f87171"), ("warn", "#fbbf24"), ("ok", "#4ade80"),
                           ("conn", "#60a5fa"), ("cmd", "#64748b")):
            text.tag_configure(tag, foreground=color)
        text.configure(state="disabled")
        widgets["text"] = text
        self.nb.add(tab, text=f"  {worker.label}  ")
        self.nb.select(tab)
        self.workers.append((worker, widgets))
        cmd_shown = " ".join(a if " " not in a else f'"{a}"' for a in worker.args)
        self._append(widgets, f"> {cmd_shown}")
        self._update_profile_statuses()

    def _show_stats(self, wd):
        st = wd["stats"]
        if "progress" not in wd:
            return
        total = st["total"]
        wd["progress"].configure(maximum=max(total, 1), value=min(st["row"], max(total, 1)))
        where = f"Row {st['row']} of {total}" if total else "Waiting for the first row"
        wd["counts"].config(text=f"{where}     ✓ {st['found']} found     – {st['not_found']} "
                                 f"not found     ✕ {st['failed']} failed")

    def _toggle_pause(self, w):
        btn = dict((id(x), wd) for x, wd in self.workers)[id(w)]["buttons"]["Pause"]
        if w.state == "paused":
            w.resume()
            btn.config(text="Pause")
        else:
            w.pause()
            btn.config(text="Resume")

    def _force(self, w):
        if messagebox.askyesno("Force stop", f"Stop '{w.label}' right now and close its Chrome?\n\n"
                               "Rows already finished are saved; the current row is not."):
            w.force_stop()

    def _open_log(self, w):
        name = f"scraper_{w.profile}.log" if w.profile not in (None, DEFAULT_PROFILE) else "scraper.log"
        path = os.path.join(PROJECT_DIR, name)
        if os.path.exists(path):
            self._open_path(path)

    def _append(self, widgets, *lines):
        t = widgets["text"]
        at_end = t.yview()[1] >= 0.999
        t.configure(state="normal")
        for line in lines:
            t.insert("end", line + "\n", log_tag(line))
        extra = int(t.index("end-1c").split(".")[0]) - _MAX_LOG_LINES
        if extra > 0:
            t.delete("1.0", f"{extra}.0")
        if at_end:
            t.see("end")
        t.configure(state="disabled")

    def close_finished(self):
        keep = []
        for w, wd in self.workers:
            if w.running:
                keep.append((w, wd))
            else:
                self.nb.forget(wd["tab"])
                w.cleanup()
        self.workers = keep
        if not self.workers:
            self.nb.add(self.empty, text="  Overview  ")

    def _refresh_counts(self):
        out = self.form().get("output_csv") or DEFAULTS.output_csv
        got = results_summary(out)
        self.stat_results.config(text=str(got.get("total", "–")))
        self.stat_found.config(text=str(got.get("found", "–")))
        self.status_right.config(text=f"{os.path.basename(out)}  ·  {got.get('total', 0)} rows saved"
                                 if got else f"{os.path.basename(out)} not created yet")

    def _tick(self):
        changed = False
        for w, wd in self.workers:
            lines = w.new_lines()
            if lines:
                self._append(wd, *lines)
                moved = False
                for line in lines:
                    moved |= update_run_stats(wd["stats"], line)
                    conn = connection_from_line(line)
                    if conn:
                        w.connection = conn
                        trying = conn.startswith("Trying")
                        wd["conn"].config(text=f"⇄  Connection: {conn}",
                                          fg=C["warn"] if trying else C["ok"],
                                          bg=C["warn_soft"] if trying else C["ok_soft"])
                        changed = True
                if moved:
                    self._show_stats(wd)
            state = w.state
            if wd["state"] != state:
                wd["state"] = state
                text, fg, bg = state_style(state)
                wd["status"].config(text=text, fg=fg, bg=bg)
                changed = True
                if not w.running:
                    for b in wd["buttons"].values():
                        b.state(["disabled"])
                    self.nb.tab(wd["tab"], text=f"  {w.label}  ·  {state}  ")
                    self._say(f"{w.label}: {state}.")
                    if w.kind == "setup":
                        self.refresh_profiles()
                    self._refresh_counts()
        if changed:
            self._update_profile_statuses()
        self._ticks += 1
        if self._ticks % 25 == 0:                 # every ~5 s
            self._refresh_counts()
        self.root.after(200, self._tick)

    # ── Preferences & closing ───────────────────────────────
    def _load_prefs(self) -> dict:
        try:
            with open(_PREFS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        if "profiles" not in data and data:          # old single-scraper GUI prefs
            old = data
            data = {"last_form": {
                "input_csv": old.get("input_csv", ""), "start": old.get("start", ""),
                "end": old.get("end", ""), "proxy": old.get("proxy", ""),
                "resume": old.get("resume", True), "retry_failed": old.get("retry_failed", False),
                "skip_vpn_check": old.get("skip_vpn_check", True)}}
        return data

    def _remember(self, profile, form):
        self.prefs.setdefault("profiles", {})[profile] = form
        self.prefs["last_profile"] = profile
        self.prefs["last_form"] = form
        try:
            with open(_PREFS_FILE, "w", encoding="utf-8") as f:
                json.dump(self.prefs, f, indent=2)
        except OSError:
            pass

    def _on_close(self):
        live = [w for w, _ in self.workers if w.running]
        if live:
            if not messagebox.askyesno("Scrapers running",
                                       f"{len(live)} scraper(s) still running. Stop them all and "
                                       "close?\n\nFinished rows are saved."):
                return
            for w in live:
                w.force_stop()
        for w, _ in self.workers:
            w.cleanup()
        self.root.destroy()


def main():
    logging.getLogger().addHandler(logging.NullHandler())
    try:                                   # crisp text on scaled (125%/150%) displays
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    apply_theme(root)
    root._themed = True
    ScraperGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
