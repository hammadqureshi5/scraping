"""Tests for the Settings dataclass and the defaults -> env -> CLI precedence."""

import argparse

import pytest

from web_crawler.config import read_proxy_file, DEFAULTS, Settings, load_settings


def _ns(**kw):
    """Build an argparse.Namespace with every CLI attribute defaulting to None/False."""
    base = dict(
        input=None, output=None, start=None, end=None,
        resume=False, no_resume=False, retry_failed=False,
        chrome_path=None, user_data_dir=None, profile=None, cdp_port=None, proxy=None,
        require_vpn=False, skip_vpn_check=False,
    )
    base.update(kw)
    return argparse.Namespace(**base)


def test_defaults_are_stable():
    assert DEFAULTS.min_match_score == 0.5
    assert DEFAULTS.max_retries == 3
    assert DEFAULTS.resume is True          # auto-resume default
    assert DEFAULTS.headless is False       # manual CAPTCHA needs a window
    assert DEFAULTS.profile_dir == "Profile 11"


def test_viewport_property():
    s = Settings(viewport_width=800, viewport_height=600)
    assert s.viewport == {"width": 800, "height": 600}


def test_load_settings_none_returns_defaults():
    s = load_settings(None)
    assert s.resume is True
    assert s.proxy_server == ""


def test_cli_overrides_defaults():
    s = load_settings(_ns(input="in.csv", output="out.csv", proxy="host:9000",
                          start=2, end=9, profile="Profile 1", cdp_port=9333))
    assert s.input_csv == "in.csv"
    assert s.output_csv == "out.csv"
    assert s.proxy_server == "host:9000"
    assert s.start_row == 2 and s.end_row == 9
    assert s.profile_dir == "Profile 1"
    assert s.cdp_port == 9333


def test_no_resume_flag_disables_resume():
    assert load_settings(_ns(no_resume=True)).resume is False
    assert load_settings(_ns(resume=True)).resume is True
    assert load_settings(_ns()).resume is True  # default stays True


def test_env_overrides_default_but_cli_wins(monkeypatch):
    monkeypatch.setenv("WEB_CRAWLER_PROXY_SERVER", "envhost:1111")
    monkeypatch.setenv("WEB_CRAWLER_MAX_RETRIES", "7")
    # env applies when no CLI value
    s_env = load_settings(_ns())
    assert s_env.proxy_server == "envhost:1111"
    assert s_env.max_retries == 7
    # CLI beats env
    s_cli = load_settings(_ns(proxy="clihost:2222"))
    assert s_cli.proxy_server == "clihost:2222"


def test_env_malformed_value_ignored(monkeypatch):
    monkeypatch.setenv("WEB_CRAWLER_CDP_PORT", "not-an-int")
    s = load_settings(None)
    assert s.cdp_port == DEFAULTS.cdp_port  # falls back, doesn't crash


def test_load_settings_accepts_dict():
    s = load_settings({"input": "d.csv"})
    assert s.input_csv == "d.csv"


# ── read_proxy_file ─────────────────────────────────────────
# The rotation list: on a Cloudflare block the only remedy is another exit IP.
def test_read_proxy_file_parses_one_per_line(tmp_path):
    f = tmp_path / "proxies.txt"
    f.write_text("http://u:p@1.2.3.4:1111\nhttp://u:p@5.6.7.8:2222\n", encoding="utf-8")
    assert read_proxy_file(str(f)) == ["http://u:p@1.2.3.4:1111", "http://u:p@5.6.7.8:2222"]


def test_read_proxy_file_skips_blanks_comments_and_duplicates(tmp_path):
    f = tmp_path / "proxies.txt"
    f.write_text("\n# a comment\nhost:1\n\nhost:1\nhost:2\n", encoding="utf-8")
    assert read_proxy_file(str(f)) == ["host:1", "host:2"]


def test_read_proxy_file_missing_file_is_empty_not_an_error(tmp_path):
    assert read_proxy_file(str(tmp_path / "nope.txt")) == []
    assert read_proxy_file("") == []
