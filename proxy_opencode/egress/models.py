"""Egress value objects: spec, runtime state, lease, quota-window helpers.

Pure data + small invariants — no I/O, no tasks, no selection policy. Keeping
these here lets ``pool`` (policy) and ``zen.client`` (which holds leases) share
the types without the selection machinery importing the adapter layer.
"""

from __future__ import annotations

import ipaddress
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx

# The upstream's daily quota window resets at UTC 00:00 == 08:00 Asia/Shanghai.
_WINDOW_TZ = timezone(timedelta(hours=8))
# Public alias for the fixed-offset window timezone (shared with counters;
# counters must agree with the pool on "one window down to the second").
window_tz = _WINDOW_TZ

# How far a 429's Retry-After may miss the next 08:00 Asia/Shanghai reset and
# still count as "this address is really out of allowance". Measured across
# 199 production 429s on 2026-11-23..25: every one that carried a usable
# Retry-After landed at 08:00-08:58 CST on the next reset day, and the two
# that carried none were momentary. One hour of slack covers the spread.
WINDOW_RESET_TOLERANCE_S = 3600.0


def _device_of(agent_url: str) -> str:
    """Fate-sharing key for an agent URL: the host, never the port.

    Two buckets on the same host are two uplinks of ONE machine, so an ONT
    reboot on either one drops both agents. Stripping the port is what makes
    that relationship visible to the pool; keeping the port would model them
    as independent devices, which is exactly the 2026-11-24 bug (2 of 3
    carrier buckets declared dead by a rotation that only needed one).

    The URL is parsed defensively: a malformed value falls back to the raw
    string, which at worst makes a bucket its own device (today's behaviour)
    rather than raising inside a constructor the config loader calls.
    """

    try:
        parts = urlsplit(agent_url)
    except ValueError:
        return agent_url
    return (parts.hostname or agent_url).lower()


def prefix_parts(expect_prefix: str | None) -> list[str]:
    """Split a CIDR prefix list, dropping blank parts.

    Accepts both commas (in-memory shapes) and semicolons: the env var
    ``ZEN_EGRESS_EXPECT_PREFIX`` is comma-separated key=value pairs, so a
    bucket's multi-CIDR value must use semicolons there; single-bucket
    construction sites can use either freely.
    """

    if not expect_prefix:
        return []
    return [
        p.strip() for p in expect_prefix.replace(";", ",").split(",") if p.strip()
    ]


class EgressSpec:
    """One egress path: name, agent URL, optional bucket-identity prefix."""

    __slots__ = ("name", "agent_url", "expect_prefix", "device")

    def __init__(
        self,
        name: str,
        agent_url: str,
        expect_prefix: str | None = None,
        device: str | None = None,
    ) -> None:
        if not name or "/" in name:
            raise ValueError(f"bad egress name {name!r}")
        if not agent_url.startswith(("http://", "https://")):
            raise ValueError(f"egress {name}: agent url must be http(s): {agent_url!r}")
        for part in prefix_parts(expect_prefix):
            try:
                ipaddress.ip_network(part, strict=False)
            except ValueError as exc:
                raise ValueError(f"egress {name}: bad expect_prefix: {exc}") from exc
        self.name = name
        self.agent_url = agent_url
        self.expect_prefix = expect_prefix
        # Physical host this agent runs on — the fate-sharing domain. Two
        # buckets that differ only by PORT are two uplinks of ONE machine
        # (production: `100.109.109.108:10001` = mobile wired,
        # `:10002` = telecom WiFi, both on the same Windows box). Rebooting
        # either ONT takes that machine — and therefore BOTH agents — off the
        # network for the whole rotation, measured 2026-11-24: every mobile
        # rotation was followed by a telecom `probe_failed` 31-51s later, and
        # every telecom rotation by a mobile one 44s later, while cc9's
        # rotations never touched a sibling. Derived from the URL host by
        # default so a mis-set config cannot silently split a shared box into
        # two independent "devices"; `device=` overrides it for deployments
        # that front several hosts through one address.
        self.device = device if device else _device_of(agent_url)

    def matches_prefix(self, ip: str | None) -> bool:
        """True when the reported IP satisfies the bucket prefix.

        Accepts multi-CIDR (comma/semicolon). If no prefix configured, any
        reported IP passes — ip-matching is not a hard gate.
        """

        if not self.expect_prefix:
            return True
        if not ip:
            return False
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(
            addr in ipaddress.ip_network(part, strict=False)
            for part in prefix_parts(self.expect_prefix)
        )


