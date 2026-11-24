"""zen-direct adapter: one upstream attempt, bucket failover, transport choice.

Scope of this module — orchestration only. The protocol facts it composes live
next to it: :mod:`.protocol` (headers/ids), :mod:`.prompt` (body gate),
:mod:`.tools` (shape gate), :mod:`.body` (composition), :mod:`.aggregate`
(non-streaming replies), :mod:`.errors` (free-tier rewrites).

Responsibilities:

* **Always stream upstream.** The free tier 403s ``stream: false``, so a
  non-streaming client is served by aggregating the SSE.
* **Bucket failover.** 429 / 5xx / transport failure / free-tier 403 release
  the lease and retry on the next bucket — none of these depend on the request
  and no client byte has been sent yet. The loop is bounded so a drained pool
  answers instead of hanging. Never retried after bytes reached the client.
  The backup chain engages only after the pool's attempts are spent (or in a
  pool-wide blackout): a healthy sibling answers with the same model, which
  is always preferable — 2026-10-29: a dead backup chain turned every
  single-bucket 429 into a hard 503 while three siblings were healthy.
* **Per-attempt session mint.** Headers are rebuilt inside the loop: upstream
  sessions are single-use, and a replay returns the quota-shaped 429.
* **Transport choice.** bun (boringssl/HTTP2) is required by the transport
  fingerprint gate; httpx remains the dev/test fallback.

Authority for every rule above: AGENTS.md 硬约束 1.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from typing import Any, Mapping
from urllib.parse import quote_plus, urlparse

import httpx

from ...config import Settings
from ...egress.pool import EgressPool, Lease, PoolExhausted
from ...model_profile import estimate_billed_tokens, estimate_upstream_tokens
from ...model_profile import profile as model_profile
from ..openai_http import ResponseLike, StreamRelay, _raw_relay_body
from ..zen_bun_transport import BunTransport, BunTransportError
from .aggregate import StreamStalled, aggregate_sse
from .body import build_body
from .errors import (
    egress_unavailable_result,
    is_free_tier_rejection,
)
from .policy import Applied, apply_request_policy
from .protocol import build_headers, retry_after_seconds
from .tools import builtin_tools

logger = logging.getLogger("proxy_opencode.zen")

# Bucket-failover cap for 429 / 5xx / free-tier 403 / transport retries. A
# fully-drained pool must still surface its last upstream error instead of
# looping until the client times out. 4 consecutive bucket failures before
# the backup chain may engage (ops decision 2026-11-04: three was too eager
# to hand hermes-shaped traffic to the truncating backup).
FAILOVER_MAX_ATTEMPTS = 4

# StreamRelay close-hook outcome -> (pool release ok, kind).
#
# Only transport-level failures count against the egress bucket: a stalled or
# interrupted stream means the tunnel/upstream path stopped delivering, and
# three consecutive failures cordon the bucket. A clean upstream cut ("cut") is
# an upstream-content failure a healthy tunnel merely forwarded. Unknown
# outcomes default to failure so a new outcome can never count as success.
STREAM_OUTCOMES: dict[str, tuple[bool, str]] = {
    "completed": (True, ""),
    "disconnected": (True, "client_disconnected"),
    "cut": (True, "stream_cut"),
    "stalled": (False, "stream_stalled"),
    "interrupted": (False, "stream_interrupted"),
}

_ALLOWED_UPSTREAM_HOSTS = ("opencode.ai", "localhost", "127.0.0.1")


class ZenDirectAdapter:
    """OpenAI-compatible adapter speaking the opencode client protocol."""

    name = "zen-direct"

    def __init__(self, settings: Settings, pool: EgressPool | None = None) -> None:
        self._settings = settings
        # When the pool is configured, chat leaves through the per-bucket
        # device agents instead of this local client (the container has no
        # free-tier quota — every bucket is a device's public IP).
        self._pool = pool
        base = settings.zen_base_url
        if (urlparse(base).hostname or "") not in _ALLOWED_UPSTREAM_HOSTS:
            raise ValueError(
                "OPENCODE_ZEN_BASE_URL host not allowed for zen-direct "
                f"(got {base!r}; use UPSTREAM_MODE=openai for arbitrary hosts)"
            )
        # Absolute upstream base for request URLs: the pool's per-egress
        # clients carry no base_url (they exist only to route through a device
        # proxy), so paths must be absolute or httpx raises.
        self._base = base.rstrip("/")
        self.client = httpx.AsyncClient(
            base_url=base,
            timeout=httpx.Timeout(float(settings.zen_timeout_s), connect=15.0),
            proxy=settings.zen_proxy or None,
            # trust_env stays False by default: following ambient HTTP_PROXY
            # couples the egress path to machine state (measured 2026-10-01).
            trust_env=settings.upstream_trust_env,
        )
        self._auth_free = not settings.zen_api_key
        # x-opencode-project: "global" by default (1.19.5 wire fact, capture
        # 2026-11-03); a captured value can be pinned via
        # OPENCODE_ZEN_PROJECT_ID.
        self._project_id = settings.zen_project_id
        self._builtin_tools = builtin_tools()
        self._bun = BunTransport.from_settings(settings)
        # (Backup-chain wiring lives in the FailoverAdapter wrapper, not
        # here: this adapter walks the pool itself and only surfaces a
        # failure once every attempt is spent — see chat().)

    async def aclose(self) -> None:
        await self.client.aclose()

    # ------------------------------------------------------------------ API

    async def list_models(self) -> dict[str, Any]:
        data: list[dict[str, Any]] = []
        try:
            resp = await self.client.get(
                "/models", headers=self._headers(request_id=False)
            )
            if resp.status_code == 200:
                body = resp.json()
                for m in body.get("data", []):
                    if isinstance(m, dict) and m.get("id"):
                        data.append(
                            {
                                "id": f"opencode/{m['id']}",
                                "object": "model",
                                "created": 0,
                                "owned_by": "opencode-zen",
                            }
                        )
        except httpx.HTTPError:
            logger.warning("zen /models unreachable; falling back to static list")
        if not data:
            data = [
                {
                    "id": m,
                    "object": "model",
                    "created": 0,
                    "owned_by": "opencode-zen",
                }
                for m in self._settings.zen_models
            ]
        return {
            "object": "list",
            "data": data,
            "metadata": {"adapter": self.name, "source": "opencode-zen"},
        }

    async def chat(self, payload: dict[str, Any]) -> Any:
        """Handle one chat completion (see the module docstring for the rules).

        Returns a JSON body, a ``StreamRelay`` for streaming clients, or an
        error-relay dict shaped ``{"__status__": int, "content": {...}}``.
        """

        model = self._zen_model(payload.get("model"))
        body = self._build_body(payload, model)
        body["stream"] = True
        self._apply_policy(body, model)
        stream = bool(payload.get("stream"))
        # Prompt tokens this request will be BILLED, stamped onto every lease
        # below so the bucket's daily token budget is metered in the currency
        # the upstream actually charges in (2026-10-28: 166 calls == 10.3M
        # billed prompt tokens == one IP's daily allowance).
        #
        # Deliberately NOT ``applied.estimated_input``: that is
        # ``estimate_request``, opencode's own ``chars / 4`` reading, which is
        # a different quantity by construction (it under-reports the vendor
        # bill by ~2.7x, and it does not count the injected marker prompt or
        # the merged tool catalogue the gateway adds). Using it as the budget
        # input is what made the 2026-11-24 rotation thresholds meaningless —
        # see ``estimate_billed_tokens``.
        estimated = estimate_billed_tokens(
            body.get("messages") or [], body.get("tools") or ()
        )

        if self._pool is None:
            result = await self._exchange(
                self.client, body, self._headers(), model, stream, None
            )
            return self._egress_gate_answer(result)

        attempts = min(self._pool.size, FAILOVER_MAX_ATTEMPTS)

        # Conversation fingerprint for egress affinity (2026-11-04): system
        # message + first user message identify one hermes/CLI session; the
        # same conversation keeps ONE egress (one IP) like a genuine client,
        # while retries inside this request pass NO key so the sibling walk
        # can migrate after a failure.
        session_key = _session_fingerprint(payload)

        async def _acquire(
            sticky: bool = True, exclude: frozenset[str] = frozenset()
        ) -> Lease:
            """Acquire a bucket and stamp this request's token estimate."""

            held = await self._pool.acquire(  # type: ignore[union-attr]
                session_key=session_key if sticky else "",
                exclude=exclude,
            )
            held.tokens = estimated
            return held

        # Buckets this request's retry walk has already failed on: the walk
        # must never re-pick one (measured 38 esp32 attempts for 10 client
        # requests when the only non-cordoned bucket was re-acquired four
        # times per request).
        tried: set[str] = set()

        try:
            lease = await _acquire()
        except PoolExhausted as exc:
            # 0.8.22: every bucket was already cordoned/benched before this
            # request even started. Touching a cordoned IP would keep its
            # 429 alive (the gateway's own bombardment IS the throttle —
            # measured twice on 2026-11-04), so stay silent and hand the
            # request to the backup chain as a request-scoped 429 relay.
            # No blackout hint: a single verdict must never become a
            # chain-wide deadline (same rule as the walk handoff below).
            #
            # A pool-wide exhaustion is different: the primary is down for
            # every client, and answering it from the PAID backup is what
            # drained the daily budget on 2026-11-24. Ask the device side
            # for new IPs and surface the condition instead (see
            # PoolExhausted.exhausted).
            if exc.exhausted:
                logger.error(
                    "every egress bucket is unusable; asking the device side "
                    "for fresh IPs and answering without burning the backup "
                    "budget",
                    extra={"session": session_key},
                )
                self._pool.request_recovery()
                raise _pool_down_error(exc) from exc
            logger.warning(
                "every egress bucket is cordoned; handing this request to "
                "the backup chain without touching upstream",
                extra={"session": session_key},
            )
            return {
                "__status__": 429,
                "content": {
                    "error": {
                        "message": (
                            "all egress buckets are under upstream quota "
                            "cordons; the gateway stayed silent so the "
                            "per-IP token buckets can refill"
                        ),
                        "type": "quota_cordoned",
                        "param": None,
                        "code": "all_egress_cordoned",
                    }
                },
            }
        while True:
            try:
                result = await self._exchange(
                    lease.client, body, self._headers(), model, stream, lease
                )
            except (httpx.HTTPError, ConnectionError) as exc:
                # _exchange already released the lease as a transport failure
                # (it wraps httpx transport errors in a plain ConnectionError).
                attempts -= 1
                # A stalled aggregate is a bucket verdict, not a generic
                # transport fault: keep the two kinds apart so the daily
                # report can tell a silent tunnel from a broken socket.
                kind = "stream_stalled" if isinstance(exc, StreamStalled) else "transport"
                if attempts <= 0:
                    # Pool exhausted for this request: the failover wrapper
                    # answers it. This is the last resort — a healthy
                    # sibling is always tried first (see __init__ note).
                    raise _transport_error(exc) from exc
                _log_failover(
                    kind=kind,
                    remaining=attempts,
                    detail=str(exc)[:120],
                    egress=lease.name,
                )
                tried.add(lease.name)
                try:
                    lease = await _acquire(
                        sticky=False, exclude=frozenset(tried)
                    )
                except PoolExhausted as pexc:
                    if pexc.exhausted:
                        # The walk ran the pool dry: no bucket is selectable
                        # for anybody. Ask the device side for fresh IPs and
                        # keep the paid backup out of it.
                        self._pool.request_recovery()
                        raise _pool_down_error(pexc) from exc
                    raise _transport_error(exc) from exc
                continue
            except BaseException:
                # Cancellation (client hung up before any byte) or an
                # unexpected adapter fault: hand the in-flight slot back
                # without judging the bucket. ``abandon`` is a no-op when
                # _exchange already released the lease.
                self._pool.abandon(lease)
                raise
            if isinstance(result, StreamRelay):
                return result
            status = result.get("__status__")
            if status == 429:
                attempts -= 1
                # The bucket that just answered 429 is already cordoned, so
                # the next acquire lands on a sibling. A sibling answers
                # with the SAME model and a 429 burns no quota, so walking
                # the pool is strictly better than the backup chain (which
                # serves a different model — or, out of balance, a 503).
                # The walk is bounded by ``exclude`` (every bucket is tried
                # at most once per request), not by a pool-wide blackout.
                if attempts > 0:
                    _log_failover(
                        kind="http_429_quota",
                        remaining=attempts,
                        detail=f"egress={lease.name}",
                        egress=lease.name,
                    )
                    tried.add(lease.name)
                    try:
                        lease = await _acquire(
                            sticky=False, exclude=frozenset(tried)
                        )
                    except PoolExhausted:
                        # Every sibling is either tried or benched: hand the
                        # 429 to the backup chain now instead of re-walking.
                        logger.warning(
                            "quota verdict on every usable bucket; handing "
                            "this request to the backup chain",
                            extra={"egress": lease.name if lease else ""},
                        )
                        return result
                    continue
                # Every attempt burned: request-scoped handoff to the
                # backup chain. The failover wrapper treats this as a
                # request-scoped failure — no deadline hint exists anymore
                # (0.8.23 removed the blackout machinery), so the next
                # request retries the pool after the flat hold.
                logger.warning(
                    "quota verdict on every usable bucket; handing this "
                    "request to the backup chain",
                    extra={"egress": lease.name},
                )
                return result
            if isinstance(status, int) and status >= 500:
                # A 5xx is that bucket's failure: retry on a sibling first
                # (same model), and only hand the request to the backup
                # chain once the pool's attempts are used up.
                attempts -= 1
                if attempts <= 0:
                    return result
                _log_failover(
                    kind=f"http_{status}", remaining=attempts, egress=lease.name
                )
                tried.add(lease.name)
                try:
                    lease = await _acquire(
                        sticky=False, exclude=frozenset(tried)
                    )
                except PoolExhausted:
                    return result
                continue
            if (
                self._auth_free
                and is_free_tier_rejection(status, result.get("content"))
            ):
                # Defensive failover on a gate rejection: with the four-real-
                # name toolset this should stay cold; if the gate tightens
                # again, cordons + the rotator recover automatically. A
                # sibling is tried before the backup chain, like every
                # other bucket-scoped failure.
                attempts -= 1
                if attempts <= 0:
                    return self._egress_gate_answer(result)
                _log_failover(
                    kind="http_403_free_tier",
                    remaining=attempts,
                    egress=lease.name,
                )
                tried.add(lease.name)
                try:
                    lease = await _acquire(
                        sticky=False, exclude=frozenset(tried)
                    )
                except PoolExhausted:
                    return self._egress_gate_answer(result)
                continue
            # 200 body, or a request-level 4xx: final for this request.
            return result

    def _egress_gate_answer(self, result: Any) -> Any:
        """Map a final anonymous free-tier 403 onto a retryable 503.

        A relayed 403 makes clients blame their own credentials and stop
        retrying; keyed mode and other 403 bodies pass through untouched
        because those really are request-level answers.
        """

        if (
            isinstance(result, dict)
            and self._auth_free
            and is_free_tier_rejection(result.get("__status__"), result.get("content"))
        ):
            logger.warning("free tier egress gate final; answering 503 to the client")
            return egress_unavailable_result()
        return result

    # ------------------------------------------------------------- transport

    async def _exchange(
        self,
        client: httpx.AsyncClient,
        body: dict[str, Any],
        headers: dict[str, str],
        model: str,
        stream: bool,
        lease: Lease | None,
    ) -> Any:
        """Route one upstream attempt through the configured transport."""

        if self._bun is not None:
            return await self._exchange_via_bun(
                self._bun, body, headers, model, stream, lease
            )
        return await self._exchange_via_httpx(
            client, body, headers, model, stream, lease
        )

    async def _exchange_via_bun(
        self,
        bun: BunTransport,
        body: dict[str, Any],
        headers: dict[str, str],
        model: str,
        stream: bool,
        lease: Lease | None,
    ) -> Any:
        """Send one attempt through the bun forwarder (production stack)."""

        try:
            resp = await bun.post(
                base_url=self._base,
                path="/chat/completions",
                headers=headers,
                body=json.dumps(body).encode("utf-8"),
                proxy_url=self._egress_proxy_url(lease),
                timeout_s=float(self._settings.zen_timeout_s),
                ttfb_s=self._header_deadline_s(lease),
            )
        except BunTransportError as exc:
            await self._release(lease, ok=False, kind="transport")
            raise ConnectionError(f"zen request failed: {exc}") from exc
        if resp.status_code != 200:
            raw = b"".join([chunk async for chunk in resp.aiter_bytes()])
            result = _raw_relay_body(resp.status_code, raw)
            await self._release_for_status(resp.status_code, resp.headers, result, lease)
            return result
        return await self._consume_ok(resp, model, stream, lease, body)

    async def _exchange_via_httpx(
        self,
        client: httpx.AsyncClient,
        body: dict[str, Any],
        headers: dict[str, str],
        model: str,
        stream: bool,
        lease: Lease | None,
    ) -> Any:
        """Send one attempt with httpx (dev/tests, no-bun images)."""

        req = client.build_request(
            "POST", f"{self._base}/chat/completions", json=body, headers=headers
        )
        try:
            # The deadline is applied to the HEADER phase only: with
            # stream=True httpx returns as soon as the response head is in,
            # so wrapping the send (not the body iteration) shortens the
            # wait for a demoted bucket without imposing a 15s read timeout
            # on the streamed body — that is STREAM_STALL_S's job.
            deadline = self._header_deadline_s(lease)
            send = client.send(req, stream=True)
            if deadline > 0:
                resp = await asyncio.wait_for(send, timeout=deadline)
            else:
                resp = await send
        except (TimeoutError, asyncio.TimeoutError) as exc:
            await self._release(lease, ok=False, kind="transport")
            raise ConnectionError(
                f"zen request failed: header deadline {deadline:.0f}s exceeded"
            ) from exc
        except httpx.HTTPError as exc:
            await self._release(lease, ok=False, kind="transport")
            raise ConnectionError(f"zen request failed: {exc}") from exc
        if resp.status_code != 200:
            raw = await resp.aread()
            await resp.aclose()
            result = _raw_relay_body(resp.status_code, raw)
            await self._release_for_status(resp.status_code, resp.headers, result, lease)
            return result
        return await self._consume_ok(resp, model, stream, lease, body)

    async def _consume_ok(
        self,
        resp: ResponseLike,
        model: str,
        stream: bool,
        lease: Lease | None,
        body: Mapping[str, Any] | None = None,
    ) -> Any:
        """Relay a streaming answer, or aggregate a non-streaming one."""

        if stream:
            return self._stream_relay(
                resp, float(self._settings.stream_stall_s), lease, body
            )
        try:
            result = await aggregate_sse(
                resp, model, stall_s=float(self._settings.stream_stall_s)
            )
        except StreamStalled:
            # Released as its own kind: "aggregate_error" would fold a dead
            # tunnel into the same bucket-accounting line as a malformed
            # upstream body, and the two need different follow-up.
            await self._release(lease, ok=False, kind="stream_stalled")
            raise
        except Exception:
            await self._release(lease, ok=False, kind="aggregate_error")
            raise
        else:
            await self._release(lease, ok=True)
            return result
        finally:
            await resp.aclose()

    async def _release_for_status(
        self,
        status: int,
        headers: Mapping[str, str] | None,
        result: Any,
        lease: Lease | None,
    ) -> None:
        """Fold a non-200 upstream verdict into the lease.

        Classification is identical for both transports: 429 carries the
        quota verdict (with Retry-After), 5xx is an upstream fault, and a
        free-tier 403 is an egress-level rejection worth cordoning.
        """

        if status == 429:
            hard_after = retry_after_seconds(headers)
            # 0.8.23: the Retry-After no longer graduates into any relay
            # hint. The pool decides on it alone (egress/models.py:
            # is_window_reset_429 — only a header naming the next 08:00
            # reset benches the bucket and asks for a new IP); the failover
            # hold stays flat so the chain always re-probes the primary
            # after ZEN_FALLBACK_HOLD_S.
            await self._release(
                lease,
                ok=False,
                kind="http_429",
                retry_after_s=hard_after,
            )
        elif status >= 500:
            await self._release(lease, ok=False, kind=f"http_{status}")
        elif (
            status == 403
            and self._auth_free
            and is_free_tier_rejection(status, result.get("content"))
        ):
            await self._release(lease, ok=False, kind="free_tier_rejected")
        else:
            # Request-level 4xx (incl. a 403 that is not a FreeTierError) is
            # deliberately NOT an egress failure — see the
            # *_is_not_an_egress_failure regressions. NOTE for the 2026-11-14
            # triad analysis: this still reaches counters.record() as a
            # completed request, so 20x HTTP 403 inflated the 30-request
            # rotation threshold. Left as an observation, not changed here;
            # changing it would flip a settled protocol contract.
            await self._release(lease, ok=True)

    async def _release(
        self,
        lease: Lease | None,
        *,
        ok: bool,
        kind: str = "",
        retry_after_s: float | None = None,
    ) -> None:
        if lease is not None and self._pool is not None:
            await self._pool.release(
                lease, ok=ok, kind=kind, retry_after_s=retry_after_s
            )

    def _stream_relay(
        self,
        resp: ResponseLike,
        stall_s: float,
        lease: Lease | None,
        body: Mapping[str, Any] | None = None,
    ) -> StreamRelay:
        """Build the streaming relay + pool release hook (shared transports)."""

        # The free tier sends no usage frame on a streaming answer, so the
        # relay synthesises one from the request we actually sent (marker and
        # merged tool catalogue included).
        estimate = (
            None
            if body is None
            else (
                lambda: estimate_upstream_tokens(
                    body.get("messages") or [], body.get("tools") or ()
                )
            )
        )
        if lease is None:
            return StreamRelay(resp, {}, stall_s=stall_s, estimate_prompt=estimate)
        pool = self._pool
        assert pool is not None
        held: Lease = lease

        async def _released(outcome: str) -> None:
            ok, kind = STREAM_OUTCOMES.get(outcome, (False, outcome))
            if not ok:
                # Attribution: which egress stopped delivering? StreamRelay
                # already logged the mechanism; this ties it to the bucket.
                logger.warning(
                    "upstream stream failed mid-way",
                    extra={"egress": held.name, "reason": kind},
                )
            await pool.release(held, ok=ok, kind=kind)

        return StreamRelay(
            resp, {}, on_close=_released, stall_s=stall_s, estimate_prompt=estimate
        )

    def _header_deadline_s(self, lease: Lease | None) -> float:
        """Response-header deadline for THIS attempt (see ZEN_TTFB_DEMOTED_S).

        A bucket with a clean record gets the full ``ZEN_TTFB_S`` window: a
        legitimately slow first byte must never be cut. A bucket that is
        demoted (a recent failure, i.e. egress cooldown) or that has already
        failed in this request gets the much shorter demoted deadline, so the
        user does not wait a second full minute for a leg that just told us
        it cannot answer. ``zen_ttfb_demoted_s <= 0`` folds back to the single
        deadline.

        Note this only ever SHORTENS: it cannot raise the deadline above
        ``ZEN_TTFB_S`` even if the demoted value is configured larger.
        """

        full = float(getattr(self._settings, "zen_ttfb_s", 60.0) or 0.0)
        short = float(getattr(self._settings, "zen_ttfb_demoted_s", 0.0) or 0.0)
        if short <= 0 or lease is None:
            return full
        now = time.monotonic()
        state = lease.state
        if state.cooling_down(now):
            return min(full, short) if full > 0 else short
        return full

    def _egress_proxy_url(self, lease: Lease | None) -> str | None:
        """HTTP-proxy URL for the leased bucket's agent (bun subprocess env).

        Credentials come from ``zen_egress_secret`` and are composed per
        attempt, so no secret value is stored in specs, admin snapshots or
        logs.
        """

        if lease is None:
            return None
        agent = lease.state.spec.agent_url
        secret = self._settings.zen_egress_secret
        if not secret:
            return agent
        parsed = urlparse(agent)
        creds = quote_plus(secret)
        return f"{parsed.scheme}://{creds}:{creds}@{parsed.netloc}{parsed.path or ''}"

    # ------------------------------------------------------------- internals

    def _zen_model(self, model: Any) -> str:
        """Return the model id to send upstream, verbatim by default.

        Resolution order:

        1. an explicit ``ZEN_MODEL_MAP`` hit (operator override — the *only*
           remaining rewrite, and empty by default);
        2. the provider prefix stripped exactly like opencode does, so
           ``opencode/big-pickle`` still reaches ``big-pickle``;
        3. empty → the first configured zen model.

        2026-11-17 (owner): the ``PUBLIC_MODELS`` alias branch is gone. It
        existed only to translate the historical
        ``deepseek-ai/deepseek-v4.1-flash`` alias into ``big-pickle``; with the
        alias removed there is nothing to translate, and every other id was
        already passed through by the prefix strip. Do not reintroduce it —
        ids now reach the upstream exactly as the client wrote them.
        """

        raw = str(model or "")
        mapped = self._settings.zen_model_map.get(raw)
        if mapped:
            return mapped
        _provider, sep, model_id = raw.partition("/")
        return model_id if sep else (raw or self._default_model())

    def _default_model(self) -> str:
        models = self._settings.zen_models
        return models[0] if models else "big-pickle"

    def _headers(self, *, request_id: bool = True) -> dict[str, str]:
        """One attempt's protocol headers (new session id every call)."""

        return build_headers(
            client_version=self._settings.zen_client_version,
            bun_version=self._settings.zen_bun_version,
            project_id=self._project_id,
            api_key=self._settings.zen_api_key,
            request_id=request_id,
        )

    def _build_body(self, payload: dict[str, Any], model: str) -> dict[str, Any]:
        """Compose this request's upstream body (marker + tools + clean)."""

        return build_body(
            payload,
            model=model,
            auth_free=self._auth_free,
            marker_mode=self._settings.zen_marker_mode,
            tools_mode=self._settings.zen_tools_mode,
            builtins=self._builtin_tools,
        )

    def _apply_policy(self, body: dict[str, Any], model: str) -> Applied:
        """Apply the model's published parameters to the composed body.

        Runs after composition so the estimate includes the injected marker
        prompt and builtin tools — those are real prompt tokens and the
        context guard must see them. Raises :class:`ContextOverflow` (a
        client-fault 400 with ``context_length_exceeded``) without touching
        the network: refusing locally costs no free-tier quota.
        """

        applied = apply_request_policy(
            body,
            profile=model_profile(model),
            reasoning_policy=self._settings.zen_reasoning_policy,
            context_guard=self._settings.zen_context_guard,
            input_limit_override=self._settings.zen_context_input,
            output_budget_mode=self._settings.zen_output_budget,
        )
        if applied.dropped:
            # Field NAMES only — never their values (日志红线).
            logger.info(
                "thinking controls dropped: model publishes no effort levels",
                extra={"model": model, "dropped": ",".join(applied.dropped)},
            )
        if applied.clamped:
            logger.info(
                "max_tokens clamped to the room left in the context window",
                extra={
                    "model": model,
                    "max_tokens": applied.max_tokens,
                    "estimated_input": applied.estimated_input,
                },
            )
        return applied


