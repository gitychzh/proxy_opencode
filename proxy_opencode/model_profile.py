"""Model parameters, mirrored from the opencode client that the gateway fronts.

The gateway is a *stand-in for the provider*, so its numbers must be the
provider's numbers. Everything here is transcribed from two agreeing
authoritative sources (2026-11-14):

* ``models.dev`` provider ``opencode`` — the live catalogue the CLI syncs;
* the ``opencode`` 1.19.5 CLI's own embedded snapshot (binary grep), which
  matches models.dev value-for-value for all twelve free ids.

Deviations from the catalogue are only ever *live measurements*, kept as the
advertised floor with the measurement recorded (big-pickle, below).

* ``packages/core/src/util/token.ts`` — ``CHARS_PER_TOKEN = 4``: the prompt
  estimator both sides use.
* ``packages/core/src/session/compaction.ts`` — auto-compaction ceiling:
  ``(limit.input || limit.context) - max(15% of window, 16k)``; big-pickle
  (catalogue 2026-11-23: context 200k / input 160k) therefore compacts at
  ``160000 - 24000 = 136000`` tokens. A provider
  "context too long" rejection also starts a compaction (``reason:
  "overflow"``), which is why :class:`~proxy_opencode.errors.ContextOverflow`
  must keep the OpenAI ``context_length_exceeded`` shape.
* ``packages/core/src/session/model-request.ts`` — output budget:
  ``min(limit.output, max(1024, context - measured - ceil(estimate*1.15)))``
  with ``OUTPUT_TOKEN_MAX`` 256k, ``OUTPUT_TOKEN_FALLBACK`` 32k.

Keeping this table tiny and frozen is deliberate: a model whose parameters we
invent is a model whose limits clients cannot reason about.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

# opencode: packages/core/src/util/token.ts
CHARS_PER_TOKEN = 4
# Free-tier prompt gate — HISTORICAL CONSTANT, DO NOT ENFORCE (2026-11-23).
#
# It was fitted from a 2026-11-17/18 bisection on four free ids (92,675 chars
# accepted, 94,442 refused) as ``round(chars * 0.33966) <= 32000``.
#
# That model of the vendor no longer holds. Evidence that it is wrong *today*
# comes from the vendor's own client, not from our probes: an opencode session
# on the built-in ``opencode`` provider with ``deepseek-v4.1-flash-free`` ran
# its context up to **169,767 prompt tokens** across ~90 turns (all 200), then
# compacted at that point (200,000 context − 15 % reserve). Meanwhile this
# constant makes the gateway answer a 241,531-char request with "at most 32000
# prompt tokens are accepted" — a sentence the upstream contradicts 5x over.
#
# The char→token ratio is also content-dependent: a 130,701-char request billed
# 17,760 prompt tokens upstream (≈7.4 chars/token), so the 0.33966 ratio
# overstates tokens for ordinary text by roughly 2.7x on top of the bogus cap.
#
# Keep these for ``scripts/probe_model_context.py`` and for reading old logs.
# No profile may set ``prompt_chars`` (see
# ``test_the_character_gate_is_retired_from_every_profile``). Size limits —
# context window, compaction point, max input — belong to the agent.
GATE_PROMPT_TOKENS = 32_000
GATE_CHARS_RATIO = 0.33966
#: Largest prompt the *old* extrapolated gate admitted: 94,200 characters.
GATE_PROMPT_CHARS = 94_200
# opencode: session/compaction.ts — reserve below the input limit before compacting.
RESERVE_SHARE = 0.15
RESERVE_MIN = 16_000
# opencode: session/model-request.ts — output budget bounds.
OUTPUT_TOKEN_MAX = 256_000
OUTPUT_TOKEN_MIN = 1_024
OUTPUT_TOKEN_FALLBACK = 32_000
ESTIMATE_ERROR = 0.15
# opencode: compaction.ts UNKNOWN_WINDOW — assumed window when the model is unknown.
UNKNOWN_WINDOW = 200_000


@dataclass(frozen=True)
class Limits:
    """Token limits exactly as the upstream catalogue declares them."""

    context: int = 0
    input: int = 0
    output: int = 0
    #: Measured *character* ceiling of the free tier's prompt gate: the vendor
    #: rejects at ``round(chars * GATE_CHARS_RATIO) > GATE_PROMPT_TOKENS``, a
    #: content-agnostic rule that no token count can express. 0 = not measured,
    #: in which case the gateway enforces nothing beyond the token window.
    prompt_chars: int = 0

    def window(self) -> int:
        """The window used for budgeting: the input limit wins (opencode)."""

        return self.input or self.context


@dataclass(frozen=True)
class Capabilities:
    """Capability flags the CLI reads from the catalogue."""

    tools: bool = True
    reasoning: bool = False
    # Declared effort levels. Empty == the model reasons, but the user cannot
    # choose a strength (opencode renders no selector for it).
    efforts: tuple[str, ...] = ()
    structured_output: bool = True
    temperature: bool = True
    attachment: bool = False
    # Name of the delta field carrying thinking text (interleaved reasoning).
    reasoning_field: str = "reasoning_content"


@dataclass(frozen=True)
class ModelProfile:
    """One upstream model's published parameters."""

    id: str
    limits: Limits
    capabilities: Capabilities
    source: str = "models.dev/opencode@2026-11-14"

    def ceiling(self) -> int:
        """First prompt size at which opencode compacts this model."""

        return compaction_ceiling(self.limits)

    def as_metadata(self) -> dict[str, Any]:
        """Catalogue-shaped view for ``/v1/models_cus?format=json``."""

        cap = self.capabilities
        return {
            "id": self.id,
            "object": "model",
            "created": 0,
            "owned_by": "opencode",
            "limit": {
                "context": self.limits.context,
                "input": self.limits.input,
                "output": self.limits.output,
                # Measured free-tier character ceiling of the prompt gate; 0
                # when this id's gate has never been bisected.
                "prompt_chars": self.limits.prompt_chars,
            },
            "capabilities": {
                "tools": cap.tools,
                "reasoning": cap.reasoning,
                "reasoning_efforts": list(cap.efforts),
                "structured_output": cap.structured_output,
                "temperature": cap.temperature,
                "attachment": cap.attachment,
            },
            "reasoning_field": cap.reasoning_field,
            "compaction_ceiling": self.ceiling(),
            "source": self.source,
        }


