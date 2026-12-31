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

"""Automatic model checks inside ``@aid.agent`` (``check_models=True``).

The supported model methods are patched once, the first time an agent with model
checks runs, and restored on ``shutdown``. Outside such an agent the patches pass
straight through. Inside one, each call's messages are checked before it is sent
and its reply after; a redaction is applied to the request or reply, and a block
raises ``BlockedError``. Calls that can't be checked (streaming, Gemini automatic
function calling) raise ``UnsupportedError``.

The safety net patches each library's low-level request method: a model request
inside an agent that didn't come through a checked method is logged and marked
with the span attribute ``aidefense.unchecked``, or raises with ``strict=True``.
"""

from __future__ import annotations

import contextvars
import copy
import importlib
import json
import logging
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from opentelemetry import trace

from ._decorators import _jsonable
from ._providers import reply_message, with_text
from ._scope import AgentScope, current_agent, models_handled
from .errors import BlockedError, UnsupportedError

logger = logging.getLogger("aidefense.v2")

UNCHECKED_ATTR = "aidefense.unchecked"

# True while a checked model method runs, so the safety net knows its request is covered.
_in_checked_call: contextvars.ContextVar[bool] = contextvars.ContextVar("aidefense_v2_checked_call", default=False)


def _active() -> Optional[AgentScope]:
    scope = current_agent()
    if scope is None or not scope.check_models or models_handled():
        return None
    return scope


def _unchecked(scope: AgentScope, what: str) -> None:
    if scope.core.options.strict:
        raise UnsupportedError(
            f"{what} inside agent {scope.name!r} isn't checked by AI Defense (strict=True). "
            "Use a supported model method, or check it with @aid.model or the inspect functions."
        )
    logger.warning("%s inside agent %r isn't checked by AI Defense", what, scope.name)
    trace.get_current_span().set_attribute(UNCHECKED_ATTR, True)


def _unsupported(what: str) -> UnsupportedError:
    return UnsupportedError(
        f"{what} can't be checked inside an agent with model checks on. Call it outside the agent, "
        "turn model checks off for this agent (@aid.agent(check_models=False)), or check it yourself."
    )


# --- reading and redacting requests ------------------------------------------------------


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _set(obj: Any, name: str, value: Any) -> Any:
    """A copy of ``obj`` with ``name`` set to ``value``."""
    if isinstance(obj, dict):
        return {**obj, name: value}
    model_copy = getattr(obj, "model_copy", None)
    if callable(model_copy):
        return model_copy(update={name: value})
    new = copy.copy(obj)
    setattr(new, name, value)
    return new


_TEXT_TYPES = ("text", "input_text", "output_text")


def _is_text_part(part: Any) -> bool:
    if isinstance(part, str):
        return True
    kind = _get(part, "type")
    if kind is not None:
        return kind in _TEXT_TYPES
    return _get(part, "text") is not None and not _get(part, "thought")  # Gemini and Bedrock parts


def _part_text(part: Any) -> str:
    return part if isinstance(part, str) else (_get(part, "text") or "")


def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        return "".join(_part_text(p) for p in content if _is_text_part(p))
    return _part_text(content) if _is_text_part(content) else ""


def _replace_text(parts: List[Any], text: str) -> Optional[List[Any]]:
    """``parts`` with the first text part set to ``text`` and other text parts dropped.
    None when there is no text part to put it in."""
    out, done = [], False
    for part in parts:
        if _is_text_part(part):
            if done:
                continue
            part = text if isinstance(part, str) else _set(part, "text", text)
            done = True
        out.append(part)
    return out if done else None


