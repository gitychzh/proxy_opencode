"""Configuration from environment variables.

Single source of truth for all env knobs. Keep names stable; document every
one in README.md.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from urllib.parse import urlparse

UPSTREAM_MODES = ("openai", "opencode-serve", "zen-direct")

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")

# Model id namespaces differ per mode:
#   - zen-direct talks to opencode.ai, whose catalogue switched to BARE ids
#     on 2026-10-02 ("big-pickle"); the historical "opencode/big-pickle"
#     spelling now answers 401 ModelError ("Model ... is not supported").
#   - opencode-serve drives a local `opencode serve`, which still uses the
#     opencode-internal "provider/model" ids.
DEFAULT_SERVE_MODELS = ("opencode/big-pickle",)
DEFAULT_ZEN_MODELS = ("big-pickle",)

# Public-facing model catalogue. Entries are "id:display_name:upstream".
# Users only ever see `id`; upstream is resolved server-side and scrubbed
# from every response (JSON bodies and streamed SSE chunks alike). The
# standard /v1/models body is plain OpenAI shape (id/object/created/
# owned_by); `display_name` stays internal.
#
# 2026-11-17 (owner): the historical alias "big-pickle disguised as
# deepseek-ai/deepseek-v4.1-flash" is REMOVED. There is no paid/free split at
# this gateway: every model id is passed through verbatim to the upstream, and
# the catalogue is served straight from the upstream/free snapshot. An empty
# tuple means "no alias layer at all" — the registry then runs as a pure
# passthrough (resolve/public_id are identity), which is exactly the owner's
# contract. Do not reintroduce an alias here.
DEFAULT_PUBLIC_MODELS: tuple[str, ...] = ()

# Admin API keys: permanent, can manage the dynamic key store via /admin/*.
# This is a clearly-fake LOCAL DEV placeholder, never a real credential (see
# SECURITY.md: no key may ever be committed). Production deployments MUST set
# ADMIN_API_KEYS explicitly; otherwise anyone who reads this repo knows the
# admin key of every gateway that kept the default.
DEFAULT_ADMIN_API_KEYS = ("dev-admin-key",)


def _default_public_models() -> list[dict[str, str]]:
    """Dataclass default factory — same parsing rules as PUBLIC_MODELS.

    Delegates to `_parse_public_models` so a built-in display name containing
    a colon is split exactly like an env-supplied one (the old `split(":", 2)`
    disagreed with the env path and silently moved the colon into `upstream`).
    """
    return _parse_public_models(",".join(DEFAULT_PUBLIC_MODELS))

# Client fingerprint constants, re-captured from a genuine opencode 1.19.5 CLI
# (local capture server, 2026-10-29 04:49; UA observed verbatim:
# ``opencode/1.19.5 ai-sdk/provider-utils/4.0.23 runtime/bun/1.4.4``).
# The value is not gate-sensitive per AGENTS.md, but keeping it behind reality
# is what makes the drift check (`scripts/sync_opencode.py`) meaningful.
DEFAULT_ZEN_CLIENT_VERSION = "1.19.5"
DEFAULT_ZEN_BUN_VERSION = "1.4.4"


@dataclass
class Settings:
    # upstream_mode selects the adapter: "openai" (plain HTTP passthrough to
    # any OpenAI-compatible endpoint), "opencode-serve" (local official
    # `opencode serve`), or "zen-direct" (direct OpenAI-compatible calls to
    # OpenCode Zen with the reconstructed opencode client protocol).
    upstream_mode: str = "zen-direct"
    upstream_base_url: str = "https://api.openai.com"
    upstream_api_key: str = ""

    gateway_api_keys: list[str] = field(default_factory=list)
    # Permanent admin keys (manage /admin/keys; also valid for chat calls).
    admin_api_keys: list[str] = field(
        default_factory=lambda: list(DEFAULT_ADMIN_API_KEYS)
    )
    # Dynamic key store (JSON file). Keys created via POST /admin/keys live
    # here with an expiry timestamp; static GATEWAY_API_KEYS stay permanent.
    key_store_path: str = "keys.json"
    key_default_ttl_hours: float = 24.0
    # Model masking: when True, /v1/models lists only the public catalogue
    # and every response's model field is rewritten to the public id.
    mask_models: bool = True
    public_models: list[dict[str, str]] = field(
        default_factory=_default_public_models
    )
    # Bind address. Loopback by default; set HOST=0.0.0.0 to serve the LAN
    # (requires GATEWAY_API_KEYS — enforced in load_settings).
    host: str = "127.0.0.1"
    port: int = 8787
    reasoning_passthrough: bool = True

    # opencode-serve mode (official `opencode serve` on loopback only).
    opencode_serve_url: str = "http://127.0.0.1:4096"
    opencode_server_username: str = "opencode"
    opencode_server_password: str = ""
    opencode_serve_models: list[str] = field(
        default_factory=lambda: list(DEFAULT_SERVE_MODELS)
    )
    opencode_serve_timeout_s: int = 120
    # How long one opencode agent turn may run before the gateway 504s.
    opencode_serve_wait_timeout_s: int = 600
    # Cleanup: delete opencode sessions after use (stateless bridging).
    opencode_serve_ephemeral_sessions: bool = True

    # zen-direct mode (direct OpenAI-compatible calls to OpenCode Zen).
    zen_base_url: str = "https://opencode.ai/zen/v1"
    # Free-tier body gate (round 5, re-verified 2026-10-25 by live ablation
    # on a fresh egress IP): in addition to the tool-name shape gate, the
    # upstream requires the CURRENT genuine opencode system prompt in the
    # body — a tiny bridge note (or any small system message) yields the
    # layer-2-shaped 429 FreeUsageLimitError even with a fresh session,
    # bun transport and genuine tool schemas. Tool schemas and the user
    # message content/length stay irrelevant (4 synthetic schemas + a
    # one-line user message pass, once the genuine prompt is present).
    # Marker injection is therefore configurable:
    #   "full" (default)  — prepend opencode's genuine default prompt
    #                       (zen_prompt_default.txt asset) + bridge note;
    #                       the only mode proven to pass the body gate
    #   "bridge"          — tiny system note only (~70 tokens); FAILS the
    #                       body gate since 2026-10-24 (429 masquerade)
    #   "none"            — no system message injected at all; also fails
    zen_marker_mode: str = "full"
    # Which builtin tool schemas to inject for the free-tier gate.
    # Re-measured live 2026-10-29 against opencode 1.19.5: the gate now wants
    # the CURRENT CLI's complete builtin tool set (12 names) and rejects any
    # strict subset with the quota-shaped 429. Extra tools are tolerated, so
    # the client's own tools are appended after the builtins.
    #   "full"      (default) — all 12 captured builtins + the client's tools
    #   "all"                 — same as full (kept for older env files)
    #   "captured2"           — the old {bash, read} subset: fails the gate
    #   "minimal"             — synthesized names: fails the gate
    zen_tools_mode: str = "full"
    # --- Model parameters, mirrored from the opencode client -----------------
    # Everything below is copied from the CLI's own source (see
    # model_profile.py). Changing these numbers silently makes the gateway
    # disagree with the client it stands in for, so they are env-overridable
    # only for experiments.
    #
    # Context guard (OFF by default). The gateway must be a transparent proxy:
    # a prompt the upstream would accept must never be refused here. Size and
    # cost limits (max context, auto-compaction, max input) belong to the
    # *agent* — opencode computes its own compaction ceiling from the limits it
    # publishes per model — not to the relay.
    #
    # The two numbers this used to enforce were both wrong in practice:
    #   * the 94,200-character "free tier gate" was extrapolated as
    #     ``round(chars * 0.33966) <= 32000`` from one bisection on dense
    #     content; on ordinary text it massively overestimates tokens. Live
    #     2026-11-23: a 1,200,000-character prompt (the same shape that used to
    #     be refused with "about 82038 prompt tokens") returned 200 upstream
    #     with the guard off — 4.4x the character budget, accepted.
    #   * the token window cap refused a 120,235-byte body in 0.7s that the
    #     upstream then accepted in 12s (17,760 prompt tokens).
    # Setting this to 1 re-enables local refusals with the vendor's own
    # ``context_length_exceeded`` shape (used by probe scripts).
    zen_context_guard: bool = False
    # Override the profile's input limit when the guard is on (0 = profile).
    zen_context_input: int = 0
    # Thinking-strength handling. big-pickle publishes NO effort levels
    # (models.dev snapshot: capabilities.reasoning = {supported: true}), so the
    # CLI shows no selector and sends no control — the model reasons at its
    # built-in maximum.
    #   "client" (default) — forward exactly what the client asked. The agent
    #                        owns its thinking settings; a gateway that rewrites
    #                        them is not a 1:1 reverse proxy. Live 2026-11-23:
    #                        undeclared tiers are accepted upstream anyway
    #                        (hy4 low/medium, big-pickle low — all 200).
    #   "max"              — drop client thinking controls for models that
    #                        publish no efforts; keep a valid `reasoning_effort`
    #                        for models that do; never send a lower strength.
    #                        Kept for diagnostics; off in production.
    #   "off"              — always strip thinking controls.
    zen_reasoning_policy: str = "client"
    # max_tokens handling.
    #   "off"    (default) — leave the client's field untouched. The gateway
    #                        does not invent an output budget the agent never
    #                        asked for; opencode's `outputLimit` is the agent's
    #                        own concern.
    #   "mirror"           — write the computed budget when the client sent
    #                        none, clamp when it asked for more room than the
    #                        window leaves.
    #   "clamp"            — only ever lower a client-supplied value.
    zen_output_budget: str = "off"
    # Debug: dump every raw client request body to this directory (one JSON
    # file per request, oldest pruned beyond 200 files). Empty -> disabled.
    # Bodies are dumped BEFORE whitelist filtering, so client-side prompt
    # bloat (claude code tool schemas, hermes system prompt, ...) can be
    # audited offline for token waste. Covers all three protocol routes.
    payload_dump_dir: str = ""
    # Empty -> anonymous free tier ("Bearer public" + system-prompt marker).
    zen_api_key: str = ""
    # The relay allowlist: the ONLY upstream models this gateway fronts.
    # /v1/models_cus lists it, and the unmasked list_models fallback uses it.
    # Clients address models by public alias (PUBLIC_MODELS), never by these
    # raw ids.
    zen_models: list[str] = field(default_factory=lambda: list(DEFAULT_ZEN_MODELS))
    # Daily snapshot written by scripts/sync_zen_free_models.py. Empty keeps
    # the legacy single-alias behaviour; when set, its free bare ids are
    # published verbatim and hot-reloaded by mtime (no container restart).
    zen_free_models_file: str = ""
    # Requested model id -> upstream bare id rewrite (round 5, 2026-10-25):
    # the anonymous free tier only serves the ``-free`` suffixed ids; a paid
    # bare id (e.g. deepseek-v4.1-flash) answers 401 AuthError "Missing API
    # key" even with an otherwise perfect body. Map public aliases to free
    # ids here, e.g. ZEN_MODEL_MAP=deepseek-ai/deepseek-v4.1-flash=deepseek-v4.1-flash-free
    zen_model_map: dict[str, str] = field(default_factory=dict)
    zen_timeout_s: int = 300
    # First-byte (response header) deadline for one upstream attempt.
    #
    # zen_timeout_s bounds the WHOLE exchange, so an egress hop that accepts
    # the TCP connection and then blackholes the request (a dead tunnel, an
    # ONT mid-reboot, a CONNECT that never answers) used the full 300s before
    # the adapter could fail over: measured 2026-10-25 on the production pool,
    # 5 client requests in 12h finished at 305-315s with a fast stream
    # afterwards, i.e. 300s of pure wait plus one quick retry on another
    # bucket. The stream watchdogs cannot see this phase — they only start
    # once response headers arrived.
    #
    # This is the header deadline, enforced in the bun forwarder (abort the
    # fetch) and on the python side (META line). It must stay well under
    # zen_timeout_s so a blackholed bucket costs one attempt, not the whole
    # request budget. 0 disables the extra timer (legacy behaviour).
    #
    # 60s is the measured compromise (354 requests, 12h): time-to-headers is
    # p50 5.9s / p90 12.2s / p95 21.3s, with one legitimate 50.4s outlier and
    # then a clear gap to the six 300s+ hangs. 60s keeps every healthy
    # request and still cuts a hung hop by 5x.
    zen_ttfb_s: float = 60
    # Stricter response-header deadline for a bucket that just failed or is
    # cooling down (owner requirement 2026-10-29: "让用户拥有好的体验").
    #
    # The 60s deadline above is calibrated for a FIRST attempt on a bucket
    # with a clean record: the measured gap between a healthy first byte
    # (p95 21s) and the six 300s+ hangs is wide, so waiting up to a minute
    # once is the price of never cutting a legitimately slow turn. That
    # reasoning does not hold twice in a row: once a leg has failed it is
    # already demoted (egress cooldown), and letting it consume another full
    # minute before the backup chain answers is exactly the "card 60s" UX
    # the owner rejected. Attempts on a cooling bucket therefore use this
    # much shorter deadline, so the fallback serves the turn in seconds.
    #
    # Measured 2026-10-29 (24h, 209 completions): p50 5.9s, p95 28.5s for
    # the whole request; a healthy bucket's first byte is well inside 15s.
    # 0 disables the distinction (every attempt uses ZEN_TTFB_S).
    #   ZEN_TTFB_DEMOTED_S=15
    zen_ttfb_demoted_s: float = 15.0
    # Stream stall watchdog: max tolerated silence between SSE body bytes
    # (covering both the first byte after the response headers and gaps
    # mid-stream) before StreamRelay stops waiting, synthesises a terminal
    # finish_reason:"length" chunk + [DONE] and releases the egress lease
    # as a failure (kind=stream_stalled -> three consecutive failures
    # cordon the bucket). Measured 2026-10-19: a dead egress tunnel held a
    # stream silent for the full 300s zen_timeout_s read timeout, the
    # resulting httpx.ReadTimeout tore the client connection down with no
    # terminator and hermes reported stream_drop; its own silent-stream
    # watchdog fires at 45s, so the default stays well below 300s.
    # 0 disables the watchdog (legacy behaviour).
    stream_stall_s: float = 60
    # Client-write stall watchdog: max seconds the consumer may go without
    # pulling the next relayed chunk while `relay_stream` is parked at its
    # yield (that state == the ASGI server is blocked writing that chunk to
    # the client: uvicorn drains under backpressure). Measured 2026-10-19:
    # a blackholed home-broadband leg left hermes receiving nothing for
    # 600.5s while upstream kept producing — the gateway held the stream
    # open until hermes killed it; with the watchdog it logs a WARNING
    # (`client write stalled`), ends the stream as `client_stalled` and
    # closes the client connection after ~client_stall_s instead, so the
    # client fails over in seconds rather than minutes. 0 disables.
    client_stall_s: float = 60
    # Optional egress proxy for the zen client, e.g. "http://127.0.0.1:7897".
    zen_proxy: str = ""
    # Whether the httpx clients may follow ambient proxy settings
    # (HTTP_PROXY / HTTPS_PROXY / ALL_PROXY / NO_PROXY, plus the Windows
    # registry proxy). Applies to every outbound client: zen-direct, the
    # generic openai passthrough adapter.
    #
    # Default FALSE. Measured 2026-10-01: the win10-local bucket inherited a
    # stale HTTP_PROXY pointing at a dead Clash instance, so every upstream
    # call failed with ConnectError in ~2.0s and the bucket answered 502 while
    # its network was perfectly healthy. Coupling the egress path to ambient
    # machine state is fragile; route explicitly with ZEN_PROXY instead.
    upstream_trust_env: bool = False
    # LEGACY (kept for env compatibility with openai-serve-era deployments):
    # the 1.19.4 client no longer sends an `x-session-id` header at all,
    # so the gateway does not either. Reading this env has no effect since
    # 0.7.6.
    zen_session_id: str = ""
    # 2026-11-03 mirror note: the live 1.19.5 client sends the literal
    # "global" in `x-opencode-project` when workspace-less (1.19.4 sent a
    # 40-hex workspace hash). Empty -> "global" (protocol.PROJECT_ANONYMOUS);
    # set OPENCODE_ZEN_PROJECT_ID to pin a specific captured value.
    zen_project_id: str = ""
    zen_client_version: str = DEFAULT_ZEN_CLIENT_VERSION
    # bun transport (2026-10-24 stack gate): the anonymous free tier judges
    # the TLS/HTTP transport fingerprint — byte-exact httpx replays of a
    # genuine client capture got the quota-shaped 429 from fresh IPs while
    # bun (boringssl, HTTP/2) replays of the same bytes got 200. When
    # enabled, the zen-direct adapter drives one short-lived `bun
    # forward.ts` subprocess per attempt instead of httpx (SSE passthrough;
    # egress pool / failover semantics unchanged). Off by default so tests
    # and no-bun deployments keep the httpx fallback; the gateway image
    # ships the bun binary and sets ZEN_BUN_TRANSPORT=1.
    zen_bun_transport: bool = False
    zen_bun_bin: str = "/usr/local/bin/bun"
    # Empty -> <repo>/proxy_opencode/zen_bun/forward.ts (the bundled script).
    zen_bun_script: str = ""
    zen_bun_version: str = DEFAULT_ZEN_BUN_VERSION
    # 0.7.x egress pool: per-bucket device agents. Format:
    #   ZEN_EGRESS_PROXIES="name=http://<device>:10001,name2=http://<device>:10002"
    # Optional bucket-identity prefixes (an agent reporting an IP outside the
    # prefix is treated as unhealthy — it would silently consume another
    # bucket's quota):
    #   ZEN_EGRESS_EXPECT_PREFIX="owin10-mobile=117.95.231.0/24,..."
    zen_egress_proxies: dict[str, str] = field(default_factory=dict)
    # Buckets that must only absorb overflow, never normal traffic. A weak
    # uplink (measured 2026-10-29: the ESP32-C3 bucket needs ~15s to push a
    # 20KB prompt body, so its first byte routinely misses ZEN_TTFB_S=60 and
    # the request burns a full minute before failing over) must not take an
    # equal share of round-robin picks: with 4 buckets that turned every
    # fourth interactive turn into a 60s stall.
    #   ZEN_EGRESS_LAST_RESORT="esp32-bucket"
    zen_egress_last_resort: frozenset[str] = frozenset()
    # Reboot an ONT/MiFi when an upstream 429 classifies as "daily quota"
    # (Retry-After > 1h). DEFAULT OFF: measured 2026-10-29, the free tier's
    # allowance is ACCOUNT-scoped, so a new IP inherits the same exhausted
    # allowance — rotation rebooted every ONT for nothing and dropped each
    # LAN's uplink (and its tunnel) for ~65s per attempt.
    #   ZEN_ROTATE_ON_HARD_429=false
    zen_rotate_on_hard_429: bool = False
    zen_egress_expect_prefix: dict[str, str] = field(default_factory=dict)
    # Fate-sharing overrides for buckets whose agent URL does not reveal the
    # physical host. Default is derived from the URL HOST (port ignored), which
    # is what production needs: `100.109.109.108:10001` and `:10002` are two
    # uplinks of ONE Windows box, so rebooting either ONT drops both.
    #   ZEN_EGRESS_DEVICES="owin10-mobile=win10,owin10-telecom=win10"
    # Only set this when several agents are fronted by one address but live on
    # different machines — the derived value would then wrongly couple them.
    zen_egress_devices: dict[str, str] = field(default_factory=dict)
    # Shared secret for the agents' /healthz + /rotate endpoints (basic auth).
    zen_egress_secret: str = ""
    zen_egress_probe_interval_s: int = 30
    # Consecutive *soft* probe failures (agent answers 200 with ready=false /
    # egress_probe_ok=false) tolerated before the bucket is pulled from
    # selection. 1 = the historical behaviour (one soft failure drops it).
    # Measured 2026-10-29: 13 such flaps in 5h, every one self-healed within
    # the next probe 30s later and none was backed by a request-level failure
    # (buckets served 20/21 requests with failures=0). Pulling a healthy
    # bucket on a single LTE blip concentrates traffic on the remaining IPs
    # and burns their daily allowance faster. Transport failures against the
    # agent are NOT tolerated (they stay hard, see ZEN_EGRESS_PROBE_*).
    #   ZEN_EGRESS_PROBE_FAIL_TOLERANCE=2
    zen_egress_probe_fail_tolerance: int = 1
    zen_egress_cordon_s: int = 300
    # Demotion window after ONE failed attempt (owner decision 2026-10-29:
    # "不要移出轮换"). A bucket is never benched for a single failure — that
    # request goes to the backup chain, the bucket sinks to the back of the
    # pick order for this many seconds and then serves again. The effective
    # window is `ZEN_EGRESS_COOLDOWN_S * consecutive_failures`, capped by
    # ZEN_EGRESS_COOLDOWN_MAX_S; a success clears it instantly, and three
    # consecutive failures still escalate to a real cordon
    # (ZEN_EGRESS_CORDON_S) because that leg is dead rather than flaky.
    # Measured 2026-10-29: benching on the first failure drained the pool
    # (114 `request_on_cordoned_bucket` in 24h, i.e. selection was forced
    # back onto the buckets it had benched).
    #   ZEN_EGRESS_COOLDOWN_S=20
    zen_egress_cooldown_s: float = 20.0
    # Upper bound on the escalated demotion (see above). Since 0.8.5 a
    # transport failure never cordons, so this window carries the whole
    # "this leg is dead" signal: it may (and does, by default) equal the old
    # cordon length. A dead leg stops winning picks without being banned.
    #   ZEN_EGRESS_COOLDOWN_MAX_S=300
    zen_egress_cooldown_max_s: float = 300.0
    # Per-bucket in-flight cap (0 = unlimited). Upstream meters a ROLLING
    # WINDOW per network segment (live A/B 2026-11-04: a fresh rotated IP
    # 429s within seconds under burst load and fully recovers ~8 minutes
    # later, while serial low-rate traffic never trips it). Capping each
    # bucket's concurrency keeps the gateway's own rate inside the window;
    # excess requests queue (bounded) instead of burning the window and
    # sweeping the pool into the paid backup.
    #   ZEN_EGRESS_MAX_INFLIGHT=2
    zen_egress_max_inflight: int = 0
    # How long acquire() may wait for an in-flight slot before exceeding
    # the cap anyway (bounded stall beats a guaranteed 429 storm).
    #   ZEN_EGRESS_INFLIGHT_WAIT_S=20
    zen_egress_inflight_wait_s: float = 20.0
    # Session affinity TTL (seconds, 0 = off). A conversation fingerprint
    # (system + first user message) pins its requests to ONE bucket for this
    # long, mirroring the genuine client's one-session-one-egress serial
    # shape; an idle expiry frees the bucket slot for a new session.
    #   ZEN_EGRESS_AFFINITY_TTL_S=600
    zen_egress_affinity_ttl_s: float = 600.0
    # Ceiling on a hard-429 cordon. A 429 carrying "Retry-After > 1h" is read
    # as a burned per-IP daily allowance and used to bench the bucket until
    # the upstream window reset (up to ~12h). That is too long: the verdict's
    # Retry-After merely names the window end, while the real condition often
    # clears in minutes. Measured 2026-10-29 20:50 CST — `owin10-mobile` was
    # cordoned at 12:34 UTC on the same IP and answered 200 again at 12:47,
    # i.e. an 11-hour bench for a 12-minute outage; with the backup chain out
    # of balance every request in between became a hard 503. Capping the
    # bench makes an expired verdict get re-tested, and one 200 lifts it
    # (a 429 costs no quota, so the retry is free). 0 = old behaviour.
    #
    # 600, not 1800: on the evening of 2026-10-29 the whole pool hit a
    # short-window throttle at once and an 1800s cap stretched that ~12-minute
    # outage into 30 minutes of 503s. Since a re-test is free, the tighter cap
    # only costs extra probes. This default must stay in step with
    # ``EgressPool(quota_cordon_max_s=...)`` and ``deploy/ecs/env.example`` —
    # they had drifted (config 1800 / pool 600 / docs 600), so any deployment
    # that never set the variable silently ran the value the docs had already
    # retired.
    #   ZEN_QUOTA_CORDON_MAX_S=600
    zen_quota_cordon_max_s: float = 600.0
    # Shared-pool burst discriminator (2026-11-17). The free tier throttles a
    # rolling window per network segment and answers that throttle with the
    # daily-quota shape (429 + Retry-After -> UTC0). >= 2 distinct buckets
    # hard-429ing inside this window is that shared burst, not independent
    # per-IP exhaustion, and is silenced for the short window only.
    #   ZEN_QUOTA_BURST_WINDOW_S=10
    #   ZEN_QUOTA_BURST_CORDON_S=45
    zen_quota_burst_window_s: float = 10.0
    zen_quota_burst_cordon_s: float = 45.0
    # Floor between two hard-429 rotations of the SAME bucket. A 429 is
    # ambiguous (transport gate / stale-prompt body gate / session reuse /
    # real per-IP quota all ship the same FreeUsageLimitError), and only the
    # last one is fixed by a new IP. 2026-10-25: treating every 429 as quota
    # produced 32/20/13 ONT reboots in one day, which tore down the agent
    # tunnels without ever fixing the 429. Zero disables the floor.
    zen_egress_rotate_min_interval_s: float = 1800.0
    # P5 IP rotation: per-bucket daily request threshold. Only listed
    # buckets rotate (those whose agent has an ONT configured); empty =
    # the whole rotation feature is off.
    #   ZEN_EGRESS_ROTATION="owin10-telecom=500,owin10-mobile=500,cc9=500"
    zen_egress_rotation: dict[str, int] = field(default_factory=dict)
    # Per-bucket daily token budget — the PRIMARY rotation trigger. The
    # upstream meters prompt+completion tokens rather than calls (measured
    # 2026-10-28: 166 requests == ~10.3M prompt tokens == one exhausted
    # IP), so a request-count threshold can only fire after the damage.
    # This one fires *before* the allowance is gone. Values are prompt
    # tokens per bucket per 08:00-window, e.g. 8M against a ~10M allowance.
    #   ZEN_EGRESS_TOKEN_ROTATION="owin10-mobile=8000000,cc9=8000000"
    zen_egress_token_rotation: dict[str, int] = field(default_factory=dict)
    # Counters/rotation JSON snapshot for restart survival (container has
    # a /data volume for exactly this); empty = in-memory only.
    #   ZEN_EGRESS_COUNTS_PATH="/data/egress_counts.json"
    zen_egress_counts_path: str = ""
    # Structured JSONL event sink for the whole egress layer (cordons, 429s,
    # probe IP changes, rotations with before/after IP). Empty = off; the
    # container mounts /data for exactly this.
    #   ZEN_EGRESS_EVENT_LOG="/data/egress_events.jsonl"
    zen_egress_event_log: str = ""

    # Backup chain failover (2026-10-25): when the zen-direct chain fails at
    # the egress level (quota 429 / 5xx / transport), serve chat through a
    # backup OpenAI-compatible gateway (proxy_ms, ModelScope aggregation,
    # same ECS host) and switch back automatically. Empty base URL disables
    # the feature entirely (wrapper never engages; the adapter is the bare
    # primary, so tests and existing deployments see zero behaviour change).
    #   ZEN_FALLBACK_BASE_URL=http://172.17.0.1:10003/v1
    #   ZEN_FALLBACK_API_KEY=<proxy_ms CLIENT_KEYS value>
    #   ZEN_FALLBACK_HOLD_S=120        (breaker hold window after a trip)
    #   ZEN_FALLBACK_MODEL_MAP=deepseek-ai/deepseek-v4.1-flash=deepseek-ai/DeepSeek-V4.1-Flash-1017
    zen_fallback_base_url: str = ""
    zen_fallback_api_key: str = ""
    zen_fallback_hold_s: float = 120.0
    # Consecutive primary successes required to declare the primary healthy
    # again after the hold window expired. 1 reproduces the old behaviour
    # (a single success closed the breaker), which flapped: on 2026-10-25 the
    # pool alternated engaged/recovered six times in 20 minutes while the
    # primary was serving roughly every other request, and every transition
    # switched the served model under the client. 2 keeps the half-open probe
    # (the first success still gets served by the primary) while requiring
    # evidence of sustained recovery before announcing it.
    zen_fallback_recover_after: int = 2
    # Request-scoped failover (owner decision 2026-10-29): the egress buckets
    # are four independent accounts. One account failing must cost exactly one
    # request — that request is served by the backup chain, the failing bucket
    # is cordoned by the pool, and the *next* request resumes normal
    # round-robin on the following bucket. A flat breaker hold (the old
    # behaviour) parked the whole client on the backup for minutes after a
    # single bucket hiccup.
    #
    # Set false to restore the hold-window breaker (only sensible when the
    # primary is a single upstream, not a pool).
    #   ZEN_FALLBACK_REQUEST_SCOPED=true
    zen_fallback_request_scoped: bool = True
    # Per-request deadline for the primary attempt (seconds, 0 = off). When
    # it expires the backup serves the turn instead, so a blackholed egress
    # hop costs `ZEN_FALLBACK_PRIMARY_TIMEOUT_S`, not the full
    # `ZEN_TIMEOUT_S`. Must stay above the healthy p99 (time-to-headers p95
    # 21s on the production pool) so normal slow turns are never switched.
    zen_fallback_primary_timeout_s: float = 90.0
    # First-chunk deadline for a streaming primary turn (seconds, 0 = off).
    # The wrapper prefetches the first SSE chunk before handing the response
    # to the client; if it does not arrive in time the turn fails over with
    # no byte written downstream. Above the p99 of a healthy first chunk
    # (headers + first delta), below the point where a client gives up.
    zen_fallback_first_chunk_timeout_s: float = 30.0
    zen_fallback_model_map: dict[str, str] = field(default_factory=dict)
    # Catch-all for ids the map misses: the zen catalogue's bare ids can never
    # exist on the backup gateway, so an unmapped id would be rejected there.
    # NOTE the wrapper receives ids AFTER the route layer's alias resolution
    # (the public alias deepseek-ai/deepseek-v4.1-flash arrives as big-pickle),
    # so map keys must be the resolved upstream ids, not the public ones.
    zen_fallback_default_model: str = ""
    # Daily cap on requests the backup chain may serve (UTC day, 0 = off).
    # The backup is PAID per token (proxy_ms): an unbounded fallback during a
    # CGNAT-wide burnout (2026-11-04: 662 fallbacks in one evening) bills real
    # money for truncated answers. Past the cap the primary's own error is
    # relayed to the client untouched instead.
    zen_fallback_daily_max: int = 0

    @property
    def dev_open(self) -> bool:
        """No GATEWAY_API_KEYS configured -> open dev mode (loopback only use)."""
        return len(self.gateway_api_keys) == 0

    @property
    def is_opencode_serve(self) -> bool:
        return self.upstream_mode == "opencode-serve"

    @property
    def is_zen_direct(self) -> bool:
        return self.upstream_mode == "zen-direct"


def _csv(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _api_base(value: str) -> str:
    """Normalise an OpenAI-compatible base URL to its scheme://host[:port] root.

    Adapters append ``/v1/chat/completions`` themselves, so a base that ends
    in ``/v1`` composes ``/v1/v1/chat/completions``. Measured 2026-10-28 on the
    desktop instance: with ``.../10003/v1`` the backup chain answered 404 on
    every request, turning a rate-limited primary into ``fallback_backup_error``
    instead of an answer — the failure looked like "the backup is broken" while
    the real cause was one duplicated path segment. Both spellings are accepted
    and address the same endpoint.
    """

    base = value.strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")].rstrip("/")
    return base


def _model_map(value: str) -> dict[str, str]:
    """Parse ``ZEN_MODEL_MAP`` entries of the form ``from=to`` (csv)."""
    mapping: dict[str, str] = {}
    for part in _csv(value):
        src, sep, dst = part.partition("=")
        if sep and src and dst:
            mapping[src] = dst
    return mapping


def _parse_kv(value: str) -> dict[str, str]:
    """Parse "name=url,name2=url2" into a dict (egress pool specs)."""

    out: dict[str, str] = {}
    for part in _csv(value):
        key, sep, item = part.partition("=")
        if not sep or not key.strip() or not item.strip():
            raise ValueError(
                f"bad key=value entry {part!r} (expected 'name=url,...')"
            )
        out[key.strip()] = item.strip()
    return out


def _parse_kv_int(value: str) -> dict[str, int]:
    """Parse "name=500,..." into an int dict (rotation thresholds)."""

    out: dict[str, int] = {}
    for part in _csv(value):
        key, sep, item = part.partition("=")
        try:
            num = int(item) if sep else 0
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"bad integer entry {part!r} (expected 'name=500,...')"
            ) from exc
        if not sep or not key.strip() or num <= 0:
            raise ValueError(
                f"bad integer entry {part!r} (expected 'name=<positive int>,...')"
            )
        out[key.strip()] = num
    return out


def _parse_public_models(value: str) -> list[dict[str, str]]:
    """Parse "id:display_name:upstream" entries into catalogue dicts.

    `id` never contains a colon and `upstream` is a "provider/model" pair that
    never contains one either, so the display name is allowed to (everything
    between the first and last segment). Malformed entries are skipped rather
    than silently dropping the whole catalogue.
    """
    out: list[dict[str, str]] = []
    for part in _csv(value):
        pieces = part.split(":")
        if len(pieces) < 3:
            continue
        mid = pieces[0].strip()
        upstream = pieces[-1].strip()
        display = ":".join(pieces[1:-1]).strip()
        if not (mid and upstream):
            continue
        out.append({"id": mid, "display_name": display, "upstream": upstream})
    return out


def _env_bool(name: str, default: bool) -> bool:
    """Parse a boolean env var; unset OR empty means "use the default".

    Treating an empty value as False was a footgun: `set MASK_MODELS=` in a
    .cmd/.env file silently turned model masking off, leaking upstream model
    names. Write an explicit `false`/`0`/`no` to disable a flag.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _validate_serve_url(url: str, password: str) -> None:
    """opencode-serve is strictly loopback-only; passwordless binds 127.0.0.1."""
    host = (urlparse(url).hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise ValueError(
            "OPENCODE_SERVE_URL must be loopback-only "
            f"(127.0.0.1/localhost/::1), got host {host!r}"
        )
    if not password and host != "127.0.0.1":
        raise ValueError(
            "OPENCODE_SERVE_URL with an empty OPENCODE_SERVER_PASSWORD is only "
            f"allowed on 127.0.0.1, got host {host!r}; set a password first"
        )


def load_settings() -> Settings:
    mode = os.environ.get("UPSTREAM_MODE", "zen-direct").strip().lower()
    if mode not in UPSTREAM_MODES:
        raise ValueError(
            f"UPSTREAM_MODE must be one of {UPSTREAM_MODES}, got {mode!r}"
        )
    serve_url = os.environ.get(
        "OPENCODE_SERVE_URL", "http://127.0.0.1:4096"
    ).rstrip("/")
    serve_password = os.environ.get("OPENCODE_SERVER_PASSWORD", "")
    if mode == "opencode-serve":
        _validate_serve_url(serve_url, serve_password)
    serve_models = _csv(
        os.environ.get("OPENCODE_SERVE_MODELS", ",".join(DEFAULT_SERVE_MODELS))
    )
    if not serve_models:
        serve_models = list(DEFAULT_SERVE_MODELS)
    host = os.environ.get("HOST", "127.0.0.1").strip().lower()
    gateway_api_keys = _csv(os.environ.get("GATEWAY_API_KEYS", ""))
    admin_api_keys = _csv(os.environ.get("ADMIN_API_KEYS", ""))
    if host not in LOOPBACK_HOSTS:
        if not gateway_api_keys:
            raise ValueError(
                f"Binding a non-loopback host ({host!r}) without GATEWAY_API_KEYS "
                "would expose an unauthenticated OpenAI-compatible proxy to the "
                "network; set GATEWAY_API_KEYS first"
            )
        # The built-in admin default is a *published* local-dev placeholder
        # (this repo is public), so it must never guard a network-exposed
        # gateway: anyone could then mint API keys. Loopback keeps the
        # convenience default; anything else must be configured explicitly.
        if not admin_api_keys:
            raise ValueError(
                f"Binding a non-loopback host ({host!r}) without ADMIN_API_KEYS "
                "would leave the built-in placeholder ('dev-admin-key') as the "
                "admin key, and that value is public. Set ADMIN_API_KEYS "
                "explicitly (or bind 127.0.0.1 for local development)."
            )
    public_models = _parse_public_models(
        os.environ.get(
            "PUBLIC_MODELS", ",".join(DEFAULT_PUBLIC_MODELS)
        )
    )
    if not public_models:
        public_models = _parse_public_models(",".join(DEFAULT_PUBLIC_MODELS))
    zen_marker_mode = os.environ.get("ZEN_MARKER_MODE", "full").strip().lower()
    if zen_marker_mode not in ("full", "bridge", "none"):
        raise ValueError(
            "ZEN_MARKER_MODE must be one of full|bridge|none, "
            f"got {zen_marker_mode!r}"
        )
    zen_tools_mode = os.environ.get("ZEN_TOOLS_MODE", "full").strip().lower()
    if zen_tools_mode not in ("full", "minimal", "captured2", "all"):
        raise ValueError(
            "ZEN_TOOLS_MODE must be one of full|minimal|captured2|all, "
            f"got {zen_tools_mode!r}"
        )
    zen_reasoning_policy = (
        os.environ.get("ZEN_REASONING_POLICY", "client").strip().lower()
    )
    if zen_reasoning_policy not in ("max", "client", "off"):
        raise ValueError(
            "ZEN_REASONING_POLICY must be one of max|client|off, "
            f"got {zen_reasoning_policy!r}"
        )
    zen_output_budget = (
        os.environ.get("ZEN_OUTPUT_BUDGET", "off").strip().lower()
    )
    if zen_output_budget not in ("mirror", "clamp", "off"):
        raise ValueError(
            "ZEN_OUTPUT_BUDGET must be one of mirror|clamp|off, "
            f"got {zen_output_budget!r}"
        )
    return Settings(
        upstream_mode=mode,
        upstream_base_url=os.environ.get(
            "UPSTREAM_BASE_URL", "https://api.openai.com"
        ).rstrip("/"),
        upstream_api_key=os.environ.get("UPSTREAM_API_KEY", ""),
        gateway_api_keys=gateway_api_keys,
        admin_api_keys=admin_api_keys or list(DEFAULT_ADMIN_API_KEYS),
        key_store_path=os.environ.get("KEY_STORE_PATH", "keys.json"),
        key_default_ttl_hours=float(os.environ.get("KEY_DEFAULT_TTL_HOURS", "24")),
        mask_models=_env_bool("MASK_MODELS", True),
        public_models=public_models,
        host=host,
        port=int(os.environ.get("PORT", "8787")),
        reasoning_passthrough=_env_bool("REASONING_PASSTHROUGH", True),
        opencode_serve_url=serve_url,
        opencode_server_username=os.environ.get(
            "OPENCODE_SERVER_USERNAME", "opencode"
        ),
        opencode_server_password=serve_password,
        opencode_serve_models=serve_models,
        opencode_serve_timeout_s=int(
            os.environ.get("OPENCODE_SERVE_TIMEOUT_S", "120")
        ),
        opencode_serve_wait_timeout_s=int(
            os.environ.get("OPENCODE_SERVE_WAIT_TIMEOUT_S", "600")
        ),
        opencode_serve_ephemeral_sessions=_env_bool(
            "OPENCODE_SERVE_EPHEMERAL_SESSIONS", True
        ),
        zen_base_url=os.environ.get(
            "OPENCODE_ZEN_BASE_URL", "https://opencode.ai/zen/v1"
        ).rstrip("/"),
        zen_marker_mode=zen_marker_mode,
        zen_tools_mode=zen_tools_mode,
        zen_context_guard=_env_bool("ZEN_CONTEXT_GUARD", False),
        zen_context_input=int(os.environ.get("ZEN_CONTEXT_INPUT", "0") or 0),
        zen_reasoning_policy=zen_reasoning_policy,
        zen_output_budget=zen_output_budget,
        payload_dump_dir=os.environ.get("PAYLOAD_DUMP_DIR", "").strip(),
        zen_api_key=os.environ.get("OPENCODE_ZEN_API_KEY", ""),
        zen_models=_csv(
            os.environ.get("OPENCODE_ZEN_MODELS", ",".join(DEFAULT_ZEN_MODELS))
        )
        or list(DEFAULT_ZEN_MODELS),
        zen_free_models_file=os.environ.get("ZEN_FREE_MODELS_FILE", "").strip(),
        zen_model_map=_model_map(os.environ.get("ZEN_MODEL_MAP", "")),
        zen_timeout_s=int(os.environ.get("OPENCODE_ZEN_TIMEOUT_S", "300")),
        zen_ttfb_s=float(os.environ.get("ZEN_TTFB_S", "60")),
        # 0 disables the distinction: every attempt then uses ZEN_TTFB_S.
        zen_ttfb_demoted_s=max(
            0.0, float(os.environ.get("ZEN_TTFB_DEMOTED_S", "15"))
        ),
        stream_stall_s=float(os.environ.get("STREAM_STALL_S", "60")),
        client_stall_s=float(os.environ.get("CLIENT_STALL_S", "60")),
        zen_proxy=os.environ.get("ZEN_PROXY", "").strip(),
        upstream_trust_env=_env_bool("UPSTREAM_TRUST_ENV", False),
        zen_session_id=os.environ.get("OPENCODE_ZEN_SESSION_ID", "").strip(),
        zen_client_version=os.environ.get(
            "OPENCODE_ZEN_CLIENT_VERSION", DEFAULT_ZEN_CLIENT_VERSION
        ),
        zen_bun_transport=_env_bool("ZEN_BUN_TRANSPORT", False),
        zen_bun_bin=os.environ.get("ZEN_BUN_BIN", "/usr/local/bin/bun").strip(),
        zen_bun_script=os.environ.get("ZEN_BUN_SCRIPT", "").strip(),
        zen_bun_version=os.environ.get(
            "OPENCODE_ZEN_BUN_VERSION", DEFAULT_ZEN_BUN_VERSION
        ),
        zen_project_id=os.environ.get("OPENCODE_ZEN_PROJECT_ID", "").strip(),
        zen_egress_proxies=_parse_kv(os.environ.get("ZEN_EGRESS_PROXIES", "")),
        zen_egress_last_resort=frozenset(
            _csv(os.environ.get("ZEN_EGRESS_LAST_RESORT", ""))
        ),
        zen_rotate_on_hard_429=_env_bool("ZEN_ROTATE_ON_HARD_429", False),
        zen_egress_expect_prefix=_parse_kv(
            os.environ.get("ZEN_EGRESS_EXPECT_PREFIX", "")
        ),
        zen_egress_devices=_parse_kv(os.environ.get("ZEN_EGRESS_DEVICES", "")),
        zen_egress_secret=os.environ.get("ZEN_EGRESS_SECRET", "").strip(),
        zen_egress_probe_interval_s=int(
            os.environ.get("ZEN_EGRESS_PROBE_INTERVAL_S", "30")
        ),
        zen_egress_probe_fail_tolerance=max(
            1, int(os.environ.get("ZEN_EGRESS_PROBE_FAIL_TOLERANCE", "1"))
        ),
        zen_egress_cordon_s=int(os.environ.get("ZEN_EGRESS_CORDON_S", "300")),
        zen_egress_cooldown_s=float(os.environ.get("ZEN_EGRESS_COOLDOWN_S", "20")),
        zen_egress_cooldown_max_s=float(
            os.environ.get("ZEN_EGRESS_COOLDOWN_MAX_S", "300")
        ),
        zen_egress_max_inflight=max(
            0, int(os.environ.get("ZEN_EGRESS_MAX_INFLIGHT", "0") or "0")
        ),
        zen_egress_inflight_wait_s=float(
            os.environ.get("ZEN_EGRESS_INFLIGHT_WAIT_S", "20")
        ),
        zen_egress_affinity_ttl_s=float(
            os.environ.get("ZEN_EGRESS_AFFINITY_TTL_S", "600")
        ),
        zen_quota_cordon_max_s=float(
            os.environ.get("ZEN_QUOTA_CORDON_MAX_S", "600")
        ),
        zen_quota_burst_window_s=float(
            os.environ.get("ZEN_QUOTA_BURST_WINDOW_S", "10")
        ),
        zen_quota_burst_cordon_s=float(
            os.environ.get("ZEN_QUOTA_BURST_CORDON_S", "45")
        ),
        zen_egress_rotate_min_interval_s=float(
            os.environ.get("ZEN_EGRESS_ROTATE_MIN_INTERVAL_S", "1800")
        ),
        zen_egress_rotation=_parse_kv_int(os.environ.get("ZEN_EGRESS_ROTATION", "")),
        zen_egress_token_rotation=_parse_kv_int(
            os.environ.get("ZEN_EGRESS_TOKEN_ROTATION", "")
        ),
        zen_egress_counts_path=os.environ.get(
            "ZEN_EGRESS_COUNTS_PATH", ""
        ).strip(),
        zen_egress_event_log=os.environ.get(
            "ZEN_EGRESS_EVENT_LOG", ""
        ).strip(),
        zen_fallback_base_url=_api_base(
            os.environ.get("ZEN_FALLBACK_BASE_URL", "")
        ),
        zen_fallback_api_key=os.environ.get("ZEN_FALLBACK_API_KEY", "").strip(),
        zen_fallback_hold_s=float(os.environ.get("ZEN_FALLBACK_HOLD_S", "120")),
        zen_fallback_recover_after=max(
            1, int(os.environ.get("ZEN_FALLBACK_RECOVER_AFTER", "2"))
        ),
        zen_fallback_request_scoped=_env_bool(
            "ZEN_FALLBACK_REQUEST_SCOPED", True
        ),
        zen_fallback_primary_timeout_s=max(
            0.0, float(os.environ.get("ZEN_FALLBACK_PRIMARY_TIMEOUT_S", "90"))
        ),
        zen_fallback_first_chunk_timeout_s=max(
            0.0, float(os.environ.get("ZEN_FALLBACK_FIRST_CHUNK_TIMEOUT_S", "30"))
        ),
        zen_fallback_model_map=_model_map(
            os.environ.get("ZEN_FALLBACK_MODEL_MAP", "")
        ),
        zen_fallback_default_model=os.environ.get(
            "ZEN_FALLBACK_DEFAULT_MODEL", ""
        ).strip(),
        zen_fallback_daily_max=max(
            0, int(os.environ.get("ZEN_FALLBACK_DAILY_MAX", "0") or "0")
        ),
    )
