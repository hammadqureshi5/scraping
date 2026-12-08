"""Tests for Chrome executable / user-data-dir resolution."""

import os

import pytest

from web_crawler import chrome
from web_crawler.chrome import (
    _pids_using_user_data_dir,
    default_user_data_dir,
    find_chrome_executable,
    pick_profile_dir,
)


def test_explicit_path_used_when_exists(tmp_path):
    exe = tmp_path / "chrome.exe"
    exe.write_text("", encoding="utf-8")
    assert find_chrome_executable(str(exe)) == str(exe)


def test_explicit_path_missing_raises():
    with pytest.raises(FileNotFoundError):
        find_chrome_executable(r"C:\nope\chrome.exe")


def test_autodetect_picks_first_existing(tmp_path, monkeypatch):
    real = tmp_path / "chrome.exe"
    real.write_text("", encoding="utf-8")
    # Point the common-paths list at our fake exe.
    monkeypatch.setattr(chrome, "_COMMON_CHROME_PATHS", [str(real)])
    monkeypatch.setattr(chrome, "_localappdata_chrome", lambda: "")
    monkeypatch.setattr(chrome, "_registry_chrome", lambda: None)
    monkeypatch.setattr(chrome.shutil, "which", lambda *a: None)
    assert find_chrome_executable(None) == str(real)


def test_autodetect_none_found_raises(monkeypatch):
    monkeypatch.setattr(chrome, "_COMMON_CHROME_PATHS", [])
    monkeypatch.setattr(chrome, "_localappdata_chrome", lambda: "")
    monkeypatch.setattr(chrome, "_registry_chrome", lambda: None)
    monkeypatch.setattr(chrome.shutil, "which", lambda *a: None)
    with pytest.raises(FileNotFoundError):
        find_chrome_executable(None)


def test_autodetect_falls_through_to_registry(tmp_path, monkeypatch):
    reg = tmp_path / "chrome.exe"
    reg.write_text("", encoding="utf-8")
    monkeypatch.setattr(chrome, "_COMMON_CHROME_PATHS", [r"C:\nope\chrome.exe"])
    monkeypatch.setattr(chrome, "_localappdata_chrome", lambda: "")
    monkeypatch.setattr(chrome, "_registry_chrome", lambda: str(reg))
    monkeypatch.setattr(chrome.shutil, "which", lambda *a: None)
    assert find_chrome_executable(None) == str(reg)


def test_default_user_data_dir(monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\Someone\AppData\Local")
    expected = os.path.join(r"C:\Users\Someone\AppData\Local", "Google", "Chrome", "User Data")
    assert default_user_data_dir() == expected


# ── scoped kill: only the project profile's PIDs are matched ───────────────

_PROJECT_DIR = r"C:\proj\.chrome-profile"
_REAL_DIR = r"C:\Users\Someone\AppData\Local\Google\Chrome\User Data"


def test_pids_match_only_project_profile():
    procs = [
        {"ProcessId": 100, "CommandLine": f'chrome.exe --user-data-dir={_PROJECT_DIR} --profile-directory="Profile 11"'},
        {"ProcessId": 101, "CommandLine": f'chrome.exe --type=renderer --user-data-dir={_PROJECT_DIR}'},
        {"ProcessId": 200, "CommandLine": f'chrome.exe --user-data-dir={_REAL_DIR}'},   # everyday Chrome
        {"ProcessId": 300, "CommandLine": "chrome.exe"},                                 # everyday Chrome, no flag
    ]
    pids = _pids_using_user_data_dir(procs, _PROJECT_DIR)
    assert pids == [100, 101]


def test_pids_match_is_case_insensitive():
    procs = [{"ProcessId": 7, "CommandLine": f"chrome.exe --user-data-dir={_PROJECT_DIR.upper()}"}]
    assert _pids_using_user_data_dir(procs, _PROJECT_DIR) == [7]


def test_pids_empty_when_none_match():
    procs = [{"ProcessId": 200, "CommandLine": f"chrome.exe --user-data-dir={_REAL_DIR}"}]
    assert _pids_using_user_data_dir(procs, _PROJECT_DIR) == []


def test_pids_tolerate_missing_commandline():
    procs = [{"ProcessId": 1, "CommandLine": None}, {"ProcessId": 2}]
    assert _pids_using_user_data_dir(procs, _PROJECT_DIR) == []


# ── pick_profile_dir ────────────────────────────────────────
# Launching a profile name that doesn't exist makes Chrome create an empty one,
# silently dropping the NopeCHA extension and every cookie — so every CAPTCHA
# waits out its timeout. These pin the substitution rules.
def test_pick_profile_dir_keeps_the_requested_profile_when_it_exists():
    assert pick_profile_dir("Profile 11", ["Default", "Profile 11"]) == "Profile 11"


def test_pick_profile_dir_falls_back_to_chromes_last_used():
    # The real case found in .chrome-profile: config asked for "Profile 11" but
    # only "Profile" exists, and it holds NopeCHA.
    assert pick_profile_dir("Profile 11", ["Profile"], last_used="Profile") == "Profile"


def test_pick_profile_dir_prefers_default_when_last_used_is_unknown():
    assert pick_profile_dir("Profile 11", ["Default", "Profile 3"]) == "Default"


def test_pick_profile_dir_uses_the_only_profile_present():
    assert pick_profile_dir("Profile 11", ["Profile 7"]) == "Profile 7"


def test_pick_profile_dir_ignores_a_last_used_that_is_gone():
    assert pick_profile_dir("Profile 11", ["Default"], last_used="Profile 9") == "Default"


def test_pick_profile_dir_keeps_request_when_nothing_exists():
    # First run: no profiles yet, so the requested name is created as-is.
    assert pick_profile_dir("Profile 11", []) == "Profile 11"


def test_pick_profile_dir_keeps_request_when_choice_is_ambiguous():
    assert pick_profile_dir("Profile 11", ["Profile 3", "Profile 7"]) == "Profile 11"


# ── ps_argument_list: Start-Process does not quote its arguments ────────────
# Unquoted, "--profile-directory=Profile 11" reached Chrome split in two, so it
# created a profile named "Profile" and opened "11" as a URL.
def test_ps_argument_list_quotes_args_with_spaces():
    rendered = chrome.ps_argument_list(["--no-first-run", "--profile-directory=Profile 11"])
    assert rendered == "'--no-first-run', '\"--profile-directory=Profile 11\"'"


def test_ps_argument_list_quotes_a_user_data_dir_with_spaces():
    rendered = chrome.ps_argument_list([r"--user-data-dir=C:\Users\John Smith\.chrome-profile"])
    assert rendered == "'\"--user-data-dir=C:\\Users\\John Smith\\.chrome-profile\"'"


def test_ps_argument_list_escapes_single_quotes():
    assert chrome.ps_argument_list(["--x=O'Brien"]) == "'--x=O''Brien'"


def test_ps_argument_list_does_not_double_quote():
    assert chrome.ps_argument_list(['"a b"']) == "'\"a b\"'"