# --------------------------------------------------------------------------
# The relayed models. Values are the upstream catalogue's own numbers
# (models.dev provider "opencode" @ 2026-11-14, cross-checked against the
# opencode 1.19.5 binary snapshot — the two agree on every free id). A model
# missing here is served with no enforced limits rather than with invented
# ones (see profile()).
#
# Live-measured context edges (filler-calibrated probes, primary chain
# verified via usage.opencode.billing_source == "free", report:
# model_test/context_probe_20261114/report.json) — the upstream is a
# *heterogeneous backend pool*, so rejections past the declared window are a
# lottery on which backend answers (big-pickle, 2026-10-29):
#     268k target → 2/6 accepted · 300k → 4/6 · 315k → 0/6
# The table therefore advertises the *guaranteed* floor, never the lucky
# draw; the measured ceilings below document what the pool sometimes gives.
# --------------------------------------------------------------------------
_PROFILES: dict[str, ModelProfile] = {
    # Catalogue limits, not pool-probe highs. An earlier revision mirrored a
    # single live probe (262,139) because the pool sometimes serves larger
    # backends; the agent, however, computes its compaction point from the
    # catalogue, and a gateway advertising more than the catalogue invites a
    # request the client thinks it has room for. Keep these equal to what
    # opencode sees (== what the anonymous catalogue publishes).
    # Verified live 2026-10-27: reasoning supported with no effort options —
    # the CLI exposes no thinking-strength switch for it, so neither do we.
    "big-pickle": ModelProfile(
        id="big-pickle",
        # 2026-11-23 anonymous catalogue: context 200000 / input 160000 /
        # output 32000. The old 262,139/261,000 came from a live probe of a
        # heterogeneous pool, not from the catalogue; the catalogue is what
        # opencode computes its compaction ceiling from, so it wins.
        limits=Limits(
            context=200_000,
            input=160_000,
            output=32_000,
        ),
        capabilities=Capabilities(
            tools=True,
            reasoning=True,
            efforts=(),
            structured_output=True,
            temperature=True,
            attachment=False,
        ),
        source="live upstream (2026-10-29, 2026-11-14)",
    ),
    # 2026-11-14: declared 200000; live 170k/200k/216k/248k/280,812 prompt
    # tokens all 200, no rejection (soft edge, heterogeneous pool).
    "deepseek-v4.1-flash-free": ModelProfile(
        id="deepseek-v4.1-flash-free",
        limits=Limits(context=200_000, output=32_000),
        capabilities=Capabilities(reasoning=True, efforts=("low", "high", "max")),
    ),
    # 2026-11-14: declared 200000; live 280,511 prompt tokens accepted 5/5,
    # no rejection (soft edge, heterogeneous pool).
    "mimo-v2.6-flash-free": ModelProfile(
        id="mimo-v2.6-flash-free",
        limits=Limits(context=200_000, output=32_000),
        capabilities=Capabilities(
            reasoning=True,
            efforts=(),
            structured_output=False,
            attachment=True,
        ),
    ),
    # 2026-11-23 catalogue: context 262144 / output 131072.
    "iceman-free": ModelProfile(
        id="iceman-free",
        limits=Limits(context=262_144, output=131_072),
        capabilities=Capabilities(
            reasoning=True,
            efforts=(),
            structured_output=False,
            temperature=False,
            attachment=False,
            reasoning_field="",
        ),
    ),
    # --- ids that entered the free catalogue 2026-11-23 (verbatim limits) ---
    "tidepool-alpha-free": ModelProfile(
        id="tidepool-alpha-free",
        limits=Limits(context=1_048_576, output=131_072),
        capabilities=Capabilities(reasoning=True, efforts=()),
    ),
    "qwen4-max-free": ModelProfile(
        id="qwen4-max-free",
        limits=Limits(context=1_000_000, output=262_144),
        capabilities=Capabilities(reasoning=True, efforts=(), attachment=True),
    ),
    # The catalogue publishes a 64k window and no output limit (its output
    # modality is "decision", not text), so the output budget falls back to the
    # CLI's OUTPUT_TOKEN_FALLBACK of 32k.
    "jev-1.13-free": ModelProfile(
        id="jev-1.13-free",
        limits=Limits(context=64_000, output=32_000),
        capabilities=Capabilities(
            reasoning=False, efforts=(), attachment=True, structured_output=False
        ),
    ),
    "beam-free": ModelProfile(
        id="beam-free",
        limits=Limits(context=1_048_576, output=131_072),
        capabilities=Capabilities(
            reasoning=True,
            efforts=("low", "medium", "high", "xhigh", "max"),
        ),
    ),
    "flint-40b-free": ModelProfile(
        id="flint-40b-free",
        limits=Limits(context=262_144, output=65_536),
        capabilities=Capabilities(
            reasoning=True,
            efforts=("low", "medium", "high", "xhigh", "max"),
        ),
    ),
    "nemotron-3.5-super-vl-free": ModelProfile(
        id="nemotron-3.5-super-vl-free",
        limits=Limits(context=1_048_576, input=1_048_576, output=131_072),
        capabilities=Capabilities(
            reasoning=True,
            # "none" published; no "max" level for this id.
            efforts=("none", "minimal", "low", "medium", "high", "xhigh"),
            structured_output=False,
            attachment=True,
        ),
    ),
    "nemotron-3.5-lightning-free": ModelProfile(
        id="nemotron-3.5-lightning-free",
        limits=Limits(context=262_144, output=262_144),
        capabilities=Capabilities(
            reasoning=True,
            efforts=(),
        ),
    ),
    # Values transcribed verbatim from the anonymous catalogue (re-read
    # 2026-11-23): context 1,048,576 / input 983,040 / output 65,536, four
    # image input modalities. Measured 2026-11-23: a 1,200,000-character
    # prompt billed 269,310 prompt tokens and returned 200 — the binding
    # limit is the real 1M-token window. "none" is only a client-selectable
    # effort level; reasoning is ON by default and the gateway never disables
    # thinking.
    "hy4-flash-free": ModelProfile(
        id="hy4-flash-free",
        limits=Limits(context=1_048_576, input=983_040, output=65_536),
        capabilities=Capabilities(
            reasoning=True,
            efforts=("none", "high"),
            structured_output=True,
            temperature=True,
            attachment=True,
        ),
        source="live upstream catalogue @2026-11-17 + measured 2026-11-17",
    ),
}


