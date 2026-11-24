"""The client-facing parameter policy: what the gateway forwards, refuses, fits.

Rules under test come from the opencode source tree (see ``zen/policy.py``):
the gateway is a *transparent* relay — the client's thinking knobs and size
are forwarded as sent (no local refusals, no invented output budget, no
rewritten effort) unless an operator explicitly opts back in.

The size guards are exercised with explicit arguments: their production
defaults are off (2026-11-23, see ``config.Settings.zen_context_guard``).
"""

from __future__ import annotations

import json

import pytest

from proxy_opencode.errors import ContextOverflow
from proxy_opencode.model_profile import profile
from proxy_opencode.upstreams.zen.policy import apply_request_policy

BIG_PICKLE = profile("big-pickle")
DEEPSEEK = profile("deepseek-v4.1-flash-free")


def _body(**extra: object) -> dict[str, object]:
    body: dict[str, object] = {
        "model": "big-pickle",
        "messages": [{"role": "user", "content": "hi"}],
    }
    body.update(extra)
    return body


# ------------------------------------------------------------ reasoning


def test_client_policy_is_the_default_and_forwards_every_control():
    """The gateway is a 1:1 reverse proxy: it never rewrites thinking knobs.

    Measured 2026-11-23: upstream accepts tiers the catalogue never declared
    (``hy4-flash-free`` low/medium, ``big-pickle`` low — all 200), so a
    gateway-side filter only ever makes the client's request different from
    what it asked for.
    """

    body = _body(
        reasoning_effort="low",
        thinking={"type": "enabled", "budget_tokens": 4096},
        reasoning={"effort": "high"},
        include_reasoning=True,
    )
    applied = apply_request_policy(body, profile=BIG_PICKLE)
    assert body["reasoning_effort"] == "low"
    assert body["thinking"] == {"type": "enabled", "budget_tokens": 4096}
    assert body["reasoning"] == {"effort": "high"}
    assert body["include_reasoning"] is True
    assert applied.dropped == ()


def test_client_policy_keeps_an_undeclared_level():
    body = _body(reasoning_effort="ultra")
    applied = apply_request_policy(body, profile=DEEPSEEK)
    assert body["reasoning_effort"] == "ultra"
    assert applied.dropped == ()


def test_max_policy_drops_the_clients_choice_for_a_model_without_efforts():
    body = _body(reasoning_effort="high")
    applied = apply_request_policy(
        body, profile=BIG_PICKLE, reasoning_policy="max"
    )
    assert "reasoning_effort" not in body
    assert applied.dropped == ("reasoning_effort",)


def test_max_policy_drops_every_control_shape_for_big_pickle():
    body = _body(
        reasoning_effort="low",
        thinking={"type": "enabled", "budget_tokens": 4096},
        reasoning={"effort": "high"},
        include_reasoning=True,
    )
    applied = apply_request_policy(
        body, profile=BIG_PICKLE, reasoning_policy="max"
    )
    assert set(applied.dropped) == {
        "reasoning_effort",
        "thinking",
        "reasoning",
        "include_reasoning",
    }
    for field in applied.dropped:
        assert field not in body


def test_max_policy_keeps_a_declared_choice():
    body = _body(reasoning_effort="high")
    applied = apply_request_policy(body, profile=DEEPSEEK, reasoning_policy="max")
    assert body["reasoning_effort"] == "high"
    assert applied.dropped == ()


def test_max_policy_drops_a_level_the_model_never_declared():
    body = _body(reasoning_effort="ultra")
    applied = apply_request_policy(body, profile=DEEPSEEK, reasoning_policy="max")
    assert "reasoning_effort" not in body
    assert applied.dropped == ("reasoning_effort",)


def test_off_mode_strips_controls_even_when_the_model_publishes_efforts():
    body = _body(reasoning_effort="high")
    applied = apply_request_policy(body, profile=DEEPSEEK, reasoning_policy="off")
    assert "reasoning_effort" not in body
    assert applied.dropped == ("reasoning_effort",)


def test_unknown_policy_name_is_rejected_at_the_boundary():
    with pytest.raises(ValueError, match="unknown reasoning policy"):
        apply_request_policy(_body(), profile=BIG_PICKLE, reasoning_policy="loud")


# ----------------------------------------------------------- output budget


