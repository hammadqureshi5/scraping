"""Tests for proxy credential parsing and the --proxy / --proxy-auth split."""

import argparse

from web_crawler.cli import prompt_proxy_credentials
from web_crawler.config import Settings, load_settings, parse_proxy
from web_crawler.proxy_auth import _inject_auth


def _ns(**kw):
    base = dict(
        input=None, output=None, start=None, end=None,
        resume=False, no_resume=False, retry_failed=False,
        chrome_path=None, user_data_dir=None, profile=None, cdp_port=None,
        proxy=None, proxy_auth=None,
        require_vpn=False, skip_vpn_check=False,
    )
    base.update(kw)
    return argparse.Namespace(**base)


def test_parse_proxy_empty():
    assert parse_proxy("") == ("", "", "")
    assert parse_proxy(None) == ("", "", "")
    assert parse_proxy("   ") == ("", "", "")


def test_parse_proxy_host_port_only():
    assert parse_proxy("host:9000") == ("host:9000", "", "")
    assert parse_proxy(" 1.2.3.4:6754 ") == ("1.2.3.4:6754", "", "")


def test_parse_proxy_with_credentials():
    assert parse_proxy("user:pass@1.2.3.4:6754") == ("1.2.3.4:6754", "user", "pass")


def test_parse_proxy_with_scheme_and_credentials():
    assert parse_proxy("http://avtxwbpt:akl09gc5uuo3@31.59.20.176:6754") == (
        "31.59.20.176:6754", "avtxwbpt", "akl09gc5uuo3",
    )


def test_parse_proxy_with_scheme_no_credentials():
    assert parse_proxy("http://host:8080") == ("host:8080", "", "")


def test_parse_proxy_host_port_user_pass_format():
    assert parse_proxy("31.56.127.193:7684:avtxwbpt:akl09gc5uuo3") == (
        "31.56.127.193:7684", "avtxwbpt", "akl09gc5uuo3",
    )


def test_parse_proxy_host_port_only_not_mistaken_for_4part():
    # only 2 parts -> stays a plain host:port, no creds
    assert parse_proxy("host:9000") == ("host:9000", "", "")


def test_load_settings_splits_credentialed_proxy():
    s = load_settings(_ns(proxy="http://avtxwbpt:akl09gc5uuo3@31.59.20.176:6754"))
    assert s.proxy_server == "31.59.20.176:6754"   # bare host:port for Chrome
    assert s.proxy_username == "avtxwbpt"
    assert s.proxy_password == "akl09gc5uuo3"


def test_load_settings_plain_proxy_has_no_creds():
    s = load_settings(_ns(proxy="host:9000"))
    assert s.proxy_server == "host:9000"
    assert s.proxy_username == "" and s.proxy_password == ""


def test_proxy_auth_flag_overrides_url_creds():
    s = load_settings(_ns(proxy="user:pass@host:9000", proxy_auth="real:secret"))
    assert s.proxy_server == "host:9000"
    assert s.proxy_username == "real"
    assert s.proxy_password == "secret"


def test_proxy_auth_flag_with_bare_proxy():
    s = load_settings(_ns(proxy="host:9000", proxy_auth="user:pass"))
    assert s.proxy_server == "host:9000"
    assert s.proxy_username == "user"
    assert s.proxy_password == "pass"


AUTH = b"Proxy-Authorization: Basic QUJD"


def test_inject_auth_into_connect():
    block = b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n"
    out = _inject_auth(block, AUTH)
    assert out == (
        b"CONNECT example.com:443 HTTP/1.1\r\n"
        b"Proxy-Authorization: Basic QUJD\r\n"
        b"Host: example.com:443\r\n\r\n"
    )


def test_inject_auth_preserves_body():
    block = b"POST http://x/ HTTP/1.1\r\nHost: x\r\n\r\n{\"k\":1}"
    out = _inject_auth(block, AUTH)
    assert out.endswith(b"\r\n\r\n{\"k\":1}")
    assert b"Proxy-Authorization: Basic QUJD\r\n" in out


def test_inject_auth_replaces_existing_header():
    block = b"CONNECT x:443 HTTP/1.1\r\nProxy-Authorization: Basic OLD\r\nHost: x\r\n\r\n"
    out = _inject_auth(block, AUTH)
    assert b"OLD" not in out
    assert out.count(b"Proxy-Authorization:") == 1


def test_prompt_credentials_collects_user_and_pass(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "avtxwbpt")
    monkeypatch.setattr("getpass.getpass", lambda _: "akl09gc5uuo3")
    s = prompt_proxy_credentials(Settings(proxy_server="1.2.3.4:6754"))
    assert s.proxy_username == "avtxwbpt"
    assert s.proxy_password == "akl09gc5uuo3"


def test_prompt_credentials_blank_username_skips(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "")
    s = prompt_proxy_credentials(Settings(proxy_server="1.2.3.4:6754"))
    assert s.proxy_username == "" and s.proxy_password == ""


def test_prompt_credentials_no_proxy_is_noop(monkeypatch):
    def _boom(_):  # input must NOT be called when there's no proxy
        raise AssertionError("should not prompt")
    monkeypatch.setattr("builtins.input", _boom)
    s = prompt_proxy_credentials(Settings(proxy_server=""))
    assert s.proxy_server == ""


def test_prompt_credentials_skipped_when_creds_present(monkeypatch):
    def _boom(_):
        raise AssertionError("should not prompt when creds already set")
    monkeypatch.setattr("builtins.input", _boom)
    s = prompt_proxy_credentials(
        Settings(proxy_server="1.2.3.4:6754", proxy_username="u", proxy_password="p"))
    assert s.proxy_username == "u"
