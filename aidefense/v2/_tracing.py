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

"""OpenTelemetry wiring and sessions.

Spans go to AI Defense, which forwards them to Splunk AO. Export runs through
splunk_ao's span processor, which also writes the session id on every span as
``gen_ai.conversation.id``. The agent API key is passed to our exporter directly:
nothing is read from or written to ``OTEL_*`` or ``SPLUNK_AO_*`` environment
variables, so the app's own OpenTelemetry settings are left alone.
"""

from __future__ import annotations

import contextvars
import logging
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from opentelemetry import propagate, trace
from opentelemetry.context import Context
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor, TracerProvider

from .errors import ConfigurationError

TRACES_PATH = "/api/v2/traces/agent"
API_KEY_HEADER = "X-Cisco-AI-Defense-API-Key"
CONVERSATION_ID_ATTR = "gen_ai.conversation.id"

logger = logging.getLogger("aidefense.v2")

# The SDK's own record of the open session. inspect calls read it, and it lets a
# nested session put the outer one back on exit.
_session_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("aidefense_v2_session_id", default=None)

# Set once tracing is on: mirrors the session into splunk_ao's session context,
# which its span processor reads when a span starts.
_splunk_set_session: Optional[Callable[[Optional[str]], None]] = None

# The provider AI Defense exports through, once ``init`` has set up tracing. The
# SDK's own spans use it, so they are exported even when it isn't the global one.
_provider: Optional[TracerProvider] = None

TRACER_NAME = "aidefense.v2"


def get_tracer() -> trace.Tracer:
    """The tracer for spans the SDK writes itself (agent, tool and model spans)."""
    provider = _provider
    return provider.get_tracer(TRACER_NAME) if provider is not None else trace.get_tracer(TRACER_NAME)


def current_session_id() -> Optional[str]:
    """The id of the session open in this context, if any."""
    return _session_id.get()


def _set_session(session_id: Optional[str]) -> None:
    _session_id.set(session_id)
    if _splunk_set_session is not None:
        # None puts splunk_ao back to "no local session", so a caller's session
        # from inbound baggage applies again.
        _splunk_set_session(session_id)


class Session:
    """One agent conversation. Spans started inside it, and checks made inside it,
    carry the same session id. Use it as a context manager (``with`` or ``async with``).

    Leaving a nested session puts the outer one back.
    """

    def __init__(self, session_id: Optional[str] = None):
        if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
            raise ValueError("session_id must be a non-empty string")
        self.id = session_id or str(uuid.uuid4())
        self._outer: List[Optional[str]] = []

    def __enter__(self) -> "Session":
        self._outer.append(_session_id.get())
        _set_session(self.id)
        return self

    def __exit__(self, *exc: Any) -> None:
        _set_session(self._outer.pop())

    async def __aenter__(self) -> "Session":
        return self.__enter__()

    async def __aexit__(self, *exc: Any) -> None:
        self.__exit__(*exc)

    def __repr__(self) -> str:
        return f"Session(id={self.id!r})"


class _Switch(SpanProcessor):
    """Passes spans to the export processor until AI Defense shuts down.

    A processor can't be removed from a TracerProvider, and the global provider
    can only be set once, so after ``shutdown`` this one stays attached and
    drops spans quietly.
    """

    def __init__(self, inner: SpanProcessor):
        self._inner = inner
        self._on = True

    def on_start(self, span: Span, parent_context: Optional[Context] = None) -> None:
        if self._on:
            self._inner.on_start(span, parent_context)

    def on_end(self, span: ReadableSpan) -> None:
        if self._on:
            self._inner.on_end(span)

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis) if self._on else True

    def shutdown(self) -> None:
        if self._on:
            self._on = False
            self._inner.shutdown()


class Tracing:
    """AI Defense's part of the app's tracing: one export processor on one provider."""

    def __init__(self, provider: TracerProvider, processor: _Switch, created_provider: bool):
        self.provider = provider
        self._processor = processor
        self.created_provider = created_provider

    def flush(self, timeout_millis: int = 30000) -> bool:
        return self._processor.force_flush(timeout_millis)

    def shutdown(self) -> None:
        global _provider
        self._processor.shutdown()
        if _provider is self.provider:
            _provider = None


def _exporter(base_url: str, api_key: str, timeout: float):
    from opentelemetry.exporter.otlp.proto.http import Compression
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    return OTLPSpanExporter(
        endpoint=base_url.rstrip("/") + TRACES_PATH,
        headers={API_KEY_HEADER: api_key},
        compression=Compression.Gzip,
        timeout=timeout,
    )


def _choose_provider(
    tracer_provider: Optional[Any], service_name: Optional[str], resource_attributes: Optional[Dict[str, str]]
) -> Tuple[TracerProvider, bool]:
    """The provider to add to, and whether we created it."""
    if tracer_provider is not None:
        if not isinstance(tracer_provider, TracerProvider):
            raise ConfigurationError("tracer_provider must be an opentelemetry.sdk.trace.TracerProvider")
        return tracer_provider, False
    current = trace.get_tracer_provider()
    if isinstance(current, TracerProvider):
        return current, False
    if not isinstance(current, trace.ProxyTracerProvider):
        raise ConfigurationError(
            f"The global tracer provider is a {type(current).__name__}, not an OpenTelemetry SDK TracerProvider, "
            "so AI Defense can't add its exporter to it. Pass tracer_provider=, or use tracing=False."
        )
    from opentelemetry.sdk.resources import Resource

    attrs: Dict[str, str] = dict(resource_attributes or {})
    if service_name:
        attrs["service.name"] = service_name
    provider = TracerProvider(resource=Resource.create(attrs))
    trace.set_tracer_provider(provider)
    return provider, True


def setup_tracing(
    base_url: str,
    api_key: str,
    *,
    timeout: float,
    service_name: Optional[str] = None,
    resource_attributes: Optional[Dict[str, str]] = None,
    tracer_provider: Optional[Any] = None,
) -> Tracing:
    """Send this process's spans to AI Defense.

    Adds to ``tracer_provider`` if given, else to the app's global SDK provider if it
    set one (its other exporters keep working), else creates a provider and makes it
    the global one so upstream instrumentations use it. ``service_name`` and
    ``resource_attributes`` only apply to a provider created here.
    """
    global _splunk_set_session, _provider
    from . import _splunk_ao

    splunk = _splunk_ao.load()
    provider, created = _choose_provider(tracer_provider, service_name, resource_attributes)
    processor = _Switch(splunk.span_processor(_exporter=_exporter(base_url, api_key, timeout)))
    provider.add_span_processor(processor)
    _splunk_set_session = splunk.set_session_context
    _provider = provider
    # A session opened before tracing started applies to spans from now on.
    if _session_id.get() is not None:
        splunk.set_session_context(_session_id.get())
    return Tracing(provider, processor, created)


def trace_headers() -> Dict[str, str]:
    """W3C trace context of the current span (traceparent, tracestate, baggage)."""
    carrier: Dict[str, str] = {}
    propagate.inject(carrier)
    return carrier


def current_trace_id() -> Optional[str]:
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None