def _replace_tool_result(blocks: List[Any], text: str) -> Optional[List[Any]]:
    """``blocks`` with the last tool result's content set to ``text`` (Anthropic
    ``tool_result`` or Bedrock ``toolResult``). None when there is none."""
    blocks = list(blocks)
    for i in range(len(blocks) - 1, -1, -1):
        block = blocks[i]
        if _get(block, "type") == "tool_result":
            inner = _get(block, "content")
            new = text if isinstance(inner, str) or inner is None else _replace_text(list(inner), text)
            if new is not None:
                blocks[i] = _set(block, "content", new)
                return blocks
        elif isinstance(block, dict) and isinstance(block.get("toolResult"), dict):
            result = block["toolResult"]
            new = _replace_text(list(result.get("content") or []), text)
            if new is not None:
                blocks[i] = {**block, "toolResult": {**result, "content": new}}
                return blocks
    return None


def _redacted_content(content: Any, text: str) -> Optional[Any]:
    if isinstance(content, str) or content is None:
        return text
    if isinstance(content, (list, tuple)):
        new = _replace_text(list(content), text)
        return new if new is not None else _replace_tool_result(list(content), text)
    return None


def _call(call_id: Any, name: Any, arguments: Any) -> Dict[str, Any]:
    if not isinstance(arguments, str):
        arguments = json.dumps(_jsonable(arguments if arguments is not None else {}))
    return {"id": call_id or name, "type": "function", "function": {"name": name, "arguments": arguments}}


class Adapter:
    """How to read one provider's request, and put redacted text into it."""

    label = ""

    def unsupported(self, args: tuple, kwargs: dict) -> Optional[str]:
        return "Streaming" if kwargs.get("stream") else None

    def messages(self, args: tuple, kwargs: dict) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def redact(self, args: tuple, kwargs: dict, text: str) -> Optional[Tuple[tuple, dict]]:
        raise NotImplementedError


def _redact_last(items: List[Any], text: str, content_key: str = "content",
                 has_content: Callable[[Any], bool] = lambda m: True) -> Optional[List[Any]]:
    """``items`` with the text of the last item that has content replaced."""
    items = list(items)
    for i in range(len(items) - 1, -1, -1):
        if not has_content(items[i]):
            continue
        new = _redacted_content(_get(items[i], content_key), text)
        if new is None:
            return None
        items[i] = _set(items[i], content_key, new)
        return items
    return None


class OpenAIChat(Adapter):
    label = "OpenAI chat completions"

    def messages(self, args, kwargs):
        out = []
        for m in kwargs.get("messages") or []:
            msg = {"role": _get(m, "role"), "content": _text_of(_get(m, "content"))}
            calls = _get(m, "tool_calls")
            if calls:
                msg["tool_calls"] = [_call(_get(c, "id"), _get(_get(c, "function"), "name"),
                                           _get(_get(c, "function"), "arguments")) for c in calls
                                     if _get(c, "function") is not None]
            if _get(m, "tool_call_id"):
                msg["tool_call_id"] = _get(m, "tool_call_id")
            out.append(msg)
        return out

    def redact(self, args, kwargs, text):
        messages = _redact_last(kwargs.get("messages") or [], text)
        return None if messages is None else (args, {**kwargs, "messages": messages})


class OpenAIResponses(Adapter):
    label = "OpenAI responses"

    def messages(self, args, kwargs):
        out = []
        if kwargs.get("instructions"):
            out.append({"role": "system", "content": kwargs["instructions"]})
        items = kwargs.get("input")
        if isinstance(items, str):
            return out + [{"role": "user", "content": items}]
        for item in items or []:
            kind = _get(item, "type")
            if _get(item, "role") is not None:
                out.append({"role": _get(item, "role"), "content": _text_of(_get(item, "content"))})
            elif kind == "function_call":
                out.append({"role": "assistant", "content": "", "tool_calls": [
                    _call(_get(item, "call_id"), _get(item, "name"), _get(item, "arguments"))]})
            elif kind == "function_call_output":
                out.append({"role": "tool", "tool_call_id": _get(item, "call_id"), "content": _text_of(
                    _get(item, "output"))})
        return out

    def redact(self, args, kwargs, text):
        items = kwargs.get("input")
        if isinstance(items, str):
            return args, {**kwargs, "input": text}
        items = _redact_last(items or [], text, has_content=lambda i: _get(i, "role") is not None)
        return None if items is None else (args, {**kwargs, "input": items})


class AnthropicMessages(Adapter):
    label = "Anthropic messages"

    def messages(self, args, kwargs):
        out = []
        system = kwargs.get("system")
        if system:
            out.append({"role": "system", "content": _text_of(system)})
        for m in kwargs.get("messages") or []:
            role, content = _get(m, "role"), _get(m, "content")
            if isinstance(content, str):
                out.append({"role": role, "content": content})
                continue
            msg: Dict[str, Any] = {"role": role, "content": _text_of(content)}
            calls = [_call(_get(b, "id"), _get(b, "name"), _get(b, "input"))
                     for b in content or [] if _get(b, "type") == "tool_use"]
            if calls:
                msg["tool_calls"] = calls
            results = [{"role": "tool", "tool_call_id": _get(b, "tool_use_id"), "content": _text_of(_get(b, "content"))}
                       for b in content or [] if _get(b, "type") == "tool_result"]
            out += results
            if msg["content"] or calls or not results:
                out.append(msg)
        return out

    def redact(self, args, kwargs, text):
        messages = _redact_last(kwargs.get("messages") or [], text)
        return None if messages is None else (args, {**kwargs, "messages": messages})


def _is_content(item: Any) -> bool:
    return _get(item, "parts") is not None or _get(item, "role") is not None


class GeminiGenerate(Adapter):
    label = "Gemini generate_content"

    def unsupported(self, args, kwargs):
        config = kwargs.get("config")
        tools = _get(config, "tools") or []
        afc = _get(config, "automatic_function_calling")
        if any(callable(t) for t in tools) and not _get(afc, "disable"):
            return "Gemini automatic function calling"
        return None

    @staticmethod
    def _contents(contents: Any) -> List[Any]:
        if isinstance(contents, list) and contents and all(_is_content(c) for c in contents):
            return contents
        return [contents]

    def messages(self, args, kwargs):
        out = []
        system = _get(kwargs.get("config"), "system_instruction")
        if system is not None:
            out.append({"role": "system", "content": _text_of(_get(system, "parts", system))})
        for c in self._contents(kwargs.get("contents")):
            if _is_content(c):
                role = "assistant" if _get(c, "role") == "model" else (_get(c, "role") or "user")
                parts = _get(c, "parts") or []
                msg = {"role": role, "content": _text_of(parts)}
                calls = [_call(_get(_get(p, "function_call"), "id"), _get(_get(p, "function_call"), "name"),
                               _get(_get(p, "function_call"), "args")) for p in parts if _get(p, "function_call")]
                if calls:
                    msg["tool_calls"] = calls
                out.append(msg)
            else:
                out.append({"role": "user", "content": _text_of(c if isinstance(c, list) else [c])})
        return out

    def redact(self, args, kwargs, text):
        contents = kwargs.get("contents")
        if isinstance(contents, str):
            return args, {**kwargs, "contents": text}
        if isinstance(contents, list) and contents and all(_is_content(c) for c in contents):
            new = _redact_last(contents, text, content_key="parts",
                               has_content=lambda c: _get(c, "role") != "model")
            return None if new is None else (args, {**kwargs, "contents": new})
        if _is_content(contents):
            parts = _replace_text(list(_get(contents, "parts") or []), text)
            return None if parts is None else (args, {**kwargs, "contents": _set(contents, "parts", parts)})
        parts = _replace_text(contents if isinstance(contents, list) else [contents], text)
        return None if parts is None else (args, {**kwargs, "contents": parts})