def profile(model_id: Any) -> ModelProfile | None:
    """Look up a profile by upstream id, tolerating a ``provider/`` prefix."""

    raw = str(model_id or "").strip()
    if not raw:
        return None
    if raw in _PROFILES:
        return _PROFILES[raw]
    _, sep, tail = raw.partition("/")
    if sep and tail in _PROFILES:
        return _PROFILES[tail]
    return None


def profiles() -> Mapping[str, ModelProfile]:
    """Read-only view of the table (tests and catalogue rendering)."""

    return dict(_PROFILES)


# ---------------------------------------------------------------- estimators


def estimate_text(text: Any) -> int:
    """opencode's estimator: ``round(len(text) / 4)``, never negative."""

    if not isinstance(text, str) or not text:
        return 0
    return max(0, round(len(text) / CHARS_PER_TOKEN))


def _text_of(content: Any) -> str:
    """Flatten an OpenAI message ``content`` (str or part list) to text."""

    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                value = part.get("text") or part.get("content")
                parts.append(value if isinstance(value, str) else "")
        return "".join(parts)
    return ""


def estimate_message(message: Mapping[str, Any]) -> int:
    """Prompt tokens one message costs, including tool calls and results."""

    total = estimate_text(_text_of(message.get("content")))
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        for call in calls:
            if not isinstance(call, dict):
                continue
            fn = call.get("function")
            if not isinstance(fn, dict):
                continue
            total += estimate_text(fn.get("name"))
            total += estimate_text(fn.get("arguments"))
    return total


