"""Proxy refusals named by their real reason; bandwidth saver; traffic count;
helper programs started without a window."""
import asyncio
import subprocess

import pytest

from web_crawler import cli
from web_crawler.cli import (format_traffic, parse_args, proxy_quota_guidance,
                             should_skip_request)
from web_crawler.config import load_settings
from web_crawler.proxy_auth import describe_proxy_refusal, start_proxy_relay

WEBSHARE_402 = (b"HTTP/1.1 402 Payment Required\r\nProxy-Connection: close\r\n"
                b"X-Webshare-Error: 402\r\nX-Webshare-Reason: bandwidthlimit\r\n"
                b"Content-Length: 68\r\n\r\n"
                b"Bandwidth limit reached. Please upgrade to continue using the proxy.")


# ---- describe_proxy_refusal -------------------------------------------------

def test_bandwidth_limit_is_named():
    text = describe_proxy_refusal(WEBSHARE_402)
    assert "402" in text and "bandwidth is used up" in text
    assert "Bandwidth limit reached" in text


def test_bad_login_is_named():
    text = describe_proxy_refusal(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
    assert "407" in text and "username/password" in text


def test_tunnel_established_is_not_a_refusal():
    assert describe_proxy_refusal(b"HTTP/1.1 200 Connection established\r\n\r\n") is None


def test_other_connect_refusal_keeps_status_and_reason():
    text = describe_proxy_refusal(b"HTTP/1.1 502 Bad Gateway\r\nX-Reason: upstream\r\n\r\nno route")
    assert text.startswith("HTTP 502 Bad Gateway") and "upstream" in text and "no route" in text


def test_plain_http_site_answers_are_not_proxy_refusals():
    # A 403/404 from the *site* over plain HTTP must not be blamed on the proxy.
    assert describe_proxy_refusal(b"HTTP/1.1 403 Forbidden\r\n\r\n", is_connect=False) is None
    assert describe_proxy_refusal(WEBSHARE_402, is_connect=False) is not None


def test_garbage_or_empty_is_ignored():
    assert describe_proxy_refusal(b"") is None
    assert describe_proxy_refusal(b"\x16\x03\x01 tls bytes") is None


def test_quota_guidance_says_switching_cannot_help():
    text = proxy_quota_guidance()
    assert "bandwidth" in text and "switching between them cannot help" in text


# ---- relay records the refusal and counts traffic ----------------------------

@pytest.mark.asyncio
async def test_relay_records_the_upstream_refusal_and_counts_bytes():
    async def fake_upstream(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(WEBSHARE_402)
        await writer.drain()
        writer.close()

    upstream = await asyncio.start_server(fake_upstream, "127.0.0.1", 0)
    up_port = upstream.sockets[0].getsockname()[1]
    relay = await start_proxy_relay(f"127.0.0.1:{up_port}", "u", "p")
    try:
        r, w = await asyncio.open_connection("127.0.0.1", relay.port)
        w.write(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
        await w.drain()
        answer = await asyncio.wait_for(r.read(), timeout=5)
        w.close()
        assert answer.startswith(b"HTTP/1.1 402")          # still reaches Chrome unchanged
        for _ in range(50):
            if relay.last_refusal:
                break
            await asyncio.sleep(0.02)
        assert "bandwidth is used up" in relay.last_refusal
        assert relay.bytes_relayed >= len(WEBSHARE_402)
    finally:
        await relay.aclose()
        upstream.close()


# ---- bandwidth saver ---------------------------------------------------------

@pytest.mark.parametrize("rtype", ["image", "media", "font"])
def test_saver_drops_heavy_resources(rtype):
    assert should_skip_request(rtype, "https://www.fastpeoplesearch.com/img/logo.png")


@pytest.mark.parametrize("rtype", ["document", "script", "stylesheet", "xhr", "fetch"])
def test_saver_keeps_what_pages_and_challenges_need(rtype):
    assert not should_skip_request(rtype, "https://www.fastpeoplesearch.com/x")


def test_saver_never_touches_captcha_hosts_or_data_urls():
    assert not should_skip_request("image", "https://challenges.cloudflare.com/cdn-cgi/x.png")
    assert not should_skip_request("image", "https://www.google.com/recaptcha/api2/payload")
    assert not should_skip_request("image", "data:image/png;base64,AAAA")


def test_saver_is_on_by_default_and_flag_turns_it_off():
    assert load_settings(parse_args([])).save_bandwidth is True
    assert load_settings(parse_args(["--load-images"])).save_bandwidth is False


def test_format_traffic():
    assert format_traffic(10 * 1_048_576) == "10.0 MB"
    assert format_traffic(10 * 1_048_576, 4) == "10.0 MB (2.50 MB per row)"


# ---- no console windows ------------------------------------------------------

def test_helper_programs_start_without_a_window(monkeypatch):
    """A scraper started by the GUI has no console, so every PowerShell/taskkill
    call opened its own window unless CREATE_NO_WINDOW is passed."""
    from web_crawler import chrome, notify
    calls = []

    def fake(cmd, *a, **kw):
        calls.append((cmd[0], kw.get("creationflags", 0)))
        class R:
            returncode, stdout, stderr = 0, "", ""
        return R()

    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setattr(subprocess, "Popen", fake)
    chrome._chrome_processes()
    try:
        notify.toast("t", "m")
    except Exception:
        pass
    want = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    assert calls, "no helper program was started"
    for prog, flags in calls:
        assert flags & want == want, f"{prog} would open a window"


def test_cli_module_still_exposes_proxy_helpers():
    assert callable(cli.install_bandwidth_saver)
