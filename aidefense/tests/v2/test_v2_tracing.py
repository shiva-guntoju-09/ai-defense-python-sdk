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

"""init/shutdown, tracing through splunk_ao's span processor, and sessions."""

import asyncio
import contextvars
import http.server
import json
import os
import subprocess
import sys
import textwrap
import threading

import pytest

httpx = pytest.importorskip("httpx")
pytest.importorskip("opentelemetry.sdk")
pytest.importorskip("splunk_ao")

from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

import aidefense.v2 as aid  # noqa: E402
from aidefense.v2 import _tracing  # noqa: E402

from .conftest import BASE, CONV, KEY  # noqa: E402


@pytest.fixture
def traced(monkeypatch):
    """init on a test provider, with the OTLP exporter swapped for an in-memory one."""
    exporter = InMemorySpanExporter()
    monkeypatch.setattr(_tracing, "_exporter", lambda base_url, api_key, timeout: exporter)
    provider = TracerProvider()
    aid.init(KEY, base_url=BASE, tracer_provider=provider)
    tracer = provider.get_tracer("test")

    def finished():
        aid.shutdown()
        return {s.name: s.attributes.get(CONV) for s in exporter.get_finished_spans()}

    return tracer, finished


# --- splunk_ao compatibility: the non-public names the SDK depends on ---------------


def test_splunk_ao_private_names_still_work():
    """Fails when splunk-ao renames or changes what the SDK uses. Runs against the
    installed release, so a new splunk-ao shows up here first."""
    from splunk_ao.otel import SplunkAOSpanProcessor
    from splunk_ao.session_context import set_session_context

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SplunkAOSpanProcessor(_exporter=exporter))
    tracer = provider.get_tracer("compat")

    def run():
        set_session_context("compat-1")
        with tracer.start_as_current_span("inside"):
            pass
        set_session_context(None)
        with tracer.start_as_current_span("after"):
            pass

    contextvars.copy_context().run(run)
    provider.force_flush()
    got = {s.name: s.attributes.get(CONV) for s in exporter.get_finished_spans()}
    assert got == {"inside": "compat-1", "after": None}


def test_loader_reports_a_changed_splunk_ao(monkeypatch):
    from aidefense.v2 import _splunk_ao

    class Changed:
        def __init__(self, exporter=None):
            pass

    monkeypatch.setattr(_splunk_ao, "_loaded", None)
    monkeypatch.setattr("splunk_ao.otel.SplunkAOSpanProcessor", Changed)
    with pytest.raises(aid.ConfigurationError, match="no longer takes _exporter"):
        _splunk_ao.load()


# --- init / shutdown ----------------------------------------------------------------


def test_init_twice_raises_and_shutdown_allows_again():
    aid.init(KEY, base_url=BASE, tracing=False)
    with pytest.raises(aid.ConfigurationError, match="already called"):
        aid.init(KEY, base_url=BASE, tracing=False)
    aid.shutdown()
    aid.init(KEY, base_url=BASE, tracing=False)


def test_module_functions_need_init():
    with pytest.raises(aid.NotInitializedError):
        aid.session("s")


def test_init_needs_key_and_one_feature(monkeypatch):
    monkeypatch.delenv("AI_DEFENSE_AGENT_API_KEY", raising=False)
    with pytest.raises(aid.ConfigurationError, match="agent API key"):
        aid.init(base_url=BASE)
    with pytest.raises(aid.ConfigurationError, match="both off"):
        aid.init(KEY, base_url=BASE, tracing=False, inspect=False)
    with pytest.raises(aid.NotInitializedError):
        aid.session()


def test_init_rejects_a_non_sdk_provider():
    with pytest.raises(aid.ConfigurationError, match="must be an opentelemetry.sdk.trace.TracerProvider"):
        aid.init(KEY, base_url=BASE, tracer_provider=object())
    aid.init(KEY, base_url=BASE, tracing=False)  # the failed init left nothing behind