def estimate_request(
    messages: Iterable[Any],
    tools: Iterable[Any] | None = None,
) -> int:
    """Prompt tokens for a whole request (opencode's ``estimateRequest``)."""

    total = 0
    for message in messages:
        if isinstance(message, dict):
            total += estimate_message(message)
    for tool in tools or ():
        if isinstance(tool, dict):
            fn = tool.get("function")
            payload = fn if isinstance(fn, dict) else tool
            total += estimate_text(payload.get("name"))
            total += estimate_text(payload.get("description"))
            params = payload.get("parameters") or payload.get("input_schema")
            if params is not None:
                total += estimate_text(_compact_json(params))
    return total


def _compact_json(value: Any) -> str:
    import json

    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return ""


# ------------------------------------------------- upstream prompt accounting
#
# The free tier charges prompts in two different currencies and clients see
# whichever one the transport happens to carry:
#
#   * the *gate*: ``about = round(chars * 0.339) <= 32000`` — content-agnostic,
#     which is why four models share the exact same ~94,395-char ceiling
#     (2026-11-17 and 2026-11-18 bisections agree);
#   * the *bill*: ``usage.prompt_tokens`` from the vendor tokenizer — measured
#     0.678 tokens/char on 92,675 chars of natural Chinese (62,807 billed),
#     0.67-0.89 t/char across the 2026-11-18 shots.
#
# Streaming answers carry no usage at all upstream (verified 2026-11-18: eight
# content chunks, terminal finish, no ``choices: []`` usage frame), so a
# streaming client otherwise reports zero tokens forever. The relay therefore
# synthesises one usage frame from this estimator; it is billed-token shaped,
# not gate-shaped, so a client's "context used" reading matches the vendor's
# own numbers to within a few percent instead of being 2.7x low.