def test_absent_max_tokens_is_filled_with_the_cli_budget():
    body = _body()
    applied = apply_request_policy(body, profile=BIG_PICKLE, output_budget_mode="mirror")
    assert body["max_tokens"] == 32_000
    assert applied.max_tokens == 32_000
    assert applied.clamped is False


def test_oversized_max_tokens_is_clamped_to_the_window():
    body = _body(max_tokens=200_000)
    applied = apply_request_policy(body, profile=BIG_PICKLE, output_budget_mode="mirror")
    assert body["max_tokens"] == 32_000
    assert applied.clamped is True


def test_smaller_client_budget_is_left_alone():
    body = _body(max_tokens=512)
    applied = apply_request_policy(body, profile=BIG_PICKLE, output_budget_mode="mirror")
    assert body["max_tokens"] == 512
    assert applied.clamped is False


def test_numeric_string_budget_is_normalised_to_int():
    body = _body(max_tokens="8000")
    applied = apply_request_policy(body, profile=BIG_PICKLE, output_budget_mode="mirror")
    assert body["max_tokens"] == 8_000
    assert isinstance(body["max_tokens"], int)
    assert applied.max_tokens == 8_000
    assert applied.clamped is False


def test_numeric_string_budget_above_budget_is_clamped():
    body = _body(max_tokens="800000")
    applied = apply_request_policy(body, profile=BIG_PICKLE, output_budget_mode="mirror")
    assert body["max_tokens"] == 32_000
    assert applied.clamped is True


def test_uninterpretable_budget_is_replaced_with_the_budget():
    for garbage in (True, "8e3", 8000.5, ["8000"]):
        body = _body(max_tokens=garbage)
        applied = apply_request_policy(
            body, profile=BIG_PICKLE, output_budget_mode="mirror"
        )
        assert body["max_tokens"] == 32_000, garbage
        assert applied.max_tokens == 32_000
        assert applied.clamped is True, garbage


def test_integral_float_budget_is_normalised_to_int():
    body = _body(max_tokens=512.0)
    applied = apply_request_policy(body, profile=BIG_PICKLE, output_budget_mode="mirror")
    assert body["max_tokens"] == 512
    assert isinstance(body["max_tokens"], int)
    assert applied.clamped is False


def test_max_completion_tokens_is_the_field_that_gets_fitted():
    body = _body(max_completion_tokens=999_999)
    apply_request_policy(body, profile=BIG_PICKLE, output_budget_mode="mirror")
    assert body["max_completion_tokens"] == 32_000
    assert "max_tokens" not in body


def test_clamp_mode_never_adds_a_budget_the_client_did_not_ask_for():
    body = _body()
    apply_request_policy(body, profile=BIG_PICKLE, output_budget_mode="clamp")
    assert "max_tokens" not in body


def test_off_mode_is_the_default():
    body = _body(max_tokens=200_000)
    applied = apply_request_policy(body, profile=BIG_PICKLE)
    assert body["max_tokens"] == 200_000
    assert applied.max_tokens is None


def test_off_mode_leaves_the_field_untouched():
    body = _body(max_tokens=200_000)
    apply_request_policy(body, profile=BIG_PICKLE, output_budget_mode="off")
    assert body["max_tokens"] == 200_000


# ---------------------------------------------------------- context guard


def test_prompt_past_the_input_window_is_refused_locally():
    # ICEMAN has no measured free-tier character gate, so the token window is
    # the only limit in play (the gated ids are covered below).
    iceman = profile("iceman-free")
    body = _body(messages=[{"role": "user", "content": "x" * 1_200_000}])
    with pytest.raises(ContextOverflow) as excinfo:
        apply_request_policy(body, profile=iceman, context_guard=True)
    err = excinfo.value
    assert err.input_limit == 262_144
    assert err.estimated_tokens > 262_144
    assert "262144" in str(err)


def test_the_character_gate_is_retired_from_every_profile():
    # 2026-11-23: the 94,200-char cap was an extrapolation, not a vendor limit
    # — upstream accepted 1,200,000 chars with the guard off. No production
    # profile may carry it again, or the gateway starts refusing valid traffic.
    from proxy_opencode.model_profile import profiles

    for model_id, prof in profiles().items():
        assert prof.limits.prompt_chars == 0, model_id


def test_a_large_prompt_is_forwarded_by_default():
    # The failure users hit: a 241,531-char agent request (82k "tokens" by the
    # old estimate) is refused before the upstream ever sees it. Defaults must
    # forward it untouched.
    body = _body(messages=[{"role": "user", "content": "x" * 241_531}])
    applied = apply_request_policy(body, profile=DEEPSEEK)
    assert applied.estimated_input == round(241_531 / 4)


