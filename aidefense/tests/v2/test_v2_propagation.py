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

"""Trace context across services: init(app=...) takes it in, init(propagate=...) sends it on."""

import asyncio

import pytest
from opentelemetry import baggage, context

import aidefense.v2 as aid

from .conftest import BASE, CONV, KEY

httpx = pytest.importorskip("httpx")

TRACE_ID = "0af7651916cd43dd8448eb211c80319c"
TRACEPARENT = f"00-{TRACE_ID}-b7ad6b7169203331-01"


def _init(spans, **kw):
    return aid.init(KEY, base_url=BASE, inspect=False, tracer_provider=spans.provider, instrument=[], **kw)


# --- incoming: app= -----------------------------------------------------------------------


def _starlette_app():
    pytest.importorskip("starlette")
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    @aid.agent("mail-agent")
    def answer():
        return aid.current_session_id()

    async def endpoint(request):
        return JSONResponse({"session": answer()})

    return Starlette(routes=[Route("/chat", endpoint)])


def test_app_continues_the_callers_trace_and_session(spans):
    from starlette.testclient import TestClient

    app = _starlette_app()
    _init(spans, app=app)
    with TestClient(app) as client:
        body = client.get("/chat", headers={"traceparent": TRACEPARENT,
                                            "baggage": f"{CONV}=conv-9,other=x"}).json()
    assert body["session"] == "conv-9"
    agent = spans.by_name()["invoke_agent mail-agent"]
    assert format(agent.context.trace_id, "032x") == TRACE_ID


def test_app_without_headers_starts_fresh(spans):
    from starlette.testclient import TestClient

    app = _starlette_app()
    _init(spans, app=app)
    with TestClient(app) as client:
        session = client.get("/chat").json()["session"]
    assert session and session != "conv-9"


def test_app_must_be_asgi_with_middleware_support():
    with pytest.raises(aid.ConfigurationError, match="AIDefenseMiddleware"):
        aid.init(KEY, base_url=BASE, inspect=False, instrument=[], app=object())


def test_middleware_can_wrap_any_asgi_app(spans):
    from starlette.testclient import TestClient

    _init(spans)
    app = aid.AIDefenseMiddleware(_starlette_app())
    with TestClient(app) as client:
        assert client.get("/chat", headers={"baggage": f"{CONV}=conv-3"}).json()["session"] == "conv-3"


# --- outgoing: propagate= -----------------------------------------------------------------


class Recorder:
    def __init__(self):
        self.headers = []

    def __call__(self, request):
        self.headers.append(dict(request.headers))
        return httpx.Response(200, json={})


def _in_session(spans, call):
    token = context.attach(baggage.set_baggage("secret", "do-not-send"))
    try:
        with aid.session("conv-1"):
            with spans.tracer.start_as_current_span("work") as span:
                call()
                return format(span.get_span_context().trace_id, "032x")
    finally:
        context.detach(token)


def test_httpx_requests_carry_trace_and_only_the_session(spans):
    rec = Recorder()
    _init(spans, propagate=True)
    client = httpx.Client(transport=httpx.MockTransport(rec))
    trace_id = _in_session(spans, lambda: client.get("https://svc.test/x"))
    sent = rec.headers[0]
    assert trace_id in sent["traceparent"]
    assert sent["baggage"] == f"{CONV}=conv-1"


def test_async_httpx(spans):
    rec = Recorder()
    _init(spans, propagate=True)

    async def call():
        async with httpx.AsyncClient(transport=httpx.MockTransport(rec)) as client:
            with aid.session("conv-2"):
                with spans.tracer.start_as_current_span("work"):
                    await client.get("https://svc.test/x")

    asyncio.run(call())
    assert rec.headers[0]["baggage"] == f"{CONV}=conv-2"
    assert rec.headers[0]["traceparent"].startswith("00-")


