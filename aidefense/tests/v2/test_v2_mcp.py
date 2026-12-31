# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# SPDX-License-Identifier: Apache-2.0

"""MCP calls: automatic checks and spans inside @aid.agent, and aid.wrap_mcp."""

import re

import anyio
import pytest

import aidefense.v2 as aid
from aidefense.v2 import BlockedError, UnsupportedError

from .conftest import BASE, KEY, Inspector

pytest.importorskip("mcp.server")
from mcp.client import Client  # noqa: E402
from mcp.client.session import ClientSession  # noqa: E402
from mcp.client.streamable_http import StreamableHTTPTransport  # noqa: E402
from mcp.server import MCPServer  # noqa: E402
from mcp.server.mcpserver import Context  # noqa: E402

URL = "https://mcp.example.test/mcp"
REDACT = {"action": "Redact", "is_safe": False, "redacted_content": "card [X]"}
BLOCK = {"action": "Block", "is_safe": False}


class Server:
    def __init__(self):
        self.calls, self.meta = [], []
        self.app = MCPServer("t")

        @self.app.tool()
        def lookup(q: str, ctx: Context) -> str:
            self.calls.append(q)
            self.meta.append(dict(ctx.request_context.meta or {}))
            return f"card 4111 {q}"

        @self.app.resource("res://doc")
        def doc() -> str:
            return "resource card 4111"

        @self.app.prompt()
        def greet(name: str) -> str:
            return f"hello {name}"


def _init(spans, insp, **kw):
    return aid.init(KEY, base_url=BASE, tracer_provider=spans.provider, instrument=[],
                    http_client=insp.sync_client(), async_http_client=insp.async_client(), **kw)


async def _connect(server, url=URL):
    """Open a client the way the streamable HTTP transport does: the transport is
    made for ``url`` just before the session (the session itself runs in memory)."""
    if url:
        server.transport = StreamableHTTPTransport(url)  # alive while connected, as in streamable_http_client
    return Client(server.app)


def _run(body):
    return anyio.run(body)


def _raises(exc_type, body, match=None):
    """Errors inside ``async with Client(...)`` come out of mcp's task group as an ExceptionGroup."""
    with pytest.raises(BaseException) as info:
        _run(body)
    err = info.value
    while isinstance(err, BaseExceptionGroup) and len(err.exceptions) == 1:
        err = err.exceptions[0]
    assert isinstance(err, exc_type), repr(info.value)
    if match:
        assert re.search(match, str(err)), str(err)


def test_mcp_call_inside_agent_is_checked_and_traced(spans):
    insp, server = Inspector(), Server()
    _init(spans, insp)

    @aid.agent
    async def run():
        async with await _connect(server) as client:
            return await client.call_tool("lookup", {"q": "x"})

    result = _run(run)
    assert result.content[0].text == "card 4111 x"
    assert insp.hooks() == ["pre_tool", "post_tool"]
    pre, post = insp.bodies
    assert pre["destination"]["mcp"]["server_url"] == URL
    assert pre["destination"]["mcp"]["tool_name"] == "lookup"
    assert pre["step"]["tool"] == {"name": "lookup", "arguments": {"q": "x"}}
    assert post["step"]["tool"]["result"].startswith("card 4111 x")
    assert server.meta[0]["traceparent"].startswith("00-")
    named = spans.by_name()
    tool_span = named["execute_tool lookup"]
    assert tool_span.parent.span_id == named["invoke_agent run"].context.span_id
    assert tool_span.attributes["gen_ai.tool.type"] == "extension"
    assert format(tool_span.context.trace_id, "032x") in server.meta[0]["traceparent"]


def test_mcp_call_outside_agent_is_left_alone(spans):
    insp, server = Inspector(), Server()
    _init(spans, insp)

    async def run():
        async with await _connect(server) as client:
            return await client.call_tool("lookup", {"q": "x"})

    _run(run)
    assert insp.requests == []
    assert "traceparent" not in server.meta[0]


def test_mcp_without_url_inside_agent_points_to_wrap_mcp(spans):
    insp, server = Inspector(), Server()
    _init(spans, insp)

    @aid.agent
    async def run():
        async with await _connect(server, url=None) as client:
            return await client.call_tool("lookup", {"q": "x"})

    _raises(UnsupportedError, run, match="wrap_mcp")
    assert server.calls == []


def test_blocked_mcp_call_never_reaches_the_server(spans):
    insp, server = Inspector(**BLOCK), Server()
    _init(spans, insp, raise_on_block=False)

    @aid.agent
    async def run():
        async with await _connect(server) as client:
            return await client.call_tool("lookup", {"q": "x"})

    _raises(BlockedError, run)
    assert server.calls == []


def test_mcp_result_is_redacted(spans):
    insp, server = Inspector(by_hook={"post_tool": REDACT}), Server()
    _init(spans, insp)

    @aid.agent
    async def run():
        async with await _connect(server) as client:
            return await client.call_tool("lookup", {"q": "x"})

    result = _run(run)
    assert [c.text for c in result.content] == ["card [X]"]
    assert result.structured_content is None  # can't be redacted, so it is dropped


