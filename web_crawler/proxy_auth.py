# ============================================================
# proxy_auth.py — local authenticating proxy relay
# ============================================================
"""Supply username/password credentials to an upstream proxy.

Chrome's ``--proxy-server`` flag takes only ``host:port`` — it cannot carry
credentials. The obvious reactive trick (answer the proxy's ``407`` challenge
over CDP with ``Fetch.continueWithAuth``) only works if the proxy actually
*sends* a 407. Many commercial proxies don't: ours replies ``402 Payment
Required`` and closes the tunnel when the very first ``CONNECT`` arrives without
credentials, so there is never a challenge to answer.

So we authenticate *proactively*, the way ``curl -x user:pass@host:port`` does:
a tiny localhost relay accepts Chrome's unauthenticated connection, injects a
``Proxy-Authorization: Basic …`` header into the request, and forwards to the
upstream proxy. Chrome points ``--proxy-server`` at ``127.0.0.1:<relay-port>``.
This is the same approach as the ``proxy-chain`` npm package, in ~70 lines of
asyncio with no extra dependencies.

The credential split (``user:pass@host:port`` → server + creds) is done by the
pure :func:`web_crawler.config.parse_proxy`; this module is the async, socket-
facing half.
"""

import asyncio
import base64
import logging

logger = logging.getLogger(__name__)

_CHUNK = 65536


class ProxyRelay:
    """A running local proxy relay. Hold a reference for the run's lifetime and
    :meth:`aclose` it when done."""

    def __init__(self, server, port: int, connections=None, refusals=None, traffic=None):
        self._server = server
        self.port = port
        # The upstream proxy's own refusals (status + reason), newest last —
        # Chrome only ever reports ERR_TUNNEL_CONNECTION_FAILED for them.
        self._refusals = refusals if refusals is not None else []
        # Bytes relayed in both directions — what the proxy provider bills.
        self._traffic = traffic if traffic is not None else [0]
        # Live handler tasks. Tracked so shutdown can cancel them: Chrome's
        # CONNECT tunnels stay open for as long as the browser is alive.
        self._connections = connections if connections is not None else set()

    @property
    def bytes_relayed(self) -> int:
        return self._traffic[0]

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    @property
    def last_refusal(self):
        """The upstream's latest refusal as a human sentence, or None."""
        return self._refusals[-1] if self._refusals else None

    async def aclose(self, timeout: float = 5.0):
        """Stop accepting, drop live tunnels, and never block the caller.

        ``Server.wait_closed()`` waits for every handler task to finish, and a
        relayed CONNECT tunnel only ends when Chrome closes it — so awaiting it
        while Chrome is still running (which is the normal case here: the browser
        is deliberately left open, and on a proxy switch it hasn't been
        relaunched yet) hangs forever. Cancelling the tunnels first and bounding
        the wait keeps shutdown finite.
        """
        self._server.close()
        for task in list(self._connections):
            if not task.done():
                task.cancel()
        self._connections.clear()
        try:
            await asyncio.wait_for(self._server.wait_closed(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.debug("[PROXY] Relay still had open sockets after %.1fs; "
                         "abandoning them (harmless — the port is released "
                         "when they drop).", timeout)
        except Exception:  # pragma: no cover - shutdown races
            pass


async def start_proxy_relay(upstream: str, username: str, password: str) -> ProxyRelay:
    """Start a localhost relay that forwards to *upstream* (``host:port``) with
    Basic proxy auth injected. Returns a :class:`ProxyRelay`; point Chrome's
    ``--proxy-server`` at ``relay.address``."""
    up_host, _, up_port_s = upstream.partition(":")
    up_port = int(up_port_s)
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    auth_line = f"Proxy-Authorization: Basic {token}".encode()

    connections = set()
    refusals = []
    traffic = [0]

    async def handle(client_reader, client_writer):
        up_writer = None
        task = asyncio.current_task()
        if task is not None:
            connections.add(task)
        try:
            header = await _read_header_block(client_reader)
            if not header:
                return
            upstream_reader, up_writer = await asyncio.open_connection(up_host, up_port)
            up_writer.write(_inject_auth(header, auth_line))
            await up_writer.drain()
            # Read the upstream's first answer before splicing, so a refusal
            # (402 bandwidth limit, 407 bad login…) is logged with its reason
            # instead of reaching us only as Chrome's ERR_TUNNEL_CONNECTION_FAILED.
            first = await _read_header_block(upstream_reader)
            reason = describe_proxy_refusal(first, header.startswith(b"CONNECT "))
            if reason:
                if not refusals or refusals[-1] != reason:
                    logger.warning(f"[PROXY] {upstream} refused the connection: {reason}")
                refusals.append(reason)
                del refusals[:-5]
            client_writer.write(first)
            await client_writer.drain()
            traffic[0] += len(header) + len(first)
            # Then splice both directions raw — for CONNECT this is the opaque
            # TLS tunnel after the upstream's "200 Connection Established".
            await asyncio.gather(
                _pipe(client_reader, up_writer, traffic),
                _pipe(upstream_reader, client_writer, traffic),
            )
        except Exception as e:  # a dropped connection is normal churn
            logger.debug(f"[PROXY] relay connection note: {e}")
        finally:
            if task is not None:
                connections.discard(task)
            for w in (client_writer, up_writer):
                if w is not None:
                    try:
                        w.close()
                    except Exception:
                        pass

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    logger.info(f"[PROXY] Local auth relay listening on 127.0.0.1:{port} -> {upstream}")
    return ProxyRelay(server, port, connections, refusals, traffic)


async def _read_header_block(reader) -> bytes:
    """Read bytes until the end of the HTTP header block (``\\r\\n\\r\\n``).
    Any body bytes read past the headers are returned too and forwarded as-is."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = await reader.read(_CHUNK)
        if not chunk:
            return data  # client closed before completing headers
        data += chunk
        if len(data) > 1_048_576:  # 1 MiB guard against a runaway header
            break
    return data


def describe_proxy_refusal(response: bytes, is_connect: bool = True):
    """Pure: the upstream proxy's refusal as one readable sentence, or None.

    Measured 2026-12-11: every proxy in proxies.txt answered
    ``402 Payment Required`` with ``X-Webshare-Reason: bandwidthlimit`` and the
    body "Bandwidth limit reached" — the provider's plan was used up — while the
    log only showed Chrome's ERR_TUNNEL_CONNECTION_FAILED ("bad login or refused
    connection"). For a CONNECT anything but 2xx is a refusal; for a plain HTTP
    request only the proxy's own statuses (402/407) are, since any other status
    is the target site's answer."""
    if not response:
        return None
    head, _, body = response.partition(b"\r\n\r\n")
    lines = head.decode("latin-1", "replace").split("\r\n")
    parts = lines[0].split(None, 2)
    if len(parts) < 2 or not parts[0].upper().startswith("HTTP/") or not parts[1].isdigit():
        return None
    status = int(parts[1])
    if 200 <= status < 300 or (not is_connect and status not in (402, 407)):
        return None
    headers = {}
    for ln in lines[1:]:
        k, sep, v = ln.partition(":")
        if sep:
            headers[k.strip().lower()] = v.strip()
    phrase = parts[2] if len(parts) > 2 else ""
    reason = next((v for k, v in headers.items() if k.endswith("-reason")), "")
    text = body.decode("utf-8", "replace").strip().splitlines()
    text = text[0][:160] if text else ""
    if status == 402 and "bandwidth" in (reason + text).lower():
        return (f"HTTP 402 — the proxy plan's bandwidth is used up ({text or reason}). "
                "Top up or upgrade the plan at the proxy provider; every proxy on "
                "that account is refused until then.")
    if status == 407:
        return "HTTP 407 — the proxy rejected the username/password."
    detail = "; ".join(x for x in (reason, text) if x)
    return f"HTTP {status} {phrase}".strip() + (f" ({detail})" if detail else "")


def _inject_auth(header_block: bytes, auth_line: bytes) -> bytes:
    """Pure: insert *auth_line* after the request line, replacing any existing
    Proxy-Authorization header. Preserves the rest of the block/body verbatim."""
    head, sep, rest = header_block.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    lines = [ln for ln in lines if not ln.lower().startswith(b"proxy-authorization:")]
    lines.insert(1, auth_line)  # after the request/CONNECT line
    return b"\r\n".join(lines) + sep + rest


async def _pipe(reader, writer, traffic=None):
    """Forward bytes from *reader* to *writer* until EOF, adding them to
    ``traffic[0]`` when given."""
    try:
        while True:
            chunk = await reader.read(_CHUNK)
            if not chunk:
                break
            if traffic is not None:
                traffic[0] += len(chunk)
            writer.write(chunk)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass
