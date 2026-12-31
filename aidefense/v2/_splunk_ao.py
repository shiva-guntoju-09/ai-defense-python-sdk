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

"""The only place the SDK touches splunk_ao.

splunk_ao's public session API (``splunk_ao_context.set_session``) first creates
its logger, and the logger only starts when Splunk AO deployment settings are in
the environment. So the SDK uses two names splunk_ao doesn't export:

- ``splunk_ao.otel.SplunkAOSpanProcessor`` with its ``_exporter`` argument, which
  writes ``gen_ai.conversation.id`` on every span and exports through our exporter;
- ``splunk_ao.session_context.set_session_context``, which sets the session that
  processor reads.

The splunk_ao team has been asked to keep them stable. If they change, ``init``
fails here with a clear message instead of exporting spans without sessions.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from importlib import metadata
from typing import Any, Callable, Optional

from .errors import ConfigurationError


@dataclass(frozen=True)
class SplunkAO:
    span_processor: Any  # SplunkAOSpanProcessor class
    set_session_context: Callable[[Optional[str]], None]


_loaded: Optional[SplunkAO] = None


def _version() -> str:
    try:
        return metadata.version("splunk-ao")
    except metadata.PackageNotFoundError:
        return "not installed"


def load() -> SplunkAO:
    """Import the splunk_ao pieces the SDK needs, or raise ConfigurationError."""
    global _loaded
    if _loaded is not None:
        return _loaded
    try:
        from splunk_ao.otel import SplunkAOSpanProcessor
        from splunk_ao.session_context import set_session_context
    except ImportError as exc:
        raise ConfigurationError(
            f"AI Defense tracing needs splunk-ao 0.10 or later (found: {_version()}): {exc}. "
            'Install it with: pip install "cisco-aidefense-sdk[v2]"'
        ) from exc
    if "_exporter" not in inspect.signature(SplunkAOSpanProcessor.__init__).parameters:
        raise ConfigurationError(
            f"splunk-ao {_version()} is not supported: SplunkAOSpanProcessor no longer takes _exporter."
        )
    _loaded = SplunkAO(span_processor=SplunkAOSpanProcessor, set_session_context=set_session_context)
    return _loaded
