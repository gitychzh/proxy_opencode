"""Per-window observation counters for the egress pool (P5).

These numbers are **logging only** (owner decision 2026-11-25). Earlier
versions used them as rotation GATES — a per-bucket request threshold and an
estimated-token budget, each firing an ONT reboot when crossed. Both were
wrong meters:

* the upstream does not meter requests (166 calls once burned a full day's
  allowance, 2026-10-28, while other days served hundreds);
* the token estimate is our own guess at a quantity the upstream never
  reports back, so its budget could neither be validated nor tuned.

Rotations are now triggered by exactly one fact: a 429 whose ``Retry-After``
names the next 08:00 Asia/Shanghai reset (see ``models.is_window_reset_429``
and ``EgressPool.release``). These counters still record what each bucket
did — so the ledger and the nightly report stay readable, and an operator can
see how close a bucket is to burning out — but crossing a budget only writes
a log line.

The window is ``[08:00, 08:00+1d)`` Asia/Shanghai (== UTC 00:00, the
upstream's daily reset); at 08:00 every counter restarts from zero.

State is in-memory plus a JSON snapshot for restart survival; the snapshot
lives outside the repo and carries no message content.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .eventlog import EVENTS
from .models import next_window_reset, window_tz

logger = logging.getLogger("proxy_opencode.egress.counters")

_SNAPSHOT_VERSION = 1


@dataclass
class BucketCounts:
    """Mutable counter state for one egress (per daily window)."""

    window_start: float = 0.0
    count: int = 0
    # Estimated prompt tokens folded from completed requests in this
    # window. Observation only — see the module docstring.
    tokens: int = 0
    rotations: int = 0
    last_rotation_ok: bool | None = None
    last_rotation_at: str = ""
    last_rotation_detail: str = ""
    # Wall-clock epoch of the last rotation result (persisted for restart
    # survival and for the admin view).
    last_rotation_epoch: float = 0.0
    # Set once per window when the informational budget line was logged, so a
    # busy bucket does not repeat it on every release.
    budget_logged: bool = False


class EgressCounters:
    """Per-egress window counters + rotation bookkeeping (no gating)."""

    def __init__(
        self,
        budgets: dict[str, int] | None = None,
        *,
        token_budgets: dict[str, int] | None = None,
        snapshot_path: str | None = None,
    ) -> None:
        # ``budgets`` (request counts) and ``token_budgets`` are accepted for
        # config compatibility and only used for the informational log line.
        self._request_budgets = {
            name: int(v) for name, v in (budgets or {}).items() if int(v) > 0
        }
        self._token_budgets = {
            name: int(v) for name, v in (token_budgets or {}).items() if int(v) > 0
        }
        self._path = snapshot_path or None
        self._records: dict[str, BucketCounts] = {}
        self.load()

    # ----------------------------------------------------------------- API

    @property
    def names(self) -> frozenset[str]:
        """Every bucket this counter observes."""

        return frozenset(self._request_budgets) | frozenset(self._token_budgets)

    @staticmethod
    def window_start(ts: float | None = None) -> float:
        """Start of the [08:00, 08:00+1d) window containing ``ts`` (s)."""

        now_ts = ts if ts is not None else time.time()
        at = datetime.fromtimestamp(now_ts, tz=window_tz)
        return next_window_reset(at) - 86400.0

    def record(
        self, name: str, *, tokens: int = 0, now: float | None = None
    ) -> None:
        """Fold one completed (ok) request into the window counters.

        Purely observational: this never fires a rotation. The first time a
        bucket crosses an informational budget inside a window it writes one
        log line, so an operator can see how much traffic an address took
        before the upstream answered 429.
        """

        ts = now if now is not None else time.time()
        rec = self._record_for(name, ts)
        rec.count += 1
        if tokens > 0:
            rec.tokens += int(tokens)
        if not rec.budget_logged:
            over_requests = rec.count >= self._request_budgets.get(name, 0) > 0
            over_tokens = rec.tokens >= self._token_budgets.get(name, 0) > 0
            if over_requests or over_tokens:
                rec.budget_logged = True
                logger.info(
                    "egress window budget crossed (observation only; rotations "
                    "are driven by a 429 that names the window reset)",
                    extra={
                        "egress": name,
                        "count": rec.count,
                        "request_budget": self._request_budgets.get(name, 0),
                        "tokens": rec.tokens,
                        "token_budget": self._token_budgets.get(name, 0),
                    },
                )
        self._save()

    def note_rotation_started(self, name: str, *, now: float | None = None) -> None:
        """Record one rotation attempt in this window."""

        rec = self._record_for(name, now if now is not None else time.time())
        rec.rotations += 1
        self._save()

    def reset(self, name: str, *, now: float | None = None) -> None:
        """Restart the counter (successful rotation: the new IP is new quota)."""

        rec = self._record_for(name, now if now is not None else time.time())
        rec.count = 0
        rec.tokens = 0
        rec.budget_logged = False
        self._save()

    def note_rotation_result(
        self,
        name: str,
        *,
        ok: bool,
        detail: str = "",
        now: float | None = None,
    ) -> None:
        ts = now if now is not None else time.time()
        rec = self._record_for(name, ts)
        rec.last_rotation_ok = ok
        rec.last_rotation_epoch = ts
        rec.last_rotation_at = (
            datetime.fromtimestamp(ts, tz=window_tz).isoformat(timespec="seconds")
        )
        rec.last_rotation_detail = detail[:240]
        logger.info(
            "egress rotation finished",
            extra={"egress": name, "ok": ok, "detail": detail[:160]},
        )
        self._save()

    def record_for_test(self, name: str) -> BucketCounts:  # pragma: no cover
        """Direct record access, for deterministic test setup only."""

        return self._record_for(name, time.time())

    def counts(self, name: str, *, now: float | None = None) -> BucketCounts:
        return self._record_for(name, now if now is not None else time.time())

    # ------------------------------------------------------------- snapshot

    def snapshot(self, *, now: float | None = None) -> dict[str, dict[str, Any]]:
        """Log/admin-safe view: counts, windows and last rotation results."""

        ts = now if now is not None else time.time()
        win_start = self.window_start(ts)
        reset_at = next_window_reset(datetime.fromtimestamp(ts, tz=window_tz))
        out: dict[str, dict[str, Any]] = {}
        for name in sorted(self.names | set(self._records)):
            rec = self.counts(name, now=ts)
            out[name] = {
                "window_start": datetime.fromtimestamp(
                    rec.window_start or win_start, tz=window_tz
                ).isoformat(timespec="seconds"),
                "window": [win_start, reset_at],
                "resets_at": datetime.fromtimestamp(
                    reset_at, tz=window_tz
                ).isoformat(timespec="seconds"),
                "count": rec.count,
                "tokens": rec.tokens,
                "rotations": rec.rotations,
                "last_rotation_ok": rec.last_rotation_ok,
                "last_rotation_at": rec.last_rotation_at,
                "last_rotation_detail": rec.last_rotation_detail,
            }
        return out

    # ----------------------------------------------------------- persistence

    def as_json(self, *, saved_at: str | None = None) -> dict[str, Any]:
        return {
            "version": _SNAPSHOT_VERSION,
            "saved_at": saved_at
            or datetime.now(tz=window_tz).isoformat(timespec="seconds"),
            "buckets": {
                name: {
                    "window_start": rec.window_start,
                    "count": rec.count,
                    "tokens": rec.tokens,
                    "rotations": rec.rotations,
                    "last_rotation_ok": rec.last_rotation_ok,
                    "last_rotation_at": rec.last_rotation_at,
                    "last_rotation_detail": rec.last_rotation_detail,
                    "last_rotation_epoch": rec.last_rotation_epoch,
                }
                for name, rec in self._records.items()
            },
        }

    def load(self, *, now: float | None = None) -> None:
        if not self._path:
            return
        try:
            with open(self._path, encoding="utf-8") as fh:
                payload = json.load(fh)
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            # A corrupt snapshot must never block startup; counters restart
            # at zero and the per-IP quota window is upstream anyway.
            logger.error(
                "egress counters snapshot unreadable; starting fresh",
                extra={"error": type(exc).__name__},
            )
            return
        if not isinstance(payload, dict) or not isinstance(
            payload.get("buckets"), dict
        ):
            return
        for name, raw in payload["buckets"].items():
            if not isinstance(raw, dict):
                continue
            try:
                rec = BucketCounts(
                    window_start=float(raw.get("window_start") or 0.0),
                    count=int(raw.get("count") or 0),
                    tokens=int(raw.get("tokens") or 0),
                    rotations=int(raw.get("rotations") or 0),
                    last_rotation_ok=(
                        None
                        if raw.get("last_rotation_ok") is None
                        else bool(raw.get("last_rotation_ok"))
                    ),
                    last_rotation_at=str(raw.get("last_rotation_at") or ""),
                    last_rotation_detail=str(raw.get("last_rotation_detail") or ""),
                    last_rotation_epoch=float(raw.get("last_rotation_epoch") or 0.0),
                )
            except (TypeError, ValueError):
                continue
            # Snapshots written before last_rotation_epoch existed carry
            # only the formatted timestamp: parse it back so the admin view
            # and the retry bookkeeping survive the upgrade.
            if (
                rec.last_rotation_ok is False
                and rec.last_rotation_epoch == 0.0
                and rec.last_rotation_at
            ):
                try:
                    rec.last_rotation_epoch = datetime.fromisoformat(
                        rec.last_rotation_at
                    ).timestamp()
                except ValueError:
                    pass
            self._records[str(name)] = rec
        # Rows from previous windows are stale; drop their counts so a
        # restart just after 08:00 does not resurrect yesterday's total.
        win = self.window_start(now if now is not None else time.time())
        stale = [n for n, r in self._records.items() if 0 < r.window_start < win]
        for name in stale:
            self._records[name] = BucketCounts(window_start=win)
        if stale:
            logger.info(
                "dropped stale egress counter windows (post-rollover restart)",
                extra={"egresses": stale},
            )
        # Buckets that are no longer configured (a retired egress) must not
        # linger in the snapshot or the admin view forever — 2026-10-28: the
        # retired `esp32-bucket`/`ecs` rows survived every redeploy.
        retired = [n for n in self._records if n not in self.names]
        for name in retired:
            del self._records[name]
        if retired:
            logger.info(
                "dropped counter rows for buckets no longer configured",
                extra={"egresses": retired},
            )

    def save(self) -> None:
        self._save()

    def _save(self) -> None:
        if not self._path:
            return
        tmp = f"{self._path}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.as_json(), fh, ensure_ascii=False)
            os.replace(tmp, self._path)
        except OSError as exc:
            # Losing a snapshot only costs a few minutes of observation state;
            # never block the request path.
            logger.error(
                "egress counters snapshot write failed",
                extra={"error": type(exc).__name__},
            )

    # -------------------------------------------------------------- internal

    def _record_for(self, name: str, ts: float) -> BucketCounts:
        win = self.window_start(ts)
        rec = self._records.get(name)
        if rec is None:
            rec = BucketCounts(window_start=win)
            self._records[name] = rec
        elif rec.window_start != win:
            # Daily rollover at 08:00: every counter restarts from zero.
            #
            # Field note for the audit trail: ``ended_window`` carries the
            # window's *start* epoch (kept stable for report consumers),
            # so the window it names is the one ending 24h later — not a
            # stale window discovered a day late (2026-10-30 misread).
            EVENTS.emit(
                "window_rollover",
                egress=name,
                ended_window=rec.window_start,
                final_count=rec.count,
                final_tokens=rec.tokens,
                rotations=rec.rotations,
            )
            rec.window_start = win
            rec.count = 0
            rec.tokens = 0
            rec.budget_logged = False
            rec.rotations = 0
        return rec
