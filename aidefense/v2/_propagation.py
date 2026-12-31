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

"""Trace context across services.

Incoming: ``AIDefenseMiddleware`` (added by ``init(app=...)``) reads ``traceparent`` and
``baggage`` from each request, so an agent called by another service joins the
caller's trace and session.

Outgoing: ``init(propagate=...)`` adds ``traceparent`` and a ``baggage`` entry with
only the session id to requests made with httpx, requests and aiohttp. Other baggage
entries are never sent. A header the request already has is kept.
"""

from __future__ import annotations

import importlib
import threading
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import quote, urlsplit

from opentelemetry import baggage, context
from opentelemetry.baggage.propagation import W3CBaggagePropagator
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from ._tracing import CONVERSATION_ID_ATTR, current_session_id
from .errors import ConfigurationError

_INCOMING = CompositePropagator([TraceContextTextMapPropagator(), W3CBaggagePropagator()])
_TRACE = TraceContextTextMapPropagator()


# --- incoming -----------------------------------------------------------------------------


class AIDefenseMiddleware:
    """ASGI middleware: continue the caller's trace and session (``traceparent``, ``baggage``).

    ``init(app=app)`` adds it to FastAPI and Starlette apps. For other ASGI apps:
    ``app = aid.AIDefenseMiddleware(app)``.
    """

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        carrier = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        token = context.attach(_INCOMING.extract(carrier, context=context.Context()))
        try:
            return await self.app(scope, receive, send)
        finally:
            context.detach(token)


def add_middleware(app: Any) -> None:
    add = getattr(app, "add_middleware", None)
    if not callable(add):
        raise ConfigurationError(
            f"app= takes a FastAPI or Starlette app; for {type(app).__name__}, wrap it yourself: "
            "app = aid.AIDefenseMiddleware(app)"
        )
    try:
        add(AIDefenseMiddleware)
    except RuntimeError as exc:  # Starlette refuses once the app has started
        raise ConfigurationError(f"Couldn't add AIDefenseMiddleware: {exc}. Call aid.init before the app starts.") from exc


# --- outgoing -----------------------------------------------------------------------------

Hosts = Optional[Sequence[str]]  # None means every host


def _allowed(host: Optional[str], hosts: Hosts) -> bool:
    if hosts is None:
        return True
    host = (host or "").lower()
    for entry in hosts:
        entry = entry.lower()
        if entry.startswith("."):
            if host.endswith(entry) or host == entry[1:]:
                return True
        elif host == entry:
            return True
    return False


def _session() -> Optional[str]:
    sid = current_session_id() or baggage.get_baggage(CONVERSATION_ID_ATTR)
    return sid if isinstance(sid, str) and sid else None


def _updates(host: Optional[str], existing: Mapping[str, str], hosts: Hosts) -> Dict[str, str]:
    """Headers to set on a request to ``host`` that already has ``existing``."""
    if not _allowed(host, hosts):
        return {}
    present = {k.lower(): v for k, v in existing.items()}
    out: Dict[str, str] = {}
    if "traceparent" not in present:
        _TRACE.inject(out)
    sid = _session()
    if sid:
        current = present.get("baggage", "")
        names = {item.split("=", 1)[0].strip() for item in current.split(",") if item.strip()}
        if CONVERSATION_ID_ATTR not in names:
            entry = f"{CONVERSATION_ID_ATTR}={quote(sid, safe='')}"
            out["baggage"] = f"{current},{entry}" if current else entry
    return out


def _strip(headers: Any) -> None:
    """Remove the trace headers AI Defense would add. Redirects copy a request's
    headers to the next hop, which may be a host that must not get them."""
    ours: Dict[str, str] = {}
    _TRACE.inject(ours)
    for name in ("traceparent", "tracestate"):
        if ours.get(name) and headers.get(name) == ours[name]:
            del headers[name]
    sid = _session()
    current = headers.get("baggage")
    if sid and current:
        entry = f"{CONVERSATION_ID_ATTR}={quote(sid, safe='')}"
        kept = [item for item in current.split(",") if item.strip() and item.strip() != entry]
        if kept:
            headers["baggage"] = ",".join(kept)
        else:
            del headers["baggage"]


def _apply(host: Optional[str], headers: Any, hosts: Hosts) -> None:
    if _allowed(host, hosts):
        headers.update(_updates(host, headers, hosts))
    else:
        _strip(headers)


def _httpx_send(original: Callable, hosts: Hosts, is_async: bool) -> Callable:
    # Patched on _send_single_request, which runs once per hop, redirects included.
    def apply(request):
        _apply(request.url.host, request.headers, hosts)

    if is_async:
        async def async_send(self, request, *args, **kwargs):
            apply(request)
            return await original(self, request, *args, **kwargs)

        return async_send

    def send(self, request, *args, **kwargs):
        apply(request)
        return original(self, request, *args, **kwargs)

    return send


def _requests_send(original: Callable, hosts: Hosts) -> Callable:
    def send(self, request, **kwargs):
        _apply(urlsplit(request.url).hostname, request.headers, hosts)  # runs again for each redirect
        return original(self, request, **kwargs)

    return send


def _aiohttp_request(original: Callable, hosts: Hosts) -> Callable:
    async def _request(self, method, str_or_url, *args, **kwargs):
        from multidict import CIMultiDict
        from yarl import URL

        headers = CIMultiDict(self.headers or {})
        headers.update(CIMultiDict(kwargs.get("headers") or {}))
        build = getattr(self, "_build_url", None)  # resolves a relative URL against base_url
        url = build(str_or_url) if callable(build) else URL(str(str_or_url))
        updates = _updates(url.host, headers, hosts)
        if updates:
            headers.update(updates)
            kwargs["headers"] = headers
        return await original(self, method, str_or_url, *args, **kwargs)

    return _request


_lock = threading.Lock()
_installed: List[Tuple[Any, str, Any, Any]] = []


def check(propagate: Any) -> Union[bool, Hosts]:
    """The hosts to send to (None for all), or False for off. Raises on a bad value."""
    if propagate is False or propagate is None:
        return False
    if propagate is True:
        return None
    if isinstance(propagate, (str, bytes)) or not all(isinstance(h, str) and h for h in propagate):
        raise ConfigurationError("propagate= takes True or a list of host names")
    return list(propagate)


def install(propagate: Union[bool, Sequence[str]]) -> None:
    """Add trace headers to outgoing requests. ``True`` for every host, or a list of
    hosts (``".example.com"`` matches subdomains)."""
    hosts = check(propagate)
    if hosts is False:
        return
    targets: List[Tuple[str, str, str, Callable[[Callable], Callable]]] = []
    for mod in ("httpx", "httpx2"):
        targets += [(mod, "Client", "_send_single_request", lambda o: _httpx_send(o, hosts, False)),
                    (mod, "AsyncClient", "_send_single_request", lambda o: _httpx_send(o, hosts, True))]
    targets += [("requests", "Session", "send", lambda o: _requests_send(o, hosts)),
                ("aiohttp", "ClientSession", "_request", lambda o: _aiohttp_request(o, hosts))]
    with _lock:
        if _installed:
            return
        for mod_name, cls_name, method, build in targets:
            try:
                cls = getattr(importlib.import_module(mod_name), cls_name)
            except (ImportError, AttributeError):
                continue
            original = cls.__dict__.get(method)
            if original is None:
                continue
            patched = build(original)
            patched.__name__, patched.__qualname__ = original.__name__, original.__qualname__
            setattr(cls, method, patched)
            _installed.append((cls, method, original, patched))


def uninstall() -> None:
    with _lock:
        while _installed:
            cls, method, original, patched = _installed.pop()
            if cls.__dict__.get(method) is patched:
                setattr(cls, method, original)
