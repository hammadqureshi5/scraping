"""GUI logic that doesn't need a window: the command each scraper is started
with, the checks before starting, pause/stop via the control file, and the
profile Add / Edit / Remove helpers."""

import asyncio
import json
import os
import sys

import pytest

from web_crawler import gui, profiles
from web_crawler.cli import FileRunControl, parse_args
from web_crawler.config import load_settings

FULL = {
    "source": "fps", "input_csv": "in.csv", "output_csv": "out.csv",
    "start": "10", "end": "40", "proxy": "user:pw@1.2.3.4:80", "proxy_auth": "u:p",
    "proxy_file": "px.txt", "delay_min": "8", "delay_max": "12", "dwell_scale": "0.7",
    "captcha_timeout": "120", "skip_vpn_check": True, "require_vpn": True,
    "resume": False, "retry_failed": True, "page_reuse": False, "save_bandwidth": False, "solver_check": False,
    "chrome_path": r"C:\Chrome\chrome.exe", "cdp_port": "9400",
    "chrome_profile_dir": "Profile 7", "user_data_dir": r"C:\data",
}


# ── build_cli_args ──────────────────────────────────────────

def test_minimal_default_run():
    assert gui.build_cli_args({}) == ["--source", "tps", "--skip-vpn-check"]


def test_every_option_reaches_the_cli_parser():
    args = gui.build_cli_args(FULL, gui.DEFAULT_PROFILE, "c.ctl")
    ns = parse_args(args)
    assert (ns.source, ns.input, ns.output, ns.start, ns.end) == ("fps", "in.csv", "out.csv", 10, 40)
    assert (ns.proxy, ns.proxy_auth, ns.proxy_file) == ("user:pw@1.2.3.4:80", "u:p", "px.txt")
    assert (ns.delay_min, ns.delay_max, ns.dwell_scale, ns.captcha_timeout) == (8.0, 12.0, 0.7, 120)
    assert ns.skip_vpn_check and ns.require_vpn and ns.no_resume and ns.retry_failed
    assert ns.no_page_reuse and ns.skip_solver_check and ns.load_images
    assert (ns.chrome_path, ns.cdp_port, ns.profile, ns.user_data_dir) == \
        (r"C:\Chrome\chrome.exe", 9400, "Profile 7", r"C:\data")
    assert ns.control_file == "c.ctl"


def test_scraper_profile_is_passed_and_default_only_fields_are_not():
    args = gui.build_cli_args(FULL, "p2")
    assert args[:2] == ["--scraper-profile", "p2"]
    assert "--profile" not in args and "--user-data-dir" not in args
    assert load_settings(parse_args(args)).scraper_profile == "p2"


def test_ticked_defaults_add_no_flags():
    args = gui.build_cli_args({"resume": True, "page_reuse": True, "save_bandwidth": True,
                               "solver_check": True})
    for flag in ("--no-resume", "--no-page-reuse", "--skip-solver-check", "--retry-failed"):
        assert flag not in args


def test_vpn_check_is_always_skipped_in_the_worker():
    # The GUI checks the VPN itself; the CLI's check would wait for Enter.
    assert "--skip-vpn-check" in gui.build_cli_args({"skip_vpn_check": False})


# ── ranges_overlap ──────────────────────────────────────────

@pytest.mark.parametrize("a,b,expected", [
    ((10, 40), (41, 80), False),
    ((10, 40), (40, 80), True),
    ((None, None), (5, 6), True),
    ((None, 9), (10, None), False),
    ((50, None), (10, 60), True),
])
def test_ranges_overlap(a, b, expected):
    assert gui.ranges_overlap(*a, *b) is expected


# ── validate_form ───────────────────────────────────────────

@pytest.fixture
def input_csv(tmp_path):
    p = tmp_path / "input.csv"
    p.write_text("Name\nA\n", encoding="utf-8")
    return str(p)


def test_good_form_passes(input_csv):
    assert gui.validate_form({"input_csv": input_csv, "start": "1", "end": "5"}, "p1", []) == []


