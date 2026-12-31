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

"""Model replies from different providers, in the one message shape AI Defense checks.

AI Defense takes OpenAI-style chat messages: ``{"role", "content", "tool_calls"}``.
This module reads replies from OpenAI (Chat Completions and Responses), Anthropic,
Gemini and Bedrock by their shape, without importing any provider SDK, and puts
redacted text back into a copy of the reply.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict, List, Optional

Message = Dict[str, Any]


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _tool_call(call_id: Optional[str], name: str, arguments: Any) -> Dict[str, Any]:
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments if arguments is not None else {})
    return {"id": call_id or name, "type": "function", "function": {"name": name, "arguments": arguments}}


def _message(text: str, tool_calls: List[Dict[str, Any]]) -> Message:
    msg: Message = {"role": "assistant", "content": text}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return msg


def _kind(reply: Any) -> str:
    """Which provider shape ``reply`` has. Works for SDK objects and their raw JSON dicts."""
    if isinstance(reply, str):
        return "text"
    if isinstance(reply, dict) and isinstance(reply.get("output"), dict) and "message" in reply["output"]:
        return "bedrock"
    if _get(reply, "choices") is not None:
        return "openai_chat"
    if _get(reply, "candidates") is not None:
        return "gemini"
    if isinstance(_get(reply, "output"), list) and _get(reply, "object") == "response":
        return "openai_responses"
    if isinstance(_get(reply, "content"), list) and _get(reply, "type") == "message":
        return "anthropic"
    if isinstance(reply, dict):
        return "message" if "role" in reply else "unknown"
    if _get(reply, "role") == "assistant" and hasattr(reply, "tool_calls"):
        return "openai_message"
    return "unknown"


def _chat_tool_call(call: Any) -> Dict[str, Any]:
    if _get(call, "type") == "custom":  # free-form tool: the input is a plain string
        custom = _get(call, "custom")
        return _tool_call(_get(call, "id"), _get(custom, "name"), _get(custom, "input") or "")
    fn = _get(call, "function")
    return _tool_call(_get(call, "id"), _get(fn, "name"), _get(fn, "arguments"))


def _openai_message(msg: Any) -> Message:
    calls = [_chat_tool_call(c) for c in (_get(msg, "tool_calls") or [])]
    return _message(_get(msg, "content") or "", calls)


def reply_message(reply: Any) -> Message:
    """The assistant message in ``reply``. Raises TypeError for an unknown shape."""
    kind = _kind(reply)
    if kind == "text":
        return {"role": "assistant", "content": reply}
    if kind == "message":
        return dict(reply)
    if kind == "openai_message":
        return _openai_message(reply)
    if kind == "openai_chat":
        choices = _get(reply, "choices")
        if not choices:
            return _message("", [])
        return _openai_message(_get(choices[0], "message"))
    if kind == "openai_responses":
        texts, calls = [], []
        for item in _get(reply, "output"):
            if _get(item, "type") == "message":
                texts += [_get(p, "text") or "" for p in _get(item, "content") or [] if _get(p, "type") == "output_text"]
            elif _get(item, "type") == "function_call":
                calls.append(_tool_call(_get(item, "call_id"), _get(item, "name"), _get(item, "arguments")))
            elif _get(item, "type") == "custom_tool_call":
                calls.append(_tool_call(_get(item, "call_id"), _get(item, "name"), _get(item, "input") or ""))
        return _message("".join(texts), calls)
    if kind == "anthropic":
        texts, calls = [], []
        for block in _get(reply, "content"):
            if _get(block, "type") == "text":
                texts.append(_get(block, "text") or "")
            elif _get(block, "type") == "tool_use":
                calls.append(_tool_call(_get(block, "id"), _get(block, "name"), _get(block, "input")))
        return _message("".join(texts), calls)
    if kind == "gemini":
        candidates = _get(reply, "candidates") or []
        parts = (_get(_get(candidates[0], "content"), "parts") or []) if candidates else []
        texts, calls = [], []
        for part in parts:
            if _get(part, "text") is not None and not _get(part, "thought"):
                texts.append(_get(part, "text"))
            fc = _get(part, "function_call")
            if fc is not None:
                calls.append(_tool_call(_get(fc, "id"), _get(fc, "name"), _get(fc, "args")))
        return _message("".join(texts), calls)
    if kind == "bedrock":
        texts, calls = [], []
        for block in reply["output"]["message"].get("content") or []:
            if "text" in block:
                texts.append(block["text"])
            elif "toolUse" in block:
                tu = block["toolUse"]
                calls.append(_tool_call(tu.get("toolUseId"), tu.get("name"), tu.get("input")))
        return _message("".join(texts), calls)
    raise TypeError(
        f"Can't read a model reply from {type(reply).__name__}. Pass a message dict, a string, or an "
        "OpenAI, Anthropic, Gemini or Bedrock response."
    )


def _copy(obj: Any) -> Any:
    model_copy = getattr(obj, "model_copy", None)
    return model_copy(deep=True) if callable(model_copy) else copy.deepcopy(obj)


def _set(obj: Any, name: str, value: Any) -> None:
    if isinstance(obj, dict):
        obj[name] = value
    else:
        setattr(obj, name, value)


def _replace_texts(blocks: List[Any], text: str, is_text, set_text) -> List[Any]:
    """Put ``text`` in the first text block and drop the other text blocks."""
    out, done = [], False
    for block in blocks:
        if is_text(block):
            if done:
                continue
            set_text(block, text)
            done = True
        out.append(block)
    return out


def with_text(reply: Any, text: str) -> Any:
    """A copy of ``reply`` with its text replaced by ``text`` (used for redaction).

    Tool calls are kept. Replies with no text block get none added, since the text
    a policy redacts comes from a text block.
    """
    kind = _kind(reply)
    if kind == "text":
        return text
    new = _copy(reply)
    if kind == "message":
        new["content"] = text
    elif kind == "openai_message":
        _set(new, "content", text)
    elif kind == "openai_chat":
        if _get(new, "choices"):
            _set(_get(_get(new, "choices")[0], "message"), "content", text)
    elif kind == "openai_responses":
        done = False
        for item in _get(new, "output"):
            if _get(item, "type") == "message":
                parts = _replace_texts(
                    list(_get(item, "content") or []),
                    "" if done else text,
                    lambda p: _get(p, "type") == "output_text",
                    lambda p, t: _set(p, "text", t),
                )
                _set(item, "content", parts)
                done = done or any(_get(p, "type") == "output_text" for p in parts)
    elif kind == "anthropic":
        _set(new, "content", _replace_texts(
            list(_get(new, "content")), text, lambda b: _get(b, "type") == "text", lambda b, t: _set(b, "text", t)
        ))
    elif kind == "gemini":
        candidates = _get(new, "candidates")
        if candidates:
            content = _get(candidates[0], "content")
            _set(content, "parts", _replace_texts(
                list(_get(content, "parts") or []),
                text,
                lambda p: _get(p, "text") is not None and not _get(p, "thought"),
                lambda p, t: _set(p, "text", t),
            ))
    elif kind == "bedrock":
        msg = new["output"]["message"]
        msg["content"] = _replace_texts(
            list(msg.get("content") or []), text, lambda b: "text" in b, lambda b, t: b.__setitem__("text", t)
        )
    else:
        raise TypeError(f"Can't put redacted text into {type(reply).__name__}.")
    return new


_PROVIDER_NAMES = {
    "openai_chat": "openai",
    "openai_responses": "openai",
    "openai_message": "openai",
    "anthropic": "anthropic",
    "gemini": "gcp.gemini",
    "bedrock": "aws.bedrock",
}


def reply_details(reply: Any) -> Dict[str, Any]:
    """Provider, model, token counts and finish reason found in ``reply`` (missing ones are None)."""
    kind = _kind(reply)
    out: Dict[str, Any] = {"provider": _PROVIDER_NAMES.get(kind), "model": None, "input_tokens": None,
                           "output_tokens": None, "finish_reason": None}
    if kind in ("text", "message", "unknown"):
        return out
    out["model"] = _get(reply, "model") or _get(reply, "model_version")
    usage = _get(reply, "usage") or _get(reply, "usage_metadata")
    if kind == "openai_chat":
        out["input_tokens"], out["output_tokens"] = _get(usage, "prompt_tokens"), _get(usage, "completion_tokens")
        choices = _get(reply, "choices") or []
        out["finish_reason"] = _get(choices[0], "finish_reason") if choices else None
    elif kind in ("openai_responses", "anthropic"):
        out["input_tokens"], out["output_tokens"] = _get(usage, "input_tokens"), _get(usage, "output_tokens")
        out["finish_reason"] = _get(reply, "stop_reason") or _get(reply, "status")
    elif kind == "gemini":
        out["input_tokens"] = _get(usage, "prompt_token_count")
        out["output_tokens"] = _get(usage, "candidates_token_count")
        candidates = _get(reply, "candidates") or []
        reason = _get(candidates[0], "finish_reason") if candidates else None
        out["finish_reason"] = getattr(reason, "value", reason)
    elif kind == "bedrock":
        out["input_tokens"], out["output_tokens"] = _get(usage, "inputTokens"), _get(usage, "outputTokens")
        out["finish_reason"] = reply.get("stopReason")
    return out


def semconv_messages(messages: List[Message], finish_reason: Optional[str] = None) -> List[Dict[str, Any]]:
    """Chat messages in the OpenTelemetry GenAI ``gen_ai.*.messages`` shape (role + parts)."""
    out = []
    for m in messages:
        parts: List[Dict[str, Any]] = []
        content = m.get("content")
        if isinstance(content, str):
            if content:
                parts.append({"type": "text", "content": content})
        elif isinstance(content, list):  # OpenAI content parts
            parts += [{"type": "text", "content": p.get("text", "")} for p in content
                      if isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text")]
        for call in m.get("tool_calls") or []:
            fn = call.get("function") or {}
            parts.append({"type": "tool_call", "id": call.get("id"), "name": fn.get("name"),
                          "arguments": fn.get("arguments")})
        if m.get("role") == "tool":
            parts = [{"type": "tool_call_response", "id": m.get("tool_call_id"), "response": content}]
        msg: Dict[str, Any] = {"role": m.get("role", "user"), "parts": parts}
        if finish_reason:
            msg["finish_reason"] = finish_reason
        out.append(msg)
    return out
