"""Tests for egress_agent.health."""

from __future__ import annotations

import json
import time

from egress_agent.health import PROBE_READY_GRACE_S, HealthState, extract_ip


def _state() -> HealthState:
    return HealthState(egress_name="owin10-mobile", bind_source=None, echo_url="http://x")


def test_extract_ip_ipv4_from_chinese_echo() -> None:
    assert extract_ip("当前 IP：117.95.231.70  来自于：中国 江苏 宿迁  电信") == "117.95.231.70"


def test_extract_ip_ipv6() -> None:
    text = "current ip 2408:823c:be11:313d:a726:5525:b61f:8f54 done"
    assert extract_ip(text) == "2408:823c:be11:313d:a726:5525:b61f:8f54"


def test_extract_ip_plain_text_echo() -> None:
    assert extract_ip("36.149.54.158\n") == "36.149.54.158"


def test_extract_ip_no_ip() -> None:
    assert extract_ip("no address here at all") is None


def test_payload_shape_and_counters() -> None:
    state = _state()
    state.probe_at = time.monotonic()  # probe loop alive: fresh stamp
    state.tunnels_active = 2
    state.tunnels_total = 7
    payload = state.payload()
    assert payload["egress"] == "owin10-mobile"
    assert payload["ready"] is True
    assert payload["tunnels_active"] == 2
    assert payload["tunnels_total"] == 7
    assert payload["egress_ip"] is None
    assert "uptime_s" in payload
    # secret-free by construction
    blob = json.dumps(payload)
    assert "password" not in blob


def test_ready_false_when_egress_probe_failed() -> None:
    # Recent probe attempt that could not reach the echo: dead outbound path
    # must flip ready off (2026-10-24 zombie-bucket incident).
    state = _state()
    state.probe_at = time.monotonic()
    state.egress_probe_ok = False
    assert state.payload()["ready"] is False


def test_ready_false_when_probe_loop_stale() -> None:
    # Loop stopped firing (crash/hang): a stale ready=true must not be served
    # beyond the grace window (interval + margin).
    state = _state()
    state.probe_at = time.monotonic() - (PROBE_READY_GRACE_S + 1.0)
    state.egress_probe_ok = True
    assert state.payload()["ready"] is False


def test_ready_false_before_first_probe_attempt() -> None:
    # Boot state: probe_at never stamped -> loop not running yet -> not ready.
    state = _state()
    state.egress_probe_ok = True  # even a hand-set True cannot fake freshness
    assert state.payload()["ready"] is False


def test_note_rotation_clears_stale_ip() -> None:
    state = _state()
    state.egress_ip = "1.2.3.4"
    state.note_rotation(ok=True)
    assert state.egress_ip is None
    assert state.last_rotation_ok is True
    assert state.last_rotation_at is not None


async def test_static_resolver_answers_from_table() -> None:
    """The probe pre-resolves unpinned and feeds the result back through a
    static resolver, so Host/SNI/cert stay on the real hostname."""

    from egress_agent.health import _StaticResolver

    resolver = _StaticResolver({("myip.ipip.net", 443): ("93.184.216.34", 443)})
    info = await resolver.resolve("myip.ipip.net", 443)
    assert info == [{
        "hostname": "myip.ipip.net",
        "host": "93.184.216.34",
        "port": 443,
        "family": __import__("socket").AF_INET,
        "proto": 0,
        "flags": __import__("socket").AI_NUMERICHOST,
    }]
    await resolver.close()


async def test_static_resolver_falls_back_to_getaddrinfo(monkeypatch) -> None:
    import socket as _socket

    from egress_agent.health import _StaticResolver

    monkeypatch.setattr(
        _socket, "getaddrinfo",
        lambda host, port, family, socktype: [
            (family, socktype, 0, "", ("198.51.100.7", port))
        ],
    )
    resolver = _StaticResolver({})
    info = await resolver.resolve("example.com", 80)
    assert info[0]["host"] == "198.51.100.7"
    assert info[0]["hostname"] == "example.com"
    await resolver.close()
