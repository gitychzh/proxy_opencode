"""Outbound source-address binding helpers.

One agent instance fronts exactly one uplink, so every outbound socket
must leave through that uplink's address even when the OS default route
points elsewhere (the owin10-telecom bucket pins 192.168.2.235 so it cannot
silently egress over the mobile uplink — same idea as the old gateway's uid
policy routing, here it is explicit).

* ``interface_address`` — resolve a Linux interface name to its IPv4
  (``SIOCGIFADDR``). Used to reach the right ONT when two ONTs share one IP:
  that was the retired opc2 device (wired V173-50 vs wireless HG8020C both
  on 192.168.1.1, offline since the owin10 cutover), where the source
  address was the only reliable discriminator — the same ``curl
  --interface`` method proven in production.
* ``local_addr_for`` — the ``local_addr`` tuple ``asyncio.open_connection``
  and ``aiohttp.TCPConnector`` want, or ``None`` for OS routing.

``SO_BINDTODEVICE`` is deliberately NOT used: it needs CAP_NET_RAW, and the
agent must be able to run as an unprivileged service user.
"""

from __future__ import annotations

import ipaddress
import socket
import struct
import sys
from typing import Any

# ioctl request number for SIOCGIFADDR on Linux.
_SIOCGIFADDR = 0x8915


def interface_address(name: str) -> str | None:
    """IPv4 address of a Linux interface, or ``None`` if unavailable.

    Non-Linux platforms return ``None`` (Windows/Android builds use OS
    routing; see deploy/windows/ and egress-agent-android/).
    """

    if sys.platform != "linux" or not name:
        return None
    import fcntl  # Linux-only module; imported lazily on purpose

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = fcntl.ioctl(
            sock.fileno(), _SIOCGIFADDR, struct.pack("256s", name[:15].encode())
        )
        return socket.inet_ntoa(packed[20:24])
    except OSError:
        return None
    finally:
        sock.close()


def source_address(value: str | None) -> str | None:
    """IPv4 source address used to pin this uplink's outbound sockets.

    ``value`` is a Linux interface name (resolved via ``SIOCGIFADDR``) or a
    literal IPv4 address. The literal form is what hosts without an ioctl
    path (Windows/Android) have to use: two uplinks can front ONTs that share
    ``192.168.1.1``, and the source address is then the only discriminator —
    exactly the ``curl --interface 192.168.2.235`` trick, expressed in config.
    """

    if not value:
        return None
    resolved = interface_address(value)
    if resolved:
        return resolved
    try:
        return str(ipaddress.IPv4Address(value))
    except ValueError:
        return None


def local_addr_for(bind_source: str | None) -> tuple[str, int] | None:
    """``local_addr`` argument for asyncio/aiohttp outbound connections.

    Accepts an interface name or a literal IPv4 address. aiohttp/asyncio
    only understand an IP here, so an interface name is resolved through
    ``SIOCGIFADDR`` first — passing the raw name yields
    ``OSError: bind on address ('wlan0', 0): try again``.
    """

    if not bind_source:
        return None
    resolved = interface_address(bind_source)
    if resolved:
        return (resolved, 0)
    return (bind_source, 0)


def resolve_pinned(host: str, port: int, bind_source: str | None,
                   family: int = socket.AF_INET) -> tuple[str, int]:
    """Resolve ``host`` WITHOUT the source pin, then return a connect target.

    Why this exists: ``local_addr`` binds the DNS query too when the
    resolver is reached over UDP from the same process. On hosts whose
    resolver is systemd-resolved's stub (127.0.0.53) that stub only answers
    queries sourced from loopback, so a source-pinned ``getaddrinfo`` fails
    with ``gaierror``/timeout while a plain one succeeds. Resolving first
    (unpinned) and then pinning only the TCP connect keeps DNS working and
    still guarantees the egress leaves through the intended uplink.

    Numeric hosts are returned unchanged (no resolver involved). Raises
    ``socket.gaierror`` when resolution fails.
    """

    try:
        ipaddress.IPv4Address(host)
        return (host, port)
    except ValueError:
        pass
    info = socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)
    if not info:
        raise socket.gaierror(socket.EAI_NONAME, "no address")
    sockaddr = info[0][4]
    return (str(sockaddr[0]), int(sockaddr[1]))


def listen_socket(host: str, port: int) -> socket.socket:
    """Pre-bound, listening, non-blocking socket for ``start_server(sock=...)``.

    Binding synchronously (instead of letting ``asyncio.start_server`` resolve
    the host through the loop's getaddrinfo executor) keeps startup
    deterministic: the agent binds numeric addresses only, and the loop's
    resolver thread pool is a known source of intermittent hangs under test
    runners that recycle loops (pytest-asyncio) on Windows.
    """

    host = host or "0.0.0.0"
    family = socket.AF_INET
    sockaddr: Any = (host, port)
    try:
        parsed = ipaddress.ip_address(host)
    except ValueError:
        parsed = None
    if parsed is not None and parsed.version == 6:
        family = socket.AF_INET6
        sockaddr = (host, port, 0, 0)
    elif parsed is None:
        info = socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
        )
        family, _type, _proto, _canon, sockaddr = info[0]
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(sockaddr)
    sock.listen(256)
    sock.setblocking(False)
    return sock


def describe_bind(bind_source: str | None) -> dict[str, Any]:
    """Secret-free bind description for logs and /healthz payloads."""

    return {"bind_source": bind_source or "(OS routing)"}
