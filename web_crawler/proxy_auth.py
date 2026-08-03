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

    def __init__(self, server, port: int, connections=None):
        self._server = server
        self.port = port
        # Live handler tasks. Tracked so shutdown can cancel them: Chrome's
        # CONNECT tunnels stay open for as long as the browser is alive.
        self._connections = connections if connections is not None else set()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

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
            # After the (modified) first request, splice both directions raw —
            # for CONNECT this is the opaque TLS tunnel; the upstream's "200
            # Connection Established" flows straight back to Chrome.
            await asyncio.gather(
                _pipe(client_reader, up_writer),
                _pipe(upstream_reader, client_writer),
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
    return ProxyRelay(server, port, connections)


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


def _inject_auth(header_block: bytes, auth_line: bytes) -> bytes:
    """Pure: insert *auth_line* after the request line, replacing any existing
    Proxy-Authorization header. Preserves the rest of the block/body verbatim."""
    head, sep, rest = header_block.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    lines = [ln for ln in lines if not ln.lower().startswith(b"proxy-authorization:")]
    lines.insert(1, auth_line)  # after the request/CONNECT line
    return b"\r\n".join(lines) + sep + rest


async def _pipe(reader, writer):
    """Forward bytes from *reader* to *writer* until EOF."""
    try:
        while True:
            chunk = await reader.read(_CHUNK)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass
