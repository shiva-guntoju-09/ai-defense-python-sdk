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

"""MCP calls: checked and traced inside ``@aid.agent``, or anywhere through ``aid.wrap_mcp``.

``init`` patches ``mcp.client.session.ClientSession`` (``call_tool``, ``read_resource``,
``get_prompt``). Inside an agent each call gets an ``execute_tool`` span, a check before
it is sent and a check of its result, and carries the trace context in ``_meta``.

The policy needs the server's URL. It is taken from the streamable HTTP transport the
session was opened on (the transport made just before the session, in the same task).
When there is no URL (stdio, SSE, in-memory) or it isn't clear which one, wrap the
session with ``aid.wrap_mcp(session, server_url=...)``.
"""

from __future__ import annotations

import base64
import contextvars
import importlib
import json
import threading
import weakref
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from ._checks import Destination
from ._decorators import OP, _jsonable, _text
from ._propagation import _updates as trace_headers_for
from ._scope import current_agent, handling_tools, tools_handled
from ._tracing import get_tracer
from .errors import BlockedError, UnsupportedError

_AMBIGUOUS = "<ambiguous>"

# The transport made most recently in this task and not yet given to a session: its URL
# and a weak reference to it. A transport whose connection failed is gone, so its URL
# isn't handed to a later session.
_pending_url: contextvars.ContextVar[Optional[Tuple[str, Any]]] = contextvars.ContextVar(
    "aidefense_v2_mcp_url", default=None)
_session_urls: "weakref.WeakKeyDictionary[Any, str]" = weakref.WeakKeyDictionary()


def _no_url_error(what: str) -> UnsupportedError:
    return UnsupportedError(
        f"Can't check MCP {what}: the server URL isn't known (it is found only for streamable HTTP "
        "sessions, one transport at a time). Wrap the session: aid.wrap_mcp(session, server_url=...)."
    )


# --- reading and redacting results -------------------------------------------------------


def _texts(items: List[Any]) -> List[str]:
    return [i.text for i in items if isinstance(getattr(i, "text", None), str)]


def _tool_result_text(result: Any) -> str:
    # Structured content is checked too: it reaches the caller next to the text.
    texts = _texts(getattr(result, "content", None) or [])
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        texts.append(json.dumps(_jsonable(structured)))
    return "\n".join(texts)


def _blob_text(item: Any) -> Optional[str]:
    """The text of a resource blob that holds text (text, JSON, XML), else None."""
    blob = getattr(item, "blob", None)
    if not isinstance(blob, str):
        return None
    try:
        return base64.b64decode(blob, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None  # binary content, such as an image


def _resource_text(result: Any) -> str:
    items = getattr(result, "contents", None) or []
    return "\n".join(_texts(items) + [t for t in (_blob_text(i) for i in items) if t is not None])


def _prompt_text(result: Any) -> str:
    return "\n".join(_texts([getattr(m, "content", None) for m in getattr(result, "messages", None) or []]))


def _replace_first_text(items: List[Any], text: str, get=lambda i: i, put=None) -> List[Any]:
    """``items`` with the first text item's text set to ``text`` and other text items dropped."""
    put = put or (lambda item, new: new)
    out, done = [], False
    for item in items:
        inner = get(item)
        if isinstance(getattr(inner, "text", None), str):
            if done:
                continue
            item = put(item, inner.model_copy(update={"text": text}))
            done = True
        out.append(item)
    return out if done else None


def _redact_tool_result(result: Any, text: str) -> Any:
    from mcp import types

    content = list(getattr(result, "content", None) or [])
    new = _replace_first_text(content, text)
    if new is None:
        new = [types.TextContent(type="text", text=text)] + content
    # Structured content can't be redacted in place, so it is dropped.
    return result.model_copy(update={"content": new, "structured_content": None})


def _redact_resource(result: Any, text: str) -> Any:
    new = _replace_first_text(list(result.contents), text)
    if new is None:
        raise ValueError("no text to redact")
    return result.model_copy(update={"contents": new})


def _redact_prompt(result: Any, text: str) -> Any:
    new = _replace_first_text(list(result.messages), text, get=lambda m: m.content,
                              put=lambda m, c: m.model_copy(update={"content": c}))
    if new is None:
        raise ValueError("no text to redact")
    return result.model_copy(update={"messages": new})


# --- one checked step --------------------------------------------------------------------


def _redacted_arguments(arguments: Dict[str, Any], checked: Any) -> Dict[str, Any]:
    if not checked.redacted:
        return arguments
    try:
        changes = json.loads(checked.redacted_content)
    except (TypeError, ValueError):
        changes = None
    if not isinstance(changes, dict) or not set(changes) <= set(arguments):
        raise BlockedError(checked)  # can't apply it safely: fail closed
    return {**arguments, **changes}


async def _step(core: Any, url: Optional[str], server_name: Optional[str], name: str, arguments: Dict[str, Any],
                send: Callable[[Dict[str, Any], Dict[str, Any]], Awaitable[Any]],
                read: Callable[[Any], str], redact: Callable[[Any, str], Any]) -> Any:
    destination = Destination.mcp(url, tool_name=name, server_name=server_name) if url else None
    capture = core.options.capture_content
    args = _jsonable(arguments)
    attrs = {OP: "execute_tool", "gen_ai.tool.name": name, "gen_ai.tool.type": "extension"}
    if capture:
        attrs["gen_ai.tool.call.arguments"] = _text(args)
    with get_tracer().start_as_current_span(f"execute_tool {name}", attributes=attrs) as span:
        checked = await core._arun(core._tool_call(name, args, None, None, destination, None, None), True)
        arguments = _redacted_arguments(arguments, checked)
        # traceparent, and baggage with only the session id: other baggage entries stay here.
        carrier: Dict[str, Any] = trace_headers_for(None, {}, None)
        with handling_tools():
            result = await send(arguments, carrier)
        text = read(result)
        checked = await core._arun(core._tool_result(name, text, None, None, destination, None, None), True)
        if checked.redacted:
            try:
                result = redact(result, checked.redacted_content)
            except ValueError:
                raise BlockedError(checked) from None
            text = checked.redacted_content
        if capture:
            span.set_attribute("gen_ai.tool.call.result", text)
        return result


def _with_meta(kwargs: Dict[str, Any], carrier: Dict[str, Any]) -> Dict[str, Any]:
    if not carrier:
        return kwargs
    return {**kwargs, "meta": {**(kwargs.get("meta") or {}), **carrier}}


# The three session calls: how each names its step, sends, reads and redacts.

def _call_tool_step(name, arguments=None, *args, **kwargs) -> Tuple[str, Dict[str, Any], Callable, Callable, Callable]:
    def send(target_call, new_args, carrier):
        return target_call(name, new_args, *args, **_with_meta(kwargs, carrier))

    return name, dict(arguments or {}), send, _tool_result_text, _redact_tool_result


def _read_resource_step(uri, *args, **kwargs):
    def send(target_call, new_args, carrier):
        return target_call(new_args["uri"], *args, **_with_meta(kwargs, carrier))

    return "read_resource", {"uri": str(uri)}, send, _resource_text, _redact_resource


def _get_prompt_step(name, arguments=None, *args, **kwargs):
    def send(target_call, new_args, carrier):
        return target_call(new_args["name"], new_args.get("arguments"), *args, **_with_meta(kwargs, carrier))

    return "get_prompt", {"name": name, "arguments": dict(arguments or {})}, send, _prompt_text, _redact_prompt


_STEPS = {"call_tool": _call_tool_step, "read_resource": _read_resource_step, "get_prompt": _get_prompt_step}


async def _run(core, url, server_name, method, target_call, args, kwargs):
    step_name, arguments, send, read, redact = _STEPS[method](*args, **kwargs)
    return await _step(core, url, server_name, step_name, arguments,
                       lambda new_args, carrier: send(target_call, new_args, carrier), read, redact)


# --- automatic: patched ClientSession -----------------------------------------------------


def _session_method(method: str, original: Callable) -> Callable:
    async def patched(self, *args, **kwargs):
        scope = current_agent()
        if scope is None or tools_handled():
            return await original(self, *args, **kwargs)
        url = _session_urls.get(self)
        if url == _AMBIGUOUS:
            url = None
        if url is None and scope.core.options.inspect:
            raise _no_url_error(method)
        return await _run(scope.core, url, None, method, lambda *a, **k: original(self, *a, **k), args, kwargs)

    return patched


def _transport_init(original: Callable) -> Callable:
    def __init__(self, url, *args, **kwargs):
        original(self, url, *args, **kwargs)
        _pending_url.set((_AMBIGUOUS if _live(_pending_url.get()) else str(url), weakref.ref(self)))

    return __init__


def _live(pending: Optional[Tuple[str, Any]]) -> bool:
    return pending is not None and pending[1]() is not None


def _session_init(original: Callable) -> Callable:
    def __init__(self, *args, **kwargs):
        pending = _pending_url.get()
        if pending is not None:
            _pending_url.set(None)
        original(self, *args, **kwargs)
        if _live(pending):
            _session_urls[self] = pending[0]

    return __init__


_lock = threading.Lock()
_installed: List[Tuple[Any, str, Any, Any]] = []


def install() -> None:
    """Patch the MCP client, if it is installed. Safe to call again."""
    with _lock:
        if _installed:
            return
        try:
            session_mod = importlib.import_module("mcp.client.session")
        except ImportError:
            return
        targets = [(session_mod.ClientSession, m, lambda o, m=m: _session_method(m, o)) for m in _STEPS]
        targets.append((session_mod.ClientSession, "__init__", _session_init))
        try:
            http_mod = importlib.import_module("mcp.client.streamable_http")
            targets.append((http_mod.StreamableHTTPTransport, "__init__", _transport_init))
        except (ImportError, AttributeError):
            pass
        for cls, name, build in targets:
            original = cls.__dict__.get(name)
            if original is None:
                continue
            patched = build(original)
            patched.__name__, patched.__qualname__ = original.__name__, original.__qualname__
            patched.__doc__ = original.__doc__
            setattr(cls, name, patched)
            _installed.append((cls, name, original, patched))


def uninstall() -> None:
    with _lock:
        while _installed:
            cls, name, original, patched = _installed.pop()
            if cls.__dict__.get(name) is patched:  # keep a wrapper added on top of ours
                setattr(cls, name, original)


# --- explicit: wrap_mcp -------------------------------------------------------------------


class WrappedMCP:
    """An MCP session (or ``mcp.client.Client``) whose tool calls, resource reads and
    prompts are checked and traced. Everything else passes through."""

    def __init__(self, resolve: Callable[[], Any], target: Any, server_url: str, server_name: Optional[str]):
        if not server_url:
            raise ValueError("wrap_mcp needs the server_url the policy knows the server by")
        self._resolve, self._target = resolve, target
        self._url, self._server_name = server_url, server_name

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target, name)

    async def _call(self, method: str, args: tuple, kwargs: dict) -> Any:
        target_call = getattr(self._target, method)
        if tools_handled():  # inside @aid.tool, which checks the call itself
            return await target_call(*args, **kwargs)
        return await _run(self._resolve(), self._url, self._server_name, method, target_call, args, kwargs)

    async def call_tool(self, *args, **kwargs):
        return await self._call("call_tool", args, kwargs)

    async def read_resource(self, *args, **kwargs):
        return await self._call("read_resource", args, kwargs)

    async def get_prompt(self, *args, **kwargs):
        return await self._call("get_prompt", args, kwargs)