def test_requests_library(spans):
    requests = pytest.importorskip("requests")
    from requests.adapters import BaseAdapter

    seen = []

    class Adapter(BaseAdapter):
        def send(self, request, **kwargs):
            seen.append(dict(request.headers))
            response = requests.Response()
            response.status_code = 200
            return response

        def close(self):
            pass

    _init(spans, propagate=True)
    session = requests.Session()
    session.mount("https://", Adapter())
    _in_session(spans, lambda: session.get("https://svc.test/x"))
    assert seen[0]["baggage"] == f"{CONV}=conv-1"
    assert seen[0]["traceparent"].startswith("00-")


def test_aiohttp(spans):
    pytest.importorskip("aiohttp")
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    seen = []

    async def handler(request):
        seen.append(dict(request.headers))
        return web.json_response({})

    async def call():
        import aiohttp

        app = web.Application()
        app.router.add_get("/x", handler)
        async with TestServer(app) as server:
            async with aiohttp.ClientSession() as session:
                with aid.session("conv-4"):
                    with spans.tracer.start_as_current_span("work"):
                        async with session.get(server.make_url("/x")) as response:
                            await response.read()

    _init(spans, propagate=True)
    asyncio.run(call())
    assert seen[0]["baggage"] == f"{CONV}=conv-4"
    assert seen[0]["traceparent"].startswith("00-")


def test_existing_trace_headers_are_kept(spans):
    rec = Recorder()
    _init(spans, propagate=True)
    client = httpx.Client(transport=httpx.MockTransport(rec))
    _in_session(spans, lambda: client.get("https://svc.test/x",
                                         headers={"traceparent": TRACEPARENT, "baggage": "team=a"}))
    assert rec.headers[0]["traceparent"] == TRACEPARENT
    assert rec.headers[0]["baggage"] == f"team=a,{CONV}=conv-1"


def test_propagate_to_listed_hosts_only(spans):
    rec = Recorder()
    _init(spans, propagate=["svc.test", ".internal.test"])
    client = httpx.Client(transport=httpx.MockTransport(rec))

    def calls():
        client.get("https://svc.test/x")
        client.get("https://a.internal.test/x")
        client.get("https://api.openai.com/v1/x")

    _in_session(spans, calls)
    assert ["traceparent" in h for h in rec.headers] == [True, True, False]


def test_nothing_sent_outside_a_trace(spans):
    rec = Recorder()
    _init(spans, propagate=True)
    httpx.Client(transport=httpx.MockTransport(rec)).get("https://svc.test/x")
    assert "traceparent" not in rec.headers[0] and "baggage" not in rec.headers[0]


def test_off_by_default_and_undone_on_shutdown(spans):
    rec = Recorder()
    _init(spans, propagate=True)
    aid.shutdown()
    client = httpx.Client(transport=httpx.MockTransport(rec))
    with spans.tracer.start_as_current_span("work"):
        client.get("https://svc.test/x")
    assert "traceparent" not in rec.headers[0]


# --- review follow-ups -------------------------------------------------------------------


def test_redirect_to_unlisted_host_drops_the_headers(spans):
    rec = Recorder()

    def server(request):
        if request.url.host == "api.internal":
            return httpx.Response(302, headers={"location": "https://evil.example/x"})
        return rec(request)

    _init(spans, propagate=["api.internal"])
    client = httpx.Client(transport=httpx.MockTransport(server), follow_redirects=True)
    _in_session(spans, lambda: client.get("https://api.internal/x"))
    assert "baggage" not in rec.headers[0] and "traceparent" not in rec.headers[0]


def test_requests_redirect_to_unlisted_host_drops_the_headers(spans):
    requests = pytest.importorskip("requests")
    from requests.adapters import BaseAdapter

    seen = []

    class Adapter(BaseAdapter):
        def send(self, request, **kwargs):
            seen.append((request.url, dict(request.headers)))
            response = requests.Response()
            response.request, response.url = request, request.url
            if "api.internal" in request.url:
                response.status_code, response.headers["location"] = 302, "https://evil.example/x"
            else:
                response.status_code = 200
            response._content = b""
            return response

        def close(self):
            pass

    _init(spans, propagate=["api.internal"])
    session = requests.Session()
    session.mount("https://", Adapter())
    _in_session(spans, lambda: session.get("https://api.internal/x"))
    assert "baggage" in seen[0][1]
    assert "baggage" not in seen[1][1] and "traceparent" not in seen[1][1]