#: Billed prompt tokens per CJK character. Two bisections of the same 92,675
#: chars of natural Chinese billed 62,807 (2026-11-18) and 71,238 (2026-11-17)
#: — the pool's tokenizer/backend mix moves the ratio by ~13%, so 0.70 is the
#: midpoint: high by 3.8% on the low sample, low by 8.5% on the high one.
CJK_TOKEN_RATIO = 0.70
#: Billed prompt tokens per ASCII/code character (~3.6 chars per token).
#: Re-measured 2026-11-24 against the vendor's own ``usage.prompt_tokens``
#: on 166 production requests: 370,191 message chars billed 82,747 tokens =
#: **0.2235 t/char**, so 0.28 was 26% high. The estimator is used for two
#: things with opposite tolerance: the synthesised client-facing usage frame
#: (a few percent is fine) and the per-bucket rotation budget (a 26% bias
#: fires the ONT reboot 26% early, on EVERY bucket, all day). The rotation
#: path now de-biases explicitly via :data:`BILLED_TOKEN_SCALE`; this ratio
#: keeps its original value so client-visible usage does not move.
ASCII_TOKEN_RATIO = 0.28
#: Estimated-to-billed correction for the rotation budget.
#: ``estimate_upstream_tokens`` over-reports ASCII prompts by ~26% (it counts
#: the injected marker prompt and tool JSON at the same density as prose).
#: Measured 2026-11-24 across 166 production requests: 14.04M billed vs
#: 17.66M estimated. Applying this makes a "N tokens" budget mean N *billed*
#: tokens, which is the currency the upstream's daily allowance is metered in
#: (``counters.record``'s 166-calls == 10.3M-tokens calibration is billed).
BILLED_TOKEN_SCALE = 0.795
#: Fixed framing cost: role markers, tool JSON wrapper, chat template.
PROMPT_OVERHEAD_TOKENS = 300
#: Billed completion tokens per generated character (CJK-heavy answers).
COMPLETION_TOKEN_RATIO = 0.6


def _cjk_chars(text: str) -> int:
    """Count characters the vendor tokenizer bills near one token each."""

    count = 0
    for ch in text:
        cp = ord(ch)
        if (
            0x3000 <= cp <= 0x303F  # CJK punctuation
            or 0x3400 <= cp <= 0x4DBF  # extension A
            or 0x4E00 <= cp <= 0x9FFF  # unified ideographs
            or 0xF900 <= cp <= 0xFAFF  # compatibility ideographs
            or 0xFF00 <= cp <= 0xFF60  # fullwidth forms
            or 0xFFE0 <= cp <= 0xFFE6
        ):
            count += 1
    return count


