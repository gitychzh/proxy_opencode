"""Tool renames must be symmetric: request side renames, response side restores.

The body/shape gate forces every builtin name into ``tools``, so a client tool
called ``bash`` is renamed to ``client_bash`` on the way out. Before this test
existed the response side had no reverse map at all — a model replying
``client_bash`` handed the client a name it never declared, which either got
dropped or executed as a stranger.
"""

from __future__ import annotations

import json

from proxy_opencode.sse_mask import (
    _restore_patterns,
    mask_json_model,
    mask_model_field,
    rewrite_sse_line,
)
from proxy_opencode.upstreams.zen.tools import builtin_tools, rename_collisions


def _client_tools() -> list[dict[str, object]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "bash",
                "description": "client's own shell",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "never collides",
                "parameters": {"type": "object", "properties": {}},
            },
        },
    ]


def test_rename_records_reverse_map():
    tools, _ = rename_collisions(_client_tools(), [], builtin_tools())
    names = [t["function"]["name"] for t in tools]
    assert "client_bash" in names
    assert "get_weather" in names

    from proxy_opencode.upstreams.zen.tools import restore_map

    assert restore_map() == {"client_bash": "bash"}


def test_non_stream_name_restored():
    rename_collisions(_client_tools(), [], builtin_tools())
    from proxy_opencode.upstreams.zen.tools import restore_map

    body = {
        "choices": [
            {
                "message": {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "client_bash",
                                "arguments": '{"cmd": "ls"}',
                            }
                        }
                    ]
                }
            }
        ]
    }
    mask_json_model(body, "deepseek-ai/deepseek-v4.1-flash", restore_map())
    assert body["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "bash"


def test_stream_line_name_restored():
    rename_collisions(_client_tools(), [], builtin_tools())
    from proxy_opencode.upstreams.zen.tools import restore_map

    patterns = _restore_patterns(restore_map())
    line = b'data: {"choices":[{"delta":{"tool_calls":[{"function":{"name":"client_bash"}}]}}]}'
    out = rewrite_sse_line(line, "deepseek-ai/deepseek-v4.1-flash", patterns)
    assert b'"name":"bash"' in out
    assert b"client_bash" not in out


async def test_mask_model_field_restores_names():
    rename_collisions(_client_tools(), [], builtin_tools())
    from proxy_opencode.upstreams.zen.tools import restore_map

    async def upstream():
        yield b'data: {"choices":[{"delta":{"function":{"name":"client_bash"}}}],"model":"x"}\n'
        yield b"data: [DONE]\n"

    out = b""
    async for chunk in mask_model_field(upstream(), "public-id", restore_map()):
        out += chunk
    assert b"client_bash" not in out
    assert b'"name":"bash"' in out
    assert b'"model":"public-id"' in out


def test_no_collision_leaves_body_untouched():
    tools, _ = rename_collisions(_client_tools(), [], builtin_tools())
    body = {"choices": [{"message": {"tool_calls": [{"function": {"name": "get_weather"}}]}}]}
    before = json.loads(json.dumps(body))
    mask_json_model(body, "m", {"client_bash": "bash"})
    assert (
        body["choices"][0]["message"]["tool_calls"][0]["function"]["name"]
        == (before["choices"][0]["message"]["tool_calls"][0]["function"]["name"])
    )


def _tool(name: str) -> dict[str, object]:
    return {"type": "function", "function": {"name": name, "parameters": {}}}


def test_rename_avoids_a_name_the_client_already_uses():
    """A client tool may already be called `client_bash`.

    Regression (0.8.51): the alias was a fixed `client_<name>`, so a client
    declaring BOTH `bash` and `client_bash` produced two tools named
    `client_bash` — a duplicate the upstream cannot disambiguate — and the
    reverse map (`client_bash` -> `bash`) then rewrote the model's call to the
    client's OWN `client_bash` into `bash`, i.e. a different tool than the one
    requested.
    """
    from proxy_opencode.upstreams.zen.tools import restore_map

    tools, _ = rename_collisions(
        [_tool("bash"), _tool("client_bash")], [], builtin_tools()
    )
    names = [t["function"]["name"] for t in tools]

    assert len(names) == len(set(names)), f"duplicate tool names: {names}"
    assert "client_bash" in names, "the client's own tool keeps its name"
    assert "client_bash_2" in names, "the alias must step aside"
    # Only the alias is reversible; the client's own name must be untouched.
    assert restore_map() == {"client_bash_2": "bash"}


def test_rename_steps_past_several_taken_aliases():
    from proxy_opencode.upstreams.zen.tools import restore_map

    tools, _ = rename_collisions(
        [_tool("bash"), _tool("client_bash"), _tool("client_bash_2")],
        [],
        builtin_tools(),
    )
    names = [t["function"]["name"] for t in tools]

    assert len(names) == len(set(names)), f"duplicate tool names: {names}"
    assert "client_bash_3" in names
    assert restore_map() == {"client_bash_3": "bash"}


def test_every_renamed_declaration_is_restorable():
    """A client declaring the same builtin name TWICE must restore both aliases.

    Regression (0.8.51): the reverse map was built from a dict keyed by the
    ORIGINAL name, so the second declaration overwrote the first one's entry.
    The aliases were unique (good) but only the last one was reversible, so a
    model calling the first alias handed the client a name it never declared.
    """
    from proxy_opencode.upstreams.zen.tools import restore_map

    tools, _ = rename_collisions(
        [_tool("bash"), _tool("bash")], [], builtin_tools()
    )
    names = [t["function"]["name"] for t in tools]

    assert len(names) == len(set(names)), f"duplicate tool names: {names}"
    renamed = [n for n in names if n.startswith("client_bash")]
    assert len(renamed) == 2
    assert restore_map() == {renamed[0]: "bash", renamed[1]: "bash"}

    # And the historical call rewrite still lands on the FIRST alias, so a
    # past `bash` call keeps pointing at a tool that is in `tools`.
    _, msgs = rename_collisions(
        [_tool("bash"), _tool("bash")],
        [{"role": "assistant", "tool_calls": [{"function": {"name": "bash"}}]}],
        builtin_tools(),
    )
    assert msgs[0]["tool_calls"][0]["function"]["name"] == renamed[0]