class BedrockConverse(Adapter):
    label = "Bedrock Converse"

    def unsupported(self, args, kwargs):
        return None

    def messages(self, args, kwargs):
        params = args[1]
        out = []
        if params.get("system"):
            out.append({"role": "system", "content": _text_of(params["system"])})
        for m in params.get("messages") or []:
            blocks = m.get("content") or []
            msg: Dict[str, Any] = {"role": m.get("role"), "content": _text_of(blocks)}
            calls = [_call(b["toolUse"].get("toolUseId"), b["toolUse"].get("name"), b["toolUse"].get("input"))
                     for b in blocks if "toolUse" in b]
            if calls:
                msg["tool_calls"] = calls
            for b in blocks:
                if "toolResult" in b:
                    out.append({"role": "tool", "tool_call_id": b["toolResult"].get("toolUseId"),
                                "content": _text_of(b["toolResult"].get("content"))})
            if msg["content"] or calls:
                out.append(msg)
        return out

    def redact(self, args, kwargs, text):
        operation, params = args
        messages = _redact_last(params.get("messages") or [], text)
        return None if messages is None else ((operation, {**params, "messages": messages}), kwargs)


# --- the checked call --------------------------------------------------------------------


def _blocked_unapplied(checked: Any) -> BlockedError:
    # A redaction we can't put into the request is treated as a block: fail closed.
    return BlockedError(checked)


def _before(scope: AgentScope, adapter: Adapter, args: tuple, kwargs: dict, checked: Any) -> Tuple[tuple, dict]:
    if not checked.redacted:
        return args, kwargs
    redacted = adapter.redact(args, kwargs, checked.redacted_content)
    if redacted is None:
        raise _blocked_unapplied(checked)
    return redacted


def _reply_request(scope: AgentScope, reply: Any) -> Optional[Dict[str, Any]]:
    try:
        reply_message(reply)
    except TypeError:
        _unchecked(scope, f"A model reply of type {type(reply).__name__}")
        return None
    return scope.core._model_output(reply, None, None, None, None, None)


def _after(reply: Any, checked: Any) -> Any:
    return with_text(reply, checked.redacted_content) if checked.redacted else reply


def _checked_sync(original: Callable, adapter: Adapter, call: Callable) -> Callable:
    def wrapper(*args, **kwargs):
        scope = _active()
        if scope is None:
            return original(*args, **kwargs)
        self, args = args[0], args[1:]
        what = adapter.unsupported(args, kwargs)
        if what:
            raise _unsupported(f"{what} ({adapter.label})")
        core = scope.core
        checked = core._run(core._model_input(adapter.messages(args, kwargs), None, None, None, None, None), True)
        args, kwargs = _before(scope, adapter, args, kwargs, checked)
        token = _in_checked_call.set(True)
        try:
            reply = call(original, self, args, kwargs)
        finally:
            _in_checked_call.reset(token)
        body = _reply_request(scope, reply)
        return reply if body is None else _after(reply, core._run(body, True))

    return wrapper


def _checked_async(original: Callable, adapter: Adapter, call: Callable) -> Callable:
    async def wrapper(*args, **kwargs):
        scope = _active()
        if scope is None:
            return await original(*args, **kwargs)
        self, args = args[0], args[1:]
        what = adapter.unsupported(args, kwargs)
        if what:
            raise _unsupported(f"{what} ({adapter.label})")
        core = scope.core
        body = core._model_input(adapter.messages(args, kwargs), None, None, None, None, None)
        args, kwargs = _before(scope, adapter, args, kwargs, await core._arun(body, True))
        token = _in_checked_call.set(True)
        try:
            reply = await call(original, self, args, kwargs)
        finally:
            _in_checked_call.reset(token)
        body = _reply_request(scope, reply)
        return reply if body is None else _after(reply, await core._arun(body, True))

    return wrapper


def _plain_call(original, self, args, kwargs):
    return original(self, *args, **kwargs)