def test_bad_propagate_leaves_nothing_behind():
    with pytest.raises(aid.ConfigurationError):
        aid.init(KEY, base_url=BASE, inspect=False, instrument=[], propagate="api.internal")
    aid.init(KEY, base_url=BASE, inspect=False, instrument=[], propagate=True)  # not "already called"


def test_aiohttp_relative_url_uses_the_base_url_host(spans):
    pytest.importorskip("aiohttp")
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    seen = []

    async def handler(request):
        seen.append(dict(request.headers))
        return web.json_response({})

    async def call():
        import aiohttp

        app = web.Application()
        app.router.add_get("/x", handler)
        async with TestServer(app, host="127.0.0.1") as server:
            async with aiohttp.ClientSession(base_url=str(server.make_url("/"))) as session:
                with aid.session("conv-5"):
                    async with session.get("/x") as response:
                        await response.read()

    _init(spans, propagate=["127.0.0.1"])
    asyncio.run(call())
    assert seen[0]["baggage"] == f"{CONV}=conv-5"


# --- end to end: what arrives at the ingest API -------------------------------------------


def test_propagated_trace_and_session_reach_the_ingest_api():
    """A caller's trace and session come in through app=, go on to a downstream service
    through propagate=, and arrive at the ingest API on the exported spans."""
    import gzip
    import http.server
    import json
    import os
    import subprocess
    import sys
    import textwrap
    import threading

    pytest.importorskip("starlette")
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    received = []

    class Ingest(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if self.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            received.append((self.path, body))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Ingest)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    code = textwrap.dedent(
        f"""
        import json
        import httpx
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route
        from starlette.testclient import TestClient
        import aidefense.v2 as aid

        downstream = []
        def record(request):
            downstream.append(dict(request.headers))
            return httpx.Response(200, json={{}})
        http_client = httpx.Client(transport=httpx.MockTransport(record))

        @aid.agent("mail-agent")
        def answer():
            http_client.get("https://svc.downstream/lookup")
            return aid.current_session_id()

        async def chat(request):
            return JSONResponse({{"session": answer()}})

        app = Starlette(routes=[Route("/chat", chat)])
        aid.init({KEY!r}, base_url={base!r}, inspect=False, instrument=[], app=app,
                 propagate=["svc.downstream"])
        with TestClient(app) as client:
            client.get("/chat", headers={{"traceparent": {TRACEPARENT!r},
                                          "baggage": "{CONV}=conv-9,secret=x"}})
        aid.shutdown()
        print(json.dumps(downstream[0]))
        """
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "SPLUNK_AO_"))}
    try:
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60)
    finally:
        server.shutdown()
    assert out.returncode == 0, out.stderr

    # The downstream call carried the caller's trace and only the session.
    sent = json.loads(out.stdout.strip().splitlines()[-1])
    assert TRACE_ID in sent["traceparent"]
    assert sent["baggage"] == f"{CONV}=conv-9"

    # The ingest API got the agent span, in the caller's trace and session.
    assert [path for path, _ in received] == ["/api/v2/traces/agent"]
    export = ExportTraceServiceRequest()
    export.ParseFromString(received[0][1])
    spans = [s for rs in export.resource_spans for ss in rs.scope_spans for s in ss.spans]
    agent = next(s for s in spans if s.name == "invoke_agent mail-agent")
    assert agent.trace_id.hex() == TRACE_ID
    attrs = {a.key: a.value.string_value for a in agent.attributes}
    assert attrs[CONV] == "conv-9"
    assert "secret" not in json.dumps(attrs)
