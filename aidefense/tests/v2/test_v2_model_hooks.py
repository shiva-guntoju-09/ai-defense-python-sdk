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

"""Automatic model checks inside @aid.agent (check_models=True) and the safety net."""

import asyncio
import json
import logging

import pytest

import aidefense.v2 as aid
from aidefense.v2 import BlockedError, UnsupportedError

from .conftest import BASE, KEY, Inspector

httpx = pytest.importorskip("httpx")

REDACT = {"action": "Redact", "is_safe": False, "redacted_content": "card [X]"}
BLOCK = {"action": "Block", "is_safe": False, "rules": [{"rule_name": "PII"}]}


def _init(spans, insp, **kw):
    kw.setdefault("check_models", True)
    return aid.init(KEY, base_url=BASE, tracer_provider=spans.provider, instrument=[],
                    http_client=insp.sync_client(), async_http_client=insp.async_client(), **kw)


# --- fake provider servers ---------------------------------------------------------------


class Provider:
    """Records what the model client sent and answers with ``reply``."""

    def __init__(self, reply):
        self.reply = reply
        self.sent = []

    def __call__(self, request):
        self.sent.append(json.loads(request.content) if request.content else None)
        return httpx.Response(200, json=self.reply)


CHAT = {
    "id": "c", "object": "chat.completion", "created": 0, "model": "gpt-4o",
    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "card 4111"}}],
    "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
}
RESPONSE = {
    "id": "r", "object": "response", "created_at": 0, "model": "gpt-4o", "status": "completed",
    "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
    "output": [{"type": "message", "id": "o", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": "card 4111", "annotations": []}]}],
}
MESSAGE = {
    "id": "m", "type": "message", "role": "assistant", "model": "claude-x", "stop_reason": "end_turn",
    "stop_sequence": None, "usage": {"input_tokens": 3, "output_tokens": 1},
    "content": [{"type": "text", "text": "card 4111"}],
}
GEMINI = {
    "candidates": [{"finish_reason": "STOP", "content": {"role": "model", "parts": [{"text": "card 4111"}]}}],
    "usage_metadata": {"prompt_token_count": 3, "candidates_token_count": 1},
}


def _openai(provider, is_async=False):
    openai = pytest.importorskip("openai")
    if is_async:
        return openai.AsyncOpenAI(api_key="x", http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)))
    return openai.OpenAI(api_key="x", http_client=httpx.Client(transport=httpx.MockTransport(provider)))


def _anthropic(provider):
    anthropic = pytest.importorskip("anthropic")
    httpx2 = pytest.importorskip("httpx2")

    def handler(request):
        provider.sent.append(json.loads(request.content))
        return httpx2.Response(200, json=provider.reply)

    return anthropic.Anthropic(api_key="x", http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))


@pytest.fixture
def gemini(monkeypatch):
    genai = pytest.importorskip("google.genai")
    from google.genai import _api_client

    provider = Provider(GEMINI)

    def fake_request(self, http_request, http_options=None, stream=False):
        provider.sent.append(http_request.data)
        return _api_client.HttpResponse(headers={}, response_stream=[json.dumps(provider.reply)])

    monkeypatch.setattr(_api_client.BaseApiClient, "_request", fake_request)
    return genai.Client(api_key="x"), provider


USER = [{"role": "user", "content": "card 4111"}]


# --- OpenAI ------------------------------------------------------------------------------


def test_openai_chat_checked_inside_agent(spans):
    insp, provider = Inspector(), Provider(CHAT)
    _init(spans, insp)
    client = _openai(provider)

    @aid.agent
    def run():
        return client.chat.completions.create(model="gpt-4o", messages=USER)

    assert run().choices[0].message.content == "card 4111"
    assert insp.hooks() == ["pre_model", "post_model"]
    assert insp.bodies[0]["step"]["messages"] == USER
    assert insp.bodies[1]["step"]["message"]["content"] == "card 4111"


