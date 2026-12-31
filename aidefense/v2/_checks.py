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

"""Agent inspect: ``POST /api/v2/inspect/agent``, one call per agent step.

Each check covers a model input or output, or a tool call or result, and returns
an :class:`InspectResult`. The current trace context and session id go with every
check, so AI Defense places its check span next to the step in the same trace.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import uuid
import weakref
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Union

import httpx

from ._providers import Message, reply_message
from ._tracing import (
    API_KEY_HEADER,
    current_session_id,
    current_trace_id,
    trace_headers,
)
from .errors import (
    APIError,
    BlockedError,
    ConfigurationError,
    ServiceUnavailableError,
    error_for_status,
)

INSPECT_PATH = "/api/v2/inspect/agent"

logger = logging.getLogger("aidefense.v2")


class Action(str, enum.Enum):
    """What AI Defense decided for a step."""

    ALLOW = "Allow"
    BLOCK = "Block"
    REDACT = "Redact"


class Destination:
    """Where a step is going. The policy uses it to pick the rules for the agent."""

    @staticmethod
    def mcp(server_url: str, tool_name: Optional[str] = None, server_name: Optional[str] = None) -> Dict[str, Any]:
        mcp: Dict[str, Any] = {"server_url": server_url}
        if tool_name:
            mcp["tool_name"] = tool_name
        if server_name:
            mcp["server_name"] = server_name
        return {"kind": "mcp", "mcp": mcp}

    @staticmethod
    def llm(provider: str, model: str) -> Dict[str, Any]:
        return {"kind": "llm", "llm": {"provider": provider, "model": model}}

    @staticmethod
    def http(host: str) -> Dict[str, Any]:
        return {"kind": "http", "http": {"host": host}}


@dataclass(frozen=True)
class InspectResult:
    """The result of one check.

    Only Allow lets the step run unchanged. Redact means use ``redacted_content``
    instead of the original. Any other action, including one this SDK doesn't
    know, or Redact without redacted text, counts as blocked.
    """

    action: Action
    is_safe: bool
    step_id: str = ""
    classifications: List[str] = field(default_factory=list)
    rules: List[Dict[str, Any]] = field(default_factory=list)
    redacted_content: Optional[str] = None
    detected_spans: List[Dict[str, Any]] = field(default_factory=list)
    policy: Dict[str, Any] = field(default_factory=dict)
    degraded: bool = False
    """AI Defense was unavailable and ``fail_open`` let the step through."""
    skipped: bool = False
    """Checks are off (``inspect=False``), so nothing was sent."""
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def redacted(self) -> bool:
        return self.action is Action.REDACT and self.redacted_content is not None

    @property
    def blocked(self) -> bool:
        return not (self.action is Action.ALLOW or self.redacted)

    def raise_if_blocked(self) -> "InspectResult":
        """Raise :class:`BlockedError` if the step must not run; otherwise return self."""
        if self.blocked:
            raise BlockedError(self)
        return self

    def apply(self, content: Any) -> Any:
        """What to pass on: the redacted text if policy redacted it, else ``content``.
        Raises :class:`BlockedError` if the step is blocked."""
        self.raise_if_blocked()
        return self.redacted_content if self.redacted else content

    def __str__(self) -> str:
        label = self.action.value
        matched = ", ".join(
            f"{r.get('rule_name')} ({r['classification']})" if r.get("classification") else str(r.get("rule_name"))
            for r in self.rules
            if r.get("rule_name")
        )
        return f"{label}: {matched}" if matched else label

    @classmethod
    def from_response(cls, body: Dict[str, Any]) -> "InspectResult":
        raw_action = body.get("action")
        action = Action(raw_action) if raw_action in ("Allow", "Redact") else Action.BLOCK
        return cls(
            action=action,
            is_safe=bool(body.get("is_safe", False)),
            step_id=body.get("step_id") or "",
            classifications=list(body.get("classifications") or []),
            rules=list(body.get("rules") or []),
            redacted_content=body.get("redacted_content"),
            detected_spans=list(body.get("detected_spans") or []),
            policy=dict(body.get("policy") or {}),
            raw=body,
        )

    @classmethod
    def allowed_unavailable(cls, step_id: str) -> "InspectResult":
        return cls(action=Action.ALLOW, is_safe=True, step_id=step_id, degraded=True)

    @classmethod
    def not_checked(cls, step_id: str) -> "InspectResult":
        return cls(action=Action.ALLOW, is_safe=True, step_id=step_id, skipped=True)


# --- requests ---------------------------------------------------------------------------


def _as_messages(messages: Union[str, Message, Sequence[Union[str, Message]]]) -> List[Message]:
    if isinstance(messages, (str, dict)):
        messages = [messages]
    return [{"role": "user", "content": m} if isinstance(m, str) else dict(m) for m in messages]


def _request(hook_point: str, step: Dict[str, Any], *, history=None, tools=None, destination=None,
             user=None) -> Dict[str, Any]:
    body: Dict[str, Any] = {"hook_point": hook_point, "step": step}
    if history:
        body["history"] = _as_messages(history)
    if tools:
        body["tools"] = list(tools)
    if destination:
        body["destination"] = destination
    if user:
        body["user"] = user
    session: Dict[str, str] = {}
    sid, tid = current_session_id(), current_trace_id()
    if sid:
        session["session_id"] = sid
    if tid:
        session["trace_id"] = tid
    if session:
        body["session"] = session
    return body


def _step_id(step_id: Optional[str]) -> str:
    return step_id or uuid.uuid4().hex[:16]


def model_input_request(messages, *, step_id=None, **kw) -> Dict[str, Any]:
    step = {"id": _step_id(step_id), "type": "model_input", "messages": _as_messages(messages)}
    return _request("pre_model", step, **kw)


def model_output_request(reply, *, step_id=None, **kw) -> Dict[str, Any]:
    step = {"id": _step_id(step_id), "type": "model_output", "message": reply_message(reply)}
    return _request("post_model", step, **kw)


def tool_call_request(name, arguments, *, call_id=None, step_id=None, **kw) -> Dict[str, Any]:
    tool: Dict[str, Any] = {"name": name}
    if call_id:
        tool["call_id"] = call_id
    if arguments is not None:
        tool["arguments"] = arguments
    return _request("pre_tool", {"id": _step_id(step_id), "type": "tool_call", "tool": tool}, **kw)


def tool_result_request(name, result, *, call_id=None, step_id=None, **kw) -> Dict[str, Any]:
    tool: Dict[str, Any] = {"name": name, "result": result}
    if call_id:
        tool["call_id"] = call_id
    return _request("post_tool", {"id": _step_id(step_id), "type": "tool_result", "tool": tool}, **kw)


# --- sending ----------------------------------------------------------------------------


class Transport:
    """Sends checks with a sync client, and with an async client per event loop."""

    def __init__(self, base_url: str, api_key: str, *, fail_open: bool, timeout: float, http_client=None,
                 async_http_client=None):
        self._url = base_url.rstrip("/") + INSPECT_PATH
        self._api_key = api_key
        self._fail_open = fail_open
        self._timeout = timeout
        if isinstance(http_client, httpx.AsyncClient):  # accepted in http_client too
            if async_http_client is not None:
                raise ConfigurationError("http_client is an httpx.AsyncClient; pass it as async_http_client")
            http_client, async_http_client = None, http_client
        if http_client is not None and not isinstance(http_client, httpx.Client):
            raise ConfigurationError("http_client must be an httpx.Client")
        if async_http_client is not None and not isinstance(async_http_client, httpx.AsyncClient):
            raise ConfigurationError("async_http_client must be an httpx.AsyncClient")
        # A given client carries the app's proxy and TLS settings, so a check never
        # goes around it with a client of our own.
        self._given_sync: Optional[httpx.Client] = http_client
        self._given_async: Optional[httpx.AsyncClient] = async_http_client
        self._sync: Optional[httpx.Client] = http_client
        self._owns_sync = False
        # httpx.AsyncClient connections belong to the event loop that opened them,
        # so there is one client per loop (asyncio.run makes a new loop each time).
        self._async: Optional[httpx.AsyncClient] = None
        self._async_loop: Optional[weakref.ReferenceType] = None

    def _headers(self) -> Dict[str, str]:
        headers = {API_KEY_HEADER: self._api_key, "Content-Type": "application/json", "Accept": "application/json"}
        headers.update(trace_headers())
        return headers

    def _sync_client(self) -> httpx.Client:
        if self._sync is None and self._given_async is not None:
            raise ConfigurationError(
                "Only async_http_client was given, so sync checks have no client to use. Pass http_client too."
            )
        if self._sync is None:
            self._sync = httpx.Client(timeout=self._timeout)
            self._owns_sync = True
        return self._sync

    def _async_client(self) -> httpx.AsyncClient:
        if self._given_async is not None:
            return self._given_async
        if self._given_sync is not None:
            raise ConfigurationError(
                "Only http_client was given, so async checks have no client to use. Pass async_http_client too."
            )
        loop = asyncio.get_running_loop()
        if self._async is None or self._async_loop is None or self._async_loop() is not loop:
            # A client from an earlier loop can't be closed anymore; leave it to the GC.
            self._async = httpx.AsyncClient(timeout=self._timeout)
            self._async_loop = weakref.ref(loop)
        return self._async

    def _result(self, body: Dict[str, Any], response: httpx.Response) -> InspectResult:
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code == 200:
            if isinstance(data, dict):
                return InspectResult.from_response(data)
            raise APIError(
                200, f"AI Defense sent a response that isn't a JSON object: {response.text[:200]!r}",
                response.headers.get("x-request-id"),
            )
        message = data.get("message") if isinstance(data, dict) else None
        message = message or response.reason_phrase or response.text[:200]
        err = error_for_status(response.status_code, message, response.headers.get("x-request-id"))
        if isinstance(err, ServiceUnavailableError):
            return self._unavailable(body, err)
        raise err

    def _unavailable(self, body: Dict[str, Any], err: ServiceUnavailableError) -> InspectResult:
        step_id = body["step"]["id"]
        if self._fail_open:
            logger.warning("AI Defense unavailable, allowing step %s (fail_open=True): %s", step_id, err)
            return InspectResult.allowed_unavailable(step_id)
        raise err

    def send(self, body: Dict[str, Any]) -> InspectResult:
        try:
            response = self._sync_client().post(self._url, json=body, headers=self._headers(), timeout=self._timeout)
        except httpx.TransportError as exc:
            return self._unavailable(body, ServiceUnavailableError(503, f"{type(exc).__name__}: {exc}"))
        return self._result(body, response)

    async def asend(self, body: Dict[str, Any]) -> InspectResult:
        try:
            response = await self._async_client().post(self._url, json=body, headers=self._headers(), timeout=self._timeout)
        except httpx.TransportError as exc:
            return self._unavailable(body, ServiceUnavailableError(503, f"{type(exc).__name__}: {exc}"))
        return self._result(body, response)

    def close(self) -> None:
        if self._owns_sync and self._sync is not None:
            self._sync.close()
            self._sync = None
        # An async client can only be closed on its loop (see aclose); otherwise the GC takes it.
        self._async = None

    async def aclose(self) -> None:
        client, self._async = self._async, None
        if client is not None and self._async_loop is not None and self._async_loop() is asyncio.get_running_loop():
            await client.aclose()
        self.close()
