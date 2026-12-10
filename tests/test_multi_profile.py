"""Several scrapers at once: scraper profiles, whole-path Chrome matching, and a
results.csv that several processes can write without losing rows."""

import csv
import json
import multiprocessing
import os

import pytest

from web_crawler import config, profiles
from web_crawler.chrome import _pids_using_user_data_dir
from web_crawler.records import OUTPUT_FIELDNAMES

LINES = ["user:pw@23.26.71.145:5628", "user:pw@104.239.107.47:5699"]


def _write_profiles(tmp_path, data):
    (tmp_path / "profiles.json").write_text(json.dumps({"profiles": data}), encoding="utf-8")


# ── profiles.py ─────────────────────────────────────────────

def test_resolve_gives_own_dir_port_log(tmp_path):
    prof = profiles.resolve_profile("p1", {"p1": {"cdp_port": 9231}}, str(tmp_path))
    assert prof["user_data_dir"] == os.path.join(str(tmp_path), ".chrome-profiles", "p1")
    assert prof["cdp_port"] == 9231
    assert prof["log_file"] == os.path.join(str(tmp_path), "scraper_p1.log")


def test_unknown_profile_is_an_error(tmp_path):
    with pytest.raises(ValueError, match="unknown scraper profile 'p9'"):
        profiles.resolve_profile("p9", {"p1": {"cdp_port": 9231}}, str(tmp_path))


@pytest.mark.parametrize("bad", ["../x", "p 1", "", "a" * 40])
def test_bad_names_are_refused(tmp_path, bad):
    with pytest.raises(ValueError):
        profiles.resolve_profile(bad, {bad: {"cdp_port": 9231}}, str(tmp_path))


def test_validation_catches_shared_and_reserved_ports():
    problems = profiles.validate_profiles({"a": {"cdp_port": 9231}, "b": {"cdp_port": 9231},
                                           "c": {"cdp_port": 9222}, "d": {"cdp_port": "x"}})
    text = " ".join(problems)
    assert "share port 9231" in text and "default scraper's port" in text and "'d'" in text


def test_ensure_adds_a_new_profile_with_the_next_free_port(tmp_path):
    path = str(tmp_path / "profiles.json")
    _write_profiles(tmp_path, {"p1": {"cdp_port": 9231}, "p2": {"cdp_port": 9232}})
    data, created = profiles.ensure_profile("p4", path)
    assert created and data["p4"]["cdp_port"] == 9233
    data, created = profiles.ensure_profile("p4", path)
    assert not created
    assert json.loads(open(path, encoding="utf-8").read())["profiles"]["p4"]["cdp_port"] == 9233


def test_proxy_line_brings_the_credentials_from_proxies_txt():
    assert profiles.proxy_line_for("104.239.107.47:5699", LINES) == LINES[1]
    assert profiles.proxy_line_for("1.2.3.4:80", LINES) == "1.2.3.4:80"


def test_the_shipped_profiles_file_is_valid():
    shipped = profiles.load_profiles(profiles.profiles_path(config.PROJECT_DIR))
    assert {"p1", "p2", "p3"} <= set(shipped)
    assert profiles.validate_profiles(shipped) == []
    for spec in shipped.values():          # no passwords in the profiles file
        assert "@" not in spec.get("start_proxy", "")


# ── load_settings with a profile ────────────────────────────

@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROJECT_DIR", str(tmp_path))
    _write_profiles(tmp_path, {"p1": {"cdp_port": 9231, "start_proxy": "104.239.107.47:5699"},
                               "p2": {"cdp_port": 9232}})
    (tmp_path / "proxies.txt").write_text("\n".join(LINES), encoding="utf-8")
    return tmp_path


def _load(project, **args):
    args.setdefault("proxy_file", str(project / "proxies.txt"))
    return config.load_settings(args)


def test_profile_sets_dir_port_log_and_starting_proxy(project):
    s = _load(project, scraper_profile="p1")
    assert s.scraper_profile == "p1"
    assert s.cdp_port == 9231
    assert s.user_data_dir.endswith(os.path.join(".chrome-profiles", "p1"))
    assert s.log_file.endswith("scraper_p1.log")
    assert (s.proxy_server, s.proxy_username, s.proxy_password) == ("104.239.107.47:5699", "user", "pw")


def test_command_line_values_win_over_the_profile(project):
    s = _load(project, scraper_profile="p1", cdp_port=9300, proxy="u:p@9.9.9.9:80")
    assert s.cdp_port == 9300
    assert s.proxy_server == "9.9.9.9:80"


def test_profile_without_start_proxy_keeps_no_proxy(project):
    assert _load(project, scraper_profile="p2").proxy_server == ""


def test_profile_name_given_as_profile_is_understood(project):
    s = _load(project, profile="p2")
    assert s.scraper_profile == "p2" and s.cdp_port == 9232
    assert s.profile_dir == config.DEFAULTS.profile_dir    # not a Chrome folder named "p2"


def test_real_chrome_profile_names_still_mean_a_chrome_folder(project):
    s = _load(project, profile="Profile 7")
    assert s.scraper_profile == "" and s.profile_dir == "Profile 7"