def _refuse(original: Callable, what: str, is_async: bool = False) -> Callable:
    """A method that can't be checked: refused inside an agent with model checks on."""
    if is_async:
        async def async_wrapper(*args, **kwargs):
            if _active() is not None:
                raise _unsupported(what)
            return await original(*args, **kwargs)

        return async_wrapper

    def wrapper(*args, **kwargs):
        if _active() is not None:
            raise _unsupported(what)
        return original(*args, **kwargs)

    return wrapper


# --- safety net ---------------------------------------------------------------------------


def _net(original: Callable, library: str, is_model_request: Callable[..., Optional[str]],
         is_async: bool = False) -> Callable:
    def flag(args, kwargs):
        scope = _active()
        if scope is not None and not _in_checked_call.get():
            what = is_model_request(*args, **kwargs)
            if what:
                _unchecked(scope, f"A {library} request to {what}")

    if is_async:
        async def async_wrapper(*args, **kwargs):
            flag(args, kwargs)
            return await original(*args, **kwargs)

        return async_wrapper

    def wrapper(*args, **kwargs):
        flag(args, kwargs)
        return original(*args, **kwargs)

    return wrapper


def _openai_model_path(self, cast_to, options, *a, **k) -> Optional[str]:
    path = str(getattr(options, "url", "")).split("?")[0].rstrip("/")
    return path if path.endswith(("/chat/completions", "/responses", "/completions")) else None


def _anthropic_model_path(self, cast_to, options, *a, **k) -> Optional[str]:
    path = str(getattr(options, "url", "")).split("?")[0].rstrip("/")
    is_post = str(getattr(options, "method", "post")).lower() == "post"
    return path if is_post and path.endswith(("/messages", "/messages/batches")) else None


def _gemini_model_path(self, http_method, path, *a, **k) -> Optional[str]:
    return path if ":generateContent" in path or ":streamGenerateContent" in path else None


# --- bedrock ------------------------------------------------------------------------------

_BEDROCK_STREAMS = {"ConverseStream", "InvokeModelWithResponseStream", "InvokeModelWithBidirectionalStream"}
_BEDROCK_UNCHECKED = {"InvokeModel"}


def _bedrock(original: Callable) -> Callable:
    converse = _checked_sync(original, BedrockConverse(), _plain_call)

    def _make_api_call(self, operation_name, api_params):
        scope = _active()
        if scope is None or self.meta.service_model.service_name != "bedrock-runtime":
            return original(self, operation_name, api_params)
        if operation_name in _BEDROCK_STREAMS:
            raise _unsupported(f"Streaming (Bedrock {operation_name})")
        if operation_name == "Converse":
            return converse(self, operation_name, api_params)
        if operation_name in _BEDROCK_UNCHECKED and not _in_checked_call.get():
            _unchecked(scope, f"A Bedrock {operation_name} request")
        return original(self, operation_name, api_params)

    return _make_api_call


# --- installing ---------------------------------------------------------------------------

# (module, class, method, how) - "how" builds the patch from the original.
_SYNC, _ASYNC = False, True


