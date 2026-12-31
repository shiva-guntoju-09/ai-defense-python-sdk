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

"""Turning on OpenTelemetry instrumentation for model libraries (``init(instrument=...)``).

The instrumentation packages are the community ones, installed by the app. AI Defense
only turns them on with its tracer provider and turns them off again on shutdown.
Libraries the app instrumented itself are left alone.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

from .errors import ConfigurationError

logger = logging.getLogger("aidefense.v2")


@dataclass(frozen=True)
class Library:
    target: str  # the module the library installs
    module: str  # the instrumentation module
    instrumentor: str
    package: str  # pip name of the instrumentation package
    options: str  # how capture_content is passed: "genai_mode", "openinference" or "" (env vars only)


LIBRARIES: Dict[str, Library] = {
    "openai": Library("openai", "opentelemetry.instrumentation.openai_v2", "OpenAIInstrumentor",
                      "opentelemetry-instrumentation-openai-v2", ""),
    "google_genai": Library("google.genai", "opentelemetry.instrumentation.google_genai",
                            "GoogleGenAiSdkInstrumentor", "opentelemetry-instrumentation-google-genai",
                            "genai_mode"),
    "bedrock": Library("botocore", "opentelemetry.instrumentation.botocore", "BotocoreInstrumentor",
                       "opentelemetry-instrumentation-botocore", ""),
    "anthropic": Library("anthropic", "openinference.instrumentation.anthropic", "AnthropicInstrumentor",
                         "openinference-instrumentation-anthropic", "openinference"),
    "langchain": Library("langchain_core", "openinference.instrumentation.langchain", "LangChainInstrumentor",
                         "openinference-instrumentation-langchain", "openinference"),
}


def _installed(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def _instrumentor(lib: Library):
    """The library's instrumentor (instrumentors are singletons), or None if its package is missing
    or can't be imported (often a version mismatch with opentelemetry-util-genai)."""
    try:
        module = importlib.import_module(lib.module)
    except ImportError as exc:
        logger.debug("Can't import %s: %s", lib.module, exc)
        return None
    return getattr(module, lib.instrumentor)()


def available(name: str) -> bool:
    """Whether both the library and its instrumentation package are installed."""
    lib = LIBRARIES[name]
    return _installed(lib.target) and _instrumentor(lib) is not None


def _options(lib: Library, capture_content: bool) -> Dict[str, Any]:
    if lib.options == "genai_mode":
        from opentelemetry.util.genai.types import ContentCapturingMode

        mode = ContentCapturingMode.SPAN_ONLY if capture_content else ContentCapturingMode.NO_CONTENT
        return {"content_capturing_mode": mode}
    if lib.options == "openinference":
        from openinference.instrumentation import TraceConfig

        # Splunk AO reads only the OpenTelemetry GenAI attributes (gen_ai.*).
        return {"config": TraceConfig(hide_inputs=not capture_content, hide_outputs=not capture_content,
                                      enable_genai_semconv=True)}
    return {}


class Instrumented:
    """The instrumentors AI Defense turned on, to turn off on shutdown."""

    def __init__(self, instrumentors: List[Any]):
        self._instrumentors = instrumentors

    def undo(self) -> None:
        for instrumentor in reversed(self._instrumentors):
            try:
                instrumentor.uninstrument()
            except Exception:  # never let one library stop the rest from being undone
                logger.exception("Couldn't turn off %s", type(instrumentor).__name__)
        self._instrumentors = []


def instrument(names: Optional[Sequence[str]], tracer_provider: Any, capture_content: bool) -> Instrumented:
    """Turn on instrumentation for ``names``, or for every installed library when None.

    A library named explicitly must be installed with its instrumentation package.
    """
    explicit = names is not None
    names = list(LIBRARIES) if names is None else list(names)
    unknown = [n for n in names if n not in LIBRARIES]
    if unknown:
        raise ConfigurationError(f"Unknown library {unknown[0]!r} in instrument=. Use any of: {', '.join(LIBRARIES)}.")

    chosen = []
    for name in names:
        lib = LIBRARIES[name]
        instrumentor = _instrumentor(lib)
        if instrumentor is None or not _installed(lib.target):
            if explicit:
                missing = lib.package if instrumentor is None else lib.target.split(".")[0]
                raise ConfigurationError(
                    f"instrument=[{name!r}] needs {missing}: pip install {lib.package}"
                    if instrumentor is None else f"instrument=[{name!r}] needs the {missing} library installed"
                )
            continue
        chosen.append((name, lib, instrumentor))

    turned_on = []
    for name, lib, instrumentor in chosen:
        if instrumentor.is_instrumented_by_opentelemetry:
            logger.debug("%s is already instrumented by the app; leaving it alone", lib.target)
            continue
        try:
            instrumentor.instrument(tracer_provider=tracer_provider, **_options(lib, capture_content))
        except Exception as exc:  # a broken or mismatched instrumentation package
            if explicit:
                Instrumented(turned_on).undo()
                raise ConfigurationError(
                    f"Couldn't instrument {name} with {lib.package}: {type(exc).__name__}: {exc}"
                ) from exc
            logger.warning("Skipping %s: %s failed: %s: %s", name, lib.package, type(exc).__name__, exc)
            continue
        if instrumentor.is_instrumented_by_opentelemetry:
            turned_on.append(instrumentor)
        else:  # the instrumentor refused, usually a version conflict it has logged
            logger.warning("Couldn't instrument %s; see the error logged by %s", lib.target, lib.instrumentor)
    return Instrumented(turned_on)
