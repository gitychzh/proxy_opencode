"""Tests for the model alias registry and SSE model masking."""

from __future__ import annotations

import json

import pytest

from proxy_opencode.config import Settings
from proxy_opencode.registry import ModelRegistry, UnknownModelError
from proxy_opencode.sse_mask import (
    mask_json_model,
    mask_model_field,
    rewrite_sse_line,
)


def make_registry(**kw) -> ModelRegistry:
    return ModelRegistry(Settings(**kw))


# ---------------------------------------------------------------- registry


ALIAS = "deepseek-ai/deepseek-v4.1-flash"


def test_default_catalogue_is_pure_passthrough():
    """2026-11-17 (owner): no alias layer by default.

    The historical "big-pickle disguised as deepseek-ai/deepseek-v4.1-flash"
    alias is removed. With the default empty catalogue the registry is a pure
    passthrough: nothing is masked, and any id is forwarded verbatim.
    """

    reg = make_registry()
    assert not reg.enabled
    assert reg.catalog()["data"] == []
    # every id reaches the upstream exactly as the client wrote it
    for raw in ("big-pickle", ALIAS, "deepseek-v4.1-flash-free", "gpt-4o"):
        assert reg.resolve(raw) == raw
        assert reg.public_id(raw) == raw


def test_passthrough_never_rewrites_the_alias():
    """The old alias must NOT be translated to big-pickle any more."""

    reg = make_registry()
    assert reg.resolve(ALIAS) == ALIAS
    assert reg.resolve(ALIAS) != "big-pickle"


def test_mask_off_is_passthrough():
    reg = make_registry(mask_models=False)
    assert not reg.enabled
    assert reg.resolve("gpt-4o") == "gpt-4o"
    assert reg.public_id("big-pickle") == "big-pickle"


def test_custom_catalogue_entries():
    reg = ModelRegistry(
        Settings(
            public_models=[
                {"id": "a", "display_name": "A", "upstream": "up-a"},
                {"id": "b", "display_name": "B", "upstream": "up-b"},
            ]
        )
    )
    assert reg.resolve("b") == "up-b"
    assert reg.public_id("up-a") == "a"
    # the upstream spelling is not addressable either.
    with pytest.raises(UnknownModelError):
        reg.resolve("up-b")


# --------------------------------------------------------------- sse mask


def test_rewrite_sse_line_masks_model_field():
    line = b'data: {"id":"x","model":"opencode/big-pickle","choices":[]}'
    out = rewrite_sse_line(line, "ds41f_cus")
    assert b'"model":"ds41f_cus"' in out
    assert b"big-pickle" not in out


@pytest.mark.parametrize(
    "value",
    [
        r"has \"quote\" inside",
        r"ends with a backslash \\",
        r"back\\slash and \"quote\"",
        r"plain",
    ],
)
def test_rewrite_sse_line_handles_escaped_quotes(value: str) -> None:
    """A value containing an escaped quote must not corrupt the JSON.

    Regression (0.8.49): the value pattern was `[^"]*`, which stops at the
    quote inside `\\"` — the rewrite then produced
    `"model":"public"quote\\" inside"`, i.e. invalid JSON. The client fails to
    parse the chunk instead of receiving a masked model. The same pattern
    family scrubs `delta.name`, which is a free-form provider display name and
    can legitimately contain quotes.
    """

    body = {"id": "x", "model": value, "choices": []}
    out = rewrite_sse_line(b"data: " + json.dumps(body).encode(), "public-model")

    payload = json.loads(out[5:])  # must not raise
    assert payload["model"] == "public-model"
    assert value not in out.decode() or value == "plain"


def test_rewrite_sse_line_handles_escaped_quotes_in_leaked_name() -> None:
    body = {
        "id": "x",
        "choices": [{"index": 0, "delta": {"content": "hi", "name": 'Space "Bunny"'}}],
    }
    out = rewrite_sse_line(b"data: " + json.dumps(body).encode(), "public-model")

    payload = json.loads(out[5:])  # must not raise
    assert payload["choices"][0]["delta"] == {"content": "hi"}