def test_no_checks_outside_agent_or_with_check_models_off(spans):
    insp, provider = Inspector(), Provider(CHAT)
    _init(spans, insp)
    client = _openai(provider)
    client.chat.completions.create(model="gpt-4o", messages=USER)

    @aid.agent(check_models=False)
    def run():
        return client.chat.completions.create(model="gpt-4o", messages=USER)

    run()
    assert insp.requests == []


def test_openai_chat_redacts_input_and_reply(spans):
    insp, provider = Inspector(**REDACT), Provider(CHAT)
    _init(spans, insp)
    client = _openai(provider)

    @aid.agent
    def run():
        return client.chat.completions.create(
            model="gpt-4o", messages=[{"role": "system", "content": "be nice"}] + USER)

    reply = run()
    assert provider.sent[0]["messages"] == [{"role": "system", "content": "be nice"},
                                            {"role": "user", "content": "card [X]"}]
    assert reply.choices[0].message.content == "card [X]"
    assert type(reply).__name__ == "ChatCompletion"


def test_openai_blocked_input_never_reaches_the_model(spans):
    insp, provider = Inspector(**BLOCK), Provider(CHAT)
    _init(spans, insp, raise_on_block=False)  # automatic checks always raise
    client = _openai(provider)

    @aid.agent
    def run():
        return client.chat.completions.create(model="gpt-4o", messages=USER)

    with pytest.raises(BlockedError):
        run()
    assert provider.sent == []


def test_openai_streaming_inside_agent_is_unsupported(spans):
    insp, provider = Inspector(), Provider(CHAT)
    _init(spans, insp)
    client = _openai(provider)

    @aid.agent
    def run():
        return client.chat.completions.create(model="gpt-4o", messages=USER, stream=True)

    with pytest.raises(UnsupportedError, match="(?i)stream"):
        run()

    @aid.agent
    def run2():
        return client.chat.completions.stream(model="gpt-4o", messages=USER)

    with pytest.raises(UnsupportedError, match="(?i)stream"):
        run2()
    assert provider.sent == []


def test_openai_responses_checked(spans):
    insp, provider = Inspector(), Provider(RESPONSE)
    _init(spans, insp)
    client = _openai(provider)

    @aid.agent
    def run():
        return client.responses.create(model="gpt-4o", instructions="be nice", input="card 4111")

    assert run().output_text == "card 4111"
    assert insp.bodies[0]["step"]["messages"] == [{"role": "system", "content": "be nice"},
                                                  {"role": "user", "content": "card 4111"}]
    assert insp.hooks() == ["pre_model", "post_model"]


def test_openai_responses_redact_string_input(spans):
    insp, provider = Inspector(by_hook={"pre_model": REDACT}), Provider(RESPONSE)
    _init(spans, insp)
    client = _openai(provider)

    @aid.agent
    def run():
        return client.responses.create(model="gpt-4o", input="card 4111")

    run()
    assert provider.sent[0]["input"] == "card [X]"


def test_openai_async_chat_checked(spans):
    insp, provider = Inspector(), Provider(CHAT)
    _init(spans, insp)
    client = _openai(provider, is_async=True)

    @aid.agent
    async def run():
        return await client.chat.completions.create(model="gpt-4o", messages=USER)

    asyncio.run(run())
    assert insp.hooks() == ["pre_model", "post_model"]


def test_model_decorator_inside_agent_checks_once(spans):
    insp, provider = Inspector(), Provider(CHAT)
    _init(spans, insp)
    client = _openai(provider)

    @aid.model
    def ask(messages):
        return client.chat.completions.create(model="gpt-4o", messages=messages)

    @aid.agent
    def run():
        return ask(USER)

    run()
    assert insp.hooks() == ["pre_model", "post_model"]


# --- Anthropic ---------------------------------------------------------------------------


