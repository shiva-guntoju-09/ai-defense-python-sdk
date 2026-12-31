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

"""Reading model replies from each provider, and putting redacted text back."""

import pytest

from aidefense.v2._providers import reply_details, reply_message, with_text


def _call(i, n, a):
    return {"id": i, "type": "function", "function": {"name": n, "arguments": a}}


OPENAI_CHAT = {
    "id": "c",
    "object": "chat.completion",
    "created": 0,
    "model": "gpt-4o",
    "choices": [
        {
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": "Card 4111",
                "tool_calls": [
                    {"id": "t1", "type": "function", "function": {"name": "f", "arguments": '{"a": 1}'}},
                    {"id": "t2", "type": "custom", "custom": {"name": "shell", "input": "ls /"}},
                ],
            },
        }
    ],
    "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
}
RESPONSES = {
    "id": "r",
    "object": "response",
    "created_at": 0,
    "model": "gpt-4o",
    "status": "completed",
    "parallel_tool_calls": True,
    "tool_choice": "auto",
    "tools": [],
    "output": [
        {
            "type": "message",
            "id": "o1",
            "role": "assistant",
            "status": "completed",
            "content": [
                {"type": "output_text", "text": "Card ", "annotations": []},
                {"type": "output_text", "text": "4111", "annotations": []},
            ],
        },
        {"type": "function_call", "id": "fc", "call_id": "k1", "name": "f", "arguments": "{}"},
        {"type": "custom_tool_call", "id": "ct", "call_id": "k2", "name": "shell", "input": "rm -rf /"},
    ],
    "usage": {
        "input_tokens": 4,
        "output_tokens": 2,
        "total_tokens": 6,
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 0},
    },
}
ANTHROPIC = {
    "id": "m",
    "type": "message",
    "role": "assistant",
    "model": "claude-x",
    "stop_reason": "tool_use",
    "usage": {"input_tokens": 9, "output_tokens": 4},
    "content": [
        {"type": "text", "text": "Card "},
        {"type": "tool_use", "id": "tu1", "name": "send_email", "input": {"to": "a@b.com"}},
        {"type": "text", "text": "4111"},
    ],
}
GEMINI = {
    "model_version": "gemini-2.5",
    "candidates": [
        {
            "finish_reason": "STOP",
            "content": {"role": "model", "parts": [{"text": "Card 4111"}, {"function_call": {"name": "g", "args": {"x": 2}}}]},
        }
    ],
    "usage_metadata": {"prompt_token_count": 6, "candidates_token_count": 2},
}
BEDROCK = {
    "output": {
        "message": {
            "role": "assistant",
            "content": [{"text": "Card 4111"}, {"toolUse": {"toolUseId": "b1", "name": "h", "input": {"y": 3}}}],
        }
    },
    "stopReason": "tool_use",
    "usage": {"inputTokens": 3, "outputTokens": 1},
}

EXPECTED = {
    "openai_chat": {
        "role": "assistant",
        "content": "Card 4111",
        "tool_calls": [_call("t1", "f", '{"a": 1}'), _call("t2", "shell", "ls /")],
    },
    "responses": {
        "role": "assistant",
        "content": "Card 4111",
        "tool_calls": [_call("k1", "f", "{}"), _call("k2", "shell", "rm -rf /")],
    },
    "anthropic": {
        "role": "assistant",
        "content": "Card 4111",
        "tool_calls": [_call("tu1", "send_email", '{"to": "a@b.com"}')],
    },
    "gemini": {"role": "assistant", "content": "Card 4111", "tool_calls": [_call("g", "g", '{"x": 2}')]},
    "bedrock": {"role": "assistant", "content": "Card 4111", "tool_calls": [_call("b1", "h", '{"y": 3}')]},
}
RAW = {"openai_chat": OPENAI_CHAT, "responses": RESPONSES, "anthropic": ANTHROPIC, "gemini": GEMINI, "bedrock": BEDROCK}


def _sdk_objects():
    out = {"bedrock": BEDROCK}
    chat = pytest.importorskip("openai.types.chat")
    out["openai_chat"] = chat.ChatCompletion.model_validate(OPENAI_CHAT)
    responses = pytest.importorskip("openai.types.responses")
    out["responses"] = responses.Response.model_validate(RESPONSES)
    anthropic_types = pytest.importorskip("anthropic.types")
    out["anthropic"] = anthropic_types.Message.model_validate(ANTHROPIC)
    genai = pytest.importorskip("google.genai.types")
    out["gemini"] = genai.GenerateContentResponse.model_validate(GEMINI)
    return out


@pytest.mark.parametrize("kind", sorted(RAW))
def test_reads_raw_json_replies(kind):
    assert reply_message(RAW[kind]) == EXPECTED[kind]


@pytest.mark.parametrize("kind", sorted(RAW))
def test_reads_sdk_reply_objects(kind):
    assert reply_message(_sdk_objects()[kind]) == EXPECTED[kind]


@pytest.mark.parametrize("form", ["raw", "sdk"])
@pytest.mark.parametrize("kind", sorted(RAW))
def test_with_text_redacts_and_keeps_tool_calls(kind, form):
    reply = RAW[kind] if form == "raw" else _sdk_objects()[kind]
    before = reply_message(reply)
    redacted = with_text(reply, "Card [X]")
    after = reply_message(redacted)
    assert after["content"] == "Card [X]"
    assert after.get("tool_calls") == before.get("tool_calls")
    assert type(redacted) is type(reply)
    assert reply_message(reply) == before  # the original is untouched


def test_plain_messages_and_strings():
    assert reply_message("hi") == {"role": "assistant", "content": "hi"}
    assert reply_message({"role": "assistant", "content": "hi"}) == {"role": "assistant", "content": "hi"}
    assert with_text("hi", "[X]") == "[X]"
    assert with_text({"role": "assistant", "content": "hi"}, "[X]") == {"role": "assistant", "content": "[X]"}


def test_unknown_replies_raise():
    for bad in (object(), {"foo": 1}, 42):
        with pytest.raises(TypeError, match="model reply"):
            reply_message(bad)


@pytest.mark.parametrize(
    "kind, expected",
    [
        ("openai_chat", ("openai", "gpt-4o", 5, 3, "tool_calls")),
        ("responses", ("openai", "gpt-4o", 4, 2, "completed")),
        ("anthropic", ("anthropic", "claude-x", 9, 4, "tool_use")),
        ("gemini", ("gcp.gemini", "gemini-2.5", 6, 2, "STOP")),
        ("bedrock", ("aws.bedrock", None, 3, 1, "tool_use")),
    ],
)
def test_reply_details(kind, expected):
    for reply in (RAW[kind], _sdk_objects()[kind]):
        d = reply_details(reply)
        assert (d["provider"], d["model"], d["input_tokens"], d["output_tokens"], d["finish_reason"]) == expected