def test_resources_and_prompts_are_checked(spans):
    insp, server = Inspector(), Server()
    _init(spans, insp)

    @aid.agent
    async def run():
        async with await _connect(server) as client:
            await client.read_resource("res://doc")
            await client.get_prompt("greet", {"name": "a"})

    _run(run)
    bodies = insp.bodies
    assert [b["hook_point"] for b in bodies] == ["pre_tool", "post_tool", "pre_tool", "post_tool"]
    assert bodies[0]["step"]["tool"]["arguments"] == {"uri": "res://doc"}
    assert bodies[1]["step"]["tool"]["result"] == "resource card 4111"
    assert bodies[3]["step"]["tool"]["result"] == "hello a"


def test_wrap_mcp_checks_everywhere(spans):
    insp, server = Inspector(), Server()
    _init(spans, insp)

    async def run():
        async with Client(server.app) as client:
            wrapped = aid.wrap_mcp(client, server_url="stdio://local-tools")
            result = await wrapped.call_tool("lookup", {"q": "x"})
            assert await wrapped.list_tools()  # everything else passes through
            return result

    _run(run)
    assert insp.hooks() == ["pre_tool", "post_tool"]
    assert insp.bodies[0]["destination"]["mcp"]["server_url"] == "stdio://local-tools"


def test_wrap_mcp_inside_agent_without_url_capture(spans):
    insp, server = Inspector(), Server()
    _init(spans, insp)

    @aid.agent
    async def run():
        async with Client(server.app) as client:
            return await aid.wrap_mcp(client, server_url="stdio://local-tools").call_tool("lookup", {"q": "x"})

    _run(run)
    assert insp.hooks() == ["pre_tool", "post_tool"]


def test_mcp_inside_tool_decorator_is_checked_once(spans):
    insp, server = Inspector(), Server()
    _init(spans, insp)

    @aid.tool
    async def search(q):
        async with await _connect(server) as client:
            return (await client.call_tool("lookup", {"q": q})).content[0].text

    @aid.agent
    async def run():
        return await search("x")

    _run(run)
    assert insp.hooks() == ["pre_tool", "post_tool"]


def test_two_transports_before_a_session_are_ambiguous(spans):
    insp, server = Inspector(), Server()
    _init(spans, insp)

    @aid.agent
    async def run():
        first = StreamableHTTPTransport("https://a.test/mcp")
        second = StreamableHTTPTransport("https://b.test/mcp")  # noqa: F841
        async with Client(server.app) as client:
            assert first
            return await client.call_tool("lookup", {"q": "x"})

    _raises(UnsupportedError, run, match="wrap_mcp")


def test_shutdown_restores_mcp(spans):
    original = ClientSession.call_tool
    _init(spans, Inspector())
    assert ClientSession.call_tool is not original
    aid.shutdown()
    assert ClientSession.call_tool is original


def test_mcp_meta_carries_only_the_session_from_baggage(spans):
    from opentelemetry import baggage, context

    insp, server = Inspector(), Server()
    _init(spans, insp)

    @aid.agent
    async def run():
        async with await _connect(server) as client:
            return await client.call_tool("lookup", {"q": "x"})

    async def main():
        token = context.attach(baggage.set_baggage("secret", "do-not-send"))
        try:
            with aid.session("conv-1"):
                return await run()
        finally:
            context.detach(token)

    _run(main)
    assert server.meta[0]["baggage"] == "gen_ai.conversation.id=conv-1"


def test_structured_content_is_checked_with_the_text(spans):
    insp, server = Inspector(), Server()
    _init(spans, insp)

    @aid.agent
    async def run():
        async with await _connect(server) as client:
            return await client.call_tool("lookup", {"q": "x"})

    _run(run)
    checked = insp.bodies[1]["step"]["tool"]["result"]
    assert "card 4111 x" in checked and '"result"' in checked


def test_text_blob_resources_are_checked(spans):
    import base64

    from mcp import types

    from aidefense.v2._mcp import _resource_text

    blob = types.BlobResourceContents(uri="res://b", mime_type="text/plain",
                                      blob=base64.b64encode(b"secret 4111").decode())
    image = types.BlobResourceContents(uri="res://i", mime_type="image/png", blob=base64.b64encode(b"\x89PNG").decode())
    assert "secret 4111" in _resource_text(types.ReadResourceResult(contents=[blob, image]))


def test_url_of_a_transport_that_went_away_is_not_reused(spans):
    insp, server = Inspector(), Server()
    _init(spans, insp)

    def failed_connect():
        StreamableHTTPTransport("https://mcp-a.example/mcp")  # the handshake failed; it is gone

    @aid.agent
    async def run():
        failed_connect()
        async with Client(server.app) as client:
            return await client.call_tool("lookup", {"q": "x"})

    _raises(UnsupportedError, run, match="wrap_mcp")
