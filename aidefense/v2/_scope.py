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

"""Execution-context state: the running agent, and which checks are already handled.

"Each call is checked once": when ``@aid.model`` (or ``@aid.tool``, or a wrapped MCP
session) checks a call itself, the automatic hooks inside it step aside.
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Optional


@dataclass(frozen=True)
class AgentScope:
    core: Any  # the instance whose settings and transport the agent's checks use
    name: str
    check_models: bool


_agent: contextvars.ContextVar[Optional[AgentScope]] = contextvars.ContextVar("aidefense_v2_agent", default=None)
_models_handled: contextvars.ContextVar[bool] = contextvars.ContextVar("aidefense_v2_models_handled", default=False)
_tools_handled: contextvars.ContextVar[bool] = contextvars.ContextVar("aidefense_v2_tools_handled", default=False)


def current_agent() -> Optional[AgentScope]:
    return _agent.get()


@contextmanager
def agent_scope(scope: AgentScope) -> Iterator[AgentScope]:
    token = _agent.set(scope)
    try:
        yield scope
    finally:
        _agent.reset(token)


def models_handled() -> bool:
    """A model check is already running around this call."""
    return _models_handled.get()


def tools_handled() -> bool:
    """A tool check is already running around this call."""
    return _tools_handled.get()


@contextmanager
def handling_models() -> Iterator[None]:
    token = _models_handled.set(True)
    try:
        yield
    finally:
        _models_handled.reset(token)


@contextmanager
def handling_tools() -> Iterator[None]:
    token = _tools_handled.set(True)
    try:
        yield
    finally:
        _tools_handled.reset(token)