def test_anthropic_messages_checked_with_system(spans):
    insp, provider = Inspector(), Provider(MESSAGE)
    _init(spans, insp)
    client = _anthropic(provider)

    @aid.agent
    def run():
        return client.messages.create(model="claude-x", max_tokens=5, system="be nice",
                                      messages=[{"role": "user", "content": [{"type": "text", "text": "card 4111"}]}])

    run()
    assert insp.bodies[0]["step"]["messages"] == [{"role": "system", "content": "be nice"},
                                                  {"role": "user", "content": "card 4111"}]
    assert insp.hooks() == ["pre_model", "post_model"]


def test_anthropic_redacts_text_blocks_and_reply(spans):
    insp, provider = Inspector(**REDACT), Provider(MESSAGE)
    _init(spans, insp)
    client = _anthropic(provider)

    @aid.agent
    def run():
        return client.messages.create(model="claude-x", max_tokens=5,
                                      messages=[{"role": "user", "content": [{"type": "text", "text": "card 4111"}]}])

    reply = run()
    assert provider.sent[0]["messages"] == [{"role": "user", "content": [{"type": "text", "text": "card [X]"}]}]
    assert reply.content[0].text == "card [X]"


def test_anthropic_streaming_inside_agent_is_unsupported(spans):
    insp, provider = Inspector(), Provider(MESSAGE)
    _init(spans, insp)
    client = _anthropic(provider)

    @aid.agent
    def run():
        return client.messages.create(model="claude-x", max_tokens=5, messages=USER, stream=True)

    with pytest.raises(UnsupportedError):
        run()

    @aid.agent
    def run2():
        return client.messages.stream(model="claude-x", max_tokens=5, messages=USER)

    with pytest.raises(UnsupportedError):
        run2()


# --- Gemini ------------------------------------------------------------------------------


def test_gemini_generate_content_checked_and_redacted(spans, gemini):
    client, provider = gemini
    insp = Inspector(**REDACT)
    _init(spans, insp)

    @aid.agent
    def run():
        return client.models.generate_content(model="gemini-2.5", contents="card 4111")

    reply = run()
    assert insp.bodies[0]["step"]["messages"] == [{"role": "user", "content": "card 4111"}]
    assert "card [X]" in json.dumps(provider.sent[0])
    assert reply.text == "card [X]"


def test_gemini_streaming_and_automatic_function_calling_are_unsupported(spans, gemini):
    client, _ = gemini
    from google.genai import types

    _init(spans, Inspector())

    def get_weather(city: str) -> str:
        return "sunny"

    @aid.agent
    def stream():
        return list(client.models.generate_content_stream(model="gemini-2.5", contents="hi"))

    @aid.agent
    def afc():
        return client.models.generate_content(
            model="gemini-2.5", contents="hi", config=types.GenerateContentConfig(tools=[get_weather]))

    @aid.agent
    def afc_off():
        return client.models.generate_content(model="gemini-2.5", contents="hi", config=types.GenerateContentConfig(
            tools=[get_weather], automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True)))

    with pytest.raises(UnsupportedError, match="(?i)stream"):
        stream()
    with pytest.raises(UnsupportedError, match="automatic function calling"):
        afc()
    afc_off()


# --- Bedrock -----------------------------------------------------------------------------


@pytest.fixture
def bedrock():
    boto3 = pytest.importorskip("boto3")
    from botocore.stub import Stubber

    client = boto3.client("bedrock-runtime", region_name="us-west-2",
                          aws_access_key_id="x", aws_secret_access_key="x")
    stub = Stubber(client)
    stub.activate()
    return client, stub


CONVERSE = {
    "output": {"message": {"role": "assistant", "content": [{"text": "card 4111"}]}},
    "stopReason": "end_turn",
    "usage": {"inputTokens": 3, "outputTokens": 1, "totalTokens": 4},
    "metrics": {"latencyMs": 1},
}