@pytest.mark.parametrize("bad,needle", [
    ({"start": "x"}, "Start row must be a number"),
    ({"start": "9", "end": "3"}, "Start row is after End row"),
    ({"delay_min": "9", "delay_max": "3"}, "Pause min is larger"),
    ({"dwell_scale": "-1"}, "Reading-pause scale must be at least 0"),
    ({"cdp_port": "80"}, "Chrome port must be at least 1024"),
])
def test_bad_values_are_explained(input_csv, bad, needle):
    errors = gui.validate_form({"input_csv": input_csv, **bad}, "p1", [])
    assert any(needle in e for e in errors)


def test_missing_input_file(tmp_path):
    errors = gui.validate_form({"input_csv": str(tmp_path / "nope.csv")}, "p1", [])
    assert any("Input file not found" in e for e in errors)


def test_same_profile_twice_is_refused(input_csv):
    running = [{"profile": "p1", "input_csv": input_csv, "start": "100", "end": "120"}]
    errors = gui.validate_form({"input_csv": input_csv, "start": "1", "end": "5"}, "p1", running)
    assert any("already running" in e for e in errors)


def test_overlapping_rows_are_refused(input_csv):
    running = [{"profile": "p1", "input_csv": input_csv, "start": "10", "end": "40"}]
    errors = gui.validate_form({"input_csv": input_csv, "start": "30", "end": "60"}, "p2", running)
    assert any("Rows overlap with 'p1'" in e for e in errors)


def test_separate_rows_are_fine(input_csv):
    running = [{"profile": "p1", "input_csv": input_csv, "start": "10", "end": "40"}]
    assert gui.validate_form({"input_csv": input_csv, "start": "41", "end": "60"}, "p2", running) == []


def test_same_rows_into_a_different_results_file_are_fine(input_csv, tmp_path):
    running = [{"profile": "p1", "input_csv": input_csv, "start": "10", "end": "40"}]
    form = {"input_csv": input_csv, "start": "10", "end": "40", "output_csv": str(tmp_path / "b.csv")}
    assert gui.validate_form(form, "p2", running) == []


# ── worker command ──────────────────────────────────────────

def test_worker_command_from_source():
    cmd = gui.worker_command()
    assert cmd[-3:] == ["-u", "-m", "web_crawler"]