def test_no_profile_is_the_old_single_scraper(project):
    s = _load(project)
    assert s.scraper_profile == "" and s.cdp_port == 9222


def test_unknown_profile_in_settings_is_an_error(project):
    with pytest.raises(ValueError):
        _load(project, scraper_profile="nope")


# ── Chrome: the kill must match the WHOLE profile path ──────

BASE = r"C:\proj\.chrome-profile"
PROCS = [
    {"ProcessId": 1, "CommandLine": rf'chrome.exe --user-data-dir={BASE} --profile-directory="Profile 11"'},
    {"ProcessId": 2, "CommandLine": rf"chrome.exe --user-data-dir={BASE}s\p1 --remote-debugging-port=9231"},
    {"ProcessId": 3, "CommandLine": rf"chrome.exe --type=renderer --user-data-dir={BASE}s\p10"},
    {"ProcessId": 4, "CommandLine": rf'chrome.exe "--user-data-dir={BASE}s\p1" --x'},
    {"ProcessId": 5, "CommandLine": rf"chrome.exe --user-data-dir={BASE}"},
]


def test_default_scraper_does_not_kill_profile_chromes():
    assert _pids_using_user_data_dir(PROCS, BASE) == [1, 5]


def test_p1_does_not_kill_p10():
    assert _pids_using_user_data_dir(PROCS, BASE + r"s\p1") == [2, 4]
    assert _pids_using_user_data_dir(PROCS, BASE + r"s\p10") == [3]


# ── backup copies written while results.csv was locked ──────

def _csv(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=OUTPUT_FIELDNAMES, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def _rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        return {r["Input Row #"]: r["Status"] for r in csv.DictReader(f)}


def test_backups_are_merged_and_moved(tmp_path):
    from web_crawler.storage import BACKUP_DIRNAME, merge_backup_files
    main = tmp_path / "results.csv"
    _csv(main, [{"Input Row #": 2, "Status": "SUCCESS"}, {"Input Row #": 3, "Status": "FAILED"}])
    _csv(tmp_path / "results_20261210_012943.csv", [{"Input Row #": 52, "Status": "SUCCESS"}])
    _csv(tmp_path / "results_20261210_013012.csv", [{"Input Row #": 53, "Status": "LOW_CONFIDENCE"},
                                                    {"Input Row #": 3, "Status": "SUCCESS"},
                                                    {"Input Row #": 2, "Status": "FAILED"}])
    assert merge_backup_files(str(main)) == 3
    assert _rows(main) == {"2": "SUCCESS", "3": "SUCCESS", "52": "SUCCESS", "53": "LOW_CONFIDENCE"}
    assert not list(tmp_path.glob("results_2026*.csv"))                    # moved away…
    assert len(list((tmp_path / BACKUP_DIRNAME).glob("results_*.csv"))) == 2  # …not deleted


def test_next_successful_save_merges_backups(tmp_path):
    from web_crawler.storage import save_single_result
    main = tmp_path / "results.csv"
    _csv(main, [{"Input Row #": 2, "Status": "SUCCESS"}])
    _csv(tmp_path / "results_20261210_014519.csv", [{"Input Row #": 69, "Status": "SUCCESS"}])
    save_single_result({"Input Row #": 70, "Status": "SUCCESS"}, str(main))
    assert set(_rows(main)) == {"2", "69", "70"}


def test_unrelated_files_are_not_taken_as_backups(tmp_path):
    from web_crawler.storage import merge_backup_files
    main = tmp_path / "results.csv"
    _csv(main, [{"Input Row #": 2, "Status": "SUCCESS"}])
    (tmp_path / "results_old.csv").write_text("x", encoding="utf-8")
    assert merge_backup_files(str(main)) == 0
    assert (tmp_path / "results_old.csv").exists()


# ── results.csv: several processes saving at once ───────────

def _writer(path, start, count):
    from web_crawler.storage import save_single_result
    for n in range(start, start + count):
        save_single_result({"Input Row #": n, "Target Name": f"Row {n}", "Status": "SUCCESS"}, path)


def test_parallel_writers_lose_no_rows(tmp_path):
    path = str(tmp_path / "results.csv")
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_writer, args=(path, 2 + i * 25, 25)) for i in range(3)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
    assert all(p.exitcode == 0 for p in procs)
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert sorted(int(r["Input Row #"]) for r in rows) == list(range(2, 77))
    assert list(rows[0].keys()) == OUTPUT_FIELDNAMES


def test_lock_is_exclusive_and_released(tmp_path):
    from web_crawler.storage import results_lock
    path = str(tmp_path / "results.csv")
    with results_lock(path):
        ctx = multiprocessing.get_context("spawn")
        q = ctx.Queue()
        p = ctx.Process(target=_try_lock, args=(path, q))
        p.start()
        p.join(30)
        assert q.get(timeout=5) == "timeout"     # held by us -> the other process waits
    p = ctx.Process(target=_try_lock, args=(path, q))
    p.start()
    p.join(30)
    assert q.get(timeout=5) == "locked"          # released -> the other process gets it


def _try_lock(path, q):
    from web_crawler.storage import results_lock
    try:
        with results_lock(path, timeout=0.5):
            q.put("locked")
    except TimeoutError:
        q.put("timeout")
