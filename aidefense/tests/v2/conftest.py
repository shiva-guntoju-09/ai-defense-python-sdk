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

"""Shared fixtures for the AI Defense 2.0 tests. Every test runs offline."""

import json
import sys

import pytest

if sys.version_info < (3, 11):  # the v2 extra needs Python 3.11+
    collect_ignore_glob = ["test_*.py"]
else:
    httpx = pytest.importorskip("httpx")
    pytest.importorskip("opentelemetry.sdk")

BASE = "https://example.test"
KEY = "k" * 64
CONV = "gen_ai.conversation.id"


class Inspector:
    """A fake agent inspect API. Answers every check with ``answer`` and records the requests."""

    def __init__(self, status=200, by_hook=None, **answer):
        self.status = status
        self.answer = answer or {"action": "Allow", "is_safe": True}
        self.by_hook = by_hook or {}  # hook_point -> answer, for checks that should differ
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if callable(self.status):
            return self.status(request)
        answer = self.by_hook.get(json.loads(request.content)["hook_point"], self.answer)
        return httpx.Response(self.status, json=answer, headers={"x-request-id": "req-1"})

    @property
    def bodies(self):
        return [json.loads(r.content) for r in self.requests]

    def hooks(self):
        return [b["hook_point"] for b in self.bodies]

    def sync_client(self):
        return httpx.Client(transport=httpx.MockTransport(self))

    def async_client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


@pytest.fixture(autouse=True)
def _shutdown_after_each_test():
    yield
    import aidefense.v2 as aid

    aid.shutdown()


@pytest.fixture
def inspector():
    return Inspector()


@pytest.fixture
def spans(monkeypatch):
    """init on a test provider, with the OTLP exporter swapped for an in-memory one.

    Yields (tracer, finished); ``finished()`` shuts down and returns the exported spans.
    """
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    from aidefense.v2 import _tracing

    exporter = InMemorySpanExporter()
    monkeypatch.setattr(_tracing, "_exporter", lambda base_url, api_key, timeout: exporter)
    provider = TracerProvider()

    class Spans:
        def __init__(self):
            self.provider = provider
            self.tracer = provider.get_tracer("test")
            self.exporter = exporter

        def finished(self):
            import aidefense.v2 as aid

            aid.shutdown()
            return list(exporter.get_finished_spans())

        def by_name(self):
            return {s.name: s for s in self.finished()}

    return Spans()
