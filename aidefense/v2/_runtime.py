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

"""Module-level API: ``init`` once per process, then module functions run on a default instance."""

from __future__ import annotations

import atexit
import logging
import threading
from typing import Any, Dict, Optional, Sequence, Union

from . import _decorators, _instrument, _mcp, _propagation
from ._tracing import Session, Tracing, setup_tracing
from .client import AIDefense
from .errors import ConfigurationError, NotInitializedError

logger = logging.getLogger("aidefense.v2")

_lock = threading.Lock()
_default: Optional[AIDefense] = None
_tracing: Optional[Tracing] = None
_instrumented: Optional[_instrument.Instrumented] = None
_atexit_registered = False


def init(
    api_key: Optional[str] = None,
    *,
    region: Optional[str] = None,
    base_url: Optional[str] = None,
    service_name: Optional[str] = None,
    tracing: bool = True,
    inspect: bool = True,
    raise_on_block: bool = True,
    check_models: bool = False,
    strict: bool = False,
    capture_content: bool = True,
    fail_open: bool = False,
    timeout: float = 10.0,
    resource_attributes: Optional[Dict[str, str]] = None,
    tracer_provider: Optional[Any] = None,
    instrument: Optional[Sequence[str]] = None,
    app: Any = None,
    propagate: Union[bool, Sequence[str]] = False,
    http_client: Any = None,
    async_http_client: Any = None,
) -> AIDefense:
    """Set up AI Defense for this process. Call it once, when the app starts.

    Args:
        api_key: The agent API key. Defaults to ``AI_DEFENSE_AGENT_API_KEY``.
        region: Defaults to ``AI_DEFENSE_REGION``, then ``us-west-2``.
        base_url: Overrides the region's endpoint. Defaults to ``AI_DEFENSE_BASE_URL``.
        service_name: ``service.name`` on your spans, when AI Defense creates the
            tracer provider. Defaults to ``OTEL_SERVICE_NAME``.
        tracing: Send traces. ``False`` for checks only.
        inspect: Run checks. ``False`` for traces only.
        raise_on_block: Raise ``BlockedError`` when a check blocks.
        check_models: Check supported model clients inside ``@aid.agent`` automatically.
            Off until AI Defense supports model steps.
        strict: Raise when a model request inside an agent isn't checked.
        capture_content: Include prompts, replies and tool arguments in spans.
        fail_open: Allow steps when AI Defense is unavailable (503 or network error).
        timeout: Seconds per check and per trace export.
        resource_attributes: More resource attributes for a provider AI Defense creates.
        tracer_provider: Add AI Defense to this SDK ``TracerProvider`` instead of the global one.
        instrument: Model libraries to trace with OpenTelemetry instrumentation:
            ``openai``, ``google_genai``, ``bedrock``, ``anthropic``, ``langchain``.
            ``None`` turns on every one whose instrumentation package is installed,
            ``[]`` none. Libraries you instrumented yourself are left alone.
        app: A FastAPI or Starlette app. Requests to it continue the caller's trace
            and session (``traceparent`` and ``baggage``).
        propagate: Send the trace and session on: ``True`` adds ``traceparent`` and a
            ``baggage`` entry with only the session id to every request made with
            httpx, requests or aiohttp; a list of hosts limits it to those
            (``".example.com"`` matches subdomains). Off by default.
        http_client: An ``httpx.Client`` for sync checks (proxies, custom TLS).
        async_http_client: An ``httpx.AsyncClient`` for async checks. A given client
            is never bypassed: give one for each kind of check you run.

    Returns:
        The default instance the module functions use.

    Raises:
        ConfigurationError: ``init`` was already called, a setting is invalid, the
            global tracer provider isn't an SDK provider, or splunk-ao is missing
            or unsupported.
    """
    global _default, _tracing, _instrumented, _atexit_registered
    if not (tracing or inspect):
        raise ConfigurationError("tracing and inspect are both off; turn at least one on")
    _propagation.check(propagate)  # before anything is set up
    if (app is not None or propagate) and not tracing:
        raise ConfigurationError("app= and propagate= need tracing")
    if instrument and not tracing:
        raise ConfigurationError("instrument= needs tracing; it has nothing to do with tracing=False")
    with _lock:
        if _default is not None:
            raise ConfigurationError("aidefense.v2.init() was already called; call shutdown() first to start over")
        client = AIDefense(
            api_key,
            region=region,
            base_url=base_url,
            inspect=inspect,
            raise_on_block=raise_on_block,
            check_models=check_models,
            strict=strict,
            capture_content=capture_content,
            fail_open=fail_open,
            timeout=timeout,
            http_client=http_client,
            async_http_client=async_http_client,
        )
        tracing_handle, instrumented = None, None
        if tracing:
            try:
                tracing_handle = setup_tracing(
                    client.base_url,
                    client._connection.api_key,
                    timeout=timeout,
                    service_name=service_name,
                    resource_attributes=resource_attributes,
                    tracer_provider=tracer_provider,
                )
                instrumented = _instrument.instrument(instrument, tracing_handle.provider, capture_content)
            except BaseException:
                if tracing_handle is not None:
                    tracing_handle.shutdown()
                client.close()
                raise
        if app is not None:
            try:
                _propagation.add_middleware(app)
            except BaseException:
                if tracing_handle is not None:
                    instrumented.undo()
                    tracing_handle.shutdown()
                client.close()
                raise
        _default, _tracing, _instrumented = client, tracing_handle, instrumented
        _mcp.install()
        _propagation.install(propagate)
        if not _atexit_registered:
            atexit.register(_shutdown_at_exit)
            _atexit_registered = True
        return client


