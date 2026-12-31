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

"""``@agent``, ``@tool``, ``@model`` and ``record_model_call``.

Each takes a ``resolve`` callable that returns the instance to use when the
decorated function runs, so module-level decorators can be applied at import
time, before ``init``.

Decorators always raise :class:`BlockedError` on a block, whatever
``raise_on_block`` says: they can't hand back a check result in place of the
tool's or the model's.
"""

from __future__ import annotations

import functools
import inspect
import json
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, Optional, Sequence

from opentelemetry import baggage

from ._checks import _as_messages
from ._providers import reply_details, reply_message, semconv_messages, with_text
from ._scope import AgentScope, agent_scope, handling_models, handling_tools
from ._tracing import CONVERSATION_ID_ATTR, Session, current_session_id, get_tracer
from .errors import BlockedError

Resolve = Callable[[], Any]

OP = "gen_ai.operation.name"


def _jsonable(value: Any, _open: Optional[set] = None) -> Any:
    """``value`` as plain JSON data. Keys become strings, anything else JSON can't hold
    becomes its ``str()``, and a container that holds itself becomes ``"<cycle>"``."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if not isinstance(value, (dict, list, tuple, set, frozenset)):
        return str(value)
    _open = set() if _open is None else _open
    if id(value) in _open:
        return "<cycle>"
    _open.add(id(value))
    try:
        if isinstance(value, dict):
            return {k if isinstance(k, str) else str(k): _jsonable(v, _open) for k, v in value.items()}
        return [_jsonable(v, _open) for v in value]
    finally:
        _open.discard(id(value))


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(_jsonable(value))


def _is_async(func: Callable) -> bool:
    # Look through functools.wraps wrappers too, so a plain wrapper around an
    # async function still gets the async path.
    return inspect.iscoroutinefunction(func) or inspect.iscoroutinefunction(inspect.unwrap(func))


def _reject_generators(func: Callable) -> None:
    inner = inspect.unwrap(func)
    if any(inspect.isgeneratorfunction(f) or inspect.isasyncgenfunction(f) for f in (func, inner)):
        raise TypeError(f"{func.__qualname__} is a generator; AI Defense decorators support plain and async functions")


def _with_optional_args(build: Callable[..., Callable], first: Any, **options: Any):
    """Support ``@deco``, ``@deco()`` and ``@deco("name", ...)``."""
    if callable(first):
        return build(first, None, **options)
    return lambda func: build(func, first, **options)


def _call_style(func: Callable, run_sync: Callable, run_async: Callable) -> Callable:
    _reject_generators(func)
    if _is_async(func):

        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs):
            return await run_async(*args, **kwargs)

        return async_wrapper

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        return run_sync(*args, **kwargs)

    return wrapper


# --- @agent -------------------------------------------------------------------------------


def _caller_session() -> Optional[str]:
    value = baggage.get_baggage(CONVERSATION_ID_ATTR)
    return value.strip() if isinstance(value, str) and value.strip() else None


@contextmanager
def _agent_run(core: Any, name: str, check_models: Optional[bool]) -> Iterator[None]:
    # The session: the one the app opened, else the caller's (from baggage), else a new one.
    with Session(current_session_id() or _caller_session()):
        attrs = {OP: "invoke_agent", "gen_ai.agent.name": name}
        with get_tracer().start_as_current_span(f"invoke_agent {name}", attributes=attrs):
            resolved = core.options.check_models if check_models is None else check_models
            if resolved and core.options.inspect:
                from . import _hooks

                _hooks.install()
            resolved = resolved and core.options.inspect
            with agent_scope(AgentScope(core, name, resolved)):
                yield


def agent(resolve: Resolve, name: Any = None, *, check_models: Optional[bool] = None):
    def build(func, agent_name, check_models):
        agent_name = agent_name or func.__name__

        def run_sync(*args, **kwargs):
            with _agent_run(resolve(), agent_name, check_models):
                return func(*args, **kwargs)

        async def run_async(*args, **kwargs):
            with _agent_run(resolve(), agent_name, check_models):
                return await func(*args, **kwargs)

        return _call_style(func, run_sync, run_async)

    return _with_optional_args(build, name, check_models=check_models)


# --- @tool --------------------------------------------------------------------------------


def _bound_arguments(sig: inspect.Signature, args, kwargs) -> Dict[str, Any]:
    bound = sig.bind(*args, **kwargs)
    bound.apply_defaults()
    out: Dict[str, Any] = {}
    params = list(sig.parameters.values())
    for i, (key, value) in enumerate(bound.arguments.items()):
        param = sig.parameters[key]
        if i == 0 and key in ("self", "cls") and params[0].name == key:
            continue
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            out.update(value)
        elif param.kind is inspect.Parameter.VAR_POSITIONAL:
            if value:
                out[key] = list(value)
        else:
            out[key] = value
    return out


class _ToolStep:
    """One run of a decorated tool: span, call check, result check."""

    def __init__(self, core, name, destination, arguments):
        self.core, self.name, self.destination = core, name, destination
        self.arguments = _jsonable(arguments)
        self.capture = core.options.capture_content

    @contextmanager
    def span(self):
        attrs = {OP: "execute_tool", "gen_ai.tool.name": self.name, "gen_ai.tool.type": "function"}
        if self.capture:
            attrs["gen_ai.tool.call.arguments"] = _text(self.arguments)
        with get_tracer().start_as_current_span(f"execute_tool {self.name}", attributes=attrs) as span:
            yield span

    def call_request(self):
        return self.core._tool_call(self.name, self.arguments, None, None, self.destination, None, None)

    def result_request(self, result):
        return self.core._tool_result(self.name, _jsonable(result), None, None, self.destination, None, None)

    def finish(self, span, result, checked):
        if checked.redacted:
            result = checked.redacted_content
        if self.capture:
            span.set_attribute("gen_ai.tool.call.result", _text(result))
        return result


def _redacted_call(sig: inspect.Signature, args: tuple, kwargs: dict, checked: Any):
    """The call's arguments with a pre-tool redaction applied.

    The redacted content must be a JSON object of argument names to values; anything
    else can't be applied safely, so the call is blocked.
    """
    if not checked.redacted:
        return args, kwargs
    try:
        changes = json.loads(checked.redacted_content)
    except (TypeError, ValueError):
        changes = None
    if not isinstance(changes, dict):
        raise BlockedError(checked)
    bound = sig.bind(*args, **kwargs)
    var_kw = next((p.name for p in sig.parameters.values() if p.kind is p.VAR_KEYWORD), None)
    for key, value in changes.items():
        if key in bound.arguments and key not in ("self", "cls") and key != var_kw:
            bound.arguments[key] = value
        elif var_kw is not None and key in bound.arguments.get(var_kw, {}):
            bound.arguments[var_kw][key] = value
        else:
            raise BlockedError(checked)
    return bound.args, bound.kwargs


def tool(resolve: Resolve, name: Any = None, *, destination: Optional[Dict[str, Any]] = None):
    def build(func, tool_name, destination):
        tool_name = tool_name or func.__name__
        sig = inspect.signature(func)

        def run_sync(*args, **kwargs):
            step = _ToolStep(resolve(), tool_name, destination, _bound_arguments(sig, args, kwargs))
            with step.span() as span:
                args, kwargs = _redacted_call(sig, args, kwargs, step.core._run(step.call_request(), True))
                with handling_tools():
                    result = func(*args, **kwargs)
                return step.finish(span, result, step.core._run(step.result_request(result), True))

        async def run_async(*args, **kwargs):
            step = _ToolStep(resolve(), tool_name, destination, _bound_arguments(sig, args, kwargs))
            with step.span() as span:
                checked = await step.core._arun(step.call_request(), True)
                args, kwargs = _redacted_call(sig, args, kwargs, checked)
                with handling_tools():
                    result = await func(*args, **kwargs)
                return step.finish(span, result, await step.core._arun(step.result_request(result), True))

        return _call_style(func, run_sync, run_async)

    return _with_optional_args(build, name, destination=destination)


# --- @model -------------------------------------------------------------------------------


def _redact_input(messages: Any, text: str) -> Any:
    """``messages`` with the content of the last message replaced by ``text``."""
    if isinstance(messages, str):
        return text
    if isinstance(messages, dict):
        return {**messages, "content": text}
    messages = list(messages)
    if messages:
        last = messages[-1]
        messages[-1] = {**last, "content": text} if isinstance(last, dict) else text
    return messages


def model(resolve: Resolve, func: Any = None, *, messages: Optional[str] = None,
          destination: Optional[Dict[str, Any]] = None):
    def build(func, _unused, messages, destination):
        sig = inspect.signature(func)
        names = [p for p in sig.parameters if p not in ("self", "cls")]
        param = messages or (names[0] if names else None)
        if param is None or param not in sig.parameters:
            raise TypeError(f"{func.__qualname__} has no messages argument; name it with @model(messages=...)")

        def bind(args, kwargs):
            bound = sig.bind(*args, **kwargs)
            bound.apply_defaults()
            value = bound.arguments.get(param)
            if value is not None and not isinstance(value, (str, dict, Sequence)):
                bound.arguments[param] = list(value)  # read an iterator once, for the check and the model
            return bound

        def prepare(bound, checked):
            if checked.redacted:
                bound.arguments[param] = _redact_input(bound.arguments[param], checked.redacted_content)
            return bound.args, bound.kwargs

        def input_request(core, bound):
            return core._model_input(bound.arguments[param], None, None, destination, None, None)

        def output(reply, checked):
            return with_text(reply, checked.redacted_content) if checked.redacted else reply

        def run_sync(*args, **kwargs):
            core, bound = resolve(), bind(args, kwargs)
            args, kwargs = prepare(bound, core._run(input_request(core, bound), True))
            with handling_models():
                reply = func(*args, **kwargs)
            body = core._model_output(reply, None, None, destination, None, None)
            return output(reply, core._run(body, True))

        async def run_async(*args, **kwargs):
            core, bound = resolve(), bind(args, kwargs)
            args, kwargs = prepare(bound, await core._arun(input_request(core, bound), True))
            with handling_models():
                reply = await func(*args, **kwargs)
            body = core._model_output(reply, None, None, destination, None, None)
            return output(reply, await core._arun(body, True))

        return _call_style(func, run_sync, run_async)

    return _with_optional_args(build, func, messages=messages, destination=destination)


# --- record_model_call --------------------------------------------------------------------


def record_model_call(core: Any, input: Any, response: Any = None, *, output: Optional[str] = None,
                      model: Optional[str] = None, provider: Optional[str] = None,
                      input_tokens: Optional[int] = None, output_tokens: Optional[int] = None,
                      finish_reason: Optional[str] = None) -> None:
    details = reply_details(response) if response is not None else {}
    model = model or details.get("model")
    attrs: Dict[str, Any] = {OP: "chat"}
    for key, value in (
        ("gen_ai.provider.name", provider or details.get("provider")),
        ("gen_ai.request.model", model),
        ("gen_ai.response.model", details.get("model")),
        ("gen_ai.usage.input_tokens", input_tokens if input_tokens is not None else details.get("input_tokens")),
        ("gen_ai.usage.output_tokens", output_tokens if output_tokens is not None else details.get("output_tokens")),
    ):
        if value is not None:
            attrs[key] = value
    finish_reason = finish_reason or details.get("finish_reason")
    if finish_reason:
        attrs["gen_ai.response.finish_reasons"] = [str(finish_reason)]
    if core.options.capture_content:
        attrs["gen_ai.input.messages"] = json.dumps(semconv_messages(_jsonable(_as_messages(input))))
        reply = reply_message(response) if response is not None else {"role": "assistant", "content": output or ""}
        attrs["gen_ai.output.messages"] = json.dumps(semconv_messages([_jsonable(reply)], finish_reason))
    span = get_tracer().start_span(f"chat {model}" if model else "chat", attributes=attrs)
    span.end()
