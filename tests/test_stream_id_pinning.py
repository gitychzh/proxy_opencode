"""SSE completion-id pinning (regression for the 2026-11-25 opencode failure).

Production symptom: opencode aborted turns with
``Invalid oc3113/openai-compatible-chat stream event``. Cause: the backup
chain (``proxy_wb``) can splice two upstream streams into ONE client
response — its mid-stream account retry picks a new upstream after the head
was committed — so a single 200 OK SSE body alternated between two
``chatcmpl-*`` ids. Measured over 14 production requests: 8 responses (57%)
carried two distinct ids.

OpenAI's wire contract says every chunk of a response shares one ``id``, so
the gateway now pins the first id it sees onto every later chunk.
"""

from __future__ import annotations

import json

from proxy_opencode.sse_mask import pin_stream_id


def _chunk(cid: str, finish_reason: str | None = None, **delta) -> bytes:
    body = {
        "id": cid,
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "deepseek-v4.1-flash-free",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return b"data: " + json.dumps(body).encode() + b"\n\n"


def _async_iter(items):
    async def gen():
        for item in items:
            yield item

    return gen()


async def _collect(chunks):
    out = b""
    async for piece in pin_stream_id(_async_iter(chunks)):
        out += piece
    return out


def _ids(raw: bytes) -> list[str]:
    out = []
    for line in raw.splitlines():
        if not line.startswith(b"data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == b"[DONE]":
            continue
        try:
            out.append(json.loads(payload)["id"])
        except (ValueError, KeyError):
            continue
    return out


# ------------------------------------------------------- the actual defect


async def test_spliced_stream_gets_one_id():
    """The exact production shape: two upstream ids inside one response."""

    out = await _collect([
        _chunk("chatcmpl-RcRN6gPvalYR3Iqech8lDh9W", role="assistant", content=""),
        _chunk("chatcmpl-afd61497-b399-4281-b849-fc9d35b707eb", content=None),
        _chunk("chatcmpl-afd61497-b399-4281-b849-fc9d35b707eb",
               content="OK", finish_reason="stop"),
        _chunk("chatcmpl-RcRN6gPvalYR3Iqech8lDh9W"),
    ])
    ids = _ids(out)
    assert len(set(ids)) == 1, ids
    # the FIRST id wins, so the response stays attributable to the stream the
    # client already started reading
    assert ids[0] == "chatcmpl-RcRN6gPvalYR3Iqech8lDh9W"


async def test_pinning_keeps_content_and_order_intact():
    """Only the id may change — payloads, order and terminator stay identical."""

    first = _chunk("chatcmpl-one", role="assistant", content="")
    second = _chunk("chatcmpl-two", content="hello")
    third = _chunk("chatcmpl-two", content=" world", finish_reason="stop")
    out = await _collect([first, second, third, b"data: [DONE]\n\n"])

    lines = [ln for ln in out.split(b"\n") if ln.startswith(b"data:")]
    payloads = [json.loads(ln[5:]) for ln in lines if ln[5:].strip() != b"[DONE]"]
    assert [p["choices"][0]["delta"].get("content") for p in payloads] == [
        "", "hello", " world",
    ]
    assert payloads[2]["choices"][0]["finish_reason"] == "stop"
    assert out.endswith(b"data: [DONE]\n\n")


# --------------------------------------------------------------- edge cases


async def test_tool_call_ids_are_not_rewritten():
    """A chunk's tool_calls[].id is the per-call id the client echoes back.

    Rewriting it to the completion id would corrupt tool calling, which is why
    pinning parses the chunk instead of regex-replacing every ``"id"``.
    """

    body = {
        "id": "chatcmpl-first",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [{
            "index": 0,
            "delta": {"tool_calls": [
                {"index": 0, "id": "call_abc123", "type": "function",
                 "function": {"name": "read", "arguments": "{}"}},
            ]},
            "finish_reason": None,
        }],
    }
    tool_chunk = b"data: " + json.dumps(body).encode() + b"\n\n"
    second = _chunk("chatcmpl-second", content="done")

    out = await _collect([tool_chunk, second])
    payloads = [
        json.loads(ln[5:]) for ln in out.split(b"\n")
        if ln.startswith(b"data:") and ln[5:].strip() != b"[DONE]"
    ]
    call_id = payloads[0]["choices"][0]["delta"]["tool_calls"][0]["id"]
    assert call_id == "call_abc123"
    assert payloads[0]["id"] == "chatcmpl-first"
    assert payloads[1]["id"] == "chatcmpl-first"


async def test_done_and_comment_lines_pass_through():
    out = await _collect([
        b": keep-alive\n\n",
        _chunk("chatcmpl-a", content="x"),
        b"data: [DONE]\n\n",
    ])
    assert b": keep-alive\n\n" in out
    assert out.endswith(b"data: [DONE]\n\n")


async def test_chunk_split_across_tcp_boundaries_is_pinned():
    """The id must be found even when a payload spans two TCP reads."""

    body = _chunk("chatcmpl-split", content="hi")
    cut = body.index(b'"id"') + 6
    out = await _collect([body[:cut], body[cut:], _chunk("chatcmpl-other", content="!")])
    ids = _ids(out)
    assert set(ids) == {"chatcmpl-split"}


async def test_stream_without_any_id_is_left_alone():
    """Nothing to pin: an id-less stream must not gain a fabricated id."""

    out = await _collect([b'data: {"choices":[{"index":0,"delta":{"content":"x"}}]}\n\n',
                          b"data: [DONE]\n\n"])
    assert b'"id"' not in out
    assert out.endswith(b"data: [DONE]\n\n")


async def test_malformed_payload_is_relayed_untouched():
    """A non-JSON data line must never be dropped or rewritten."""

    out = await _collect([b"data: {not json}\n\n", _chunk("chatcmpl-a", content="x")])
    assert b"data: {not json}" in out
    assert _ids(out) == ["chatcmpl-a"]


async def test_wrapped_stream_is_closed_on_early_aclose():
    """Client disconnect must release the wrapped upstream deterministically."""

    closed: list[int] = []

    async def gen():
        try:
            yield _chunk("chatcmpl-a", content="x")
            yield _chunk("chatcmpl-b", content="y")
        finally:
            closed.append(1)

    stream = pin_stream_id(gen())
    await stream.__anext__()
    await stream.aclose()
    assert closed == [1]