@dataclass
class EgressState:
    """Mutable runtime state for one egress."""

    spec: EgressSpec
    client: httpx.AsyncClient | None = None
    inflight: int = 0
    total: int = 0
    failures: int = 0
    last_error: str = ""
    last_error_at: float = 0.0
    cordoned_until: float = 0.0
    cordon_reason: str = ""
    # Short demotion after a transport-class failure. Owner decision
    # 2026-10-29: a bucket that fails once must NOT leave rotation — the
    # backup chain answers that single request and the very next request
    # resumes normal round-robin, including this bucket. Removing it turned
    # one flaky leg into a pool-wide outage: with three of four buckets
    # cordoned the pool drained and `request_on_cordoned_bucket` fired 114
    # times in a day, i.e. selection was forced to use the very buckets it
    # had benched. So a first failure only sinks the bucket to the BACK of
    # the pick order for `cooldown_s` (selection still considers it, so it
    # keeps serving when it is the only candidate); the escalating cooldown
    # below is what stops a genuinely dead leg from eating a timeout on
    # every turn, and three consecutive failures still trigger a real
    # cordon.
    cooldown_until: float = 0.0
    healthy: bool = False
    # P5 rotation: true while the ONT reboot orchestrator drives this egress
    # ("selection skips it; in-flight requests finish or die").
    rotating: bool = False
    egress_ip: str | None = None
    egress_ip_at: str | None = None
    # Completed requests served on the CURRENT egress address. Observation only:
    # it lets the ledger say how much traffic an address took before the
    # upstream answered 429 (measured 2026-11-24: a bucket rotated onto a
    # fresh address, hit 429 on its FIRST request 22s later, and earlier
    # logic read that as a spent daily allowance — a per-address allowance
    # cannot be spent by an address that served nothing, which is why the
    # rule no longer tries to infer exhaustion from this counter at all).
    served_on_ip: int = 0
    # Pure observation bookkeeping (0.8.26): signature of the last
    # (previous, current) egress-IP pair the probe recorded, and the
    # monotonic time it was recorded. ``EgressPool._probe_one`` uses the
    # pair to fold a flapping CGNAT address pair into one ledger event per
    # suppression window instead of one event per probe round. Deliberately
    # excluded from snapshot(): these are accounting fields, not
    # operator-facing state, and listing them would change the admin output
    # shape.
    ip_flap_signature: str = ""
    ip_flap_at: float = 0.0
    last_probe_at: float = 0.0
    last_probe_ok: bool | None = None
    # Consecutive *soft* probe failures (agent answered 200 but not ready).
    # Transport failures against the agent are not counted here: those are a
    # hard verdict and still drop the bucket on the first occurrence. See
    # ``EgressPool._probe_one`` for the tolerance rule.
    probe_soft_fail_streak: int = 0
    # True once the current outage segment has been logged/emitted. Lets the
    # pool report a bucket that was already broken at process start (no
    # healthy->unhealthy transition to hook on) exactly once per segment.
    probe_alert_sent: bool = False

    def cordoned(self, now: float) -> bool:
        return self.cordoned_until > now

    def cooling_down(self, now: float) -> bool:
        """True while this bucket is demoted (still usable, picked last)."""

        return self.cooldown_until > now

    def available(self, now: float) -> bool:
        """Eligible for selection at all (not cordoned, not mid-rotation)."""

        return not self.cordoned(now) and not self.rotating

    def cordon_remaining_s(self, now: float) -> float:
        return max(0.0, self.cordoned_until - now)

    def cooldown_remaining_s(self, now: float) -> float:
        return max(0.0, self.cooldown_until - now)

    def snapshot(self, now: float) -> dict[str, object]:
        return {
            "name": self.spec.name,
            "agent_url": self.spec.agent_url,
            "healthy": self.healthy,
            "cordoned": self.cordoned(now),
            # Lazy expiry: the cordon deadline is a passive time check and only
            # the active lift paths clear ``cordon_reason``, so once it has
            # passed the stale verdict must not leak into the admin view
            # (2026-11-06 production: "cordoned": false reported next to a
            # quota-exhausted reason, sending the operator chasing a cordon
            # that had already lifted).
            "cordon_reason": self.cordon_reason if self.cordoned(now) else "",
            "cordon_remaining_s": round(self.cordon_remaining_s(now), 1),
            "cooldown": self.cooling_down(now),
            "cooldown_remaining_s": round(self.cooldown_remaining_s(now), 1),
            "inflight": self.inflight,
            "total": self.total,
            "failures": self.failures,
            "last_error": self.last_error,
            "rotating": self.rotating,
            # Fate-sharing domain: buckets sharing this value share a physical
            # host, so one ONT reboot takes all of them off the network.
            "device": self.spec.device,
            "egress_ip": self.egress_ip,
            "egress_ip_at": self.egress_ip_at,
            "expect_prefix": self.spec.expect_prefix,
            "egress_ip_matches_prefix": self.spec.matches_prefix(self.egress_ip),
            "last_probe_ok": self.last_probe_ok,
        }