def test_bedrock_converse_checked_and_redacted(spans, bedrock):
    client, stub = bedrock
    insp = Inspector(**REDACT)
    _init(spans, insp)
    stub.add_response("converse", CONVERSE, {
        "modelId": "m", "messages": [{"role": "user", "content": [{"text": "card [X]"}]}],
        "system": [{"text": "be nice"}]})

    @aid.agent
    def run():
        return client.converse(modelId="m", system=[{"text": "be nice"}],
                               messages=[{"role": "user", "content": [{"text": "card 4111"}]}])

    reply = run()
    assert insp.bodies[0]["step"]["messages"] == [{"role": "system", "content": "be nice"},
                                                  {"role": "user", "content": "card 4111"}]
    assert reply["output"]["message"]["content"][0]["text"] == "card [X]"
    stub.assert_no_pending_responses()


def test_bedrock_streaming_is_unsupported_and_invoke_model_is_unchecked(spans, bedrock, caplog):
    client, stub = bedrock
    _init(spans, Inspector())
    stub.add_response("invoke_model", {"body": b"{}", "contentType": "application/json"})

    @aid.agent
    def stream():
        return client.converse_stream(modelId="m", messages=USER_BEDROCK)

    @aid.agent
    def invoke():
        return client.invoke_model(modelId="m", body=b"{}")

    with pytest.raises(UnsupportedError, match="(?i)stream"):
        stream()
    with caplog.at_level(logging.WARNING, logger="aidefense.v2"):
        invoke()
    assert "isn't checked" in caplog.text
    agent_span = spans.by_name()["invoke_agent invoke"]
    assert agent_span.attributes["aidefense.unchecked"] is True


USER_BEDROCK = [{"role": "user", "content": [{"text": "hi"}]}]


# --- safety net ---------------------------------------------------------------------------


def test_raw_model_request_is_flagged(spans, caplog):
    insp, provider = Inspector(), Provider(CHAT)
    _init(spans, insp)
    client = _openai(provider)

    @aid.agent
    def run():
        return client.post("/chat/completions", cast_to=object, body={"model": "gpt-4o", "messages": USER})

    with caplog.at_level(logging.WARNING, logger="aidefense.v2"):
        run()
    assert "isn't checked" in caplog.text
    assert insp.requests == []
    assert spans.by_name()["invoke_agent run"].attributes["aidefense.unchecked"] is True


def test_strict_raises_on_unchecked_model_request(spans):
    insp, provider = Inspector(), Provider(CHAT)
    _init(spans, insp, strict=True)
    client = _openai(provider)

    @aid.agent
    def run():
        return client.post("/chat/completions", cast_to=object, body={"model": "gpt-4o", "messages": USER})

    with pytest.raises(UnsupportedError, match="isn't checked"):
        run()
    assert provider.sent == []


def test_other_requests_are_not_flagged(spans, caplog):
    insp = Inspector()
    provider = Provider({"object": "list", "data": [{"object": "embedding", "index": 0, "embedding": [0.1]}], "model": "e", "usage": {"prompt_tokens": 1, "total_tokens": 1}})
    _init(spans, insp, strict=True)
    client = _openai(provider)

    @aid.agent
    def run():
        return client.embeddings.create(model="e", input="hi")

    run()  # no error under strict


# --- lifecycle ----------------------------------------------------------------------------


def test_shutdown_restores_the_libraries(spans):
    pytest.importorskip("openai")
    from openai.resources.chat.completions import Completions

    original = Completions.create
    insp, provider = Inspector(), Provider(CHAT)
    _init(spans, insp)

    @aid.agent
    def run():
        return _openai(provider).chat.completions.create(model="gpt-4o", messages=USER)

    run()
    assert Completions.create is not original
    aid.shutdown()
    assert Completions.create is original


def test_checks_work_with_instrumentation_on(spans):
    pytest.importorskip("opentelemetry.instrumentation.openai_v2")
    insp, provider = Inspector(), Provider(CHAT)
    aid.init(KEY, base_url=BASE, tracer_provider=spans.provider, instrument=["openai"], check_models=True,
             http_client=insp.sync_client())
    client = _openai(provider)

    @aid.agent
    def run():
        return client.chat.completions.create(model="gpt-4o", messages=USER)

    run()
    assert insp.hooks() == ["pre_model", "post_model"]
    names = set(spans.by_name())
    assert {"invoke_agent run", "chat gpt-4o"} <= names