def _patches() -> List[Tuple[str, str, str, Callable[[Callable], Callable]]]:
    chat, responses, anth, gem = OpenAIChat(), OpenAIResponses(), AnthropicMessages(), GeminiGenerate()

    def checked(adapter, is_async):
        return lambda orig: (_checked_async if is_async else _checked_sync)(orig, adapter, _call_for(is_async))

    def refused(what, is_async=False):
        return lambda orig: _refuse(orig, what, is_async)

    out = []
    for mod, sync_cls, async_cls in [("openai.resources.chat.completions.completions", "Completions", "AsyncCompletions")]:
        for cls, is_async in ((sync_cls, _SYNC), (async_cls, _ASYNC)):
            out += [(mod, cls, "create", checked(chat, is_async)), (mod, cls, "parse", checked(chat, is_async)),
                    (mod, cls, "stream", refused("Streaming (OpenAI chat completions .stream)"))]
    mod = "openai.resources.responses.responses"
    for cls, is_async in (("Responses", _SYNC), ("AsyncResponses", _ASYNC)):
        out += [(mod, cls, "create", checked(responses, is_async)), (mod, cls, "parse", checked(responses, is_async)),
                (mod, cls, "stream", refused("Streaming (OpenAI responses .stream)")),
                (mod, cls, "connect", refused("OpenAI Realtime"))]  # connect is a plain def, also on the async client
    for mod in ("anthropic.resources.messages.messages", "anthropic.resources.beta.messages.messages"):
        for cls, is_async in (("Messages", _SYNC), ("AsyncMessages", _ASYNC)):
            out += [(mod, cls, "create", checked(anth, is_async)), (mod, cls, "parse", checked(anth, is_async)),
                    (mod, cls, "stream", refused("Streaming (Anthropic messages .stream)")),
                    (mod, cls, "tool_runner", refused("The Anthropic tool runner"))]
    mod = "google.genai.models"
    out += [(mod, "Models", "generate_content", checked(gem, _SYNC)),
            (mod, "AsyncModels", "generate_content", checked(gem, _ASYNC)),
            (mod, "Models", "generate_content_stream", refused("Streaming (Gemini generate_content_stream)")),
            (mod, "AsyncModels", "generate_content_stream",
             refused("Streaming (Gemini generate_content_stream)", True))]
    out += [("botocore.client", "BaseClient", "_make_api_call", _bedrock)]
    # safety net
    for lib, mod, check in (("OpenAI", "openai._base_client", _openai_model_path),
                            ("Anthropic", "anthropic._base_client", _anthropic_model_path)):
        out += [(mod, "SyncAPIClient", "request", lambda o, lib=lib, c=check: _net(o, lib, c)),
                (mod, "AsyncAPIClient", "request", lambda o, lib=lib, c=check: _net(o, lib, c, True))]
    mod = "google.genai._api_client"
    out += [(mod, "BaseApiClient", name, lambda o, a=is_async: _net(o, "Gemini", _gemini_model_path, a))
            for name, is_async in (("request", False), ("request_streamed", False),
                                   ("async_request", True), ("async_request_streamed", True))]
    return out


def _call_for(is_async: bool) -> Callable:
    if not is_async:
        return _plain_call

    async def call(original, self, args, kwargs):
        return await original(self, *args, **kwargs)

    return call


_lock = threading.Lock()
_installed: List[Tuple[Any, str, Any, Any]] = []  # (class, method name, original, patched)


def installed() -> bool:
    return bool(_installed)


def install() -> None:
    """Patch every supported library that is installed. Safe to call again."""
    with _lock:
        if _installed:
            return
        for mod_name, cls_name, method, build in _patches():
            try:
                module = importlib.import_module(mod_name)
            except ImportError:
                continue
            except Exception as exc:  # a broken package: skip it, patch the rest
                logger.warning("Model checks skip %s: it failed to import: %s: %s", mod_name, type(exc).__name__, exc)
                continue
            cls = getattr(module, cls_name, None)
            original = None if cls is None else cls.__dict__.get(method)
            if original is None:
                continue
            patched = build(original)
            patched.__name__ = getattr(original, "__name__", method)
            patched.__qualname__ = getattr(original, "__qualname__", method)
            patched.__doc__ = getattr(original, "__doc__", None)
            # No __wrapped__ on purpose: instrumentors that unwrap a method must not
            # unwrap ours and leave theirs behind.
            setattr(cls, method, patched)
            _installed.append((cls, method, original, patched))


def uninstall() -> None:
    """Restore the original methods. A method something else wrapped after us (an
    instrumentor turned on later) keeps that wrapper; our patch under it stays,
    passing straight through outside an agent."""
    with _lock:
        while _installed:
            cls, method, original, patched = _installed.pop()
            if cls.__dict__.get(method) is patched:
                setattr(cls, method, original)
            else:
                logger.debug("%s.%s was wrapped again after AI Defense; leaving it", cls.__name__, method)
