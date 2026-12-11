"""Direct mode (own IP, no proxies, no rotation) and the on-screen connection line."""
from dataclasses import replace

from web_crawler import gui
from web_crawler.cli import connection_line, connection_route, parse_args
from web_crawler.config import DEFAULTS, load_settings


def test_direct_flag_drops_every_proxy():
    s = load_settings(parse_args(["--direct", "--proxy", "user:pw@1.2.3.4:8080"]))
    assert s.direct_connection is True
    assert s.proxy_server == "" and s.proxy_username == "" and s.proxy_password == ""


def test_direct_wins_over_a_scraper_profiles_start_proxy():
    s = load_settings(parse_args(["--direct", "--scraper-profile", "p1"]))
    assert s.proxy_server == "" and s.scraper_profile == "p1"


def test_direct_from_environment(monkeypatch):
    monkeypatch.setenv("WEB_CRAWLER_DIRECT", "1")
    assert load_settings(parse_args([])).direct_connection is True


def test_without_direct_the_proxy_is_kept():
    s = load_settings(parse_args(["--proxy", "user:pw@1.2.3.4:8080"]))
    assert s.direct_connection is False and s.proxy_server == "1.2.3.4:8080"


def test_connection_wording():
    base = replace(DEFAULTS, proxy_server="", direct_connection=False)
    assert connection_route(replace(base, proxy_server="1.2.3.4:80")) == "proxy 1.2.3.4:80"
    assert "direct mode" in connection_route(replace(base, direct_connection=True))
    assert "no proxy set" in connection_route(base)
    assert connection_line(replace(base, proxy_server="1.2.3.4:80"), "9.9.9.9") == \
        "Using IP 9.9.9.9 — proxy 1.2.3.4:80"
    assert "unknown" in connection_line(base, None)


def test_gui_reads_connection_lines():
    line = "2026-12-11 14:25:20 [p3] [INFO] [CONNECTION] Using IP 9.9.9.9 — proxy 1.2.3.4:80"
    assert gui.connection_from_line(line) == "Using IP 9.9.9.9 — proxy 1.2.3.4:80"
    assert gui.connection_from_line("[INFO] [ROW 3] SUCCESS - X") is None
    assert gui.connection_from_line("") is None


def test_gui_checkbox_maps_to_direct_flag():
    form = dict(gui.FORM_DEFAULTS, direct=True, input_csv="input.csv")
    args = gui.build_cli_args(form, "p1")
    assert "--direct" in args
    assert load_settings(parse_args(args)).proxy_server == ""
    assert "--direct" not in gui.build_cli_args(dict(gui.FORM_DEFAULTS), "p1")