def test_worker_command_when_packaged(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\app\TPS-Scraper.exe")
    assert gui.worker_command() == [r"C:\app\TPS-Scraper.exe", "--cli"]


# ── pause / stop through the control file ───────────────────

def test_control_file_words(tmp_path):
    path = tmp_path / "c.ctl"
    ctl = FileRunControl(str(path))
    assert not ctl.stopped and not ctl.paused          # missing file = run
    path.write_text("pause", encoding="utf-8")
    assert ctl.paused and not ctl.stopped
    path.write_text("stop\n", encoding="utf-8")
    assert ctl.stopped


def test_wait_while_paused_returns_on_resume(tmp_path):
    path = tmp_path / "c.ctl"
    path.write_text("pause", encoding="utf-8")
    ctl = FileRunControl(str(path))

    async def scenario():
        async def resume_later():
            await asyncio.sleep(0.3)
            path.write_text("run", encoding="utf-8")
        await asyncio.wait_for(asyncio.gather(ctl.wait_while_paused(), resume_later()), 5)
    asyncio.run(scenario())


def test_wait_while_paused_returns_on_stop(tmp_path):
    path = tmp_path / "c.ctl"
    path.write_text("pause", encoding="utf-8")
    ctl = FileRunControl(str(path))

    async def scenario():
        async def stop_later():
            await asyncio.sleep(0.3)
            path.write_text("stop", encoding="utf-8")
        await asyncio.wait_for(asyncio.gather(ctl.wait_while_paused(), stop_later()), 5)
    asyncio.run(scenario())
    assert ctl.stopped


def test_cli_accepts_the_control_file_flag():
    assert parse_args(["--control-file", "x.ctl"]).control_file == "x.ctl"


# ── profile Add / Edit / Remove ─────────────────────────────

def _profiles_file(tmp_path, data):
    p = tmp_path / "profiles.json"
    p.write_text(json.dumps({"_help": "keep me", "profiles": data}), encoding="utf-8")
    return str(p)


def test_save_profile_adds_and_strips_the_password(tmp_path):
    path = _profiles_file(tmp_path, {"p1": {"cdp_port": 9231}})
    profiles.save_profile(path, "p4", 9234, "user:secret@23.26.71.145:5628")
    data = json.loads(open(path, encoding="utf-8").read())
    assert data["profiles"]["p4"] == {"cdp_port": 9234, "start_proxy": "23.26.71.145:5628"}
    assert data["_help"] == "keep me"


def test_save_profile_refuses_a_port_clash(tmp_path):
    path = _profiles_file(tmp_path, {"p1": {"cdp_port": 9231}})
    with pytest.raises(ValueError, match="share port 9231"):
        profiles.save_profile(path, "p2", 9231)
    assert "p2" not in json.loads(open(path, encoding="utf-8").read())["profiles"]


def test_edit_clears_the_start_proxy(tmp_path):
    path = _profiles_file(tmp_path, {"p1": {"cdp_port": 9231, "start_proxy": "1.2.3.4:80"}})
    profiles.save_profile(path, "p1", 9231, "")
    assert "start_proxy" not in json.loads(open(path, encoding="utf-8").read())["profiles"]["p1"]


def test_remove_profile_keeps_the_others(tmp_path):
    path = _profiles_file(tmp_path, {"p1": {"cdp_port": 9231}, "p2": {"cdp_port": 9232}})
    profiles.remove_profile(path, "p1")
    assert list(json.loads(open(path, encoding="utf-8").read())["profiles"]) == ["p2"]


def test_profile_table_lists_default_first():
    rows = gui.profile_table()
    assert rows[0]["name"] == gui.DEFAULT_PROFILE
    assert all(r["nopecha"] in ("installed", "disabled", "not installed") for r in rows)
    assert all(os.path.isabs(r["dir"]) for r in rows)


# ---- display helpers of the redesigned window -------------------------------

def test_run_stats_follow_the_cli_log_wording():
    st = gui.new_run_stats()
    lines = [
        "2026-12-11 22:16:43 [p2] [INFO] [ROW 1/30] (Input CSV Row #152) Brian Cook | x",
        "2026-12-11 22:16:44 [p2] [INFO] [ROW 1] SUCCESS - Brian Cook",
        "2026-12-11 22:16:45 [p2] [INFO] [ROW 2/30] (Input CSV Row #153) Matt Silva | x",
        "2026-12-11 22:16:45 [p2] [INFO] [ROW 2] LOW_CONFIDENCE - M Silva",
        "2026-12-11 22:16:46 [p2] [INFO] [ROW 3/30] (Input CSV Row #154) Ada | x",
        "2026-12-11 22:16:46 [p2] [INFO] [ROW 3] No results on the site — recording NOT_FOUND",
        "2026-12-11 22:16:47 [p2] [INFO] [ROW 4/30] (Input CSV Row #155) Bo | x",
        "2026-12-11 22:16:47 [p2] [ERROR] [ROW 4] FAILED after 3 attempts — skipping",
        "2026-12-11 22:16:47 [p2] [INFO] [SEARCH] Reading the results page for 9.1s",
    ]
    changed = [gui.update_run_stats(st, l) for l in lines]
    assert st == {"row": 4, "total": 30, "found": 2, "not_found": 1, "failed": 1}
    assert changed[-1] is False


def test_state_pills():
    assert gui.state_style("running")[0].endswith("Running")
    assert gui.state_style("paused")[0].endswith("Paused")
    assert "code 1" in gui.state_style("ended (code 1)")[0]


def test_log_line_colours():
    assert gui.log_tag("x [ERROR] boom") == "error"
    assert gui.log_tag("x [WARNING] hmm") == "warn"
    assert gui.log_tag("x [INFO] [ROW 2] SUCCESS - A") == "ok"
    assert gui.log_tag("x [INFO] [CONNECTION] Using IP 1.2.3.4 — proxy a:1") == "conn"
    assert gui.log_tag("> --scraper-profile p1") == "cmd"
    assert gui.log_tag("x [INFO] plain") == ""


def test_results_summary(tmp_path):
    p = tmp_path / "results.csv"
    p.write_text("Input Row #,Status\n1,SUCCESS\n2,NOT_FOUND\n3,LOW_CONFIDENCE\n4,FAILED\n",
                 encoding="utf-8")
    assert gui.results_summary(str(p)) == {"total": 4, "found": 2}
    assert gui.results_summary(str(tmp_path / "missing.csv")) == {}