def _iter_prompt_text(
    messages: Iterable[Any], tools: Iterable[Any] | None = None
) -> Iterable[str]:
    """Every model-visible string of a request, for density accounting."""

    for message in messages:
        if not isinstance(message, dict):
            continue
        text = _text_of(message.get("content"))
        if text:
            yield text
        calls = message.get("tool_calls")
        if isinstance(calls, list):
            for call in calls:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function")
                if not isinstance(fn, dict):
                    continue
                for key in ("name", "arguments"):
                    value = fn.get(key)
                    if isinstance(value, str) and value:
                        yield value
    for tool in tools or ():
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function")
        payload = fn if isinstance(fn, dict) else tool
        for key in ("name", "description"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                yield value
        params = payload.get("parameters") or payload.get("input_schema")
        if params is not None:
            yield _compact_json(params)


def prompt_chars_of(
    messages: Iterable[Any], tools: Iterable[Any] | None = None
) -> int:
    """Characters the free tier's gate counts for this request.

    The gate is content-agnostic, so this character total — not a token
    estimate — is what decides whether the vendor accepts the prompt.
    """

    return sum(len(text) for text in _iter_prompt_text(messages, tools))


def estimate_upstream_tokens(
    messages: Iterable[Any], tools: Iterable[Any] | None = None
) -> int:
    """Billed prompt tokens for a request, as the vendor reports them.

    Distinct from :func:`estimate_request`, which reproduces *opencode's*
    ``chars / 4`` client-side estimate. This one is density-weighted towards
    the vendor tokenizer so a synthesised ``usage`` block lands near the real
    bill instead of 2.7x below it.
    """

    total = 0
    cjk = 0
    for text in _iter_prompt_text(messages, tools):
        total += len(text)
        cjk += _cjk_chars(text)
    other = max(0, total - cjk)
    return (
        round(cjk * CJK_TOKEN_RATIO + other * ASCII_TOKEN_RATIO)
        + PROMPT_OVERHEAD_TOKENS
    )


def estimate_billed_tokens(
    messages: Iterable[Any], tools: Iterable[Any] | None = None
) -> int:
    """Prompt tokens as the vendor will actually bill them.

    ``estimate_upstream_tokens`` deliberately over-reports (it is tuned so a
    client's "context used" reading errs high rather than low). That bias is
    harmless for a display but not for the rotation budget, which compares the
    running total against a *billed*-token allowance: a 26% over-report fires
    the ONT reboot 26% early on every bucket, every window.

    Measured 2026-11-24 over 166 production requests: 14.04M billed against
    17.66M estimated, i.e. :data:`BILLED_TOKEN_SCALE`. Use this — never
    ``estimate_upstream_tokens`` — whenever the number feeds a quota decision.
    """

    return max(0, round(estimate_upstream_tokens(messages, tools) * BILLED_TOKEN_SCALE))


def estimate_completion_tokens(chars: int) -> int:
    """Billed completion tokens for ``chars`` generated characters."""

    return max(0, round(max(0, chars) * COMPLETION_TOKEN_RATIO))


# ------------------------------------------------------------------- budgets


def compaction_ceiling(limits: Limits) -> int:
    """Prompt size at which opencode compacts (``calculateCeiling``).

    ``(input || context) - max(15% of the window, 16k)``; for big-pickle that
    is ``160000 - 24000 = 136000``. ``0`` when the model declares no window.
    """

    window = limits.window()
    if window <= 0:
        return 0
    floor_reserve = RESERVE_MIN if window >= 2 * RESERVE_MIN else 0
    reserve = max(int(window * RESERVE_SHARE), floor_reserve)
    return max(0, window - reserve)


def output_budget(limits: Limits, estimated_input: int = 0) -> int:
    """``max_tokens`` opencode would send for this prompt (``outputLimit``).

    ``min(limit.output, max(1024, context - measured - ceil(estimate * 1.15)))``
    with ``measured`` counted as zero (nothing is cached server-side here, and
    the estimate is deliberately pessimistic).
    """

    requested = min(
        limits.output if limits.output > 0 else OUTPUT_TOKEN_FALLBACK,
        OUTPUT_TOKEN_MAX,
    )
    if limits.context <= 0:
        return requested
    room = limits.context - estimated_input - math.ceil(estimated_input * (1 + ESTIMATE_ERROR))
    return min(requested, max(OUTPUT_TOKEN_MIN, room))


__all__ = [
    "ASCII_TOKEN_RATIO",
    "BILLED_TOKEN_SCALE",
    "CHARS_PER_TOKEN",
    "CJK_TOKEN_RATIO",
    "COMPLETION_TOKEN_RATIO",
    "GATE_CHARS_RATIO",
    "GATE_PROMPT_CHARS",
    "GATE_PROMPT_TOKENS",
    "OUTPUT_TOKEN_FALLBACK",
    "OUTPUT_TOKEN_MAX",
    "OUTPUT_TOKEN_MIN",
    "PROMPT_OVERHEAD_TOKENS",
    "UNKNOWN_WINDOW",
    "Capabilities",
    "Limits",
    "ModelProfile",
    "compaction_ceiling",
    "estimate_completion_tokens",
    "estimate_billed_tokens",
    "estimate_message",
    "estimate_request",
    "estimate_text",
    "estimate_upstream_tokens",
    "output_budget",
    "profile",
    "profiles",
    "prompt_chars_of",
]