def shutdown() -> None:
    """Send spans still in the queue and release connections. ``init`` can be called again afterwards."""
    global _default, _tracing, _instrumented
    with _lock:
        client, tracing_handle, instrumented = _default, _tracing, _instrumented
        _default, _tracing, _instrumented = None, None, None
    from . import _hooks

    _hooks.uninstall()  # before the instrumentation, which sits under the patches
    _mcp.uninstall()
    _propagation.uninstall()
    if instrumented is not None:
        instrumented.undo()
    if tracing_handle is not None:
        tracing_handle.flush()
        tracing_handle.shutdown()
    if client is not None:
        client.close()


def _shutdown_at_exit() -> None:
    try:
        shutdown()
    except Exception:  # pragma: no cover - never fail interpreter exit
        logger.exception("AI Defense shutdown at exit failed")


def default() -> AIDefense:
    """The default instance, or NotInitializedError before ``init``."""
    client = _default
    if client is None:
        raise NotInitializedError("Call aidefense.v2.init() first.")
    return client


def session(session_id: Optional[str] = None) -> Session:
    """Open a session for one conversation: ``with aid.session(conversation_id): ...``.

    Every span started inside it carries the id as ``gen_ai.conversation.id``, and
    checks made inside it send it too. Without an id, a new UUID is used. The id is
    used as is, so don't pass one that is itself sensitive.
    """
    return default().session(session_id)


# The four checks, on the default instance. See AIDefense for the arguments.


def inspect_model_input(messages, history=None, tools=None, destination=None, **kw):
    """Check the messages about to be sent to the model."""
    return default().inspect_model_input(messages, history, tools, destination, **kw)


def inspect_model_output(response_or_message, history=None, destination=None, **kw):
    """Check the model's reply, including the tool calls it asked for."""
    return default().inspect_model_output(response_or_message, history, destination, **kw)


def inspect_tool_call(name, arguments=None, call_id=None, destination=None, **kw):
    """Check a tool call before the tool runs."""
    return default().inspect_tool_call(name, arguments, call_id, destination, **kw)


def inspect_tool_result(name, result, call_id=None, destination=None, **kw):
    """Check what a tool returned, before the model sees it."""
    return default().inspect_tool_result(name, result, call_id, destination, **kw)


async def ainspect_model_input(messages, history=None, tools=None, destination=None, **kw):
    return await default().ainspect_model_input(messages, history, tools, destination, **kw)


async def ainspect_model_output(response_or_message, history=None, destination=None, **kw):
    return await default().ainspect_model_output(response_or_message, history, destination, **kw)


async def ainspect_tool_call(name, arguments=None, call_id=None, destination=None, **kw):
    return await default().ainspect_tool_call(name, arguments, call_id, destination, **kw)


async def ainspect_tool_result(name, result, call_id=None, destination=None, **kw):
    return await default().ainspect_tool_result(name, result, call_id, destination, **kw)


# Decorators. They can be applied at import time; the default instance is looked up
# when the decorated function runs.


def agent(name=None, *, check_models: Optional[bool] = None):
    """Trace a function as one agent run: ``@aid.agent("mail-agent")``.

    Each call is one turn and one trace: an ``invoke_agent <name>`` span, in the session
    the app opened, else the caller's session, else a new one. With model checks on,
    supported model clients called inside it are checked; MCP calls inside it are
    checked and traced. ``check_models`` overrides the ``init`` setting for this agent.
    Works on ``def`` and ``async def``.
    """
    return _decorators.agent(default, name, check_models=check_models)


def tool(name=None, *, destination: Optional[Dict[str, Any]] = None):
    """Check and trace a tool: ``@aid.tool``.

    Checks the call before the tool runs and the result before it is returned (a
    redacted result is returned in place of the original), and records an
    ``execute_tool <name>`` span. A block raises ``BlockedError``. ``destination`` tells
    the policy where the tool goes, for example ``Destination.mcp(url, tool_name=...)``.
    """
    return _decorators.tool(default, name, destination=destination)


def model(func=None, *, messages: Optional[str] = None, destination: Optional[Dict[str, Any]] = None):
    """Check a function that calls a model: ``@aid.model``.

    Checks the messages it receives (the first argument, or the one named by
    ``messages=``) and the reply it returns. On a redact, the function gets the
    redacted messages and the caller gets the redacted reply. A block raises
    ``BlockedError``. Model calls inside it aren't checked a second time.
    """
    return _decorators.model(default, func, messages=messages, destination=destination)


def wrap_mcp(session: Any, server_url: str, *, server_name: Optional[str] = None) -> Any:
    """Check and trace an MCP session's calls anywhere: ``mail = aid.wrap_mcp(session, server_url=URL)``.

    Use it for sessions whose URL AI Defense can't find (stdio, SSE, in-memory), or to
    check calls made outside ``@aid.agent``. Tool calls, resource reads and prompts are
    checked; everything else passes through to the session.
    """
    from ._mcp import WrappedMCP

    return WrappedMCP(default, session, server_url, server_name)


def record_model_call(input, response=None, *, output=None, model=None, provider=None, input_tokens=None,
                      output_tokens=None, finish_reason=None) -> None:
    """Write a model span for a provider AI Defense doesn't instrument.

    Reads the output, model and token counts from OpenAI, Anthropic, Gemini and
    Bedrock responses; pass them yourself for other providers. It records, it doesn't
    check.
    """
    _decorators.record_model_call(
        default(), input, response, output=output, model=model, provider=provider, input_tokens=input_tokens,
        output_tokens=output_tokens, finish_reason=finish_reason,
    )