def test_rewrite_sse_line_scrubs_leaked_delta_name_trailing():
    """Live 2026-09-30: Zen puts the upstream model display name in
    `delta.name`; the old masking only rewrote `model`, so it leaked."""
    line = (
        b'data: {"model":"big-pickle","choices":[{"index":0,"delta":'
        b'{"role":"assistant","content":"OK","name":"Space Bunny"}}]}'
    )
    out = rewrite_sse_line(line, "ds41f_cus")
    assert b"Space Bunny" not in out
    assert b'"name"' not in out
    # the rewritten line must still be valid JSON
    payload = json.loads(out[5:])
    assert payload["choices"][0]["delta"] == {"role": "assistant", "content": "OK"}


def test_rewrite_sse_line_scrubs_leaked_delta_name_in_the_middle():
    line = (
        b'data: {"choices":[{"delta":{"role":"assistant","name":"Space Bunny",'
        b'"content":"hi"}}]}'
    )
    out = rewrite_sse_line(line, "ds41f_cus")
    assert b"Space Bunny" not in out
    assert json.loads(out[5:])["choices"][0]["delta"] == {
        "role": "assistant",
        "content": "hi",
    }


def test_rewrite_sse_line_scrubs_leaked_delta_name_as_sole_key():
    """A `name` with no adjacent comma (sole member of its object) must not
    fall between the two comma-anchored patterns."""
    line = b'data: {"choices":[{"delta":{"name":"Space Bunny"}}]}'
    out = rewrite_sse_line(line, "ds41f_cus")
    assert b"Space Bunny" not in out
    payload = json.loads(out[5:])
    assert payload["choices"][0]["delta"]["name"] == ""


def test_rewrite_sse_line_keeps_real_tool_names():
    """Tool/function names never contain whitespace, so they must survive."""
    line = (
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
        b'"function":{"name":"write_file","arguments":"{}"}}]}}]}'
    )
    out = rewrite_sse_line(line, "ds41f_cus")
    assert b'"name":"write_file"' in out


def test_rewrite_sse_line_ignores_non_model_lines():
    line = b": keep-alive"
    assert rewrite_sse_line(line, "ds41f_cus") == line
    line2 = b"data: {\"choices\":[]}"
    assert rewrite_sse_line(line2, "ds41f_cus") == line2


async def _collect(chunks):
    out = b""
    async for c in mask_model_field(_async_iter(chunks), "ds41f_cus"):
        out += c
    return out


def _async_iter(items):
    async def gen():
        for i in items:
            yield i

    return gen()


async def test_mask_handles_lines_split_across_chunks():
    # One JSON payload deliberately split across two TCP chunks.
    part1 = b'data: {"id":"x","mod'
    part2 = b'el":"opencode/big-pickle","choices":[]}\n\n'
    out = await _collect([part1, part2])
    payload = json.loads(out.split(b"\n")[0][5:])
    assert payload["model"] == "ds41f_cus"


async def test_mask_passes_through_plain_lines():
    out = await _collect([b"data: [DONE]\n\n"])
    assert out == b"data: [DONE]\n\n"


async def test_mask_closes_wrapped_stream_on_early_aclose():
    """Client disconnect closes the masking generator; the wrapped upstream
    (and a 0.7.x egress lease behind it) must be released deterministically."""
    closed: list[int] = []

    async def gen():
        try:
            yield b'data: {"model":"big-pickle"}\n\n'
            yield b"data: [DONE]\n\n"
        finally:
            closed.append(1)

    stream = mask_model_field(gen(), "ds41f_cus")
    await stream.__anext__()
    await stream.aclose()
    assert closed == [1]


def test_mask_json_model_drops_leaked_message_name():
    body = {
        "model": "opencode/big-pickle",
        "choices": [
            {"message": {"role": "assistant", "content": "OK", "name": "Space Bunny"}}
        ],
    }
    mask_json_model(body, "ds41f_cus")
    assert body["model"] == "ds41f_cus"
    assert "name" not in body["choices"][0]["message"]


def test_mask_json_model_keeps_non_space_names():
    body = {"model": "x", "choices": [{"message": {"name": "assistant"}}]}
    mask_json_model(body, "ds41f_cus")
    assert body["choices"][0]["message"]["name"] == "assistant"