def test_guard_measures_the_composed_body_including_injected_tools():
    # With the guard explicitly on, the estimate must cover tools too: the
    # free tier injects its own set, so a body that fits on messages alone can
    # still trip the token window once composed.
    tools = [
        {
            "type": "function",
            "function": {"name": "bash", "description": "y" * 600_000},
        }
    ]
    body = _body(messages=[{"role": "user", "content": "x" * 600_000}])
    body["tools"] = tools
    with pytest.raises(ContextOverflow):
        apply_request_policy(body, profile=BIG_PICKLE, context_guard=True)


def test_guard_is_off_by_default():
    body = _body(messages=[{"role": "user", "content": "x" * 700_000}])
    applied = apply_request_policy(body, profile=BIG_PICKLE)
    assert applied.estimated_input > 160_000


def test_input_limit_override_moves_the_token_boundary():
    # 1_200_000 chars / 4 == 300_000 tokens: past the override, not past 262k.
    # The override tunes the *token* window; a measured character gate is a
    # vendor fact and no configuration can raise it, so this uses ICEMAN.
    iceman = profile("iceman-free")
    body = _body(messages=[{"role": "user", "content": "x" * 1_200_000}])
    with pytest.raises(ContextOverflow) as excinfo:
        apply_request_policy(
            body, profile=iceman, context_guard=True, input_limit_override=250_000
        )
    assert excinfo.value.input_limit == 250_000


def test_the_retired_character_gate_is_not_reachable_through_any_knob():
    # 2026-11-23: 1,200,000 characters were accepted upstream (150,039 prompt
    # tokens), so no combination of settings may refuse a prompt by character
    # count. Profiles carry no prompt_chars, which is what makes this true.
    body = _body(messages=[{"role": "user", "content": "x" * 120_000}])
    applied = apply_request_policy(
        body, profile=BIG_PICKLE, context_guard=True, input_limit_override=500_000
    )
    assert applied.estimated_input == round(120_000 / 4)


def test_unknown_model_gets_no_invented_limits():
    body = _body(messages=[{"role": "user", "content": "x" * 900_000}], max_tokens=500_000)
    applied = apply_request_policy(body, profile=None)
    assert applied == applied.__class__(dropped=())
    assert body["max_tokens"] == 500_000


# ------------------------------------------------------- route integration


def test_context_overflow_answers_with_the_openai_context_code():
    """A 400 with `context_length_exceeded` is what makes a client compact."""

    from fastapi.testclient import TestClient

    from proxy_opencode.app import create_app
    from proxy_opencode.config import Settings
    from proxy_opencode.errors import ContextOverflow

    class OverflowAdapter:
        name = "opencode-serve"

        async def list_models(self):
            return {"object": "list", "data": []}

        async def chat(self, payload):
            raise ContextOverflow(
                model="big-pickle",
                estimated_tokens=170_000,
                input_limit=160_000,
                context_limit=200_000,
                compaction_ceiling=136_000,
            )

    settings = Settings(
        upstream_mode="opencode-serve",
        gateway_api_keys=["gw-key"],
        opencode_server_password="pw",
    )
    app = create_app(settings)
    app.state.adapter = OverflowAdapter()
    with TestClient(app) as client:
        resp = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer gw-key"},
            json={
                "model": "deepseek-ai/deepseek-v4.1-flash",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert resp.status_code == 400
    error = resp.json()["error"]
    assert error["code"] == "context_length_exceeded"
    assert "136000" in error["message"]
    assert json.dumps(error)  # JSON-serialisable, no exception objects leaked


def test_overflow_message_carries_the_codes_a_client_parses():
    # The character-gate variant of this message is gone (no profile measures a
    # character cap any more). What must survive is the OpenAI shape the client
    # turns into a compaction: code + the window/limit numbers.
    err = ContextOverflow(
        model="deepseek-v4.1-flash-free",
        estimated_tokens=250_000,
        input_limit=200_000,
        context_limit=200_000,
        compaction_ceiling=170_000,
    )
    text = str(err)
    assert text.startswith("This model's maximum context length is 200000 tokens ")
    assert "compacts below 170000 tokens" in text
    assert "[proxy_opencode]" not in text
