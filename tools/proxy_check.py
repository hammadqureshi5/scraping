# ============================================================
# tools/proxy_check.py — are the rotation proxies alive, and what are they?
# ============================================================
"""Diagnostic (not a pytest): for every proxy in proxies.txt (or --proxy-file),
report whether it answers, which exit IP it presents, and what kind of network
that IP belongs to (ISP / hosting / country) according to ip-api.com.

Why this matters for "the CAPTCHA keeps reappearing": Cloudflare scores the
*network* an IP belongs to. A datacenter/hosting range is challenged on sight and
often re-challenged after every solve, then blocked; a residential or mobile IP
usually passes once and keeps its cf_clearance. A dead proxy, meanwhile, shows up
in the scraper log only as rows failing with ERR_TUNNEL_CONNECTION_FAILED.

Credentials are never printed. The exit-IP lookup goes through the proxy itself;
the network lookup is a plain HTTP query to ip-api.com about that public IP.

Usage:
    python tools/proxy_check.py
    python tools/proxy_check.py --proxy-file other.txt --include-direct
"""

import argparse
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from web_crawler.config import DEFAULTS, parse_proxy, read_proxy_file  # noqa: E402

# NOT api.ipify.org: measured 2026-12-08, every proxy in proxies.txt RESETs a
# tunnel to that host (while tunnelling to truepeoplesearch fine), which made
# working proxies look dead.
IP_URL = "https://ifconfig.me/ip"
INFO_URL = "http://ip-api.com/json/{ip}?fields=status,message,country,isp,org,as,hosting,proxy,mobile"


def _opener(server="", user="", password=""):
    if not server:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    cred = f"{user}:{password}@" if user else ""
    url = f"http://{cred}{server}"
    return urllib.request.build_opener(urllib.request.ProxyHandler({"http": url, "https": url}))


def exit_ip(server="", user="", password="", timeout=15):
    start = time.time()
    with _opener(server, user, password).open(IP_URL, timeout=timeout) as resp:
        ip = resp.read().decode().strip()
    return ip, time.time() - start


def network_info(ip, timeout=10):
    with _opener().open(INFO_URL.format(ip=ip), timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def classify(info):
    """Pure: a one-word network type from an ip-api answer."""
    if not info or info.get("status") != "success":
        return "unknown"
    if info.get("mobile"):
        return "MOBILE"
    if info.get("hosting"):
        return "DATACENTER"
    return "residential/ISP"


def main():
    p = argparse.ArgumentParser(description="Check rotation proxies.")
    p.add_argument("--proxy-file", default=DEFAULTS.proxy_file)
    p.add_argument("--proxy", action="append", default=[],
                   help="Check this proxy (user:pass@host:port) instead of the file; repeatable")
    p.add_argument("--include-direct", action="store_true",
                   help="Also report your own direct connection")
    args = p.parse_args()

    entries = args.proxy or read_proxy_file(args.proxy_file)
    targets = ([("DIRECT (your connection)", "", "", "")] if args.include_direct else [])
    seen = set()
    for raw in entries:
        server, user, pw = parse_proxy(raw)
        if server in seen:
            print(f"  note: {server} is listed more than once in {args.proxy_file}")
            continue
        seen.add(server)
        targets.append((server, server, user, pw))

    print(f"{'proxy':<26} {'alive':<6} {'exit ip':<16} {'secs':>5}  {'type':<16} isp / as / country")
    print("-" * 110)
    for label, server, user, pw in targets:
        try:
            ip, secs = exit_ip(server, user, pw)
        except Exception as e:
            print(f"{label:<26} {'NO':<6} {'-':<16} {'-':>5}  {'-':<16} {type(e).__name__}: {str(e)[:50]}")
            continue
        try:
            info = network_info(ip)
        except Exception as e:
            info = {"status": "fail", "message": str(e)}
        print(f"{label:<26} {'yes':<6} {ip:<16} {secs:>5.1f}  {classify(info):<16} "
              f"{info.get('isp', '?')} / {info.get('as', '?')} / {info.get('country', '?')}")
        time.sleep(1.5)   # ip-api free tier: 45 req/min


if __name__ == "__main__":
    main()