def _session_fingerprint(payload: Mapping[str, Any]) -> str:
    """Stable conversation key for egress affinity (16 hex chars).

    One conversation = system message + first user message: identical across
    every turn of the same session, different across sessions. Only a prefix
    of each content is hashed (cheap and content-free at the log layer — the
    hash itself is all that ever leaves this function).
    """

    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return ""
    head: list[str] = []
    for msg in messages[:2]:
        if isinstance(msg, dict):
            content = msg.get("content")
            head.append(str(content)[:256] if content is not None else "")
        else:
            head.append("")
    # The model id is part of the session identity (0.8.28). Without it all
    # requests sharing a prompt prefix — e.g. a 12-model E2E sweep — map to
    # ONE affinity binding and hammer a single egress IP while the other
    # buckets idle, burning that IP's allowance and defeating the 3-bucket
    # spread that the rotation threshold assumes.
    head.append(str(payload.get("model") or ""))
    return hashlib.sha1("\x00".join(head).encode("utf-8", "ignore")).hexdigest()[:16]


def _log_failover(
    *, kind: str, remaining: int, detail: str = "", egress: str = ""
) -> None:
    """Record one upstream failure handed to the bucket-failover loop.

    Counts live in the message body (they are not whitelisted extras); never
    any request content. ``detail`` carries the transport failure
    class/message — without it a 300s header stall on a dead tunnel left no
    trace at all (2026-10-25). ``egress`` names the bucket that failed:
    24h of production logs (2026-10-30) carried 351 of these lines with no
    bucket attribution, and correlating the ECONNRESET storm back to its
    source required fragile timestamp joins against ``bun upstream
    attempt`` lines. The field is whitelisted in logsetup.FIELDS.
    """

    suffix = f" [{detail}]" if detail else ""
    logger.warning(
        f"egress failover: upstream {kind} on one bucket, "
        f"retrying on another ({remaining} attempt(s) left){suffix}",
        extra={"egress": egress} if egress else None,
    )


def _transport_error(exc: BaseException) -> ConnectionError:
    """Wrap a transport failure once (the inner layer already prefixes it)."""

    message = str(exc)
    if message.startswith("zen request failed"):
        return ConnectionError(message)
    return ConnectionError(f"zen request failed: {message}")


class PoolDownError(ConnectionError):
    """Every egress bucket is unusable and a re-dial has been requested.

    Deliberately a distinct type: the failover wrapper answers a plain
    transport failure from the PAID backup, and doing that for a pool-wide
    outage is what exhausted the 150/day budget on 2026-11-24. The wrapper
    relays this one to the client as a retryable 503 instead, keeping the
    backup allowance for genuine single-request failures.
    """


def _pool_down_error(exc: BaseException) -> PoolDownError:
    return PoolDownError(
        "all egress buckets are unusable; the gateway requested fresh egress "
        f"IPs and stayed silent meanwhile ({exc})"
    )


__all__ = [
    "FAILOVER_MAX_ATTEMPTS",
    "STREAM_OUTCOMES",
    "ZenDirectAdapter",
]