class Lease:
    """One acquired egress; the holder releases it with success/failure."""

    __slots__ = ("state", "released", "tokens")

    def __init__(self, state: EgressState) -> None:
        self.state = state
        # Guard against a double verdict: a transport that already released
        # the lease and then re-raised must not decrement ``inflight`` twice
        # (that would under-count another request's in-flight slot).
        self.released = False
        # Estimated prompt tokens this attempt will consume upstream. The
        # adapter sets it right after acquiring (it already computed the
        # estimate for the context guard); ``pool.release`` folds it into
        # the bucket's daily token budget on success only — a 429/5xx
        # attempt costs no allowance, so it must not be charged.
        self.tokens = 0

    @property
    def name(self) -> str:
        return self.state.spec.name

    @property
    def client(self) -> httpx.AsyncClient:
        if self.state.client is None:  # pragma: no cover - start() guards this
            raise RuntimeError(f"egress {self.name} has no client")
        return self.state.client


def next_window_reset(now: datetime | None = None) -> float:
    """Unix timestamp of the next 08:00 Asia/Shanghai (upstream quota reset)."""

    now = now or datetime.now(_WINDOW_TZ)
    reset = now.replace(hour=8, minute=0, second=0, microsecond=0)
    if reset <= now:
        reset += timedelta(days=1)
    return reset.timestamp()


def seconds_to_window_reset() -> float:
    """Seconds until the next 08:00 Asia/Shanghai, for monotonic bookkeeping.

    Cordon deadlines live on the monotonic clock (robust against wall-clock
    jumps), so the quota window must be converted to a *duration* rather than
    stored as an epoch timestamp — mixing the two clocks once made a 429 cordon
    last until process restart.
    """

    return max(0.0, next_window_reset() - time.time())


def is_window_reset_429(
    retry_after_s: float | None, *, now: datetime | None = None
) -> bool:
    """True only for a 429 that names the next 08:00 quota reset.

    Owner rule, 2026-11-25 — the single condition that may re-dial an ONT:

      * a 429 with **no** timestamp is a momentary throttle. Retrying the
        same address a second later works, so it must never trigger a
        rotation;
      * a 429 whose ``Retry-After`` lands on the next 08:00 Asia/Shanghai
        window reset is the real "this address has no allowance left"
        answer, and only that one is cured by a new IP.

    The timestamp is the ``Retry-After`` response header (the body is a
    fixed ``FreeUsageLimitError`` sentence with no time in it). Measured
    across 199 production 429s on 2026-11-23..25: every one carrying a
    usable header pointed at 08:00-08:58 CST, and the two headerless ones
    were momentary.

    Callers pass the header value already parsed into seconds; ``None``
    (header absent or unparseable) is instantaneous by definition.
    """

    if retry_after_s is None:
        return False
    target = (now or datetime.now(_WINDOW_TZ)).timestamp() + float(retry_after_s)
    return abs(target - next_window_reset(now)) <= WINDOW_RESET_TOLERANCE_S


__all__ = [
    "WINDOW_RESET_TOLERANCE_S",
    "EgressSpec",
    "EgressState",
    "Lease",
    "is_window_reset_429",
    "next_window_reset",
    "prefix_parts",
    "seconds_to_window_reset",
    "window_tz",
]
