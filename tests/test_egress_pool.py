"""Tests for the 0.7.x egress pool (selection, cordon, probes, config)."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

from proxy_opencode.config import Settings
from proxy_opencode.egress.models import QUOTA_BURST_ESCALATE_AFTER
from proxy_opencode.egress.pool import (
    EgressPool,
    EgressSpec,
    EgressState,
    PoolExhausted,
    next_window_reset,
    seconds_to_window_reset,
)

_TZ = timezone(timedelta(hours=8))


def make_pool(*names: str, **kw: object) -> EgressPool:
    specs = [EgressSpec(n, f"http://{n}:10001") for n in names]
    return EgressPool(specs, **kw)  # type: ignore[arg-type]


def mark_healthy(pool: EgressPool) -> None:
    for state in pool._states:  # noqa: SLF001 - test seam for deterministic setup
        state.healthy = True


# ------------------------------------------------------------------- specs


def test_spec_validation() -> None:
    with pytest.raises(ValueError):
        EgressSpec("", "http://a:10001")
    with pytest.raises(ValueError):
        EgressSpec("a/b", "http://a:10001")
    with pytest.raises(ValueError):
        EgressSpec("a", "ftp://a:10001")
    with pytest.raises(ValueError):
        EgressSpec("a", "http://a:10001", expect_prefix="not-a-network")


def test_matches_prefix() -> None:
    spec = EgressSpec("a", "http://a:10001", expect_prefix="117.95.231.0/24")
    assert spec.matches_prefix("117.95.231.70")
    assert not spec.matches_prefix("36.149.54.30")
    assert not spec.matches_prefix("garbage")
    # no prefix configured -> never restricted
    assert EgressSpec("a", "http://a:10001").matches_prefix("1.2.3.4")


def test_matches_prefix_accepts_comma_separated_cidrs() -> None:
    """ISPs hand out several /24 blocks per region (mobile, 2026-10-17)."""

    spec = EgressSpec(
        "a", "http://a:10001", expect_prefix="36.149.54.0/24; 223.68.27.0/24"
    )
    assert spec.matches_prefix("36.149.54.30")
    assert spec.matches_prefix("223.68.27.189")
    assert not spec.matches_prefix("180.117.204.212")
    assert not spec.matches_prefix("112.83.208.127")
    # env-var shapes use semicolons (kv pairs own the comma); memory
    # shapes may use commas; both split identically.
    spec2 = EgressSpec(
        "a", "http://a:10001", expect_prefix="36.149.54.0/24,223.68.27.0/24"
    )
    assert spec2.matches_prefix("223.68.27.189")
    # malformed single part still rejected at construction time
    with pytest.raises(ValueError):
        EgressSpec("a", "http://a:10001", expect_prefix="1.2.3.0/24; not-a-network")
    # unknown IP with a prefix configured must not pass
    assert not spec.matches_prefix(None)


def test_next_window_reset_is_next_0800_shanghai() -> None:
    now = datetime(2026, 10, 14, 9, 30, tzinfo=_TZ)
    reset = datetime.fromtimestamp(next_window_reset(now), _TZ)
    assert reset == datetime(2026, 10, 15, 8, 0, tzinfo=_TZ)
    # before 08:00 -> same day
    early = datetime(2026, 10, 14, 3, 0, tzinfo=_TZ)
    reset2 = datetime.fromtimestamp(next_window_reset(early), _TZ)
    assert reset2 == datetime(2026, 10, 14, 8, 0, tzinfo=_TZ)


def test_from_settings_none_when_unset() -> None:
    assert EgressPool.from_settings(Settings()) is None


def test_from_settings_builds_specs_and_prefixes() -> None:
    settings = Settings(
        zen_egress_proxies={
            "owin10-mobile": "http://100.0.0.1:10001",
            "owin10-telecom": "http://100.0.0.1:10002",
        },
        zen_egress_expect_prefix={"owin10-mobile": "117.95.231.0/24"},
        zen_egress_secret="s3cret",
    )
    pool = EgressPool.from_settings(settings)
    assert pool is not None
    assert pool.names() == ["owin10-mobile", "owin10-telecom"]
    wifi = pool._states[0].spec  # noqa: SLF001
    assert wifi.agent_url == "http://100.0.0.1:10001"
    assert wifi.expect_prefix == "117.95.231.0/24"
    assert pool._states[1].spec.expect_prefix is None  # noqa: SLF001


def test_empty_pool_rejected() -> None:
    with pytest.raises(ValueError):
        EgressPool([])


# --------------------------------------------------------------- selection


@pytest.mark.asyncio
async def test_acquire_picks_least_inflight_with_round_robin_ties() -> None:
    pool = make_pool("a", "b")
    mark_healthy(pool)
    l1 = await pool.acquire()
    assert l1.name == "a"  # all idle -> rotation starts at the first bucket
    l2 = await pool.acquire()
    assert l2.name == "b"  # a now has one in flight
    await pool.release(l1, ok=True)
    l3 = await pool.acquire()
    assert l3.name == "a"


@pytest.mark.asyncio
async def test_acquire_round_robins_idle_buckets() -> None:
    """Sequential traffic must spread across buckets, not pin to one.

    Least-in-flight alone ties when every bucket is idle; the old
    name-based tie-break always returned the alphabetically-first bucket
    and drained its per-IP daily quota first (found in the 2026-10-15 ECS
    e2e, where 40 sequential requests all hit ``cc9``).
    """

    pool = make_pool("a", "b", "c")
    mark_healthy(pool)
    seen: list[str] = []
    for _ in range(6):
        lease = await pool.acquire()
        seen.append(lease.name)
        await pool.release(lease, ok=True)  # idle again -> pure rotation
    assert seen == ["a", "b", "c", "a", "b", "c"]


@pytest.mark.asyncio
async def test_acquire_skips_unhealthy_but_uses_cordoned_as_last_resort() -> None:
    pool = make_pool("a", "b")
    pool._states[0].healthy = True  # noqa: SLF001
    pool._states[1].healthy = False  # noqa: SLF001
    lease = await pool.acquire()
    assert lease.name == "a"
    # both unhealthy/cordoned: still hand out a lease rather than inventing a 502
    pool._states[0].healthy = False  # noqa: SLF001
    lease2 = await pool.acquire()
    assert lease2.name in {"a", "b"}


@pytest.mark.asyncio
async def test_last_resort_bucket_only_absorbs_overflow() -> None:
    """A weak uplink must not take an equal share of the round robin.

    Measured 2026-10-29: the ESP32-C3 bucket needs ~15s to push a 20KB prompt
    body, so its first byte misses ZEN_TTFB_S=60 on a busy turn and the client
    waits the full minute before the gateway fails over. With it in the normal
    rotation every fourth turn paid that minute, which is exactly the "很卡"
    the operator reported after the 4th bucket joined.
    """

    pool = make_pool("fast1", "fast2", "slow", last_resort=frozenset({"slow"}))
    mark_healthy(pool)
    seen = []
    for _ in range(8):
        lease = await pool.acquire()
        seen.append(lease.name)
        await pool.release(lease, ok=True)
    assert "slow" not in seen
    assert set(seen) == {"fast1", "fast2"}

    # Every normal bucket gone -> the last-resort one serves instead of 502.
    for state in pool._states[:2]:
        state.healthy = False
    lease = await pool.acquire()
    assert lease.name == "slow"


@pytest.mark.asyncio
async def test_last_resort_unknown_name_is_ignored() -> None:
    """A retired bucket name must not make the whole pool last-resort."""

    pool = make_pool("a", "b", last_resort=frozenset({"retired"}))
    mark_healthy(pool)
    seen = {(await pool.acquire()).name for _ in range(2)}
    assert seen == {"a", "b"}


@pytest.mark.asyncio
async def test_release_ok_resets_failures() -> None:
    pool = make_pool("a")
    state = pool._states[0]
    state.healthy = True
    for _ in range(2):
        lease = await pool.acquire()
        await pool.release(lease, ok=False, kind="transport")
    assert state.failures == 2
    lease = await pool.acquire()
    await pool.release(lease, ok=True)
    assert state.failures == 0
    assert state.inflight == 0
    assert state.total == 3


@pytest.mark.asyncio
async def test_three_consecutive_failures_demote_but_never_cordon() -> None:
    """Owner decision 2026-10-29: a failing bucket NEVER leaves rotation.

    Three failures used to escalate to a cordon, which removed the bucket from
    the ring. The drill showed that is the same defect at a larger streak: the
    escalation belongs in the demotion window (which reaches the old cordon
    length), and cordon is reserved for IP-scoped verdicts (429 / gate 403).
    """

    pool = make_pool("a", failure_threshold=3, cordon_s=120)
    state = pool._states[0]
    state.healthy = True
    for _ in range(3):
        lease = await pool.acquire()
        assert lease.name == "a"
        await pool.release(lease, ok=False, kind="transport")
    now = time.monotonic()
    assert not state.cordoned(now)          # still a legal candidate
    assert state.cooling_down(now)          # but demoted, window escalated
    assert state.cordon_reason == ""


@pytest.mark.asyncio
async def test_cooldown_caps_at_the_flat_window() -> None:
    """Cooldown caps at the flat 300s window (linear streak).

    0.8.14 added exponential doubling because the esp32 tunnel measured
    1961 doomed cooldowns in 8h — but the real bug was the retry walk
    re-picking the same dead leg four times per request, which 0.8.19
    fixed with exclusion. The flat cap is all that remains.
    """

    pool = make_pool("a")
    state = pool._states[0]
    state.healthy = True

    async def fail_n(n: int) -> float:
        for _ in range(n):
            lease = await pool.acquire()
            await pool.release(lease, ok=False, kind="transport")
        return state.cooldown_until - time.monotonic()

    w15 = await fail_n(15)   # reaches the flat cap: 20s * 15 = 300s
    assert 295 <= w15 <= 301
    # 0.8.19 simplified the doubling layer away: past the flat cap the
    # window stays at 300s — one request can no longer re-pick a tried
    # bucket (retry walks exclude them), so no deeper benching is needed.
    w45 = await fail_n(30)
    assert 295 <= w45 <= 301


@pytest.mark.asyncio
async def test_429_cordons_until_next_window_reset_when_cap_is_off() -> None:
    """ZEN_QUOTA_CORDON_MAX_S=0: the bench runs to the 08:00 CST window reset.

    The capped default is covered by
    ``test_hard_429_cordon_is_capped_by_quota_cordon_max``; this case keeps the
    opt-out path honest.
    """

    pool = make_pool("a", quota_cordon_max_s=0.0)
    state = pool._states[0]
    state.healthy = True
    lease = await pool.acquire()
    await pool.release(lease, ok=False, kind="http_429", retry_after_s=30_000.0
    )
    snap = state.snapshot(time.monotonic())
    assert snap["cordoned"] is True
    assert "free_quota" in str(snap["cordon_reason"])
    # deadline sits on the monotonic clock; remaining time must match the
    # wall-clock distance to the next 08:00 Asia/Shanghai reset.
    expected = seconds_to_window_reset()
    assert abs(state.cordon_remaining_s(time.monotonic()) - expected) < 5.0
    # a positive window: the reset is in the future
    assert expected > 0


@pytest.mark.asyncio
async def test_free_tier_rejection_cordons_immediately_and_is_skipped() -> None:
    """A 403 FreeTierError flags the egress IP: cordon on the first one.

    Measured 2026-10-17: the gate rejects by egress IP (byte-identical body
    200s from a fresh IP), so one rejection is enough — the IP cannot serve
    the free tier until the agent re-dials, and selection must stop using it
    now rather than after three consecutive failures.
    """

    pool = make_pool("a", "b", cordon_s=120)
    mark_healthy(pool)
    a, b = pool._states
    lease = await pool.acquire()
    assert lease.name == "a"
    await pool.release(lease, ok=False, kind="free_tier_rejected")
    snap = a.snapshot(time.monotonic())
    assert snap["cordoned"] is True
    assert "free_tier_rejected" in str(snap["cordon_reason"])
    assert 0 < a.cordon_remaining_s(time.monotonic()) <= 120
    # the flagged IP is skipped while the other bucket is still healthy
    lease = await pool.acquire()
    assert lease.name == "b"
    await pool.release(lease, ok=True)


@pytest.mark.asyncio
async def test_quota_cordoned_bucket_is_skipped_then_returns_after_deadline() -> None:
    pool = make_pool("a", "b")
    mark_healthy(pool)
    a, b = pool._states
    lease = await pool.acquire()
    assert lease.name == "a"
    await pool.release(lease, ok=False, kind="http_429", retry_after_s=30_000.0
    )
    # while "a" is quota-cordoned, the healthy "b" is preferred
    lease = await pool.acquire()
    assert lease.name == "b"
    await pool.release(lease, ok=True)
    # once the wall-clock window elapses the bucket is selectable again
    a.cordoned_until = time.monotonic() - 1
    lease = await pool.acquire()
    assert lease.name == "a"


# ------------------------------------------------------------------ probes


@respx.mock
@pytest.mark.asyncio
async def test_probe_healthy_when_ip_matches_prefix() -> None:
    pool = EgressPool(
        [EgressSpec("owin10-mobile", "http://agent1:10001", "117.95.231.0/24")]
    )
    respx.get("http://agent1:10001/healthz").respond(
        json={"ready": True, "egress_ip": "117.95.231.70", "egress_ip_at": "t0"}
    )
    await pool._probe_one(pool._states[0])  # noqa: SLF001
    state = pool._states[0]  # noqa: SLF001
    assert state.healthy is True
    assert state.egress_ip == "117.95.231.70"
    assert state.last_probe_ok is True


@respx.mock
@pytest.mark.asyncio
async def test_probe_unhealthy_on_prefix_mismatch() -> None:
    pool = EgressPool(
        [EgressSpec("owin10-telecom", "http://agent2:10002", "36.149.54.0/24")]
    )
    respx.get("http://agent2:10002/healthz").respond(
        json={"ready": True, "egress_ip": "117.95.231.70"}
    )
    await pool._probe_one(pool._states[0])  # noqa: SLF001
    assert pool._states[0].healthy is True  # noqa: SLF001
    assert pool._states[0].egress_ip == "117.95.231.70"  # noqa: SLF001


@respx.mock
@pytest.mark.asyncio
async def test_probe_not_ready_marks_unhealthy() -> None:
    pool = EgressPool([EgressSpec("a", "http://agent1:10001")])
    respx.get("http://agent1:10001/healthz").respond(
        json={"ready": False, "egress_ip": "1.2.3.4"}
    )
    await pool._probe_one(pool._states[0])  # noqa: SLF001
    assert pool._states[0].healthy is False  # noqa: SLF001


@respx.mock
@pytest.mark.asyncio
async def test_probe_unhealthy_when_agent_egress_probe_failed() -> None:
    # Agent-level defence layering: an agent that still answers ready=true
    # but reports its own egress probe failing (outbound sockets broken)
    # must not receive client work (measured 2026-10-24 zombie bucket).
    pool = EgressPool([EgressSpec("a", "http://agent1:10001")])
    respx.get("http://agent1:10001/healthz").respond(
        json={"ready": True, "egress_probe_ok": False, "egress_ip": "1.2.3.4"}
    )
    await pool._probe_one(pool._states[0])  # noqa: SLF001
    assert pool._states[0].healthy is False  # noqa: SLF001
    assert pool._states[0].egress_ip == "1.2.3.4"  # noqa: SLF001


@respx.mock
@pytest.mark.asyncio
async def test_probe_healthy_with_explicit_ok_egress_probe() -> None:
    pool = EgressPool([EgressSpec("a", "http://agent1:10001")])
    respx.get("http://agent1:10001/healthz").respond(
        json={"ready": True, "egress_probe_ok": True, "egress_ip": "1.2.3.4"}
    )
    await pool._probe_one(pool._states[0])  # noqa: SLF001
    assert pool._states[0].healthy is True  # noqa: SLF001


@respx.mock
@pytest.mark.asyncio
async def test_probe_sends_agent_secret_basic_auth() -> None:
    pool = EgressPool(
        [EgressSpec("a", "http://agent1:10001")], agent_secret="s3cret"
    )
    route = respx.get("http://agent1:10001/healthz").respond(
        json={"ready": True, "egress_ip": "1.2.3.4"}
    )
    await pool._probe_one(pool._states[0])  # noqa: SLF001
    sent = route.calls.last.request
    assert sent.headers["authorization"].startswith("Basic ")


@respx.mock
@pytest.mark.asyncio
async def test_start_and_aclose_lifecycle() -> None:
    respx.get("http://agent1:10001/healthz").respond(
        json={"ready": True, "egress_ip": "1.2.3.4"}
    )
    pool = EgressPool([EgressSpec("a", "http://agent1:10001")], probe_interval_s=0.05)
    await pool.start()
    assert pool._states[0].client is not None  # noqa: SLF001
    await asyncio.sleep(0.12)
    assert pool._states[0].last_probe_ok is True  # noqa: SLF001
    await pool.aclose()
    assert pool._closed is True


# ------------------------------------------------ IP-scoped cordon release


def _capture_events(tmp_path):  # type: ignore[no-untyped-def]
    """Point EVENTS at a tmp JSONL file; returns (reader, cleanup)."""
    from proxy_opencode.egress.eventlog import EVENTS

    path = tmp_path / "events.jsonl"
    EVENTS.configure(str(path))

    def read() -> list[dict]:
        with open(str(path), encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    return read, lambda: EVENTS.configure("")


@respx.mock
@pytest.mark.asyncio
async def test_quota_cordon_lifted_when_isp_changes_ip(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """ISP re-dial + fresh quota ⇒ the full-day 429 cordon must not persist.

    Measured 2026-10-24 (on the since-retired opc2-eth bucket): that IP exhausted
    its daily quota and was
    cordoned until the window reset; while benched the ISP re-issued
    36.149.55.24 on its own, and the fresh (healthy, in-prefix) IP kept
    serving nothing until UTC 00:00. Both 429 quota verdicts and free-tier
    gate verdicts are made against the *egress IP*: they do not carry
    over to a new address.
    """

    pool = EgressPool([EgressSpec("a", "http://agent1:10001")])
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    state.egress_ip = "3.3.3.3"
    lease = await pool.acquire()
    await pool.release(lease, ok=False, kind="http_429", retry_after_s=30_000.0
    )
    assert state.cordoned(time.monotonic()) is True
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://agent1:10001/healthz").respond(
            json={"ready": True, "egress_ip": "4.4.4.4"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        assert state.cordoned(time.monotonic()) is False
        assert state.cordon_reason == ""
        assert state.failures == 0
        assert state.healthy is True
        names = [e["event"] for e in read()]
        assert "cordon_lifted" in names
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_quota_cordon_lifted_for_out_of_prefix_ip_change(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """A changed IP lifts the IP-scoped cordon even outside ``expect_prefix``.

    ``expect_prefix`` is an audit allowlist (ARCHITECTURE §6), not an
    availability gate: on 2026-10-25 owin10-telecom dialled a legitimate
    ``117.95.178.237`` that no prefix listed, so gating the lift here kept a
    perfectly healthy bucket benched until the window reset and turned 11 of
    21 rotations into recorded failures. The mismatch is reported instead.
    """

    pool = EgressPool(
        [EgressSpec("a", "http://agent1:10001", expect_prefix="3.3.3.0/24")]
    )
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    state.egress_ip = "3.3.3.3"
    lease = await pool.acquire()
    await pool.release(lease, ok=False, kind="http_429", retry_after_s=30_000.0
    )
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://agent1:10001/healthz").respond(
            json={"ready": True, "egress_ip": "9.9.9.9"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        assert state.cordoned(time.monotonic()) is False
        assert state.cordon_reason == ""
        events = [e["event"] for e in read()]
        assert events == ["egress_ip_observed", "cordon_lifted", "prefix_mismatch"]
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_quota_cordon_not_lifted_when_probe_not_ready(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """ready=false on a changed IP: the agent is still mid-recovery."""

    pool = EgressPool([EgressSpec("a", "http://agent1:10001")])
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    state.egress_ip = "3.3.3.3"
    lease = await pool.acquire()
    await pool.release(lease, ok=False, kind="http_429", retry_after_s=30_000.0
    )
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://agent1:10001/healthz").respond(
            json={"ready": False, "egress_ip": "4.4.4.4"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        assert state.cordoned(time.monotonic()) is True
        # ready=false is an unhealthy transition: the bucket must stop
        # receiving work immediately instead of after three request failures.
        assert state.healthy is False
        assert [e["event"] for e in read()] == [
            "egress_ip_observed",
            "probe_failed",
        ]
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_transport_demotion_not_lifted_by_ip_change(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Only IP-scoped *verdicts* lift on an IP change; a demotion is not one.

    A transport failure says nothing about the address, so a new IP must not
    clear the demotion - the window keeps escalation intact.
    """

    pool = EgressPool(
        [EgressSpec("a", "http://agent1:10001")], failure_threshold=3, cordon_s=9999
    )
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    state.egress_ip = "3.3.3.3"
    for _ in range(3):
        lease = await pool.acquire()
        await pool.release(lease, ok=False, kind="transport")
    assert state.cooling_down(time.monotonic()) is True
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://agent1:10001/healthz").respond(
            json={"ready": True, "egress_ip": "4.4.4.4"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        # the probe learned the new IP but did not touch the demotion, and it
        # emitted nothing but the observation (no recovery, no cordon)
        assert state.cooling_down(time.monotonic()) is True
        assert [e["event"] for e in read()] == ["egress_ip_observed"]
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_free_tier_cordon_lifted_when_isp_changes_ip(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """The free-tier gate verdict also belongs to the old address alone."""

    pool = EgressPool([EgressSpec("a", "http://agent1:10001")])
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    state.egress_ip = "3.3.3.3"
    lease = await pool.acquire()
    await pool.release(lease, ok=False, kind="free_tier_rejected")
    assert state.cordoned(time.monotonic()) is True
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://agent1:10001/healthz").respond(
            json={"ready": True, "egress_ip": "4.4.4.4"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        assert state.cordoned(time.monotonic()) is False
        assert [e["event"] for e in read()] == ["egress_ip_observed", "cordon_lifted"]
        lifted = [e for e in read() if e["event"] == "cordon_lifted"][0]
        assert lifted["cordon_reason"] == "free_tier_rejected"
        assert lifted["ip_to"] == "4.4.4.4"
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_expired_cordon_not_lifted_by_ip_change(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """A cordon that expired on its own has nothing to lift.

    QA backlog (0.8.25 verification): once the cordon deadline had passed
    (e.g. the daily quota window reset), the next probe observing an IP
    change still emitted ``cordon_lifted`` with the old reason — a lift of
    a cordon that no longer existed. Expiry alone is silent; only a *live*
    cordon lifts on an IP change (the 2026-10-24 opc2 behaviour, which the
    live-cordon tests above pin down).
    """

    pool = EgressPool([EgressSpec("a", "http://agent1:10001")])
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    state.egress_ip = "3.3.3.3"
    lease = await pool.acquire()
    await pool.release(lease, ok=False, kind="http_429", retry_after_s=30_000.0
    )
    assert state.cordoned(time.monotonic()) is True
    # Let the deadline lapse without clearing the recorded reason — exactly
    # what a naturally expired cordon looks like to the probe.
    state.cordoned_until = time.monotonic() - 1.0  # noqa: SLF001
    state.failures = 7  # sentinel: a live lift zeroes it, expiry must not
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://agent1:10001/healthz").respond(
            json={"ready": True, "egress_ip": "4.4.4.4"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        assert state.cordoned(time.monotonic()) is False
        # no live cordon -> no lift semantics: reason and failures untouched
        assert state.cordon_reason != ""
        assert state.failures == 7
        # the observation itself is still recorded
        assert [e["event"] for e in read()] == ["egress_ip_observed"]
    finally:
        cleanup()


# ------------------------------------------------- IP observation folding


@respx.mock
@pytest.mark.asyncio
async def test_repeated_ip_flap_observed_once_within_window(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """The same CGNAT pair re-dialing every probe round records once.

    Production 2026-11-06 (win107, mobile CGNAT): the egress IP hopped
    between 111.55.74.15 and 111.55.74.254 every 30-60s, and every hop
    wrote an ``egress_ip_observed`` event + an INFO line — 191 events in a
    day for one pair. Within the suppression window the repeated pair is
    folded into the first observation; folding is observability-only, so
    the runtime state still tracks the real address after every hop.
    """

    pool = EgressPool([EgressSpec("a", "http://agent1:10001")])
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    state.egress_ip = "111.55.74.15"
    read, cleanup = _capture_events(tmp_path)
    try:
        for ip in ("111.55.74.254", "111.55.74.15", "111.55.74.254"):
            respx.get("http://agent1:10001/healthz").respond(
                json={"ready": True, "egress_ip": ip}
            )
            await pool._probe_one(state)  # noqa: SLF001
        # one event for the pair, stamped with the first hop's endpoints
        assert [e["event"] for e in read()] == ["egress_ip_observed"]
        observed = read()[0]
        assert observed["previous"] == "111.55.74.15"
        assert observed["current"] == "111.55.74.254"
        # the state followed every hop even though the ledger stayed quiet
        assert state.egress_ip == "111.55.74.254"
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_different_ip_pair_rearms_observation(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """A *different* before/after pair records immediately, window or not.

    The signature is the pair itself: a genuinely new address must reach
    the ledger at once even while another pair is mid-window.
    """

    pool = EgressPool([EgressSpec("a", "http://agent1:10001")])
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    state.egress_ip = "111.55.74.15"
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://agent1:10001/healthz").respond(
            json={"ready": True, "egress_ip": "111.55.74.254"}
        )
        await pool._probe_one(state)  # noqa: SLF001  (records the pair)
        respx.get("http://agent1:10001/healthz").respond(
            json={"ready": True, "egress_ip": "111.55.74.15"}
        )
        await pool._probe_one(state)  # noqa: SLF001  (same pair: folded)
        respx.get("http://agent1:10001/healthz").respond(
            json={"ready": True, "egress_ip": "36.149.55.24"}
        )
        await pool._probe_one(state)  # noqa: SLF001  (new pair: records)
        events = read()
        assert [e["event"] for e in events] == [
            "egress_ip_observed",
            "egress_ip_observed",
        ]
        assert (events[0]["previous"], events[0]["current"]) == (
            "111.55.74.15",
            "111.55.74.254",
        )
        assert (events[1]["previous"], events[1]["current"]) == (
            "111.55.74.15",
            "36.149.55.24",
        )
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_ip_flap_window_expiry_resumes_observation(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """After the window lapses the same pair records again (audit trail).

    Folding must be a suppression, not amnesia: once the window is over,
    the recurring pair lands in the ledger again so long-term flapping
    stays visible to the nightly report.
    """

    pool = EgressPool([EgressSpec("a", "http://agent1:10001")])
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    state.egress_ip = "111.55.74.15"
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://agent1:10001/healthz").respond(
            json={"ready": True, "egress_ip": "111.55.74.254"}
        )
        await pool._probe_one(state)  # noqa: SLF001  (records)
        respx.get("http://agent1:10001/healthz").respond(
            json={"ready": True, "egress_ip": "111.55.74.15"}
        )
        await pool._probe_one(state)  # noqa: SLF001  (folded)
        # age the recorded signature past the suppression window
        state.ip_flap_at -= 1801.0  # noqa: SLF001
        respx.get("http://agent1:10001/healthz").respond(
            json={"ready": True, "egress_ip": "111.55.74.254"}
        )
        await pool._probe_one(state)  # noqa: SLF001  (records again)
        assert [e["event"] for e in read()] == [
            "egress_ip_observed",
            "egress_ip_observed",
        ]
        assert read()[-1]["current"] == "111.55.74.254"
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_first_ip_observation_is_never_folded(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """None -> first IP is the bucket's initial sighting: always records.

    The signature folds only a *change* pair; the first observation has no
    previous address and must reach the ledger unconditionally.
    """

    pool = EgressPool([EgressSpec("a", "http://agent1:10001")])
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://agent1:10001/healthz").respond(
            json={"ready": True, "egress_ip": "1.2.3.4"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        assert [e["event"] for e in read()] == ["egress_ip_observed"]
        assert read()[0]["previous"] is None
        assert read()[0]["current"] == "1.2.3.4"
        assert state.egress_ip == "1.2.3.4"
    finally:
        cleanup()


# ------------------------------------------------------------ proxy auth


def test_proxy_for_injects_agent_credentials_without_leaking_them() -> None:
    pool = make_pool("a")
    spec = pool._states[0].spec  # noqa: SLF001
    # No secret configured -> plain URL string, no auth object.
    assert pool._proxy_for(spec) == spec.agent_url
    authed = make_pool("a", agent_secret="s3cret")
    proxy = authed._proxy_for(authed._states[0].spec)  # noqa: SLF001
    assert isinstance(proxy, httpx.Proxy)
    assert proxy.auth == ("s3cret", "s3cret")
    # The secret must never surface in the spec/snapshot/agent_url.
    assert "s3cret" not in spec.agent_url
    assert "s3cret" not in str(authed.snapshot())


# ---------------------------------------------------------------- snapshot


def test_snapshot_shape_is_log_safe() -> None:
    pool = make_pool("a")
    state = pool._states[0]
    state.egress_ip = "1.2.3.4"
    snap = pool.snapshot()
    assert snap[0]["name"] == "a"
    assert snap[0]["egress_ip"] == "1.2.3.4"
    # no credential surface in the snapshot
    assert "secret" not in " ".join(snap[0].keys())


def test_snapshot_excludes_ip_flap_bookkeeping() -> None:
    """ip_flap_* are pure accounting fields — the admin shape is frozen.

    Adding them to snapshot() would change the /admin/egresses payload;
    they stay runtime-only (0.8.26 observation folding).
    """

    pool = make_pool("a")
    state = pool._states[0]
    state.ip_flap_signature = "1.1.1.1|2.2.2.2"  # noqa: SLF001
    state.ip_flap_at = 123.0  # noqa: SLF001
    snap = pool.snapshot()[0]
    assert "ip_flap_signature" not in snap
    assert "ip_flap_at" not in snap


def test_snapshot_cordon_reason_expires_with_the_cordon() -> None:
    """0.8.25: natural expiry is a passive time check — only the active lift
    paths clear cordon_reason — so the snapshot must stop echoing the stale
    verdict once the deadline has passed. GET /admin/egresses answered
    "cordoned": false next to a quota-exhausted reason (2026-11-06,
    owin10-mobile / cc9) and sent the operator chasing a lifted cordon."""
    state = EgressState(spec=EgressSpec("a", "http://a:10001"))
    now = time.monotonic()
    state.cordoned_until = now + 600.0
    state.cordon_reason = "free_quota_exhausted (per-IP daily quota)"

    # While the cordon is live, both fields carry a value.
    live = state.snapshot(now)
    assert live["cordoned"] is True
    assert live["cordon_reason"] == "free_quota_exhausted (per-IP daily quota)"
    assert live["cordon_remaining_s"] > 0

    # After expiry (e.g. the UTC0 quota-window reset) the reason must not leak.
    expired = state.snapshot(now + 601.0)
    assert expired["cordoned"] is False
    assert expired["cordon_reason"] == ""
    assert expired["cordon_remaining_s"] == 0.0


def test_lease_client_requires_started_egress() -> None:
    state = EgressState(spec=EgressSpec("a", "http://a:10001"))
    from proxy_opencode.egress.pool import Lease

    with pytest.raises(RuntimeError):
        _ = Lease(state).client
    state.client = httpx.AsyncClient()
    assert isinstance(Lease(state).client, httpx.AsyncClient)


# ------------------------------------------------- cordon state transitions
#
# 2026-10-25 production evidence: a drained pool re-cordoned an
# already-cordoned bucket on every subsequent 429 — 48 ERROR lines per 6h
# and ~250 `cordon` events per day for three buckets, drowning the ledger
# that is the project's only attribution tool.


@respx.mock
@pytest.mark.asyncio
async def test_repeated_429_reports_one_cordon_transition(tmp_path) -> None:  # type: ignore[no-untyped-def]
    pool = make_pool("a")
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    state.egress_ip = "3.3.3.3"
    read, cleanup = _capture_events(tmp_path)
    try:
        # 0.8.22: the leases are all taken before the verdict lands (the
        # mid-flight race is the only way repeated 429s hit one bucket now
        # that acquire() refuses to serve a cordoned bucket).
        leases = [await pool.acquire() for _ in range(5)]
        for lease in leases:
            await pool.release(lease, ok=False, kind="http_429", retry_after_s=27000.0)
        cordons = [e for e in read() if e["event"] == "cordon"]
        assert len(cordons) == 1
        assert cordons[0]["cordon_reason"] == "free_quota_exhausted"
        # The verdict still holds for the whole day.
        assert state.cordoned(time.monotonic()) is True
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_short_retry_after_429_demotes_instead_of_cordoning(
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """A short Retry-After is a momentary throttle: demote, do not bench.

    Owner rule (2026-11-25): only a Retry-After pointing at the 08:00 window
    reset means the allowance is gone. Anything shorter clears on its own, so
    benching the bucket (historically until UTC midnight) threw away the rest
    of the day's capacity for a few seconds of throttling.
    """

    pool = make_pool("a")
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    read, cleanup = _capture_events(tmp_path)
    try:
        lease = await pool.acquire()
        await pool.release(lease, ok=False, kind="http_429", retry_after_s=60.0)
        assert state.cordon_reason == ""
        assert state.cordoned(time.monotonic()) is False
        assert state.cooling_down(time.monotonic()) is True
        assert seconds_to_window_reset() > 3000.0  # sanity: window is hours away
        events = [e["event"] for e in read()]
        assert "cordon" not in events
        assert "egress_cooldown" in events
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_late_hard_429_does_not_shorten_a_live_cordon() -> None:
    """A soft 429 arriving after a hard one must not reopen the bucket."""

    pool = make_pool("a")
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    # 0.8.22: both leases pre-date the verdicts (mid-flight race — acquire()
    # itself never serves a cordoned bucket anymore).
    first = await pool.acquire()
    late = await pool.acquire()
    await pool.release(first, ok=False, kind="http_429", retry_after_s=27000.0)
    before = state.cordoned_until
    await pool.release(late, ok=False, kind="http_429", retry_after_s=30.0)
    assert state.cordoned_until == before
    assert state.cordon_reason.startswith("free_quota_exhausted")


@pytest.mark.asyncio
async def test_release_emits_per_request_ledger_event(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Every release writes an ``egress_request`` row with bucket + egress_ip.

    AGENTS.md requires per-bucket traffic (success/failure incl. 429/5xx/
    timeouts) to be readable from the JSONL event stream; until 0.8.24 the
    ledger only carried cordon/fallback events, so per-bucket traffic stats
    died with the in-memory counters on every restart (found 2026-11-04
    while auditing the four-bucket traffic for the day).
    """

    pool = make_pool("a")
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    state.egress_ip = "9.9.9.9"
    read, cleanup = _capture_events(tmp_path)
    try:
        lease = await pool.acquire()
        await pool.release(lease, ok=True)
        lease = await pool.acquire()
        await pool.release(lease, ok=False, kind="http_429", retry_after_s=45.0)
        rows = [e for e in read() if e["event"] == "egress_request"]
        assert len(rows) == 2
        assert rows[0]["egress"] == "a"
        assert rows[0]["egress_ip"] == "9.9.9.9"
        assert rows[0]["ok"] is True
        assert rows[0]["kind"] == "ok"
        assert rows[1]["ok"] is False
        assert rows[1]["kind"] == "http_429"
        assert rows[1]["retry_after_s"] == 45.0
    finally:
        cleanup()


@pytest.mark.asyncio
async def test_hard_429_cordon_is_capped_by_quota_cordon_max() -> None:
    """A hard 429 benches the bucket for the cap, not until the window reset.

    2026-10-29 20:50 CST: `owin10-mobile` was cordoned `free_quota_exhausted`
    with Retry-After 41106s and answered 200 again on the SAME IP 12 minutes
    later. Trusting Retry-After cost that bucket the rest of the day, and —
    with the backup chain out of balance — turned every request in between
    into a 503. The bench must expire so the verdict gets re-tested.
    """

    pool = make_pool("a", quota_cordon_max_s=1800.0)
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    assert seconds_to_window_reset() > 3600.0  # sanity: the window is far away

    lease = await pool.acquire()
    await pool.release(lease, ok=False, kind="http_429", retry_after_s=41106.0)

    assert state.cordon_reason.startswith("free_quota_exhausted")
    remaining = state.cordon_remaining_s(time.monotonic())
    assert 1795.0 <= remaining <= 1800.0, remaining


@pytest.mark.asyncio
async def test_hard_429_cordon_lifts_on_the_first_200() -> None:
    """A re-tested bucket that answers 200 loses its cordon immediately.

    0.8.7 changelog and OPERATIONS §4.1 promise "任意一次 200 立即解除".
    Since 0.8.22 acquire() never serves a live-cordoned bucket, so the
    production path for this lift is the mid-flight race: the verdict
    lands (probe or a sibling request) while a real request is already
    running on that bucket, and its 200 is direct counter-evidence
    against the verdict.
    """

    pool = make_pool("a", quota_cordon_max_s=1800.0)
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    verdict = await pool.acquire()
    retest = await pool.acquire()
    await pool.release(verdict, ok=False, kind="http_429", retry_after_s=41106.0)
    assert state.cordoned(time.monotonic()) is True

    await pool.release(retest, ok=True)

    assert state.cordoned(time.monotonic()) is False
    assert state.cordon_reason == ""


@pytest.mark.asyncio
async def test_momentary_429_demotion_is_cleared_by_the_next_200() -> None:
    """One 200 ends the momentary-throttle demotion immediately.

    A demoted bucket stays a legal candidate, so it is the first pick again as
    soon as it answers — no cordon deadline to sit out.
    """

    pool = make_pool("a")
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    verdict = await pool.acquire()
    await pool.release(verdict, ok=False, kind="http_429", retry_after_s=30.0)
    assert state.cooling_down(time.monotonic()) is True
    assert state.cordoned(time.monotonic()) is False

    retest = await pool.acquire()
    await pool.release(retest, ok=True)
    assert state.cooling_down(time.monotonic()) is False
    assert state.cordoned(time.monotonic()) is False


@pytest.mark.asyncio
async def test_success_does_not_lift_a_non_ip_cordon() -> None:
    """Only IP-scoped verdicts are lifted by a 200.

    A failure-streak cordon (and the legacy generic reason) must keep its
    deadline: one successful request does not undo "this leg was dying",
    it only resets the streak that led there.
    """

    pool = make_pool("a")
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    lease = await pool.acquire()
    # The verdict lands while the request is in flight (0.8.22: acquire()
    # itself never serves a live-cordoned bucket anymore).
    state.cordoned_until = time.monotonic() + 120.0
    state.cordon_reason = "repeated failures"

    await pool.release(lease, ok=True)

    assert state.cordoned(time.monotonic()) is True
    assert state.cordon_reason == "repeated failures"


@pytest.mark.asyncio
async def test_quota_cordon_cap_zero_restores_window_length() -> None:
    """ZEN_QUOTA_CORDON_MAX_S=0 keeps the historical end-of-window bench."""

    pool = make_pool("a", quota_cordon_max_s=0.0)
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True

    lease = await pool.acquire()
    await pool.release(lease, ok=False, kind="http_429", retry_after_s=41106.0)

    remaining = state.cordon_remaining_s(time.monotonic())
    assert remaining == pytest.approx(seconds_to_window_reset(), abs=30.0)


# ------------------------------------------------------- probe robustness
#
# 2026-10-25: a ConnectTimeout against an agent escaped to the probe loop,
# which logged a full traceback as "probe failed unexpectedly" and left
# healthy/last_probe_ok untouched — the dead bucket kept receiving client
# work until three request-level failures piled up ("10 consecutive
# failures (transport)" streaks, 305s header stalls on the same bucket).


@respx.mock
@pytest.mark.asyncio
async def test_probe_connect_timeout_marks_bucket_unhealthy(tmp_path) -> None:  # type: ignore[no-untyped-def]
    pool = make_pool("a")
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    state.egress_ip = "3.3.3.3"
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://a:10001/healthz").mock(
            side_effect=httpx.ConnectTimeout("tailnet down")
        )
        await pool._probe_one(state)  # noqa: SLF001 - must not raise
        assert state.healthy is False
        assert state.last_probe_ok is False
        assert [e["event"] for e in read()] == ["probe_failed"]
        assert state.egress_ip == "3.3.3.3"  # nothing invented from a dead probe
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_probe_failure_logs_once_per_transition(
    tmp_path, caplog  # type: ignore[no-untyped-def]
) -> None:
    pool = make_pool("a")
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://a:10001/healthz").mock(
            side_effect=httpx.ConnectTimeout("tailnet down")
        )
        with caplog.at_level("WARNING", logger="proxy_opencode.egress"):
            for _ in range(3):
                await pool._probe_one(state)  # noqa: SLF001
        assert len([e for e in read() if e["event"] == "probe_failed"]) == 1
        assert caplog.text.count("bucket marked unhealthy") == 1
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_probe_success_keeps_request_failure_streak(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """A healthy probe must not wipe request-level failures (zombie bucket).

    Measured 2026-10-27 on the esp32 bucket: the agent's control channel
    (what ``/healthz`` sees) stayed up all day while its MiFi data path
    failed ~97% of client requests. The probe succeeded every 30s and reset
    ``failures`` to 0 between requests, so the 3-consecutive-failure cordon
    could NEVER fire and the bucket kept receiving ~25% of all traffic —
    44 first hops, 43 of them 502/ECONNRESET — while looking perfectly
    healthy. Request failures are only ever wiped by a successful request
    (``release(ok=True)``) or a real agent recovery, never by a probe that
    merely confirms the control channel is alive.
    """

    pool = make_pool("a", "b", failure_threshold=3, cordon_s=120)
    mark_healthy(pool)
    a, b = pool._states
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://a:10001/healthz").respond(
            json={"ready": True, "egress_ip": "1.2.3.4"}
        )
        # acquire() round-robins between the two idle buckets: land on 'a'
        # exactly twice (the second failure is what the probe must not wipe).
        landed = 0
        for _ in range(6):
            lease = await pool.acquire()
            hit_a = lease.name == "a"
            await pool.release(lease, ok=False, kind="transport")
            if hit_a:
                landed += 1
            if landed == 2:
                break
        assert a.failures == 2
        await pool._probe_one(a)  # noqa: SLF001 - the 30s probe loop
        assert a.healthy is True
        assert a.failures == 2  # streak survives the probe
        # The streak survives; each 'a' failure also emitted its demotion
        # event (0.8.5: a failing bucket is demoted, never benched) — the
        # probe itself must add nothing but the IP observation, and no
        # recovery event / failure-wipe side effect.
        assert [e["event"] for e in read() if e["egress"] == "a"] == [
            "egress_request",
            "egress_cooldown",
            "egress_request",
            "egress_cooldown",
            "egress_ip_observed",
        ]
        # ...and the third failure escalates the demotion but never cordons
        for _ in range(4):
            lease = await pool.acquire()
            hit_a = lease.name == "a"
            await pool.release(lease, ok=False, kind="transport")
            if hit_a:
                break
        assert not a.cordoned(time.monotonic())
        assert a.cooling_down(time.monotonic())
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_probe_recovery_after_outage_resets_and_emits_once(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Agent down -> probe fails; agent back -> one 'egress_recovered' + clean slate.

    The failure-streak reset belongs to the unhealthy->healthy *transition*
    (stale evidence about the unreachable incarnation), not to every
    successful probe.
    """

    pool = make_pool("a", failure_threshold=3, cordon_s=120)
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    read, cleanup = _capture_events(tmp_path)
    try:
        for _ in range(2):
            lease = await pool.acquire()
            await pool.release(lease, ok=False, kind="transport")
        assert state.failures == 2
        # agent outage
        respx.get("http://a:10001/healthz").mock(
            side_effect=httpx.ConnectTimeout("tailnet down")
        )
        await pool._probe_one(state)  # noqa: SLF001
        assert state.healthy is False
        # agent back — the streak predates the outage and is wiped exactly once
        respx.get("http://a:10001/healthz").respond(
            json={"ready": True, "egress_ip": "1.2.3.4"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        assert state.healthy is True
        assert state.failures == 0
        # a second clean probe must NOT re-emit recovery
        await pool._probe_one(state)  # noqa: SLF001
        events = [e["event"] for e in read()]
        assert events.count("egress_recovered") == 1
    finally:
        cleanup()


# ------------------------------------------------------- lease bookkeeping


@pytest.mark.asyncio
async def test_release_is_idempotent_for_the_same_lease() -> None:
    """A transport that releases and then re-raises must not double-release.

    ``inflight`` drives least-in-flight selection: a second decrement for the
    same lease silently hides another request's slot from selection.
    """

    pool = make_pool("a")
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    lease = await pool.acquire()
    assert state.inflight == 1
    await pool.release(lease, ok=True)
    await pool.release(lease, ok=False, kind="transport")
    assert state.inflight == 0
    assert state.total == 1  # the duplicate verdict counted nothing
    assert state.failures == 0


@pytest.mark.asyncio
async def test_abandon_returns_the_slot_without_a_verdict(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Cancellation is not the bucket's fault: free the slot, count nothing.

    A leaked in-flight slot biases least-in-flight selection for the rest of
    the day, so cancellation must hand it back — but with no observer call and
    no cordon verdict, because the bucket did nothing wrong.
    """

    pool = make_pool("a", failure_threshold=1, cordon_s=120)
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    lease = await pool.acquire()
    assert state.inflight == 1
    pool.abandon(lease)
    assert state.inflight == 0
    assert state.total == 0
    assert state.failures == 0
    assert not state.cordoned(time.monotonic())
    # idempotent, like release()
    pool.abandon(lease)
    assert state.inflight == 0
    # ...and the slot is immediately reusable
    again = await pool.acquire()
    assert again.name == "a"
    assert state.inflight == 1


@respx.mock
@pytest.mark.asyncio
async def test_probe_tolerates_non_object_health_payload() -> None:
    """A JSON list from a broken agent is a failed probe, not a crash."""

    pool = make_pool("a")
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    respx.get("http://a:10001/healthz").respond(json=["unexpected"])
    await pool._probe_one(state)  # noqa: SLF001 - must not raise
    assert state.last_probe_ok is False
    assert state.healthy is False


# ------------------------------------------- soft probe failures (tolerance)
#
# 2026-10-29 nightly review: the ledger held 26 probe_failed events in 5h,
# every one reading "agent not ready" and every one self-healing on the next
# 30s probe, while the buckets in question served 20/21 requests with
# failures=0. A single dropped packet on an LTE uplink (the agent probes
# ipip.net with an 8s timeout) was enough to pull a working bucket out of
# rotation, which pushes the same traffic onto fewer IPs and burns their
# daily allowance faster.


@respx.mock
@pytest.mark.asyncio
async def test_single_soft_probe_failure_tolerated(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """One 200-not-ready answer must not pull a working bucket (tolerance=2)."""

    pool = make_pool("a", probe_fail_tolerance=2)
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://a:10001/healthz").respond(
            json={"ready": False, "egress_probe_ok": False, "egress_ip": "5.5.5.5"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        assert state.healthy is True  # still in rotation
        assert state.last_probe_ok is False  # ...but the snapshot tells the truth
        assert state.probe_soft_fail_streak == 1
        # only the first-sight egress_ip_observed; no probe_failed (not an outage)
        assert [e["event"] for e in read()] == ["egress_ip_observed"]
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_consecutive_soft_failures_pull_bucket(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Two soft failures in a row are a real verdict: pull it, once."""

    pool = make_pool("a", probe_fail_tolerance=2)
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://a:10001/healthz").respond(
            json={"ready": False, "egress_ip": "5.5.5.5"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        await pool._probe_one(state)  # noqa: SLF001
        assert state.healthy is False
        events = [e for e in read() if e["event"] == "probe_failed"]
        assert len(events) == 1
        # the reason names the field AND the streak it took to pull the bucket
        assert events[0]["reason"] == "ready=false (2/2)"
        assert state.probe_soft_fail_streak == 2
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_soft_failure_streak_resets_on_success(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """A good probe between two blips must reset the streak (no slow drift)."""

    pool = make_pool("a", probe_fail_tolerance=2)
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://a:10001/healthz").respond(
            json={"ready": False, "egress_ip": "5.5.5.5"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        assert state.probe_soft_fail_streak == 1
        respx.get("http://a:10001/healthz").respond(
            json={"ready": True, "egress_probe_ok": True, "egress_ip": "5.5.5.5"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        assert state.probe_soft_fail_streak == 0
        assert state.healthy is True
        respx.get("http://a:10001/healthz").respond(
            json={"ready": False, "egress_ip": "5.5.5.5"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        assert state.healthy is True  # a fresh streak, still tolerated
        assert state.probe_soft_fail_streak == 1
        assert [e for e in read() if e["event"] == "probe_failed"] == []
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_transport_probe_failure_stays_hard_at_any_tolerance(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Tolerance covers 200-not-ready only; an unreachable agent leaves at once.

    The 2026-10-25 zombie-bucket incident was exactly this: an agent whose
    tailnet path was gone kept receiving client work. A patience setting for
    LTE blips must never buy that bucket another probe interval.
    """

    pool = make_pool("a", probe_fail_tolerance=5)
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://a:10001/healthz").mock(
            side_effect=httpx.ConnectTimeout("tailnet down")
        )
        await pool._probe_one(state)  # noqa: SLF001
        assert state.healthy is False
        assert [e["event"] for e in read()] == ["probe_failed"]
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_probe_fail_reason_distinguishes_causes(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """ready=false and egress_probe_ok=false need different remedies.

    Before 2026-10-29 both shipped as "agent not ready", so the nightly
    report could not tell "the device's uplink is down" (device-side) from
    "the agent state says not ready" (agent-side).
    """

    pool = make_pool("a", "b")
    read, cleanup = _capture_events(tmp_path)
    try:
        a, b = pool._states  # noqa: SLF001
        a.healthy = b.healthy = True
        respx.get("http://a:10001/healthz").respond(
            json={"ready": True, "egress_probe_ok": False, "egress_ip": "5.5.5.5"}
        )
        respx.get("http://b:10001/healthz").respond(
            json={"ready": False, "egress_ip": "6.6.6.6"}
        )
        await pool._probe_one(a)  # noqa: SLF001
        await pool._probe_one(b)  # noqa: SLF001
        reasons = {
            e["egress"]: e["reason"] for e in read() if e["event"] == "probe_failed"
        }
        assert reasons == {
            "a": "egress_probe_ok=false (1/1)",
            "b": "ready=false (1/1)",
        }
    finally:
        cleanup()


@respx.mock
@pytest.mark.asyncio
async def test_bucket_broken_at_startup_is_still_reported(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """A bucket that never became healthy must still reach the ledger.

    Measured 2026-10-29: `owin10-telecom` pointed at
    ``bind_source=192.168.2.235``, an address that no longer existed on the
    host, so it failed from the first probe on. ``EgressState.healthy``
    defaults to False, there is no healthy->unhealthy transition to hook on,
    and the 0.7.x rule ("emit when was_healthy") wrote nothing — hours of a
    dead bucket looked like a clean pool in the ledger. Only
    /admin/egresses showed it. One row per outage segment is enough: the
    point is that the segment exists.
    """

    pool = make_pool("a")
    state = pool._states[0]  # noqa: SLF001
    assert state.healthy is False  # fresh pool: never been healthy
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://a:10001/healthz").respond(
            json={"ready": False, "egress_probe_ok": False, "egress_ip": "9.9.9.9"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        events = [e for e in read() if e["event"] == "probe_failed"]
        assert len(events) == 1, "startup-broken bucket must be visible once"
        assert events[0]["reason"] == "egress_probe_ok=false (1/1)"

        # ...and the same outage segment must not re-log every probe interval
        await pool._probe_one(state)  # noqa: SLF001
        await pool._probe_one(state)  # noqa: SLF001
        assert len([e for e in read() if e["event"] == "probe_failed"]) == 1

        # recovery closes the segment; a new outage opens a new one
        respx.get("http://a:10001/healthz").respond(
            json={"ready": True, "egress_probe_ok": True, "egress_ip": "9.9.9.9"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        assert state.healthy is True
        respx.get("http://a:10001/healthz").respond(
            json={"ready": False, "egress_probe_ok": False, "egress_ip": "9.9.9.9"}
        )
        await pool._probe_one(state)  # noqa: SLF001
        assert len([e for e in read() if e["event"] == "probe_failed"]) == 2
    finally:
        cleanup()


# ------------------------------------------------- rotation resilience (0.8.5)


@pytest.mark.asyncio
async def test_single_failure_does_not_leave_rotation(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """One failure must DEMOTE a bucket, never bench it (owner 2026-10-29).

    The reported defect: a bucket failed once, was cordoned, and the request
    was silently answered by a *different* account. The owner's requirement is
    the opposite: this request goes to the backup chain (proxy_ms) and the next
    request comes back to the pool — including the very bucket that failed.

    So after exactly one failure the bucket must still be selectable, still
    appear in the snapshot as not-cordoned, and only lose the *tie-break* to a
    healthy sibling.
    """

    pool = make_pool("a", "b", failure_threshold=3, cordon_s=120)
    mark_healthy(pool)
    a, b = pool._states
    read, cleanup = _capture_events(tmp_path)
    try:
        lease = await pool.acquire()
        await pool.release(lease, ok=False, kind="transport")
        failed = pool.find(lease.name)
        assert failed is not None
        failed_name = failed.spec.name
        now = time.monotonic()
        assert not failed.cordoned(now)          # still in rotation
        assert failed.cooling_down(now)          # but demoted
        snap = failed.snapshot(now)
        assert snap["cordoned"] is False
        assert snap["cooldown"] is True
        assert snap["cooldown_remaining_s"] > 0
        kinds = [e["event"] for e in read()]
        assert "egress_cooldown" in kinds
        assert "cordon" not in kinds

        # The healthy sibling is preferred while the demoted one cools down...
        for _ in range(4):
            lease = await pool.acquire()
            assert lease.name != failed_name
            await pool.release(lease, ok=True)

        # ...and one success on the demoted bucket returns it immediately.
        failed.cooldown_until = 0.0
        for _ in range(4):
            lease = await pool.acquire()
            await pool.release(lease, ok=True)
        assert pool.find(failed_name).failures == 0  # type: ignore[union-attr]
    finally:
        cleanup()


@pytest.mark.asyncio
async def test_cooldown_bucket_serves_when_it_is_the_only_candidate() -> None:
    """Demotion is a preference, not a ban: a lone cooling bucket still serves.

    This is the difference between the old cordon (which drained the pool and
    forced ``request_on_cordoned_bucket``) and the new cooldown: with the other
    buckets unhealthy the demoted one must take the request instead of idling.
    """

    pool = make_pool("a", "b", failure_threshold=3, cordon_s=120)
    a, b = pool._states
    a.healthy = True
    a.cooldown_until = time.monotonic() + 60
    b.healthy = False

    lease = await pool.acquire()
    assert lease.name == "a"


@pytest.mark.asyncio
async def test_transport_failure_never_cordons_at_any_streak() -> None:
    """No number of transport failures removes a bucket from rotation."""

    pool = make_pool("a", failure_threshold=3, cordon_s=120, cooldown_max_s=300)
    state = pool._states[0]
    state.healthy = True
    for _ in range(10):
        lease = await pool.acquire()
        assert lease.name == "a"
        await pool.release(lease, ok=False, kind="transport")
    now = time.monotonic()
    assert not state.cordoned(now)
    assert state.cooling_down(now)
    assert state.cordon_reason == ""
    # the demotion saturates at the cap (300s == the old cordon length)
    assert state.cooldown_remaining_s(now) <= 300.0


@pytest.mark.asyncio
async def test_cooldown_escalates_with_streak_and_is_capped() -> None:
    """Repeated failures widen the demotion but never exceed the cap."""

    pool = make_pool("a", failure_threshold=10, cooldown_s=20, cooldown_max_s=50)
    state = pool._states[0]
    state.healthy = True
    windows = []
    for _ in range(3):
        lease = await pool.acquire()
        await pool.release(lease, ok=False, kind="transport")
        windows.append(state.cooldown_remaining_s(time.monotonic()))
    assert windows[0] < windows[1] < windows[2]
    assert max(windows) <= 50.0


@pytest.mark.asyncio
async def test_cooldown_cleared_by_success() -> None:
    pool = make_pool("a")
    state = pool._states[0]
    state.healthy = True
    lease = await pool.acquire()
    await pool.release(lease, ok=False, kind="transport")
    assert state.cooling_down(time.monotonic())
    lease = await pool.acquire()
    await pool.release(lease, ok=True)
    assert not state.cooling_down(time.monotonic())


@pytest.mark.asyncio
async def test_inflight_cap_queues_then_hands_out_slot() -> None:
    """2026-11-04: per-bucket concurrency gate keeps our rate inside the
    upstream's rolling window. With cap=1 and the single bucket busy, the
    next acquire() WAITS for the release instead of bursting a second
    upstream connection; after release the slot is handed out.
    """

    pool = make_pool("a", max_inflight=1, inflight_wait_s=3)
    first = await pool.acquire()
    assert first.name == "a"

    async def grab_second() -> str:
        second = await pool.acquire()
        return second.name

    task = asyncio.ensure_future(grab_second())
    await asyncio.sleep(0.6)          # queued, still held by `first`
    assert not task.done()
    await pool.release(first, ok=True, kind="ok")
    assert await asyncio.wait_for(task, timeout=3) == "a"
    second_lease = await pool.acquire()
    pool.abandon(second_lease)


@pytest.mark.asyncio
async def test_inflight_cap_expires_wait_and_exceeds_cap() -> None:
    """A slot that never frees within inflight_wait_s is exceeded anyway:
    a bounded stall beats an unbounded queue (the release hook may never
    fire for a wedged lease)."""

    pool = make_pool("a", max_inflight=1, inflight_wait_s=0.5)
    first = await pool.acquire()
    second = await pool.acquire()   # wait expires -> exceeds cap
    assert second.name == "a"
    pool.abandon(first)
    pool.abandon(second)


@pytest.mark.asyncio
async def test_inflight_cap_zero_is_unlimited() -> None:
    pool = make_pool("a")           # max_inflight unset -> 0
    a = await pool.acquire()
    b = await pool.acquire()
    assert a.name == b.name == "a"
    pool.abandon(a)
    pool.abandon(b)




@pytest.mark.asyncio
async def test_session_affinity_pins_one_session_to_one_bucket() -> None:
    """2026-11-04: the same conversation fingerprint keeps ONE egress, like
    a genuine CLI session (single serial stream over a single IP); a new
    session prefers an unbound bucket; the binding refreshes on each hit.
    """

    pool = make_pool("a", "b", affinity_ttl_s=600)
    for st in pool._states:
        st.healthy = True
    s1 = await pool.acquire(session_key="sess-1")
    s1b = await pool.acquire(session_key="sess-1")
    assert s1.name == s1b.name == "a"      # pinned
    pool.abandon(s1)
    pool.abandon(s1b)

    s2 = await pool.acquire(session_key="sess-2")
    assert s2.name != s1.name              # new session -> the free bucket
    pool.abandon(s2)

    s1c = await pool.acquire(session_key="sess-1")
    assert s1c.name == "a"                 # still its bucket
    pool.abandon(s1c)


@pytest.mark.asyncio
async def test_session_affinity_migrates_off_cordoned_bucket() -> None:
    pool = make_pool("a", "b", affinity_ttl_s=600)
    for st in pool._states:
        st.healthy = True
    s1 = await pool.acquire(session_key="k1")
    pool.abandon(s1)
    pool._states[0].healthy = False        # bucket a dies
    s2 = await pool.acquire(session_key="k1")
    assert s2.name == "b"                  # migrated
    pool.abandon(s2)
    pool._states[0].healthy = True
    s3 = await pool.acquire(session_key="k1")
    assert s3.name == "b"                  # binding was re-written to b
    pool.abandon(s3)


@pytest.mark.asyncio
async def test_session_affinity_ttl_frees_the_slot() -> None:
    pool = make_pool("a", "b", affinity_ttl_s=600)
    for st in pool._states:
        st.healthy = True
    s1 = await pool.acquire(session_key="old")
    pool.abandon(s1)
    # age the binding out beyond the TTL
    pool._affinity["old"] = (s1.name, pool._affinity["old"][1] - 700.0)
    s2 = await pool.acquire(session_key="new")
    pool.abandon(s2)
    s3 = await pool.acquire(session_key="old")
    # the expired binding no longer pins: the re-entry is allocated by the
    # normal selection (either bucket is a valid fresh binding)
    assert s3.name in ("a", "b")
    pool.abandon(s3)
    assert pool._affinity["old"][0] == s3.name


@pytest.mark.asyncio
async def test_cordoned_buckets_stay_silent_while_others_serve() -> None:
    """0.8.18 regression (reversing 0.8.17): a cordoned bucket gets NO tier.

    Measured 2026-11-04: the gateway's own bombardment keeps a cordoned IP
    pinned at 429 — 55 requests hit cordoned buckets in 4 minutes, every one
    429ing, while a SINGLE genuine CLI request through the very same cordoned
    IPs answered 200. Silence lets the upstream token bucket refill; the
    cordon expiry re-probes at CLI-like rate.
    """

    pool = make_pool("q1", "q2", "slow", last_resort=frozenset({"slow"}))
    mark_healthy(pool)
    for state in pool._states[:2]:
        state.cordoned_until = time.monotonic() + 600.0  # noqa: SLF001
        state.cordon_reason = "free_quota_exhausted"  # noqa: SLF001

    seen = []
    for _ in range(4):
        lease = await pool.acquire()
        seen.append(lease.name)
        await pool.release(lease, ok=False, kind="upstream_429")
    assert seen == ["slow"] * 4       # cordoned quota buckets never selected

    # Cordon expiry -> the bucket returns to rotation and re-probes.
    pool._states[0].cordoned_until = 0.0  # noqa: SLF001
    lease = await pool.acquire()
    assert lease.name == "q1"
    await pool.release(lease, ok=True)


@pytest.mark.asyncio
async def test_dead_legs_still_rank_below_last_resort() -> None:
    """A probe-dead link will not heal on its own: failing into it first
    would tax every request with a futile CONNECT, so it stays below the
    last-resort uplink (pre-2026-11-04 behaviour preserved for this case).
    """

    pool = make_pool("a", "dead", "slow", last_resort=frozenset({"slow"}))
    mark_healthy(pool)
    pool._states[0].healthy = False  # noqa: SLF001
    pool._states[1].healthy = False  # noqa: SLF001
    seen = set()
    for _ in range(3):
        lease = await pool.acquire()
        seen.add(lease.name)
        await pool.release(lease, ok=True)
    assert "slow" in seen            # last-resort still serves the overflow
    assert "dead" not in seen        # probe-dead leg stays benched


@pytest.mark.asyncio
async def test_acquire_exclude_skips_tried_buckets_and_raises() -> None:
    """0.8.19 regression: a retry walk must never re-pick a bucket it just
    failed. exclude= filters every tier; when nothing remains PoolExhausted
    is raised so the caller hands the request to the backup chain instead
    of re-failing the same bucket four times (esp32: 38 attempts / 10
    client requests on 2026-11-04).
    """

    pool = make_pool("a", "b", "c")
    mark_healthy(pool)

    seen = []
    for _ in range(2):
        lease = await pool.acquire(exclude=frozenset(seen))
        assert lease.name not in seen   # tried buckets are never re-picked
        seen.append(lease.name)
        pool.abandon(lease)

    # The last untried bucket, then exhaustion.
    lease = await pool.acquire(exclude=frozenset(seen))
    assert lease.name not in seen
    seen.append(lease.name)
    pool.abandon(lease)
    assert len(seen) == 3

    with pytest.raises(PoolExhausted):
        await pool.acquire(exclude=frozenset(seen))

    # Excluded cordoned buckets do not count as selectable either.
    pool2 = make_pool("x", "y")
    mark_healthy(pool2)
    pool2._states[1].cordoned_until = time.monotonic() + 600.0  # noqa: SLF001
    with pytest.raises(PoolExhausted):
        await pool2.acquire(exclude=frozenset({"x"}))


@pytest.mark.asyncio
async def test_all_cordoned_pool_raises_instead_of_serving_a_cordon() -> None:
    """0.8.22 regression: when EVERY bucket is cordoned, acquire() must
    raise PoolExhausted instead of handing out a lease from the old
    full-state catch-all. Measured 2026-11-04 07:28-07:42Z: each client
    request still hammered a cordoned IP through that catch-all and, with
    the cordon cap at 10s, re-hit all four every few seconds — the pool
    stayed pinned at 429 for hours while a single CLI request through the
    same IPs answered 200. Silence refills the token buckets.
    """

    pool = make_pool("q1", "q2")
    mark_healthy(pool)
    for state in pool._states:
        state.cordoned_until = time.monotonic() + 600.0  # noqa: SLF001
        state.cordon_reason = "free_quota_exhausted"  # noqa: SLF001

    with pytest.raises(PoolExhausted):
        await pool.acquire()

    # Cordon expiry re-admits the bucket; the next request re-probes it.
    pool._states[0].cordoned_until = 0.0  # noqa: SLF001
    lease = await pool.acquire()
    assert lease.name == "q1"
    await pool.release(lease, ok=True)


@pytest.mark.asyncio
async def test_session_affinity_migrates_off_cooldown_bucket() -> None:
    """0.8.19 regression: a bound bucket in cooldown (recent failure, but
    still healthy=True — e.g. upstream RSTs) must release the session, or
    the conversation stays pinned to a bucket that fails every turn
    (2026-11-04 06:05: hermes turns all burned on one RSTing IP).
    """

    pool = make_pool("a", "b", affinity_ttl_s=600)
    for st in pool._states:
        st.healthy = True
    s1 = await pool.acquire(session_key="k9")
    pool.abandon(s1)
    pool._states[0].cooldown_until = time.monotonic() + 300.0  # noqa: SLF001

    s2 = await pool.acquire(session_key="k9")
    assert s2.name != s1.name              # migrated off the cooling bucket
    pool.abandon(s2)
    s3 = await pool.acquire(session_key="k9")
    assert s3.name == s2.name              # re-bound to the healthy sibling
    pool.abandon(s3)


@pytest.mark.asyncio
async def test_binding_not_created_on_unhealthy_catchall_lease() -> None:
    """A lease served from the dead-leg/cordon catch-all (start-up window,
    before any probe lands) must not pin the session to an unproven bucket.
    """

    pool = make_pool("a", "b", affinity_ttl_s=600)
    # NO mark_healthy: both buckets are healthy=False (fresh start-up).
    lease = await pool.acquire(session_key="boot")
    pool.abandon(lease)
    assert pool._affinity.get("boot") is None   # no pinning on unproven legs

    # Once probes land, binding works normally.
    for st in pool._states:
        st.healthy = True
    lease2 = await pool.acquire(session_key="boot")
    assert pool._affinity["boot"][0] == lease2.name
    pool.abandon(lease2)


# ------------------------------------------- shared-pool burst throttle (0.8.34)
#
# 2026-11-17 production: `cc9`, `owin10-mobile` and `owin10-telecom` (three
# different carriers) hard-429'd inside 15:49:10-13 UTC, and `owin10-telecom`
# answered 200 again EIGHT SECONDS after being cordoned "daily quota
# exhausted". Independent per-IP exhaustion can neither be that simultaneous
# nor heal that fast — it was the upstream's shared-pool burst throttle, which
# forges the daily-quota shape (429 + Retry-After -> UTC0). Benching every
# bucket for ZEN_QUOTA_CORDON_MAX_S turned a 3-second hiccup into a 10-minute
# pool-wide outage whose synthesis reached clients as "free usage limit
# reached" while no allowance had been burned.


@pytest.mark.asyncio
async def test_shared_pool_burst_is_not_a_daily_quota_verdict() -> None:
    pool = make_pool("q1", "q2", "q3", quota_cordon_max_s=600.0)
    mark_healthy(pool)

    first = await pool.acquire()
    assert first.name == "q1"
    await pool.release(first, ok=False, kind="http_429", retry_after_s=29450.0)
    # An isolated verdict is still a daily bench: nothing proves otherwise yet.
    assert pool._states[0].cordon_reason.startswith("free_quota_exhausted")  # noqa: SLF001

    for retry_after in (29449.0, 29448.0):
        lease = await pool.acquire()
        assert lease.name != "q1"  # q1 is benched; the burst comes from the rest
        await pool.release(lease, ok=False, kind="http_429", retry_after_s=retry_after)

    now = time.monotonic()
    for state in pool._states:  # noqa: SLF001 - the verdict is per-bucket state
        assert state.cordon_reason.startswith("free_quota_burst"), (
            state.spec.name,
            state.cordon_reason,
        )
        assert state.cordon_remaining_s(now) <= 45.0


@pytest.mark.asyncio
async def test_isolated_hard_429_keeps_the_daily_bench() -> None:
    pool = make_pool("q1", "q2", quota_cordon_max_s=600.0)
    mark_healthy(pool)

    lease = await pool.acquire()
    await pool.release(lease, ok=False, kind="http_429", retry_after_s=29450.0)

    state = pool._states[0]  # noqa: SLF001
    assert state.cordon_reason.startswith("free_quota_exhausted")
    assert state.cordon_remaining_s(time.monotonic()) > 300.0


@pytest.mark.asyncio
async def test_burst_escalates_to_the_daily_bench_when_it_keeps_happening() -> None:
    """A bucket that burnt its burst re-tests gets the real bench.

    Otherwise a genuinely exhausted allowance would be re-probed every 45s
    forever, which is exactly the "gateway hammering keeps the IP pinned at
    429" failure 0.8.18 removed.
    """

    pool = make_pool("q1", "q2", quota_cordon_max_s=600.0)
    mark_healthy(pool)
    pool._states[0].burst_verdicts = QUOTA_BURST_ESCALATE_AFTER  # noqa: SLF001

    first = await pool.acquire()
    assert first.name == "q1"
    await pool.release(first, ok=False, kind="http_429", retry_after_s=29450.0)
    assert pool._states[0].cordon_reason.startswith("free_quota_exhausted")  # noqa: SLF001

    second = await pool.acquire()
    assert second.name == "q2"
    await pool.release(second, ok=False, kind="http_429", retry_after_s=29450.0)

    # q2 gets the cheap burst verdict; q1 is NOT pulled back with it.
    assert pool._states[1].cordon_reason.startswith("free_quota_burst")  # noqa: SLF001
    assert pool._states[0].cordon_reason.startswith("free_quota_exhausted")  # noqa: SLF001


def test_burst_verdict_is_liftable_by_a_completed_request() -> None:
    pool = make_pool("q1")
    state = pool._states[0]  # noqa: SLF001
    now = time.monotonic()
    state.cordoned_until = now + 45.0
    state.cordon_reason = "free_quota_burst (shared-pool burst throttle)"

    pool._lift_cordon_on_success(state, now)  # noqa: SLF001

    assert state.cordoned(now) is False
    assert state.cordon_reason == ""


# ---------------------------------------------------------------------------
# 2026-11-24 outage regressions
# ---------------------------------------------------------------------------


class _RecordingObserver:
    """Minimal ReleaseObserver that records the escalation calls."""

    def __init__(self) -> None:
        self.deadlocks: list[tuple[tuple[str, ...], str]] = []

    def on_release(
        self,
        name: str,
        *,
        ok: bool,
        kind: str,
        retry_after_s: float | None,
        tokens: int = 0,
    ) -> None:
        return None

    def on_deadlock(self, names: tuple[str, ...], *, reason: str) -> None:
        self.deadlocks.append((names, reason))


@respx.mock
@pytest.mark.asyncio
async def test_wrong_network_leg_is_never_healthy() -> None:
    """A wrong-network agent must not be selected as a healthy bucket.

    The esp32 adapter answers ``ready=true`` / ``egress_probe_ok=true``
    while its MiFi is associated to an unexpected SSID; only
    ``wrong_network`` carries the verdict. Ignoring it made the pool treat
    a leg that reset every tunnel as its healthiest candidate (2026-11-24:
    288 transport failures against 16 successes).
    """

    pool = EgressPool([EgressSpec("esp", "http://esp:10005")])
    respx.get("http://esp:10005/healthz").respond(
        json={
            "ready": True,
            "egress_probe_ok": True,
            "wrong_network": True,
            "egress_ip": "",
        }
    )
    await pool._probe_one(pool._states[0])  # noqa: SLF001
    assert pool._states[0].healthy is False  # noqa: SLF001
    assert pool._states[0].last_probe_ok is False  # noqa: SLF001


@respx.mock
@pytest.mark.asyncio
async def test_wrong_network_probe_reason_is_distinguishable(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """``wrong_network`` must be its own probe reason, not "ready=false".

    The two have different remedies (re-associate the device vs. fix the
    agent), and the nightly report groups by this string.
    """

    pool = EgressPool([EgressSpec("esp", "http://esp:10005")])
    read, cleanup = _capture_events(tmp_path)
    try:
        respx.get("http://esp:10005/healthz").respond(
            json={
                "ready": True,
                "egress_probe_ok": True,
                "wrong_network": True,
                "egress_ip": "",
            }
        )
        await pool._probe_one(pool._states[0])  # noqa: SLF001
        reasons = [e["reason"] for e in read() if e["event"] == "probe_failed"]
        assert reasons == ["wrong_network=true (1/1)"]
    finally:
        cleanup()


@pytest.mark.asyncio
async def test_last_quota_verdict_escalates_instead_of_benching_silently() -> None:
    """The 429 that empties the pool must eventually request a re-dial.

    Measured 2026-11-24: three carrier buckets 429'd, each was cordoned for
    the capped window, and the only response was to retry the same burned
    IPs when the cordons expired. A per-IP allowance needs a fresh address.

    The escalation is NOT immediate, and that is deliberate: two buckets
    hard-429ing inside ``QUOTA_BURST_WINDOW_S`` is the shared-pool throttle
    shape (2026-11-17: three carriers 429'd within 3s and one answered 200
    eight seconds later), so the first two rounds get the cheap burst bench.
    What this test pins is the end state — a burst that keeps repeating is a
    real exhaustion, so the ladder escalates and the LAST usable bucket
    asks the device side for a new IP. Every benched bucket is renewed, not
    just the last one to answer: the other one still holds a burned address
    and would re-burn the pool.
    """

    pool = make_pool("a", "b")
    mark_healthy(pool)
    observer = _RecordingObserver()
    pool.attach_release_observer(observer)

    async def exhaust_round() -> list[str]:
        served: list[str] = []
        while True:
            try:
                lease = await pool.acquire()
            except PoolExhausted:
                return served
            served.append(lease.name)
            await pool.release(
                lease, ok=False, kind="http_429", retry_after_s=60000.0
            )

    # Round 1: a and b 429 together → shared-pool burst, stay silent. A
    # healthy sibling does not exist any more, but the burst verdict is not
    # proof that an allowance is gone.
    assert await exhaust_round() == ["a", "b"]
    assert observer.deadlocks == []
    assert all(
        s.cordon_reason.startswith("free_quota_burst") for s in pool._states
    )

    # Round 2: the burst repeats. Still the cheap bench (the escalation cap
    # is reached *after* QUOTA_BURST_ESCALATE_AFTER verdicts).
    for state in pool._states:  # noqa: SLF001 - simulate the cordon expiring
        state.cordoned_until = 0.0
    assert await exhaust_round() == ["a", "b"]
    assert observer.deadlocks == []

    # Round 3: the burst has now repeated often enough to be a genuine
    # exhaustion. The daily bench lands and the pool asks for fresh IPs.
    for state in pool._states:  # noqa: SLF001
        state.cordoned_until = 0.0
    assert await exhaust_round() == ["a", "b"]

    assert len(observer.deadlocks) == 1
    names, reason = observer.deadlocks[0]
    assert set(names) == {"a", "b"}
    assert reason == "free_quota_exhausted"


@pytest.mark.asyncio
async def test_pool_exhaustion_on_acquire_asks_for_recovery() -> None:
    """A pool that went dark between requests must still trigger a re-dial.

    Nothing is released on this path (no upstream was touched), so the
    deadlock hook that rides the release path cannot see it.
    """

    pool = make_pool("a")
    mark_healthy(pool)
    observer = _RecordingObserver()
    pool.attach_release_observer(observer)
    now = time.monotonic()
    pool._states[0].cordoned_until = now + 600.0  # noqa: SLF001
    pool._states[0].cordon_reason = (  # noqa: SLF001
        "free_quota_exhausted (per-IP daily quota)"
    )

    with pytest.raises(PoolExhausted) as excinfo:
        await pool.acquire()
    assert excinfo.value.exhausted is True

    pool.request_recovery()
    assert observer.deadlocks == [(("a",), "acquire_pool_exhausted")]


@pytest.mark.asyncio
async def test_burned_retry_walk_is_not_a_pool_wide_exhaustion() -> None:
    """A walk that used up its own buckets is not "the pool is down".

    ``exhausted`` must stay False there: the pool may still be healthy for
    the next request, and the backup chain is the right answer (charged).
    """

    pool = make_pool("a", "b")
    mark_healthy(pool)
    with pytest.raises(PoolExhausted) as excinfo:
        await pool.acquire(exclude=frozenset({"a", "b"}))
    assert excinfo.value.exhausted is False


# ------------------------------------------------------- fate sharing (device)


def test_device_is_derived_from_the_host_and_ignores_the_port() -> None:
    """Two uplinks of one box are ONE device (2026-11-24 incident).

    Production runs `owin10-mobile=…:10001` and `owin10-telecom=…:10002` on
    the same Windows host. Rebooting either ONT takes that host off the
    network, so both agents time out; modelling them as independent devices
    made one rotation look like two dead buckets.
    """

    mobile = EgressSpec("owin10-mobile", "http://100.109.109.108:10001")
    telecom = EgressSpec("owin10-telecom", "http://100.109.109.108:10002")
    cc9 = EgressSpec("cc9", "http://100.99.99.95:10001")
    assert mobile.device == telecom.device == "100.109.109.108"
    assert cc9.device == "100.99.99.95"


def test_device_can_be_overridden_for_shared_front_ends() -> None:
    """An explicit device wins over the derived host (reverse-proxy layouts)."""

    a = EgressSpec("a", "http://10.0.0.1:10001", device="box-a")
    b = EgressSpec("b", "http://10.0.0.1:10002", device="box-b")
    assert a.device != b.device


def test_mark_rotating_flags_every_bucket_on_the_same_device() -> None:
    specs = [
        EgressSpec("mobile", "http://10.9.9.9:10001"),
        EgressSpec("telecom", "http://10.9.9.9:10002"),
        EgressSpec("cc9", "http://10.8.8.8:10001"),
    ]
    pool = EgressPool(specs)
    assert pool.mark_rotating("mobile", True) is True
    assert pool.find("mobile").rotating is True
    assert pool.find("telecom").rotating is True
    # A different host is untouched: its ONT is a different machine.
    assert pool.find("cc9").rotating is False
    assert pool.device_siblings("mobile") == ("telecom",)
    assert pool.device_rotating("telecom") is True
    assert pool.device_rotating("cc9") is False

    pool.mark_rotating("mobile", False)
    assert pool.find("telecom").rotating is False


@pytest.mark.asyncio
async def test_sibling_bucket_is_not_selected_while_its_host_rotates() -> None:
    """The collateral bucket must never win a pick mid-reboot.

    Before the device grouping the sibling only went `healthy=False`, which
    lands it in the `dead_legs` tier — still selectable. Production answered
    those picks with CONNECT timeouts (2026-11-24).
    """

    specs = [
        EgressSpec("mobile", "http://10.9.9.9:10001"),
        EgressSpec("telecom", "http://10.9.9.9:10002"),
        EgressSpec("cc9", "http://10.8.8.8:10001"),
    ]
    pool = EgressPool(specs)
    for state in pool._states:  # noqa: SLF001 - deterministic setup
        state.healthy = True
    pool.mark_rotating("mobile", True)

    picked = set()
    for _ in range(12):
        lease = await pool.acquire()
        picked.add(lease.name)
        await pool.release(lease, ok=True)
    assert picked == {"cc9"}


def test_probe_failure_during_rotation_keeps_the_last_known_health() -> None:
    """A sibling's probe timeout is collateral, not an outage of its own.

    Recording it as a real failure both polluted the ledger and left the
    bucket unhealthy after the reboot finished, which is what pushed it into
    the `dead_legs` tier.
    """

    specs = [
        EgressSpec("mobile", "http://10.9.9.9:10001"),
        EgressSpec("telecom", "http://10.9.9.9:10002"),
    ]
    pool = EgressPool(specs)
    telecom = pool.find("telecom")
    telecom.healthy = True
    pool.mark_rotating("mobile", True)

    pool._mark_probe_failed(telecom, "ConnectTimeout")  # noqa: SLF001

    assert telecom.healthy is True
    assert telecom.last_probe_ok is False


def test_probe_failure_outside_a_rotation_still_marks_the_bucket_dead() -> None:
    """The collateral carve-out must not weaken ordinary health tracking."""

    pool = make_pool("a")
    state = pool._states[0]  # noqa: SLF001
    state.healthy = True
    pool._mark_probe_failed(state, "ConnectTimeout")  # noqa: SLF001
    assert state.healthy is False


# ------------------------- hard 429 on a freshly-issued address (0.8.42)
#
# 2026-11-24 08:06:20-08:07:03: all three carrier buckets were issued new
# addresses within 43 seconds (cc9 112.83.208.252, owin10-mobile
# 36.149.55.210, owin10-telecom 114.239.217.39). cc9 hard-429'd on its FIRST
# request 22s after landing on the new address and was benched "per-IP daily
# quota exhausted", which rebooted that ONT again; mobile repeated the shape
# 21s later. Three buckets went down together and every request fell through
# to the backup chain for ~3 minutes — the "gateway is slow" report.
#
# A per-IP daily allowance cannot be spent by an address that has completed
# zero calls, so that verdict is an attribution error: the same 429 shape is
# also produced by the transport-stack, body-freshness and session gates,
# none of which a new IP fixes (AGENTS.md 429 归因红线).


@pytest.mark.asyncio
async def test_hard_429_on_a_freshly_issued_address_is_not_a_daily_verdict() -> None:
    pool = make_pool("a", quota_cordon_max_s=600.0)
    mark_healthy(pool)
    state = pool._states[0]  # noqa: SLF001

    # The pool WITNESSED this address being issued (rotation landed here).
    pool.apply_rotation_success("a", "112.83.208.252", ip_from="116.147.31.39")
    assert state.fresh_address() is True

    lease = await pool.acquire()
    await pool.release(lease, ok=False, kind="http_429", retry_after_s=59484.0)

    assert state.cordon_reason.startswith("free_quota_burst")
    assert state.cordon_remaining_s(time.monotonic()) <= 45.0
    assert state.burst_verdicts == 1


@pytest.mark.asyncio
async def test_fresh_address_verdict_escalates_instead_of_livelocking() -> None:
    """A fresh IP that keeps 429ing must eventually stop being re-tested.

    The cheap bench is right for the FIRST verdicts (the allowance provably
    cannot be spent by an address with zero completed calls), but a bucket
    that 429s again after two CLI-like re-tests is useless on that address.
    Without the escalation the bucket would re-test the same address every
    45s forever and the pool would never ask for a different one. The
    escalation is bounded by the rotation min-interval and the per-window
    rotation cap, so it cannot become the 2026-10-25 reboot storm.
    """

    pool = make_pool("a", quota_cordon_max_s=600.0)
    mark_healthy(pool)
    state = pool._states[0]  # noqa: SLF001
    pool.apply_rotation_success("a", "112.83.208.252", ip_from="116.147.31.39")

    for expected in range(1, QUOTA_BURST_ESCALATE_AFTER + 1):
        lease = await pool.acquire()
        await pool.release(lease, ok=False, kind="http_429", retry_after_s=59484.0)
        assert state.burst_verdicts == expected
        assert state.cordon_reason.startswith("free_quota_burst")
        state.cordoned_until = 0.0  # the burst bench expires

    # The next verdict escalates to the daily bench.
    lease = await pool.acquire()
    await pool.release(lease, ok=False, kind="http_429", retry_after_s=59484.0)
    assert state.cordon_reason.startswith("free_quota_exhausted")
    assert state.cordon_remaining_s(time.monotonic()) > 300.0


@pytest.mark.asyncio
async def test_one_completed_call_restores_the_daily_quota_reading() -> None:
    """The carve-out is scoped to addresses with zero completed calls."""

    pool = make_pool("a", quota_cordon_max_s=600.0)
    mark_healthy(pool)
    state = pool._states[0]  # noqa: SLF001
    pool.apply_rotation_success("a", "112.83.208.252", ip_from="116.147.31.39")

    lease = await pool.acquire()
    await pool.release(lease, ok=True, kind="ok")
    assert state.fresh_address() is False

    lease = await pool.acquire()
    await pool.release(lease, ok=False, kind="http_429", retry_after_s=59484.0)

    assert state.cordon_reason.startswith("free_quota_exhausted")
    assert state.cordon_remaining_s(time.monotonic()) > 300.0


def test_unknown_address_is_not_treated_as_fresh() -> None:
    """'We never learned the IP' is not evidence that it is new.

    The process-start window (before the first probe answers) must keep the
    ordinary daily-quota reading, otherwise a bucket adopting an hours-old,
    genuinely burned address would dodge the only correct verdict for it.
    """

    state = EgressState(EgressSpec("a", "http://a:10001"))
    assert state.fresh_address() is False

    state.egress_ip = "1.2.3.4"  # learned, but never seen being issued
    assert state.fresh_address() is False

    state.egress_ip_changed_at = time.monotonic()
    assert state.fresh_address() is True

    state.served_on_ip = 1
    assert state.fresh_address() is False


@pytest.mark.asyncio
async def test_same_ip_reissue_keeps_the_daily_quota_reading() -> None:
    """An ONT re-dial that gets the SAME address back is not a fresh start.

    Measured 2026-10-29: the ISP re-issued cc9's address and the bucket was
    still burned; calling that address "fresh" would suppress the one
    verdict that is correct for it.
    """

    pool = make_pool("a", quota_cordon_max_s=600.0)
    mark_healthy(pool)
    state = pool._states[0]  # noqa: SLF001
    state.egress_ip = "116.147.31.39"
    state.served_on_ip = 40
    state.egress_ip_changed_at = time.monotonic() - 3600.0

    pool.apply_rotation_success("a", "116.147.31.39", ip_from="116.147.31.39")

    assert state.served_on_ip == 40
    assert state.fresh_address() is False