def test_init_sets_and_reads_no_env_vars(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://app-collector.invalid/v1/traces")
    before = dict(os.environ)
    aid.init(KEY, base_url=BASE, tracer_provider=TracerProvider())
    assert dict(os.environ) == before


# --- sessions on spans --------------------------------------------------------------


def test_session_on_every_span_and_cleared_after(traced):
    tracer, finished = traced
    with aid.session("conv-123") as s:
        assert s.id == "conv-123" and aid.current_session_id() == "conv-123"
        with tracer.start_as_current_span("invoke_agent"):
            with tracer.start_as_current_span("chat"):
                pass
    with tracer.start_as_current_span("after"):
        pass
    assert aid.current_session_id() is None
    assert finished() == {"invoke_agent": "conv-123", "chat": "conv-123", "after": None}


def test_nested_session_restores_outer(traced):
    tracer, finished = traced
    with aid.session("outer"):
        with aid.session("inner"):
            with tracer.start_as_current_span("in-inner"):
                pass
        with tracer.start_as_current_span("back-in-outer"):
            pass
    assert finished() == {"in-inner": "inner", "back-in-outer": "outer"}


def test_session_without_id_gets_a_uuid():
    aid.init(KEY, base_url=BASE, tracing=False)
    with aid.session() as s:
        assert len(s.id) == 36
    with pytest.raises(ValueError):
        aid.Session("  ")


def test_async_tasks_keep_separate_sessions(traced):
    tracer, finished = traced

    async def turn(sid):
        async with aid.session(sid):
            await asyncio.sleep(0)
            with tracer.start_as_current_span(f"task-{sid}"):
                await asyncio.sleep(0)

    async def main():
        await asyncio.gather(turn("a"), turn("b"))

    asyncio.run(main())
    assert finished() == {"task-a": "a", "task-b": "b"}


def test_threads_need_copy_context(traced):
    tracer, finished = traced

    def work(name):
        with tracer.start_as_current_span(name):
            pass

    with aid.session("parent"):
        plain = threading.Thread(target=work, args=("plain-thread",))
        ctx = contextvars.copy_context()
        copied = threading.Thread(target=ctx.run, args=(work, "copied-context"))
        for t in (plain, copied):
            t.start()
            t.join()
    assert finished() == {"plain-thread": None, "copied-context": "parent"}


def test_spans_after_shutdown_are_dropped(traced):
    tracer, finished = traced
    aid.shutdown()
    with tracer.start_as_current_span("late"):
        pass
    assert finished() == {}


def test_checks_send_the_session():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"action": "Allow", "is_safe": True})

    aid.init(
        KEY, base_url=BASE, tracing=False, http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with aid.session("s-9"):
        aid.inspect_tool_call("send_email", {"to": "a@b.com"})
    assert seen[0]["session"] == {"session_id": "s-9"}


# --- a fresh process: the provider AI Defense creates and the exporter it builds ----------


def test_fresh_process_creates_global_provider_and_exports_to_ingest():
    """The real exporter, against a local server: path, key header and gzip."""
    received = []

    class Capture(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            received.append(
                {
                    "path": self.path,
                    "key": self.headers.get("X-Cisco-AI-Defense-API-Key") == KEY,
                    "encoding": self.headers.get("Content-Encoding"),
                    "bytes": len(body),
                }
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Capture)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    code = textwrap.dedent(
        f"""
        import json
        from opentelemetry import trace
        import aidefense.v2 as aid
        from aidefense.v2 import _runtime

        aid.init({KEY!r}, base_url={base!r}, service_name="mail-agent")
        provider = trace.get_tracer_provider()
        with aid.session("conv-1"), trace.get_tracer("t").start_as_current_span("invoke_agent"):
            pass
        print(json.dumps({{
            "created": _runtime._tracing.created_provider,
            "is_global": provider is _runtime._tracing.provider,
            "service": provider.resource.attributes.get("service.name"),
        }}))
        aid.shutdown()
        """
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "SPLUNK_AO_"))}
    try:
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60)
    finally:
        server.shutdown()
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got == {"created": True, "is_global": True, "service": "mail-agent"}
    assert len(received) == 1
    assert received[0]["path"] == "/api/v2/traces/agent"
    assert received[0]["key"] is True and received[0]["encoding"] == "gzip" and received[0]["bytes"] > 0


def test_fresh_process_rejects_a_non_sdk_global_provider():
    code = textwrap.dedent(
        f"""
        from opentelemetry import trace
        trace.set_tracer_provider(trace.NoOpTracerProvider())
        import aidefense.v2 as aid
        try:
            aid.init({KEY!r}, base_url="https://ingest.example.test")
        except aid.ConfigurationError as e:
            print("raised:", e)
        """
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert "raised:" in out.stdout and "NoOpTracerProvider" in out.stdout, out.stderr


def test_init_again_on_a_given_provider_after_shutdown():
    for _ in range(2):
        aid.init(KEY, base_url=BASE, tracer_provider=TracerProvider())
        aid.shutdown()
    assert _tracing._provider is None