# --- review follow-ups -------------------------------------------------------------------


def _run_agent_once(spans, insp, **kw):
    _init(spans, insp, **kw)

    @aid.agent
    def warm():
        return None

    warm()  # installs the hooks


def test_async_realtime_connect_still_works_outside_agents(spans):
    openai = pytest.importorskip("openai")
    _run_agent_once(spans, Inspector())
    manager = openai.AsyncOpenAI(api_key="x").responses.connect()
    assert hasattr(manager, "__aenter__")


def test_anthropic_tool_result_turn_is_redacted(spans):
    insp, provider = Inspector(by_hook={"pre_model": REDACT}), Provider(MESSAGE)
    _init(spans, insp)
    client = _anthropic(provider)
    messages = [
        {"role": "user", "content": "look it up"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "lookup", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "card 4111"}]},
    ]

    @aid.agent
    def run():
        return client.messages.create(model="claude-x", max_tokens=5, messages=messages)

    run()
    assert provider.sent[0]["messages"][-1]["content"] == [
        {"type": "tool_result", "tool_use_id": "t1", "content": "card [X]"}]


def test_bedrock_tool_result_turn_is_redacted(spans, bedrock):
    client, stub = bedrock
    insp = Inspector(by_hook={"pre_model": REDACT})
    _init(spans, insp)
    sent = [
        {"role": "user", "content": [{"text": "look it up"}]},
        {"role": "assistant", "content": [{"toolUse": {"toolUseId": "t1", "name": "lookup", "input": {}}}]},
        {"role": "user", "content": [{"toolResult": {"toolUseId": "t1", "content": [{"text": "card [X]"}]}}]},
    ]
    stub.add_response("converse", CONVERSE, {"modelId": "m", "messages": sent})

    @aid.agent
    def run():
        original = [dict(m) for m in sent[:2]] + [
            {"role": "user", "content": [{"toolResult": {"toolUseId": "t1", "content": [{"text": "card 4111"}]}}]}]
        return client.converse(modelId="m", messages=original)

    run()
    stub.assert_no_pending_responses()


def test_install_keeps_going_past_a_broken_library(spans, monkeypatch, caplog):
    from aidefense.v2 import _hooks

    real = _hooks.importlib.import_module

    def broken(name, *a, **k):
        if name.startswith("anthropic"):
            raise RuntimeError("broken package")
        return real(name, *a, **k)

    monkeypatch.setattr(_hooks.importlib, "import_module", broken)
    _hooks.install()
    try:
        from google.genai.models import Models

        assert any(cls is Models for cls, *_ in _hooks._installed)
        assert "broken package" in caplog.text
    finally:
        _hooks.uninstall()


def test_anthropic_batches_are_flagged(spans):
    insp = Inspector()
    _init(spans, insp, strict=True)
    client = _anthropic(Provider({"id": "b", "type": "message_batch"}))

    @aid.agent
    def run():
        return client.post("/v1/messages/batches", cast_to=object, body={"requests": []})

    with pytest.raises(UnsupportedError, match="isn't checked"):
        run()


def test_shutdown_keeps_instrumentation_added_after_the_hooks(spans):
    pytest.importorskip("opentelemetry.instrumentation.openai_v2")
    from openai.resources.chat.completions import Completions
    from opentelemetry.instrumentation.openai_v2 import OpenAIInstrumentor

    _run_agent_once(spans, Inspector())
    instrumentor = OpenAIInstrumentor()
    instrumentor.instrument(tracer_provider=spans.provider)
    try:
        wrapped = Completions.__dict__["create"]
        aid.shutdown()
        assert Completions.__dict__["create"] is wrapped  # the app's wrapper is still there
    finally:
        instrumentor.uninstrument()
