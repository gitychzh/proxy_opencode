"""Logging setup: human-readable text by default, JSON lines via LOG_FORMAT=json.

Red line (see AGENTS.md): never log message content, prompts, or any key.
Only the whitelisted FIELDS below are ever rendered, so an accidental
extra can't leak sensitive data into logs.
"""

from __future__ import annotations

import json
import logging
import os
import time

# Whitelisted structured fields. Everything else in record.__dict__ is
# ignored by both formatters. Adding a field here is the ONLY way an `extra`
# reaches the logs, so keep it in sync with the call sites: a name that is
# logged but missing here is silently dropped (and has bitten us before —
# key_id/ttl_hours/path used to vanish).
FIELDS = (
    "request_id",
    "model",
    "stream",
    "has_tools",
    "status",
    "latency_ms",
    "usage",
    "client",
    "reason",
    "provided",
    "mode",
    "bind",
    "keys",
    "admin_keys",
    "public_models",
    "adapter",
    "version",
    "chunks",
    "ttfb_ms",
    "duration_ms",
    "error_detail",
    "blackout_s",
    "key_id",
    "key_name",
    "ttl_hours",
    "path",
    "shape",
    # 0.7.x egress / P5 rotation observability
    "egress",
    "egresses",
    "egress_ip",
    "egress_ip_at",
    "expect_prefix",
    "previous",
    "current",
    "reset_at",
    "retry_after_s",
    "count",
    "threshold",
    "cap",
    "wait_s",
    "session",
    "trigger",
    "detail",
    "ok",
    "error",
    "ip_from",
    "ip_to",
    "elapsed_s",
    "cordon_reason",
    # Pool-exhaustion escalation (egress/pool._note_deadlock): names of the
    # buckets benched by a per-IP verdict, so the line says which devices
    # the rotation driver was asked to re-dial. Egress names only.
    "benched",
    # Hard-429-on-a-fresh-address attribution (egress/pool.release): which
    # buckets hard-429'd inside the burst window alongside this one. Egress
    # names only — same surface as "benched".
    "peers",
    # Backup-chain failover provenance (routes/_pipeline.fallback_log_fields):
    # without these the per-request log line loses the only evidence that a
    # turn was served by proxy_ms instead of the primary chain.
    "fallback",
    "fallback_model",
    "fallback_reason",
    # Explicit primary/fallback route on every chat completion record: an
    # absent "fallback" field used to be the only (implicit) proof of primary.
    "route",
    # Client-write stall watchdog (relay_stream) and the failover prefetch
    # debug line.
    "blocked_s",
    "bytes",
    "timeout_s",
    # Model-parameter policy (upstreams/zen/policy.py): which thinking controls
    # were dropped and how much prompt the guard measured. Names/numbers only —
    # the values a client sent are never logged.
    "dropped",
    "estimated_input",
    "max_tokens",
    # Per-window observation (egress/counters.record): the two meters are
    # logged when a bucket crosses an informational budget. They never
    # trigger a rotation (owner 2026-11-25), so this is operator context
    # only — "how much did this address take before the upstream said 429".
    "tokens",
    "token_budget",
    "request_budget",
    "unit",
    # IP-identity provenance (egress/pool ip_changed, rotate prefix_mismatch,
    # counters.record) — the whole rotation story is "which IP did we leave,
    # which did we land on, does it match EXPECT_PREFIX". Without these the
    # line only says "rotated" and the ISP re-issuing the SAME address (the
    # 2026-10-25 lock-up) is invisible.
    "ip",
    "previous_ip",
    "current_ip",
    "matches_prefix",
    # Rotation-cap refusal (rotate.request_rotation) and retry re-arming.
    "rotations",
    "cap",
    "original_trigger",
    # Edge primary/fallback routing (edge/app): which leg actually served.
    "route",
    # bun transport resolution (upstreams/zen_bun_transport): which binary /
    # helper script was picked, so a wrong-path misconfig is diagnosable.
    "zen_bun_bin",
    "zen_bun_script",
)

_TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


class ExtraFormatter(logging.Formatter):
    """Text formatter that appends whitelisted extras as key=value pairs."""

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        extras = " ".join(
            f"{name}={record.__dict__[name]}" for name in FIELDS if name in record.__dict__
        )
        return f"{base} {extras}" if extras else base


class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts/level/logger/msg + whitelisted extras."""

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, object] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(record.created)),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for name in FIELDS:
            if name in record.__dict__:
                out[name] = record.__dict__[name]
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, ensure_ascii=False, default=str)


def setup_logging() -> None:
    """Configure root logging. LOG_FORMAT=json switches to JSON lines."""
    log_format = os.environ.get("LOG_FORMAT", "text").strip().lower()
    handler = logging.StreamHandler()
    if log_format == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            ExtraFormatter(fmt=_TEXT_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")
        )
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # httpx logs every request line at INFO with the FULL URL — for the
    # egress pool probes that URL carries the agent's Basic credentials in
    # the userinfo (http://secret:secret@host:port/healthz), which would
    # violate the log red line. Silence the httpx/httpcore access chatter;
    # the pool's own structured probes (egress ip changed / probe failed)
    # already cover everything those lines said, without secrets.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
