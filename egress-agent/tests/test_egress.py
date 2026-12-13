"""Tests for egress_agent.egress (source binding)."""

from __future__ import annotations

import sys
from unittest import mock

import pytest

from egress_agent.egress import (
    describe_bind,
    interface_address,
    listen_socket,
    local_addr_for,
    source_address,
)


def test_local_addr_for_none() -> None:
    assert local_addr_for(None) is None
    assert local_addr_for("") is None


def test_local_addr_for_source() -> None:
    assert local_addr_for("192.168.1.222") == ("192.168.1.222", 0)


def test_interface_address_non_linux_returns_none() -> None:
    if sys.platform != "linux":
        assert interface_address("eth0") is None


@pytest.mark.skipif(sys.platform != "linux", reason="SIOCGIFADDR is Linux-only")
def test_interface_address_loopback_linux() -> None:
    assert interface_address("lo") == "127.0.0.1"


def test_interface_address_ioctl_failure_returns_none() -> None:
    if sys.platform != "linux":
        pytest.skip("ioctl path is Linux-only")
    import fcntl  # the module is imported lazily inside interface_address

    with mock.patch.object(fcntl, "ioctl", side_effect=OSError):
        assert interface_address("nope0") is None


def test_source_address_literal_ipv4() -> None:
    """Windows/Android configs name the source address directly."""

    assert source_address("192.168.2.235") == "192.168.2.235"
    assert source_address(None) is None
    assert source_address("") is None
    assert source_address("not-an-iface") is None


@pytest.mark.skipif(sys.platform != "linux", reason="SIOCGIFADDR is Linux-only")
def test_source_address_linux_interface_name() -> None:
    assert source_address("lo") == "127.0.0.1"


def test_describe_bind_never_leaks_secrets() -> None:
    assert describe_bind(None) == {"bind_source": "(OS routing)"}
    assert describe_bind("10.0.0.9") == {"bind_source": "10.0.0.9"}


def test_listen_socket_numeric_v4_binds_and_listens() -> None:
    sock = listen_socket("127.0.0.1", 0)
    try:
        assert sock.getsockname()[0] == "127.0.0.1"
        assert sock.getsockname()[1] > 0
        assert sock.getblocking() is False
    finally:
        sock.close()


def test_listen_socket_empty_host_binds_all() -> None:
    sock = listen_socket("", 0)
    try:
        assert sock.getsockname()[1] > 0
    finally:
        sock.close()


@pytest.mark.skipif(sys.platform != "linux", reason="SIOCGIFADDR is Linux-only")
def test_local_addr_for_interface_name_resolves_to_ip() -> None:
    """An interface name must become an IP — aiohttp cannot bind a name.

    Regression: passing ``("wlan0", 0)`` straight to ``local_addr`` raised
    ``OSError: bind on address ('wlan0', 0): try again`` and killed the
    health probe loop on one6.
    """

    assert local_addr_for("lo") == ("127.0.0.1", 0)


def test_local_addr_for_unknown_name_falls_back_to_raw() -> None:
    """If the interface cannot be resolved we still hand the value through,
    so the caller sees the real bind error instead of a silent ``None``."""

    if sys.platform != "linux":
        pytest.skip("ioctl path is Linux-only")
    import fcntl

    with mock.patch.object(fcntl, "ioctl", side_effect=OSError):
        assert local_addr_for("nope0") == ("nope0", 0)


def test_resolve_pinned_numeric_host_is_passthrough() -> None:
    from egress_agent.egress import resolve_pinned

    assert resolve_pinned("1.2.3.4", 443, "192.168.1.5") == ("1.2.3.4", 443)


def test_resolve_pinned_resolves_without_the_source_pin() -> None:
    """Resolution must not carry the bind source (loopback-only stub
    resolvers reject pinned queries); only the connect gets pinned."""

    from egress_agent.egress import resolve_pinned

    calls = []

    def fake_getaddrinfo(host, port, family, socktype):
        calls.append((host, port, family, socktype))
        return [(family, socktype, 0, "", ("93.184.216.34", port))]

    with mock.patch("egress_agent.egress.socket.getaddrinfo", fake_getaddrinfo):
        assert resolve_pinned("myip.ipip.net", 443, "wlan0") == ("93.184.216.34", 443)
    assert calls == [("myip.ipip.net", 443, __import__("socket").AF_INET,
                      __import__("socket").SOCK_STREAM)]
