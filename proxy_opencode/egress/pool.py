"""Egress pool policy: selection, cordon, health probes, lease accounting.

The value objects it operates on live in :mod:`.models` (spec / state / lease /
quota-window helpers); this module decides *which* bucket serves a request and
*what* a failed attempt means for that bucket:

* one ``httpx.AsyncClient`` per egress with ``proxy=<agent url>`` and
  ``trust_env=False`` (ambient HTTP_PROXY poison is a measured failure mode);
* least-in-flight selection among healthy egresses with round-robin
  tie-breaking — ties are the common case for sequential traffic, and breaking
  them by name pinned every request to one bucket until its daily quota
  drained; when every bucket is saturated the request still proceeds
  (queueing upstream beats inventing a 502);
* cordon rules: three consecutive transport failures cordon a bucket for a
  cooldown; a hard upstream 429 (per-IP daily quota) cordons it until the next
  daily window reset; an IP-scoped verdict is lifted when the IP changes;
* a slow health loop polling each agent's ``GET /healthz``, recording the
  observed egress IP and reporting ``expect_prefix`` mismatches (audit only —
  enforcing that allowlist deadlocked the pool on 2026-10-25).
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from datetime import datetime
from typing import Protocol

import httpx

from .eventlog import EVENTS
from .models import (
    HARD_QUOTA_RETRY_AFTER_S,
    QUOTA_BURST_CORDON_S,
    QUOTA_BURST_ESCALATE_AFTER,
    QUOTA_BURST_WINDOW_S,
    EgressSpec,
    EgressState,
    Lease,
    next_window_reset,
    seconds_to_window_reset,
    window_tz,
)

logger = logging.getLogger("proxy_opencode.egress")

# Observation folding window (0.8.26): a mobile CGNAT can re-dial between
# two addresses every probe round (win107, 2026-11-06: 111.55.74.15 <->
# 111.55.74.254 hopping every 30-60s wrote 191 ``egress_ip_observed``
# events in one day). The same before/after pair inside this window
# updates the runtime state silently; the ledger event + INFO log are
# recorded once and re-armed by a *different* pair or by window expiry.
_IP_FLAP_SUPPRESS_S = 1800.0


class PoolExhausted(Exception):
    """No bucket outside ``exclude`` can serve this attempt.

    Raised from ``acquire`` when the in-request retry walk has already
    tried every selectable bucket: the client should hand the request to
    the backup chain instead of re-acquiring a bucket it just failed
    (2026-11-04: the esp32 tunnel measured 38 upstream attempts for 10
    client requests because each retry walk re-picked the same — only —
    non-cordoned bucket four times).

    ``exhausted`` separates the two causes, because they need opposite
    answers from the backup chain:

    * ``exhausted=False`` — THIS REQUEST burned its walk (every bucket is
      in ``exclude``) while the pool as a whole may still be fine. Answer
      from the backup and charge the budget: the primary really could not
      serve this request.
    * ``exhausted=True`` — the POOL has nothing selectable at all (every
      bucket cordoned, benched or probe-dead). The primary is down for
      everyone, a re-dial is already being requested, and burning the
      paid backup's daily allowance on it is exactly what turned the
      2026-11-24 incident into a 150/150 budget exhaustion with three
      recoverable buckets.
    """

    def __init__(self, message: str = "", *, exhausted: bool = False) -> None:
        super().__init__(message)
        self.exhausted = exhausted


class ReleaseObserver(Protocol):
    """Hook invoked by ``EgressPool.release`` after each lease release.

    Implemented by ``egress.rotate.EgressRotator`` (P5) to fold completed
    requests into the daily-window counters and to trigger ONT rotations.
    Synchronous by design: the observer may spawn tasks, but must never block
    or fail the release path (exceptions are swallowed + logged).
    """

    def on_release(
        self,
        name: str,
        *,
        ok: bool,
        kind: str,
        retry_after_s: float | None,
        tokens: int = 0,
    ) -> None: ...

    def on_deadlock(self, names: tuple[str, ...], *, reason: str) -> None:
        """Called when a bucket's verdict left the POOL with nothing usable.

        ``names`` are every bucket this verdict benched for a per-IP reason
        and that still has a device-side re-dial available — the pool cannot
        rotate anything itself. A hard 429 that cordons the last serving
        bucket otherwise means "wait for the cordon to expire, then hit the
        same burned IP again" — measured 2026-11-24, three carrier buckets
        cycled 429 → 600s cordon → 429 for over an hour while the device
        side could have re-dialed in 30 seconds.

        Renewing only the bucket that happened to answer last is not enough:
        the other benched buckets keep their burned IPs and re-enter
        rotation when their cordons expire, which re-burns the pool in a
        staggered loop. Implementations must be non-blocking and must not
        raise (the release path swallows errors).
        """

        ...


class EgressPool:
    """Least-in-flight selection (round-robin ties) + health probes/cordons."""

    # Cordon verdicts that are anchored to the *egress IP* rather than to
    # the bucket's own agent: the upstream judges quota (429) and the
    # free-tier gate (403) per source address, so a freshly ISP-issued IP
    # inherits neither — see ``_lift_ip_scoped_cordon``.
    _IP_SCOPED_CORDON_REASONS = frozenset(
        {"free_quota_exhausted", "free_tier_rejected"}
    )
    # Cordon verdicts a *completed request* disproves (see
    # ``_lift_cordon_on_success``). The soft throttle is included: a 200
    # while benched for a short Retry-After means the throttle is gone.
    _SUCCESS_LIFTABLE_CORDON_REASONS = frozenset(
        {
            "free_quota_exhausted",
            "free_quota_soft",
            "free_quota_burst",
            "free_tier_rejected",
        }
    )

    def __init__(
        self,
        specs: list[EgressSpec],
        *,
        agent_secret: str = "",
        timeout_s: float = 300.0,
        probe_interval_s: float = 30.0,
        cordon_s: float = 300.0,
        failure_threshold: int = 3,
        cooldown_s: float = 20.0,
        cooldown_max_s: float = 300.0,
        quota_cordon_max_s: float = 600.0,
        quota_burst_window_s: float = QUOTA_BURST_WINDOW_S,
        quota_burst_cordon_s: float = QUOTA_BURST_CORDON_S,
        probe_fail_tolerance: int = 1,
        observer: ReleaseObserver | None = None,
        last_resort: frozenset[str] = frozenset(),
        max_inflight: int = 0,
        inflight_wait_s: float = 20.0,
        affinity_ttl_s: float = 600.0,
    ) -> None:
        if not specs:
            raise ValueError("EgressPool requires at least one egress spec")
        self._states = [EgressState(spec=spec) for spec in specs]
        self._agent_secret = agent_secret
        self._timeout = httpx.Timeout(timeout_s, connect=15.0)
        self._probe_interval_s = probe_interval_s
        self._cordon_s = cordon_s
        # Retained for API/back-compat and for the demotion escalation
        # curve only: a transport failure NEVER cordons since 0.8.5
        # (owner: a failing bucket must not leave rotation).
        self._failure_threshold = failure_threshold
        # Demotion window for a failing bucket (see _enter_cooldown). The
        # bucket stays in rotation and only loses tie-breaks to healthy
        # siblings; the window grows with the failure streak so a dead leg
        # stops winning picks without ever being banned.
        self._cooldown_s = max(1.0, float(cooldown_s))
        self._cooldown_max_s = max(self._cooldown_s, float(cooldown_max_s))
        # Ceiling on the hard-429 cordon (see the http_429 branch of
        # release()). 0 disables the ceiling and restores the old
        # "benched until the window reset" behaviour.
        self._quota_cordon_max_s = max(0.0, float(quota_cordon_max_s))
        # Shared-pool burst discriminator (2026-11-17). The upstream throttles
        # a rolling window per network segment and answers that throttle with
        # the daily-quota shape (429 + Retry-After -> UTC0). Treating it as a
        # daily verdict benched all three buckets for 600s each time, turning
        # a 3-second upstream hiccup into a 10-minute pool outage that clients
        # read as "free usage limit reached" while no allowance was actually
        # burned. >= 2 distinct buckets hard-429ing inside the window is a
        # burst (independent per-IP exhaustion cannot be that simultaneous).
        self._burst_window_s = max(0.0, float(quota_burst_window_s))
        self._burst_cordon_s = max(0.0, float(quota_burst_cordon_s))
        # (monotonic ts, bucket name) of recent hard 429 verdicts, pruned to
        # the burst window on every use.
        self._hard_429_log: list[tuple[float, str]] = []
        # Consecutive soft probe failures tolerated before a bucket is pulled
        # (see _probe_one). Never below 1: a tolerance of 0 would mean "pull
        # the bucket before the first failure", which is the same as 1.
        self._probe_fail_tolerance = max(1, probe_fail_tolerance)
        self._observer = observer
        # Per-bucket in-flight cap (2026-11-04). Upstream meters a ROLLING
        # WINDOW per network segment: a fresh rotated IP 429s within seconds
        # under the gateway's own burst load and fully recovers ~8 minutes
        # later, while serial low-rate traffic never trips it (live A/B
        # 2026-11-04 10:22-10:31). The gateway itself was the main window
        # burner — hermes-shaped concurrency saturated every rotated IP, then
        # the cordon cycle swept the whole pool into the paid backup. Capping
        # each bucket's concurrent requests keeps our own rate inside the
        # window; excess requests QUEUE here (bounded by inflight_wait_s)
        # instead of detonating the pool. 0 disables the cap.
        self._max_inflight = max(0, int(max_inflight))
        self._inflight_wait_s = max(0.0, float(inflight_wait_s))
        # Buckets that may only absorb overflow (see ZEN_EGRESS_LAST_RESORT).
        # Unknown names are ignored so a retired bucket cannot silently make
        # the whole pool last-resort.
        known = {s.spec.name for s in self._states}
        self._last_resort = frozenset(n for n in last_resort if n in known)
        self._probe_task: asyncio.Task[None] | None = None
        self._probe_timeout = httpx.Timeout(10.0, connect=5.0)
        self._probe_client: httpx.AsyncClient | None = None
        self._closed = False
        # Session→bucket affinity (see acquire). Key = conversation
        # fingerprint; value = (bucket name, last-seen monotonic ts).
        self._affinity: dict[str, tuple[str, float]] = {}
        self._affinity_ttl_s = max(0.0, float(affinity_ttl_s))
        # Round-robin cursor for tie-breaking (see acquire).
        self._rr = itertools.count()

    def _live_bindings(self, now: float) -> dict[str, int]:
        """How many LIVE (non-expired) sessions are bound to each bucket."""

        counts: dict[str, int] = {}
        for name, seen in self._affinity.values():
            if now - seen <= self._affinity_ttl_s:
                counts[name] = counts.get(name, 0) + 1
        return counts

    @classmethod
    def from_settings(cls, settings: object) -> "EgressPool | None":
        """Build from Settings; None when no egresses are configured."""

        specs_map = getattr(settings, "zen_egress_proxies", None) or {}
        prefixes = getattr(settings, "zen_egress_expect_prefix", None) or {}
        devices = getattr(settings, "zen_egress_devices", None) or {}
        specs = [
            EgressSpec(name, url, prefixes.get(name), devices.get(name))
            for name, url in specs_map.items()
        ]
        if not specs:
            return None
        return cls(
            specs,
            agent_secret=getattr(settings, "zen_egress_secret", "") or "",
            probe_interval_s=float(
                getattr(settings, "zen_egress_probe_interval_s", 30) or 30
            ),
            cordon_s=float(getattr(settings, "zen_egress_cordon_s", 300) or 300),
            cooldown_s=float(
                getattr(settings, "zen_egress_cooldown_s", 20) or 20
            ),
            cooldown_max_s=float(
                getattr(settings, "zen_egress_cooldown_max_s", 300) or 300
            ),
            max_inflight=int(
                getattr(settings, "zen_egress_max_inflight", 0) or 0
            ),
            inflight_wait_s=float(
                getattr(settings, "zen_egress_inflight_wait_s", 20) or 20
            ),
            affinity_ttl_s=float(
                getattr(settings, "zen_egress_affinity_ttl_s", 600) or 600
            ),
            # No `or` default here: 0 is a meaningful value (disable the
            # ceiling and fall back to "benched until the window reset").
            quota_cordon_max_s=float(
                getattr(settings, "zen_quota_cordon_max_s", 600.0)
            ),
            quota_burst_window_s=float(
                getattr(settings, "zen_quota_burst_window_s", QUOTA_BURST_WINDOW_S)
            ),
            quota_burst_cordon_s=float(
                getattr(settings, "zen_quota_burst_cordon_s", QUOTA_BURST_CORDON_S)
            ),
            probe_fail_tolerance=int(
                getattr(settings, "zen_egress_probe_fail_tolerance", 1) or 1
            ),
            last_resort=frozenset(
                getattr(settings, "zen_egress_last_resort", frozenset()) or frozenset()
            ),
        )

    # ------------------------------------------------------------ lifecycle

    def _proxy_for(self, spec: EgressSpec) -> httpx.Proxy | str:
        """Build the httpx proxy for one agent.

        The agents require Basic auth on CONNECT (the tailnet is private but
        the proxy is still gated); credentials come from the shared
        ``agent_secret`` and are injected here rather than stored in the spec,
        so ``agent_url`` — and therefore the ``/admin/egresses`` snapshot and
        logs — never carries a secret.
        """

        if not self._agent_secret:
            return spec.agent_url
        creds = (self._agent_secret, self._agent_secret)
        return httpx.Proxy(spec.agent_url, auth=creds)

    async def start(self) -> None:
        for state in self._states:
            state.client = httpx.AsyncClient(
                proxy=self._proxy_for(state.spec),
                trust_env=False,
                timeout=self._timeout,
            )
        # Probes talk to the agents directly over the tailnet (never through
        # a bucket's own proxy), so they get their own connection pool.
        self._probe_client = httpx.AsyncClient(
            trust_env=False, timeout=self._probe_timeout
        )
        self._probe_task = asyncio.create_task(self._probe_loop())
        logger.info(
            "egress pool started",
            extra={"egresses": [s.spec.name for s in self._states]},
        )

    async def aclose(self) -> None:
        self._closed = True
        if self._probe_task is not None:
            self._probe_task.cancel()
            try:
                await self._probe_task
            except asyncio.CancelledError:
                pass
        if self._probe_client is not None:
            await self._probe_client.aclose()
            self._probe_client = None
        for state in self._states:
            if state.client is not None:
                await state.client.aclose()

    # -------------------------------------------------------------- leasing

    async def acquire(
        self,
        session_key: str = "",
        exclude: frozenset[str] = frozenset(),
    ) -> Lease:
        """Pick the healthy egress with the least in-flight work.

        ``exclude`` lists buckets this request's retry walk has already
        tried: they are removed from every tier, and when nothing remains
        :class:`PoolExhausted` is raised so the caller hands the request to
        the backup chain instead of re-failing the same bucket.

        With ``session_key`` set, the pool first honours SESSION AFFINITY:
        the same conversation keeps hitting the same bucket (same IP), which
        mirrors the genuine client — one opencode CLI session is a single
        serial stream over ONE egress. A bound bucket that is unhealthy or
        cordoned releases the session, which is then re-bound to whatever
        the normal selection picks. Bindings idle for
        ``_affinity_ttl_s`` (10 min) are dropped lazily, freeing the slot
        for a new session. Retries inside one request pass an empty key on
        purpose: after a failure the sibling walk must be free to migrate.

        Ties are the common case (sequential traffic leaves every bucket
        idle), and they are broken by rotation rather than by name — the
        name-based order this replaced pinned every sequential request to
        the alphabetically-first bucket and drained its per-IP daily quota
        first (observed in the 2026-10-15 ECS e2e). The rotation is applied
        before the stable least-inflight sort.

        Ordering (owner decision 2026-10-29 — a failing bucket must not
        leave rotation; re-measured 2026-11-04: cordoned buckets get NO
        tier — the gateway's own bombardment keeps their upstream token
        bucket empty, while a single CLI request through the same cordoned
        IP answers 200. Silence refills them.):

          1. normal healthy buckets;
          2. buckets in a *cooldown* (one recent failure): still candidates,
             just picked after every healthy sibling, so the next request
             tries a different account first and this one serves again as
             soon as it is needed;
          3. last-resort buckets, withheld while any normal bucket can
             serve (a weak uplink that cannot meet the header deadline);
          4. probe-dead legs (a dead link will not heal on its own, so
             failing into it first would tax every request);
          5. nothing — a cordoned bucket is NEVER selectable (0.8.22).
             When every bucket is cordoned (or excluded by the walk),
             acquire raises :class:`PoolExhausted` and the request hands
             to the backup chain with zero upstream attempts. The 0.7.x
             full-state catch-all that used to sit here kept bombardment
             alive: measured 2026-11-04 07:28-07:42Z, once the pool went
             all-cordoned every client request still hit one cordoned IP
             through the catch-all and — with the cordon cap briefly at
             10s — re-hit all four every few seconds, which pinned the
             pool at 429 for hours while single CLI requests through the
             very same IPs answered 200. Silence refills the token
             buckets; cordon expiry re-admits the bucket to tier 1 and
             the next real request re-probes it at CLI-like rate.

        The tiers are cumulative: a bucket appears in exactly one, and the
        first non-empty tier wins. This is why a single transport failure no
        longer parks a third of the pool.
        """

        now = time.monotonic()
        healthy = [
            s for s in self._states if s.available(now) and s.healthy
        ]
        cooling = [s for s in healthy if s.cooling_down(now)]
        normal = [s for s in healthy if not s.cooling_down(now)]
        # Last-resort buckets (a weak uplink that cannot meet the first-byte
        # deadline) are withheld as long as any normal bucket can serve: an
        # equal share of round-robin picks turned every fourth turn into a
        # 60s TTFB stall followed by a failover (measured 2026-10-29).
        ready = [s for s in normal if s.spec.name not in self._last_resort]
        # Everything cordoned/unhealthy: queue upstream rather than inventing
        # a 502. Rotating egresses stay excluded while any alternative
        # exists — their ONT is mid-reboot and every data connection they
        # accept dies with it.
        # CORDONED BUCKETS GET NO TIER ON PURPOSE (0.8.18, reversing 0.8.17):
        # the upstream meters a token bucket with a slow refill per IP. The
        # gateway's own bombardment is what keeps a cordoned IP pinned at 429
        # — measured 2026-11-04 04:38-04:42Z: 55 requests hit cordoned buckets
        # in 4 minutes, every one 429ing, while a SINGLE genuine CLI request
        # through the very same cordoned IPs answered 200 (both mobile
        # 36.149.54.32 and telecom 49.70.12.133). Silence lets the bucket
        # refill; when the cordon expires the bucket returns to `ready` and
        # the first real request re-probes it at CLI-like rate. There is no
        # "exhausted quota" to wait out — only sustained self-inflicted 429s.
        # A last-resort leg that the probe has already declared dead is never
        # worth a 60s TTFB stall: when the three normal buckets are cordoned,
        # handing such a lease out made every request wait for a dead CONNECT
        # before the backup chain could answer (measured 20/20 timeouts on
        # esp32-bucket, 2026-11-14). Excluding it here makes acquire raise
        # PoolExhausted so the fallback answers immediately, with zero
        # upstream attempts. Healthy last-resort legs still serve tier 3.
        dead_legs = [
            s
            for s in self._states
            if not s.healthy
            and not s.cordoned(now)
            and s.spec.name not in self._last_resort
        ]
        tiers = [
            ready,
            # A cooling bucket is still a healthy sibling of the same speed
            # class, so it outranks a last-resort uplink that cannot meet the
            # header deadline anyway.
            [s for s in cooling if s.spec.name not in self._last_resort],
            [s for s in normal if s.spec.name in self._last_resort],
            [s for s in cooling if s.spec.name in self._last_resort],
            dead_legs,
        ]
        if exclude:
            # Retry-walk semantics (0.8.19): a walk that has burned its
            # buckets must hand the request to the backup chain, not re-fail
            # the same bucket four times (measured 38 esp32 attempts for 10
            # client requests).
            tiers = [
                [s for s in tier if s.spec.name not in exclude]
                for tier in tiers
            ]
        usable = next((t for t in tiers if t), None)
        if usable is None:
            # 0.8.22: nothing selectable — every bucket is cordoned, or the
            # walk has burned them all. Raising here (instead of serving a
            # lease from the old full-state catch-all) is what restores the
            # 0.8.18 silence: measured 2026-11-04 07:28-07:42Z, once the
            # pool went all-cordoned every client request still hammered a
            # cordoned IP via the catch-all and, with the cordon cap at 10s,
            # re-hit all four every few seconds — the bombardment kept the
            # pool pinned at 429 while single CLI requests through the same
            # IPs answered 200. The caller hands the request to the backup
            # chain; when a cordon expires the bucket re-enters `ready` and
            # the next real request re-probes it at CLI-like rate.
            raise PoolExhausted(
                "every bucket is either excluded by this request's "
                "retry walk or benched",
                # No ``exclude`` means this is not a burned walk: nothing in
                # the pool can serve anybody (see the class docstring).
                exhausted=not exclude,
            )

        # Session affinity: a bound, still-usable bucket wins outright — the
        # conversation keeps its IP and its serial stream looks exactly like
        # one genuine CLI session. An unusable bound releases the session.
        sticky: EgressState | None = None
        if session_key and self._affinity_ttl_s > 0:
            expired = [
                k
                for k, (_, seen) in self._affinity.items()
                if now - seen > self._affinity_ttl_s
            ]
            for k in expired:
                del self._affinity[k]
            bound = self._affinity.get(session_key)
            if bound is not None:
                name, _seen = bound
                st = next(
                    (s for s in self._states if s.spec.name == name), None
                )
                if (
                    st is not None
                    and st.available(now)
                    and st.healthy
                    and not st.cordoned(now)
                    and not st.cooling_down(now)
                ):
                    sticky = st
                else:
                    # Unhealthy / cordoned / cooling (a recent failure —
                    # 2026-11-04: a bound bucket whose upstream RSTs every
                    # connection stays healthy=True forever, so the session
                    # pinned to it without this clause and burned every turn
                    # on the same doomed IP) / retired: release the binding.
                    # The re-bind below logs the migration with the bucket
                    # the session actually lands on.
                    del self._affinity[session_key]

        if sticky is not None:
            rotated = [sticky]
        else:
            offset = next(self._rr) % len(usable)
            rotated = usable[offset:] + usable[:offset]
            # A NEW session prefers a bucket no other live session is bound
            # to ("往下排"): ties in the normal tier are broken by (live
            # bindings, in-flight) so four sessions spread across four
            # buckets before any bucket hosts two.
            if session_key:
                live = self._live_bindings(now)
                rotated.sort(
                    key=lambda s: (live.get(s.spec.name, 0), s.inflight)
                )
        # Per-bucket concurrency gate: only buckets with spare in-flight
        # slots are handed out; when none has one, the caller WAITS (bounded)
        # for a release instead of bursting another upstream connection into
        # an already-saturated rate window.
        if self._max_inflight > 0:
            candidates = [s for s in rotated if s.inflight < self._max_inflight]
            if not candidates:
                logger.info(
                    "egress inflight cap reached; queueing for a slot",
                    extra={"cap": self._max_inflight, "wait_s": self._inflight_wait_s},
                )
                deadline = time.monotonic() + self._inflight_wait_s
                while time.monotonic() < deadline:
                    await asyncio.sleep(0.25)
                    candidates = [s for s in rotated if s.inflight < self._max_inflight]
                    if candidates:
                        break
                if candidates:
                    rotated = candidates
                else:
                    logger.warning(
                        "inflight wait expired; exceeding cap to avoid a stall",
                        extra={"cap": self._max_inflight},
                    )
            else:
                rotated = candidates
        state = min(rotated, key=lambda s: s.inflight)
        state.inflight += 1
        if session_key and state.healthy and not state.cordoned(now):
            # (Re)bind the session to the bucket that actually served it:
            # first turns stick, migrated sessions re-bind to their new
            # bucket, and every hit refreshes the idle clock. Healthy-only:
            # a lease served from the dead-leg/cordon catch-all (e.g. the
            # start-up window before the first probe lands, measured
            # 2026-11-04 06:01 — three fresh sessions bound to the one
            # bucket whose upstream RSTs everything) must NOT pin the
            # conversation to a bucket that was never proven good.
            bound = self._affinity.get(session_key)
            self._affinity[session_key] = (state.spec.name, time.monotonic())
            if bound is None or bound[0] != state.spec.name:
                # New binding (or a migration onto a different bucket) — log
                # it so session->bucket mapping stays observable; steady hits
                # stay silent.
                logger.info(
                    "session affinity bound"
                    if bound is None
                    else "egress affinity migrated",
                    extra={"session": session_key, "egress": state.spec.name},
                )
        if state.cordoned(now):
            logger.warning(
                "no healthy egress; using cordoned bucket",
                extra={"egress": state.spec.name, "reason": state.cordon_reason},
            )
            EVENTS.emit(
                "request_on_cordoned_bucket",
                egress=state.spec.name,
                cordon_reason=state.cordon_reason[:120],
            )
        return Lease(state)

    # ------------------------------------------------------- rotation (P5)

    def attach_release_observer(self, observer: ReleaseObserver) -> None:
        """Register the release observer (builders wire the rotator late)."""

        self._observer = observer

    def request_recovery(self) -> None:
        """Ask the device side for fresh IPs while the pool serves nothing.

        Called on the acquire path when ``PoolExhausted.exhausted`` is set:
        the request that discovered it never touched an upstream, so no
        release event fires and the ``_note_deadlock`` hook (which rides the
        release path) cannot see it. Without this a pool that went dark
        between requests — or was drained by a walk that ended on a relay —
        would stay dark until the cordons expired, which is precisely the
        retry-the-same-burned-IP loop the rotation exists to break.
        """

        now = time.monotonic()
        # Daily-quota verdicts only — a burst bench clears by itself and must
        # not reboot an ONT (see _note_deadlock for the full reasoning).
        benched = tuple(
            s.spec.name
            for s in self._states
            if s.cordoned(now)
            and s.cordon_reason.split(" (", 1)[0] == "free_quota_exhausted"
        )
        if self._observer is None or not benched:
            return
        try:
            self._observer.on_deadlock(benched, reason="acquire_pool_exhausted")
        except Exception:
            logger.exception("rotation observer failed on acquire exhaustion")

    def find(self, name: str) -> EgressState | None:
        return next((s for s in self._states if s.spec.name == name), None)

    @property
    def size(self) -> int:
        """Number of configured buckets (failover budget source)."""

        return len(self._states)

    def mark_rotating(self, name: str, rotating: bool) -> bool:
        """Flag an egress as driving an ONT rotation; selection skips it.

        The flag is per DEVICE, not per bucket. Production runs two buckets on
        one Windows box (`:10001` mobile wired, `:10002` telecom WiFi); the
        ONT reboot the rotator drives takes that whole machine off the network,
        so its sibling uplink is down for exactly as long even though nothing
        asked IT to rotate. Flagging only the target left the sibling looking
        merely "unhealthy", which sent it to the `dead_legs` tier where it kept
        winning picks and answering them with CONNECT timeouts — measured
        2026-11-24: 5 of 5 mobile rotations were followed by a telecom probe
        failure 31-51s later, and every one of those rotations is 2 of the 3
        carrier buckets out of service at once.
        """

        state = self.find(name)
        if state is None:
            return False
        device = state.spec.device
        changed = False
        for peer in self._states:
            if peer.spec.device != device:
                continue
            if peer.rotating is bool(rotating):
                continue
            peer.rotating = bool(rotating)
            changed = True
            if rotating:
                # A sibling that was healthy when the reboot started is not
                # "dead" — it is collateral. Drop its alert bookkeeping so the
                # unavoidable probe failure that follows is attributed to the
                # rotation (INFO) instead of being reported as a fresh outage.
                peer.probe_alert_sent = False
        return changed

    def device_siblings(self, name: str) -> tuple[str, ...]:
        """Other buckets on the same physical host (fate-sharing peers)."""

        state = self.find(name)
        if state is None:
            return ()
        device = state.spec.device
        return tuple(
            s.spec.name for s in self._states if s.spec.device == device and s.spec.name != name
        )

    def device_rotating(self, name: str) -> bool:
        """True while ANY bucket on this egress's host is mid-rotation."""

        state = self.find(name)
        if state is None:
            return False
        device = state.spec.device
        return any(s.rotating for s in self._states if s.spec.device == device)

    def apply_rotation_success(
        self, name: str, ip: str, ip_at: str = "", ip_from: str | None = None
    ) -> bool:
        """Fold a verified rotation outcome into the egress state.

        The new IP was observed on ``/healthz`` inside the bucket prefix by
        the rotator, so the state is trustworthy here: clear any cordon
        (including the per-IP daily-quota one — the fresh IP has its own
        fresh quota) and mark the egress healthy immediately, without
        waiting for the next slow probe. ``ip_from`` is the address the
        rotator captured *before* the attempt; the probe loop often lands
        the new IP first (measured 2026-10-30 02:52:50 vs 02:53:09), so
        ``state.egress_ip`` at apply time already IS the new address and
        would make the audit event read as a no-op "same-IP rotation".
        """

        state = self.find(name)
        if state is None:
            return False
        previous = state.egress_ip
        now = time.monotonic()
        state.egress_ip = ip
        # A rotation that actually landed on a DIFFERENT address starts that
        # address's slate clean; the fresh-address attribution rule reads
        # this. A same-IP re-issue is deliberately excluded — the ONT
        # re-dialled and the ISP handed back the same address, whose daily
        # allowance is still spent, so calling it "fresh" would suppress the
        # one verdict that is correct for it.
        #
        # ``ip_from`` covers the process-start case: the rotator captured the
        # pre-attempt address even when no probe had landed yet, so
        # ``state.egress_ip`` was still None and the comparison above has
        # nothing to work with.
        before = previous or ip_from or ""
        if before and before != ip:
            state.served_on_ip = 0
            state.egress_ip_changed_at = now
        if ip_at:
            state.egress_ip_at = ip_at
        state.last_probe_ok = True
        state.last_probe_at = now
        state.healthy = True
        state.failures = 0
        state.cordoned_until = 0.0
        state.cordon_reason = ""
        state.cooldown_until = 0.0
        logger.info(
            "egress rotation complete: new egress IP live",
            extra={"egress": name, "previous_ip": previous, "current_ip": ip},
        )
        EVENTS.emit(
            "rotation_applied",
            egress=name,
            ip_from=ip_from if ip_from is not None else previous,
            ip_to=ip,
        )
        return True

    async def release(
        self, lease: Lease, *, ok: bool, kind: str = "", retry_after_s: float | None = None
    ) -> None:
        """Release a lease and fold its outcome into cordon accounting.

        Idempotent: the second call for the same lease is a no-op, so a
        transport that released and then re-raised cannot corrupt the
        bucket's in-flight accounting.
        """

        state = lease.state
        if lease.released:
            logger.debug(
                "lease already released; ignoring duplicate verdict",
                extra={"egress": state.spec.name, "reason": kind},
            )
            return
        lease.released = True
        state.inflight = max(0, state.inflight - 1)
        state.total += 1
        # Per-request ledger event (AGENTS.md: bucket traffic must be
        # readable from the JSONL event stream with bucket_name + egress_ip;
        # until 0.8.24 only cordon/fallback events existed, so per-bucket
        # traffic stats died with the in-memory counters on every restart).
        EVENTS.emit(
            "egress_request",
            egress=state.spec.name,
            egress_ip=state.egress_ip,
            ok=ok,
            kind=kind if kind else ("ok" if ok else "error"),
            retry_after_s=round(retry_after_s, 1)
            if retry_after_s is not None
            else None,
        )
        now = time.monotonic()
        if ok:
            state.failures = 0
            state.last_error = ""
            # One more completed call against this address's allowance; the
            # hard-429 attribution rule below reads it.
            state.served_on_ip += 1
            # A completed request proves the burst is over: the next hard 429
            # gets the cheap burst verdict again instead of being escalated to
            # a daily bench.
            state.burst_verdicts = 0
            # A success is the only proof the leg works again: drop the
            # demotion immediately so the bucket returns to its normal share
            # of rotation on the very next pick.
            state.cooldown_until = 0.0
            # Same proof applies to an IP-scoped cordon: the cap in
            # ZEN_QUOTA_CORDON_MAX_S exists so an expired verdict gets
            # re-tested, and the re-test answering 200 must end the bench
            # right there. Without this the capped window ran to its full
            # length even after the leg demonstrably worked — OPERATIONS
            # §4.1 and the 0.8.7 changelog both promise "任意一次 200 立即
            # 解除" (a 429 costs no quota, so the retry is free).
            self._lift_cordon_on_success(state, now)
            # The ok path used to return before the observer ran, which
            # meant counters.record() never saw a single completed request
            # and the rotation threshold could not fire (found 2026-10-17:
            # every bucket showed count=0 after a full day of 200s). The
            # release outcome must reach the trigger logic on ok too.
            self._notify_observer(
                state, ok, kind, retry_after_s, tokens=lease.tokens
            )
            return
        state.failures += 1
        state.last_error = kind or "error"
        state.last_error_at = now
        if kind == "http_429":
            # Soft throttling (short Retry-After) is NOT a daily-quota
            # verdict: benching the bucket until UTC midnight for a 30s
            # throttle used to cost the bucket the rest of the day. Only the
            # hard shape (Retry-After > 1h, or none at all) means the
            # allowance is gone.
            #
            # Scope (per-IP, settled 2026-10-29 09:15): the allowance is
            # metered per egress IP, not per account — mobile hard-429'd while
            # telecom/cc9 answered 42 requests with 200s, and cc9 recovered
            # immediately after an IP change (the 0.7.12-0.7.16 "account
            # scoped" reading is retired).
            #
            # Duration (capped 2026-10-29 20:50 CST): Retry-After on a hard
            # 429 names the window reset, but the real condition often clears
            # far sooner. Measured tonight: `owin10-mobile` was cordoned
            # `free_quota_exhausted` at 12:34 UTC (Retry-After 41106s) and
            # answered 200 again on the SAME IP (36.149.54.10) at 12:47 —
            # a 12-minute outage cost that bucket 11 hours of rotation and,
            # with the backup chain out of balance, turned every subsequent
            # request into a 503. The cordon is therefore bounded by
            # ZEN_QUOTA_CORDON_MAX_S so an expired verdict is re-tested
            # instead of being trusted for the rest of the day; a single
            # 200 lifts it (see the ok branch above).
            soft_s = (
                retry_after_s
                if retry_after_s is not None and retry_after_s <= HARD_QUOTA_RETRY_AFTER_S
                else None
            )
            if soft_s is not None:
                self._enter_cordon(
                    state,
                    now + max(30.0, float(soft_s)),
                    "free_quota_soft (short Retry-After)",
                    event_reason="free_quota_soft",
                    detail={"retry_after_s": round(float(soft_s), 1)},
                )
            else:
                # Hard shape (Retry-After absent or pointing at the window
                # reset) is NOT proof that the allowance is gone: the
                # upstream's shared-pool burst throttle forges exactly this
                # shape. 2026-11-17 production: three buckets on three
                # carriers hard-429'd inside 3 seconds and `owin10-telecom`
                # answered 200 again EIGHT SECONDS after being benched
                # "daily quota exhausted" — independent per-IP exhaustion
                # cannot be that simultaneous nor heal that fast. Benching
                # all three for ZEN_QUOTA_CORDON_MAX_S turned a 3-second
                # hiccup into a 10-minute pool outage that clients read as
                # "free usage limit reached" with no allowance burned.
                peers = self._note_hard_429(state, now)
                # Attribution before diagnosis (AGENTS.md 429 归因红线): a
                # per-IP daily allowance cannot be spent by an address that
                # has completed ZERO calls. Measured 2026-11-24 08:06:20 ->
                # 08:06:42: cc9 rotated onto 112.83.208.252 and hard-429'd on
                # its FIRST request 22s later; the daily-quota verdict then
                # rebooted that ONT again, one of three buckets down at once
                # (the other two went for threshold/pool_exhausted within the
                # same minute) which pushed every request onto the backup
                # chain for ~3 minutes. A fresh address answers the same 429
                # shape for the transport-stack / body-freshness / session
                # gates, none of which a new IP fixes — so it gets the cheap
                # burst bench, not the daily bench and not an ONT reboot.
                fresh_address = state.fresh_address()
                if fresh_address:
                    logger.warning(
                        "hard 429 on a freshly-issued egress IP with no "
                        "completed call: not a daily-quota verdict (the "
                        "allowance cannot have been spent by this address)",
                        extra={
                            "egress": state.spec.name,
                            "egress_ip": state.egress_ip,
                            "peers": ";".join(peers),
                            "retry_after_s": retry_after_s,
                        },
                    )
                    EVENTS.emit(
                        "hard_429_on_fresh_ip",
                        egress=state.spec.name,
                        egress_ip=state.egress_ip,
                        peers=";".join(peers),
                        retry_after_s=round(retry_after_s, 1)
                        if retry_after_s is not None
                        else None,
                    )
                # Two independent reasons to prefer the cheap bench over the
                # daily one. Both still escalate after
                # QUOTA_BURST_ESCALATE_AFTER verdicts — that is what keeps a
                # fresh address from becoming a livelock: an IP that keeps
                # 429ing after two CLI-like re-tests is useless, and the pool
                # must ask for a DIFFERENT address instead of re-testing this
                # one every 45s forever. The escalation is bounded by
                # ZEN_EGRESS_ROTATE_MIN_INTERVAL_S and the per-window rotation
                # cap, so it cannot become the 2026-10-25 reboot storm.
                if (
                    self._burst_cordon_s > 0
                    and (len(peers) >= 2 or fresh_address)
                    and state.burst_verdicts < QUOTA_BURST_ESCALATE_AFTER
                ):
                    state.burst_verdicts += 1
                    self._enter_cordon(
                        state,
                        now + self._burst_cordon_s,
                        "free_quota_burst (shared-pool burst throttle)",
                        event_reason="free_quota_burst",
                        detail={
                            "peers": ";".join(peers),
                            "retry_after_s": round(retry_after_s, 1)
                            if retry_after_s is not None
                            else None,
                            "cordon_s": round(self._burst_cordon_s, 1),
                        },
                    )
                    # The first bucket of the burst was already benched as a
                    # daily exhaustion a few seconds ago; pull that verdict
                    # back too, otherwise the pool still sits out the full
                    # daily bench for a hiccup that is already over.
                    self._shorten_burst_cordons(now, self._burst_cordon_s)
                    # A shared-pool burst is NOT a burned allowance, so it must
                    # not reach the rotator as a quota verdict: rebooting the
                    # ONT of every bucket that participates in a hiccup is the
                    # 2026-10-25 failure (32/20/13 reboots in one day), and it
                    # drops a whole LAN's uplink for ~80s each time. Rewriting
                    # the kind is what keeps ZEN_ROTATE_ON_HARD_429 honest —
                    # that switch is documented to fire on *daily quota*, and
                    # this shape only looks like one.
                    kind = "http_429_burst"
                else:
                    window_s = seconds_to_window_reset()
                    capped = (
                        min(window_s, self._quota_cordon_max_s)
                        if self._quota_cordon_max_s > 0
                        else window_s
                    )
                    self._enter_cordon(
                        state,
                        now + capped,
                        "free_quota_exhausted (per-IP daily quota)",
                        event_reason="free_quota_exhausted",
                        detail={
                            "reset_at": datetime.fromtimestamp(
                                next_window_reset(), tz=window_tz
                            ).isoformat(),
                            "retry_after_s": round(retry_after_s, 1)
                            if retry_after_s is not None
                            else None,
                            "cordon_s": round(capped, 1),
                            "capped_from_window_s": round(window_s, 1),
                        },
                    )
                # A per-IP allowance does not refill on its own within the
                # cordon's reach: if this verdict took the LAST usable bucket
                # out of rotation, the pool must ask the device side for a
                # new IP rather than re-test the same burned address when the
                # capped cordon expires (2026-11-24 outage).
                #
                # Only the DAILY branch escalates. A burst bench — including
                # one earned by a fresh address — clears by itself within
                # seconds on the SAME address, so re-dialling the ONT for it
                # reboots a LAN to "fix" a hiccup that is already over, and
                # since a burst hits every bucket at once the deadlock set
                # would be the whole pool (every ONT rebooted together).
                # A burst that really is an exhaustion escalates on its own
                # after QUOTA_BURST_ESCALATE_AFTER verdicts, at which point
                # this branch runs and the re-dial is correct.
                self._note_deadlock(state, now, "free_quota_exhausted")
        elif kind == "free_tier_rejected":
            # The free-tier gate flagged this bucket's egress IP: it cannot
            # serve the free tier until the agent re-dials (measured 2026-10-17:
            # byte-identical body 200s from a fresh IP, 403 from flagged IP).
            # Cordon it now so selection skips it while the rotator re-dials; a
            # successful rotation clears the cordon immediately.
            self._enter_cordon(
                state,
                now + self._cordon_s,
                "free_tier_rejected (egress IP flagged by gate)",
                event_reason="free_tier_rejected",
                detail={"egress_ip": state.egress_ip},
            )
        else:
            # Any transport failure at any streak: demote, never remove.
            #
            # Owner decision 2026-10-29 ("不要移出轮换", applied to the second
            # revision after the drill): a bucket must NOT leave rotation when
            # a request fails. That request is answered by the backup chain,
            # the bucket sinks to the back of the pick order for a cooldown,
            # and the next request resumes normal round-robin — including this
            # bucket. The old rule benched it outright; with four buckets,
            # three such cordons drained the pool and selection was forced
            # onto the buckets it had just benched (114
            # `request_on_cordoned_bucket` events in one day).
            #
            # The escalating cooldown carries the whole "this leg is dead"
            # signal now: the window grows with the streak up to
            # ``_cooldown_max_s`` (default 300s, i.e. the old cordon length),
            # so a dead leg stops winning the pick while staying a legal
            # candidate — and the demoted header deadline (15s) bounds what
            # that can cost.
            #
            # Cordon (removal) is reserved for IP-scoped VERDICTS: a hard 429
            # ("the allowance is gone until the window resets") and a
            # free-tier 403 ("this IP is flagged until it re-dials"). Those are
            # not "one request failed", they are "do not send here again".
            self._enter_cooldown(state, now, kind)
        self._notify_observer(state, ok, kind, retry_after_s)

    def _enter_cooldown(self, state: EgressState, now: float, kind: str) -> None:
        """Demote a bucket for a short window without leaving rotation.

        The cooldown grows with the consecutive-failure streak so a leg that
        is genuinely down stops being the first pick (one header deadline
        per turn), while a one-off blip costs exactly one demotion. It is
        capped well below the cordon window: this is a preference hint, not
        a health verdict.

        Simplified 0.8.19 (owner direction — fix the bug, not stack
        penalties): the exponential-doubling layer added in 0.8.14 existed
        only to stop a dead leg from being re-picked four times inside one
        request's retry walk. That walk now excludes tried buckets
        outright, so a linear streak up to ``_cooldown_max_s`` is all the
        preference a demoted bucket needs.
        """

        streak = max(1, state.failures)
        seconds = min(
            self._cooldown_s * streak,
            self._cooldown_max_s,
        )
        state.cooldown_until = max(state.cooldown_until, now + seconds)
        logger.info(
            "egress demoted (cooldown, still in rotation)",
            extra={
                "egress": state.spec.name,
                "reason": kind,
                "count": streak,
                "elapsed_s": round(seconds, 1),
            },
        )
        EVENTS.emit(
            "egress_cooldown",
            egress=state.spec.name,
            reason=kind,
            count=streak,
            elapsed_s=round(seconds, 1),
        )

    def abandon(self, lease: Lease) -> None:
        """Drop a lease with NO verdict about the bucket.

        Used when the request went away before any upstream byte reached the
        client (client disconnect / task cancellation): the bucket is not at
        fault, so nothing is counted — not a success, not a failure, no
        observer call. Only the in-flight slot is returned, which is what
        keeps least-in-flight selection honest for the rest of the day: a
        cancelled attempt used to leak the slot until the process restarted.
        """

        if lease.released:
            return
        lease.released = True
        lease.state.inflight = max(0, lease.state.inflight - 1)

    def _note_hard_429(self, state: EgressState, now: float) -> list[str]:
        """Record a hard-429 verdict; return the buckets seen inside the window.

        The upstream's burst throttle hits every egress of a shared network
        segment at once (2026-11-17 15:49:10-13 UTC: cc9, mobile and telecom
        inside 3 seconds). Independent per-IP daily exhaustion can never be
        that simultaneous, so the number of distinct buckets inside
        ``_burst_window_s`` is the discriminator between "shared-pool hiccup"
        and "this IP's allowance is gone".
        """

        self._hard_429_log.append((now, state.spec.name))
        cutoff = now - self._burst_window_s
        self._hard_429_log = [row for row in self._hard_429_log if row[0] >= cutoff]
        peers: list[str] = []
        for _, name in self._hard_429_log:
            if name not in peers:
                peers.append(name)
        return peers

    def _shorten_burst_cordons(self, now: float, seconds: float) -> None:
        """Re-classify recent daily-quota benches as shared-pool bursts.

        Only verdicts issued moments ago (they are the ones this burst
        disproves) qualify, and only towards a *shorter* deadline: a bucket
        that is somehow benched past ``now + seconds`` keeps its deadline.
        The escalated case (``burst_verdicts`` reached the cap) never calls
        this, so a genuinely exhausted allowance still gets the daily bench.
        """

        target = now + seconds
        for st in self._states:
            if not st.cordoned(now):
                continue
            if st.cordon_reason.split(" (", 1)[0] != "free_quota_exhausted":
                continue
            if st.burst_verdicts >= QUOTA_BURST_ESCALATE_AFTER:
                # Already re-tested at the burst rate this many times: the
                # allowance really is gone, keep the daily bench.
                continue
            if target >= st.cordoned_until:
                continue
            was_s = st.cordon_remaining_s(now)
            st.cordoned_until = target
            st.cordon_reason = "free_quota_burst (shared-pool burst throttle)"
            st.burst_verdicts += 1
            logger.warning(
                "egress cordon shortened: shared-pool burst, not a per-IP daily quota",
                extra={
                    "egress": st.spec.name,
                    "cordon_reason": "free_quota_exhausted->free_quota_burst",
                    "retry_after_s": round(was_s, 1),
                    "cap": round(seconds, 1),
                },
            )
            EVENTS.emit(
                "cordon_shortened",
                egress=st.spec.name,
                from_reason="free_quota_exhausted",
                to_reason="free_quota_burst",
                cordon_was_s=round(was_s, 1),
                cordon_s=round(seconds, 1),
            )

    def _enter_cordon(
        self,
        state: EgressState,
        until: float,
        reason: str,
        *,
        event_reason: str | None,
        detail: dict[str, object],
    ) -> None:
        """Cordon a bucket, reporting only real state transitions.

        Every 429 used to re-cordon and re-emit at ERROR even though the
        bucket was already benched, so a drained pool produced 48 ERROR
        lines per 6h and ~250 ``cordon`` events per day for three buckets —
        the event ledger, which is the project's only attribution tool,
        drowned in duplicates. Repeated verdicts now extend the deadline
        silently (DEBUG) and only a fresh transition logs/emits.
        """

        core = reason.split(" (", 1)[0]
        now_mono = time.monotonic()
        live = state.cordoned(now_mono)
        already = live and state.cordon_reason.split(" (", 1)[0] == core
        # Never shorten or relabel a live cordon: a soft throttle arriving
        # after a daily-quota verdict must not turn a full-day bench into a
        # 30s cooldown (nor mislabel what the bucket is waiting for).
        if already or (live and until <= state.cordoned_until):
            if not already:
                logger.debug(
                    "shorter cordon verdict ignored",
                    extra={"egress": state.spec.name, "reason": core},
                )
                return
            state.cordoned_until = max(state.cordoned_until, until)
            logger.debug(
                "cordon extended (already cordoned)",
                extra={"egress": state.spec.name, "reason": core},
            )
            return
        state.cordoned_until = until
        state.cordon_reason = reason
        if core == "free_quota_exhausted":
            logger.error(
                "egress cordoned: upstream daily quota exhausted",
                extra={"egress": state.spec.name, **detail},
            )
        elif core == "free_quota_soft":
            logger.warning(
                "egress cordoned: upstream soft throttle",
                extra={"egress": state.spec.name, "reason": reason, **detail},
            )
        elif core == "free_quota_burst":
            # Deliberately WARNING, not ERROR: this is a shared-pool burst the
            # whole segment sees at once, not this bucket's allowance running
            # out. Logging it as "daily quota exhausted" is what sent operators
            # chasing a quota that was never burned (2026-11-17).
            logger.warning(
                "egress cordoned: shared-pool burst throttle (short silence)",
                extra={"egress": state.spec.name, "reason": reason, **detail},
            )
        elif core == "free_tier_rejected":
            logger.error(
                "egress cordoned: free-tier gate flagged this egress IP",
                extra={"egress": state.spec.name, **detail},
            )
        else:
            logger.warning(
                "egress cordoned after repeated failures",
                extra={"egress": state.spec.name, "reason": reason, **detail},
            )
        EVENTS.emit(
            "cordon",
            egress=state.spec.name,
            cordon_reason=event_reason or reason[:120],
            **detail,
        )

    def _notify_observer(
        self,
        state: EgressState,
        ok: bool,
        kind: str,
        retry_after_s: float | None,
        *,
        tokens: int = 0,
    ) -> None:
        """Fold one release outcome into the rotator/counters (never fatal)."""

        if self._observer is None:
            return
        try:
            self._observer.on_release(
                state.spec.name,
                ok=ok,
                kind=kind,
                retry_after_s=retry_after_s,
                tokens=tokens,
            )
        except Exception:
            # Counter/rotation bookkeeping must never break the release
            # path; the probe loop keeps serving state independently.
            logger.exception(
                "release observer failed", extra={"egress": state.spec.name}
            )

    def _usable_after(self, state: EgressState, now: float) -> int:
        """Buckets a NEW request could be served from right now.

        ``state`` is excluded: it is the bucket whose verdict is being
        folded, and the question this answers is "can the pool still serve
        without it?". Counts only non-cordoned, agent-healthy legs — the
        same gates ``acquire`` applies before it hands out a lease.
        """

        return sum(
            1
            for s in self._states
            if s is not state and s.available(now) and s.healthy
        )

    def _note_deadlock(self, state: EgressState, now: float, reason: str) -> None:
        """Escalate to the rotation driver when the pool has nothing left.

        A per-IP quota verdict on the LAST usable bucket is not a "wait for
        the token bucket to refill" situation: the allowance is metered per
        egress IP and only a fresh IP gets a fresh allowance, which is
        exactly what the device-side rotation provides. Without this the
        cordon alone is the only response, and the capped cordon
        (``ZEN_QUOTA_CORDON_MAX_S``) turns into a retry-against-the-same-
        burned-IP loop — the 2026-11-24 outage. Silence-with-cordon remains
        correct while a healthy sibling exists, so the check is
        deliberately about the pool, not about this bucket.
        """

        if self._usable_after(state, now) > 0:
            return
        # Every bucket benched by a DAILY-quota verdict is equally burned: the
        # allowance is metered per source address, so each one needs its own
        # fresh IP before the pool is healthy again.
        #
        # A `free_quota_burst` bench is deliberately NOT collected here. That
        # verdict is the shared-pool throttle, whose defining property is that
        # it clears on its own within seconds-to-minutes on the SAME address
        # (2026-11-17: three carriers 429'd together and telecom answered 200
        # eight seconds later). Re-dialling the ONT for it reboots the LAN to
        # "fix" a hiccup that was already over — and since a burst hits every
        # bucket at once, the deadlock set would be the whole pool, i.e. every
        # ONT rebooted at the same moment. Bursts are handled by the short
        # cordon alone; if one escalates into a real exhaustion, that bucket's
        # reason becomes `free_quota_exhausted` and lands here naturally.
        benched = tuple(
            s.spec.name
            for s in self._states
            if s.cordoned(now)
            and s.cordon_reason.split(" (", 1)[0] == "free_quota_exhausted"
        )
        logger.error(
            "egress pool exhausted: the quota verdict on this bucket left "
            "no usable sibling; requesting IP rotations instead of "
            "waiting out the cordon",
            extra={
                "egress": state.spec.name,
                "reason": reason,
                "benched": ";".join(benched),
            },
        )
        EVENTS.emit(
            "pool_exhausted",
            egress=state.spec.name,
            egress_ip=state.egress_ip,
            reason=reason,
            benched=";".join(benched),
        )
        if self._observer is None or not benched:
            return
        try:
            self._observer.on_deadlock(benched, reason=reason)
        except Exception:
            logger.exception(
                "rotation observer failed on pool exhaustion",
                extra={"egress": state.spec.name},
            )

    # --------------------------------------------------------------- probes

    async def _probe_loop(self) -> None:
        while not self._closed:
            for state in self._states:
                try:
                    await self._probe_one(state)
                except Exception:  # never let one probe kill the loop
                    logger.exception(
                        "probe failed unexpectedly", extra={"egress": state.spec.name}
                    )
            await asyncio.sleep(self._probe_interval_s)

    def _lift_cordon_on_success(self, state: EgressState, now: float) -> None:
        """End an IP-scoped cordon the moment a request on it answers 200.

        The cordon is a verdict about the *egress IP* ("do not send here
        again"), and a completed request is direct counter-evidence. This
        matters because acquire() deliberately falls back to cordoned
        buckets when nothing else is left (queue upstream beats inventing a
        502), so such a re-test does happen and its result must count.
        Combined with the ZEN_QUOTA_CORDON_MAX_S cap this makes the bench
        self-correcting: expire, re-test for free, clear on first success.

        Scope: IP-scoped verdicts only (quota exhaustion, soft throttle and
        the free-tier gate). Any other cordon reason is either already
        cleared on the rotation path or is not something a single 200
        disproves.
        """

        if not state.cordoned(now):
            return
        reason = state.cordon_reason.split(" (", 1)[0]
        if reason not in self._SUCCESS_LIFTABLE_CORDON_REASONS:
            return
        state.cordoned_until = 0.0
        state.cordon_reason = ""
        logger.info(
            "cordon lifted: the bucket answered a request after the verdict",
            extra={"egress": state.spec.name, "cordon_reason": reason},
        )
        EVENTS.emit(
            "cordon_lifted",
            egress=state.spec.name,
            cordon_reason=reason,
            reason="request_ok",
        )

    def _lift_ip_scoped_cordon(self, state: EgressState, new_ip: str) -> None:
        """Undo cordons whose reason was a verdict about the previous IP.

        Both quota exhaustion (429 ``FreeUsageLimitError``) and the
        free-tier gate (403 ``FreeTierError``) are per-source-address
        verdicts (measured 2026-10-17: byte-identical bodies accept a
        fresh IP, reject the flagged one). The rotation driver already
        clears cordon on a verified rotation; this closes the remaining
        gap: the ISP re-dials on its own while the bucket sits on a
        full-day quota cordon — observed 2026-10-24 on the since-retired opc2
        bucket, which re-dialed
        after its rotate call was unreachable and the healthy new
        ``36.149.55.24`` stayed benched until the window reset.

        Preconditions: a live cordon, the probe just succeeded (``ok``),
        the IP really changed, and the cordon reason is one of the
        IP-scoped verdicts. Anything else (an expired cordon, transport
        streaks, plain cooldowns) keeps its deadline; a fresh IP that is
        also exhausted will re-cordon on its own first 429. The live-cordon
        gate runs before the reason is even read: a cordon that expired on
        its own leaves the stale reason string in place, and without the
        gate a probe that happened to observe an IP change after expiry
        still emitted ``cordon_lifted`` carrying the old reason (QA backlog
        observation, 0.8.25 verification) — there was no live cordon left
        to lift, so the event misdescribed the pool. Expired cordons are
        already invisible to selection (``cordoned`` re-checks the clock),
        so the early return changes no runtime verdict.

        ``expect_prefix`` is deliberately NOT a precondition here (it is an
        audit field, per ARCHITECTURE §6). Gating availability on a
        hand-maintained CIDR allowlist deadlocked the pool: on 2026-10-25
        owin10-telecom dialled a legitimate ``117.95.178.237`` that no
        prefix listed, so its cordon could never lift and 11 of 21
        rotations were recorded as failures while the bucket served fine.
        A mismatch is reported instead of enforced.
        """

        if not state.cordoned(time.monotonic()):
            return
        reason = state.cordon_reason.split(" (", 1)[0]
        if reason not in self._IP_SCOPED_CORDON_REASONS:
            return
        state.cordoned_until = 0.0
        state.cordon_reason = ""
        state.failures = 0
        in_prefix = state.spec.matches_prefix(new_ip)
        logger.info(
            "cordon lifted: egress IP changed, the old verdict does not carry over",
            extra={
                "egress": state.spec.name,
                "cordon_reason": reason,
                "ip": new_ip,
                "matches_prefix": in_prefix,
            },
        )
        EVENTS.emit(
            "cordon_lifted",
            egress=state.spec.name,
            cordon_reason=reason,
            ip_to=new_ip,
            matches_prefix=in_prefix,
        )
        if not in_prefix:
            # Keep the stale allowlist visible without letting it decide
            # availability: operators need to refresh expect_prefix.
            logger.warning(
                "egress ip outside the configured prefix (audit only)",
                extra={"egress": state.spec.name, "ip": new_ip},
            )
            EVENTS.emit(
                "prefix_mismatch", egress=state.spec.name, egress_ip=new_ip
            )

    async def _probe_one(self, state: EgressState) -> None:
        headers = {}
        if self._agent_secret:
            import base64

            token = base64.b64encode(
                f"{self._agent_secret}:{self._agent_secret}".encode()
            ).decode()
            headers["Authorization"] = f"Basic {token}"
        # One long-lived client for every probe (three buckets every 30s used
        # to open a fresh connection pool each round, which both churned
        # sockets on the tailnet and made a connect timeout indistinguishable
        # from a programming error).
        client = self._probe_client
        try:
            if client is None:  # pragma: no cover - start() always sets it
                async with httpx.AsyncClient(
                    trust_env=False, timeout=self._probe_timeout
                ) as one_off:
                    resp = await one_off.get(
                        f"{state.spec.agent_url.rstrip('/')}/healthz", headers=headers
                    )
                    payload = resp.json() if resp.status_code == 200 else {}
            else:
                resp = await client.get(
                    f"{state.spec.agent_url.rstrip('/')}/healthz", headers=headers
                )
                payload = resp.json() if resp.status_code == 200 else {}
        except (httpx.HTTPError, ValueError) as exc:
            # A transport failure against the agent IS the health verdict.
            # Previously the exception escaped to the probe loop, which
            # logged a full traceback as "probe failed unexpectedly" and left
            # ``healthy``/``last_probe_ok`` untouched: a dead agent kept
            # receiving client work until three request-level failures piled
            # up (2026-10-25: "10 consecutive failures (transport)" streaks
            # and 305s header stalls on the same bucket).
            self._mark_probe_failed(state, type(exc).__name__)
            return
        if not isinstance(payload, dict):
            # Any non-object JSON (a list, a bare string) is a broken agent,
            # not a crash: treating it as an empty payload keeps the loop on
            # its normal healthy/unhealthy path instead of raising
            # AttributeError out of ``payload.get`` below.
            payload = {}
        now = time.monotonic()
        state.last_probe_at = now
        ok = bool(payload.get("ready")) and resp.status_code == 200
        # Layered defence with the agent's own readiness: an agent that
        # answers ready=true but reports a failed egress probe
        # (``egress_probe_ok=false`` — outbound sockets failing) must not
        # receive client work; older agents that omit the field keep the
        # previous behaviour (default true).
        if payload.get("egress_probe_ok") is False:
            ok = False
        # ``wrong_network`` (esp32-bucket adapter): the agent is up and its
        # own outbound probe succeeds, but the MiFi it tunnels through is
        # associated to an SSID outside the expected carrier network. Its
        # ``ready``/``egress_probe_ok`` both stay true, so without this the
        # pool kept treating a leg that ECONNRESETs every tunnel as the
        # healthiest candidate — 2026-11-24: with the three carrier buckets
        # under a quota cordon it absorbed every request and produced 288
        # transport failures against 16 successes. A wrong-network leg is a
        # HARD verdict, exactly like an unreachable agent: it cannot serve
        # the free tier until the device re-associates.
        if payload.get("wrong_network") is True:
            ok = False
        previous_ok = state.healthy
        state.last_probe_ok = ok
        ip = payload.get("egress_ip") if isinstance(payload, dict) else None
        ip_changed = False
        current_ip = ""
        if isinstance(ip, str) and ip:
            current_ip = ip
            ip_changed = ip != state.egress_ip
            if ip_changed:
                # Observation folding (0.8.26): a mobile CGNAT re-dials
                # between the same two addresses every 30-60s (win107,
                # 2026-11-06: 191 ``egress_ip_observed`` events in a day for
                # one IP pair), so the same before/after pair inside the
                # suppression window updates the runtime state silently and
                # only the first occurrence reaches the ledger. The pair is
                # the signature, so a genuinely new address (different pair)
                # or an expired window re-arms full recording — long-term
                # audit capability is kept. The first observation never
                # folds (``egress_ip`` is still ``None`` then). Runtime
                # semantics are untouched: health, cordon lifts and the
                # ``egress_ip`` fields below update exactly as before.
                signature = "|".join(sorted((state.egress_ip or "", ip)))
                if (
                    signature == state.ip_flap_signature
                    and now - state.ip_flap_at < _IP_FLAP_SUPPRESS_S
                ):
                    logger.debug(
                        "egress ip flap folded inside the suppression window",
                        extra={
                            "egress": state.spec.name,
                            "previous": state.egress_ip,
                            "current": ip,
                        },
                    )
                else:
                    state.ip_flap_signature = signature
                    state.ip_flap_at = now
                    logger.info(
                        "egress ip changed",
                        extra={
                            "egress": state.spec.name,
                            "previous": state.egress_ip,
                            "current": ip,
                        },
                    )
                    # The probe loop is the IPs' source of truth: any change
                    # (rotation, ISP re-issuing, the eth leg flapping) lands
                    # here with the before/after pair for the audit trail.
                    EVENTS.emit(
                        "egress_ip_observed",
                        egress=state.spec.name,
                        previous=state.egress_ip,
                        current=ip,
                        matches_prefix=state.spec.matches_prefix(ip),
                    )
            if ip_changed and state.egress_ip:
                # The address itself changed (ISP re-dial, CGNAT flap): the
                # new one starts with a clean slate for the attribution rule.
                # Guarded on a KNOWN previous address — the first observation
                # after process start also "changes" the IP (None -> x) but
                # that address may be hours old and genuinely burned, so it
                # must keep whatever standing the pool can infer for it.
                state.served_on_ip = 0
                state.egress_ip_changed_at = now
            state.egress_ip = ip
            state.egress_ip_at = str(payload.get("egress_ip_at") or "")
        # ip-matching is informational only (do not gate health)
        if not ok:
            # A 200 answer that says "not ready" is a *soft* verdict: the
            # agent is up and talking, only its outbound leg is momentarily
            # unusable (the agent itself probes ipip.net every 30s with an
            # 8s timeout, so one dropped packet on an LTE uplink is enough).
            # Measured 2026-10-29: 13 such flaps in 5h, each self-healed on
            # the very next probe, none backed by a request-level failure
            # (those buckets served 20/21 requests with failures=0).
            # Tolerating a few of them keeps the bucket in rotation, which
            # spreads traffic over more IPs and slows daily-allowance burn.
            # Transport failures / non-200 stay HARD (handled above): a
            # bucket whose agent is unreachable must leave rotation at once
            # (2026-10-25 zombie-bucket incident).
            self._probe_soft_failure(
                state,
                self._probe_fail_reason(resp.status_code, payload),
                was_healthy=previous_ok,
            )
            return
        state.healthy = True
        state.probe_soft_fail_streak = 0
        state.probe_alert_sent = False
        if ip_changed:
            # Only lift on a *proven-good* probe: a ready=false answer with
            # a fresh IP means the agent is still mid-recovery.
            self._lift_ip_scoped_cordon(state, current_ip)
        if previous_ok is False:
            logger.info("egress agent reachable again", extra={"egress": state.spec.name})
            EVENTS.emit("egress_recovered", egress=state.spec.name)
            # The agent just came back from a probe-level outage: any failure
            # streak it accumulated while it was down is stale evidence about
            # the old (unreachable) incarnation, so give it a clean slate.
            if not state.cordoned(now):
                state.failures = 0
                state.cordon_reason = ""

    @staticmethod
    def _probe_fail_reason(status_code: int, payload: dict[str, object]) -> str:
        """Name the exact field a not-ready answer came from.

        2026-10-29 review: every flap in the ledger read ``agent not ready``,
        which is the same string for "agent admits its own outbound probe
        failed" and "agent reports ready=false" — the two have different
        remedies (device uplink vs. agent state), and the ambiguity made the
        nightly report unable to attribute them. Keep both spellings stable so
        findings can group by them.
        """

        if status_code != 200:
            return f"status {status_code}"
        if payload.get("wrong_network") is True:
            return "wrong_network=true"
        if payload.get("egress_probe_ok") is False:
            return "egress_probe_ok=false"
        return "ready=false"

    def _probe_soft_failure(
        self, state: EgressState, reason: str, *, was_healthy: bool
    ) -> None:
        """Fold a soft (200-but-not-ready) probe failure into health state.

        The bucket leaves rotation only once ``ZEN_EGRESS_PROBE_FAIL_TOLERANCE``
        consecutive soft failures pile up; below that the streak is logged as
        INFO (no WARNING, no ``probe_failed`` event) so a single LTE blip does
        not show up as a pool outage. ``last_probe_ok`` still reports the raw
        truth — the snapshot must not claim a broken probe succeeded.
        """

        state.probe_soft_fail_streak += 1
        streak = state.probe_soft_fail_streak
        suffix = f" ({streak}/{self._probe_fail_tolerance})"
        if streak < self._probe_fail_tolerance:
            logger.info(
                "egress probe soft failure (tolerated)",
                extra={"egress": state.spec.name, "reason": reason + suffix},
            )
            return
        self._mark_probe_failed(state, reason + suffix, was_healthy=was_healthy)

    def _mark_probe_failed(
        self, state: EgressState, reason: str, *, was_healthy: bool | None = None
    ) -> None:
        """Fold an unreachable/unready agent into the health state.

        One WARNING line per transition (an agent that stays down must not
        re-log every 30s) and no traceback: a connect timeout is a normal
        operating condition on this network, not a defect.
        """

        state.last_probe_at = time.monotonic()
        state.last_probe_ok = False
        # Collateral damage from a sibling's ONT reboot is not this bucket's
        # fault and must not be recorded as its own outage. The reboot drops
        # the shared machine's network, so the sibling agent times out for the
        # same ~80s the target does. Two things go wrong if that is folded in
        # as an ordinary failure (both observed 2026-11-24): the ledger reads
        # a single-uplink rotation as a pool-wide outage, and `healthy=False`
        # outlives the reboot — the sibling then sits in the `dead_legs` tier,
        # still selectable, still answering with CONNECT timeouts, until the
        # next probe round happens to land after the machine is back.
        #
        # Keeping the last-known health instead is safe because `rotating` is
        # already True for the whole window: `available()` refuses to hand out
        # a lease, so nothing is routed here while the reboot is in flight, and
        # the first probe after `mark_rotating(False)` decides for real.
        if state.rotating:
            logger.info(
                "egress probe failed while its host is mid-rotation; not an outage",
                extra={"egress": state.spec.name, "reason": reason[:80]},
            )
            EVENTS.emit(
                "probe_failed_during_rotation",
                egress=state.spec.name,
                reason=reason[:80],
            )
            return
        if was_healthy is None:
            was_healthy = state.healthy
        state.healthy = False
        # A bucket that is broken from process start never transitions
        # healthy->unhealthy, so the 0.7.x rule below wrote nothing at all:
        # `owin10-telecom` sat at bind_source=192.168.2.235 (an address that
        # no longer existed on the host) for hours while the ledger showed a
        # perfectly clean pool — the fact only surfaced through
        # /admin/egresses. `probe_alert_sent` makes the FIRST failure of an
        # outage segment visible regardless of the previous state, while
        # still logging once per segment (not every 30s).
        if was_healthy or not state.probe_alert_sent:
            state.probe_alert_sent = True
            logger.warning(
                "egress agent probe failed: bucket marked unhealthy",
                extra={"egress": state.spec.name, "reason": reason[:80]},
            )
            EVENTS.emit("probe_failed", egress=state.spec.name, reason=reason[:80])

    # ---------------------------------------------------------------- views

    def snapshot(self) -> list[dict[str, object]]:
        now = time.monotonic()
        rows = []
        for state in self._states:
            row = state.snapshot(now)
            row["last_resort"] = state.spec.name in self._last_resort
            rows.append(row)
        return rows

    def names(self) -> list[str]:
        return [state.spec.name for state in self._states]
