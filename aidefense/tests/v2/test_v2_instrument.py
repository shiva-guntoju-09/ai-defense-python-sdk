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

"""init(instrument=...): turning on OpenTelemetry instrumentation for model libraries."""

import importlib

import pytest

import aidefense.v2 as aid
from aidefense.v2 import _instrument

from .conftest import BASE, KEY

httpx = pytest.importorskip("httpx")


def _instrumentor(name):
    module, cls = _instrument.LIBRARIES[name].module, _instrument.LIBRARIES[name].instrumentor
    return getattr(importlib.import_module(module), cls)()


def _init(spans, **kw):
    return aid.init(KEY, base_url=BASE, inspect=False, tracer_provider=spans.provider, **kw)


def _chat_reply(request):
    return httpx.Response(200, json={
        "id": "c", "object": "chat.completion", "created": 0, "model": "gpt-4o",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "hi"}}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
    })


def test_named_library_is_instrumented_and_undone_on_shutdown(spans):
    pytest.importorskip("opentelemetry.instrumentation.openai_v2")
    _init(spans, instrument=["openai"])
    assert _instrumentor("openai").is_instrumented_by_opentelemetry
    assert not _instrumentor("bedrock").is_instrumented_by_opentelemetry
    aid.shutdown()
    assert not _instrumentor("openai").is_instrumented_by_opentelemetry


def test_model_call_span_goes_to_our_provider(spans):
    openai = pytest.importorskip("openai")
    pytest.importorskip("opentelemetry.instrumentation.openai_v2")
    _init(spans, instrument=["openai"])
    client = openai.OpenAI(api_key="x", http_client=httpx.Client(transport=httpx.MockTransport(_chat_reply)))
    with aid.session("conv-1"):
        client.chat.completions.create(model="gpt-4o", messages=[{"role": "user", "content": "hello"}])
    chat = spans.by_name()["chat gpt-4o"]
    assert chat.attributes["gen_ai.conversation.id"] == "conv-1"
    assert chat.attributes["gen_ai.request.model"] == "gpt-4o"


def test_default_instruments_every_installed_library(spans):
    _init(spans)
    on = [name for name in _instrument.LIBRARIES if _instrument.available(name)]
    assert on, "the test venv has the instrumentation packages"
    assert all(_instrumentor(name).is_instrumented_by_opentelemetry for name in on)
    aid.shutdown()
    assert not any(_instrumentor(name).is_instrumented_by_opentelemetry for name in on)


def test_empty_list_instruments_nothing(spans):
    _init(spans, instrument=[])
    assert not any(
        _instrumentor(name).is_instrumented_by_opentelemetry
        for name in _instrument.LIBRARIES if _instrument.available(name)
    )


def test_unknown_library_name():
    with pytest.raises(aid.ConfigurationError, match="Unknown library 'cohere'.*openai"):
        aid.init(KEY, base_url=BASE, inspect=False, instrument=["cohere"])
    from aidefense.v2 import _runtime

    assert _runtime._default is None


def test_missing_instrumentation_package_names_the_pip_install(monkeypatch):
    real = importlib.import_module

    def no_openai_v2(name, *args, **kwargs):
        if name == "opentelemetry.instrumentation.openai_v2":
            raise ImportError(name)
        return real(name, *args, **kwargs)

    monkeypatch.setattr(_instrument.importlib, "import_module", no_openai_v2)
    with pytest.raises(aid.ConfigurationError, match="pip install opentelemetry-instrumentation-openai-v2"):
        aid.init(KEY, base_url=BASE, inspect=False, instrument=["openai"])


def test_default_skips_missing_packages_quietly(spans, monkeypatch):
    real = importlib.import_module

    def no_openai_v2(name, *args, **kwargs):
        if name == "opentelemetry.instrumentation.openai_v2":
            raise ImportError(name)
        return real(name, *args, **kwargs)

    monkeypatch.setattr(_instrument.importlib, "import_module", no_openai_v2)
    _init(spans)  # no error


def test_library_the_app_instrumented_is_left_alone(spans):
    pytest.importorskip("opentelemetry.instrumentation.openai_v2")
    instrumentor = _instrumentor("openai")
    instrumentor.instrument(tracer_provider=spans.provider)
    try:
        _init(spans, instrument=["openai"])
        aid.shutdown()
        assert instrumentor.is_instrumented_by_opentelemetry
    finally:
        instrumentor.uninstrument()


def test_instrument_needs_tracing():
    with pytest.raises(aid.ConfigurationError, match="tracing"):
        aid.init(KEY, base_url=BASE, tracing=False, instrument=["openai"])


def test_capture_content_off_hides_openinference_content(spans, monkeypatch):
    pytest.importorskip("openinference.instrumentation.anthropic")
    seen = {}
    cls = type(_instrumentor("anthropic"))
    real = cls._instrument

    def spy(self, **kwargs):
        seen.update(kwargs)
        return real(self, **kwargs)

    monkeypatch.setattr(cls, "_instrument", spy)
    _init(spans, instrument=["anthropic"], capture_content=False)
    assert seen["tracer_provider"] is spans.provider
    assert seen["config"].hide_inputs and seen["config"].hide_outputs
    assert seen["config"].enable_genai_semconv  # Splunk AO reads only gen_ai.*


def test_anthropic_spans_carry_genai_attributes(spans):
    anthropic = pytest.importorskip("anthropic")
    httpx2 = pytest.importorskip("httpx2")
    pytest.importorskip("openinference.instrumentation.anthropic")

    def reply(request):
        return httpx2.Response(200, json={
            "id": "m", "type": "message", "role": "assistant", "model": "claude-x", "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 3, "output_tokens": 1},
            "content": [{"type": "text", "text": "hi"}]})

    _init(spans, instrument=["anthropic"])
    client = anthropic.Anthropic(api_key="x", http_client=httpx2.Client(transport=httpx2.MockTransport(reply)))
    client.messages.create(model="claude-x", max_tokens=5, messages=[{"role": "user", "content": "hello"}])
    span = spans.finished()[0]
    assert span.attributes["gen_ai.request.model"] == "claude-x"
    assert "gen_ai.input.messages" in span.attributes


def test_capture_content_sets_gemini_mode(spans, monkeypatch):
    pytest.importorskip("opentelemetry.instrumentation.google_genai")
    from opentelemetry.util.genai.types import ContentCapturingMode

    seen = {}
    cls = type(_instrumentor("google_genai"))
    real = cls._instrument

    def spy(self, **kwargs):
        seen.update(kwargs)
        return real(self, **kwargs)

    monkeypatch.setattr(cls, "_instrument", spy)
    _init(spans, instrument=["google_genai"])
    assert seen["content_capturing_mode"] is ContentCapturingMode.SPAN_ONLY


def _broken_instrument(monkeypatch, name):
    cls = type(_instrumentor(name))

    def boom(self, **kwargs):
        raise TypeError("incompatible versions")

    monkeypatch.setattr(cls, "_instrument", boom)


def test_default_skips_a_library_whose_instrumentation_fails(spans, monkeypatch, caplog):
    pytest.importorskip("opentelemetry.instrumentation.botocore")
    _broken_instrument(monkeypatch, "bedrock")
    _init(spans)  # the app still starts
    assert "bedrock" in caplog.text and "incompatible versions" in caplog.text


def test_named_library_whose_instrumentation_fails_raises(spans, monkeypatch):
    pytest.importorskip("opentelemetry.instrumentation.botocore")
    _broken_instrument(monkeypatch, "bedrock")
    with pytest.raises(aid.ConfigurationError, match="bedrock.*incompatible versions"):
        _init(spans, instrument=["bedrock"])
