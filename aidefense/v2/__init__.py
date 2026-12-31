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

"""AI Defense 2.0 for agents: traces and checks with one agent API key.

Install with ``pip install "cisco-aidefense-sdk[v2]"``.

    import aidefense.v2 as aid

    aid.init(service_name="mail-agent")   # reads AI_DEFENSE_AGENT_API_KEY
    with aid.session(conversation_id):
        ...
"""

try:
    import httpx  # noqa: F401
    import opentelemetry.exporter.otlp.proto.http  # noqa: F401
    import opentelemetry.sdk  # noqa: F401
except ImportError as exc:  # pragma: no cover
    raise ImportError('aidefense.v2 needs the v2 extra: pip install "cisco-aidefense-sdk[v2]"') from exc

from ._checks import Action, Destination, InspectResult
from ._propagation import AIDefenseMiddleware
from ._runtime import (
    agent,
    ainspect_model_input,
    ainspect_model_output,
    ainspect_tool_call,
    ainspect_tool_result,
    init,
    inspect_model_input,
    inspect_model_output,
    inspect_tool_call,
    inspect_tool_result,
    model,
    record_model_call,
    session,
    shutdown,
    tool,
    wrap_mcp,
)
from ._tracing import Session, current_session_id
from .client import AIDefense, AsyncAIDefense
from .errors import (
    AIDefenseError,
    APIError,
    AuthenticationError,
    BlockedError,
    ConfigurationError,
    InternalServerError,
    InvalidRequestError,
    NotInitializedError,
    PermissionDeniedError,
    RequestTooLargeError,
    ServiceUnavailableError,
    UnsupportedError,
)

__all__ = [
    "AIDefenseMiddleware",
    "init",
    "shutdown",
    "session",
    "current_session_id",
    "agent",
    "tool",
    "model",
    "record_model_call",
    "wrap_mcp",
    "inspect_model_input",
    "inspect_model_output",
    "inspect_tool_call",
    "inspect_tool_result",
    "ainspect_model_input",
    "ainspect_model_output",
    "ainspect_tool_call",
    "ainspect_tool_result",
    "AIDefense",
    "AsyncAIDefense",
    "Session",
    "Action",
    "Destination",
    "InspectResult",
    "AIDefenseError",
    "APIError",
    "AuthenticationError",
    "BlockedError",
    "ConfigurationError",
    "InternalServerError",
    "InvalidRequestError",
    "NotInitializedError",
    "PermissionDeniedError",
    "RequestTooLargeError",
    "ServiceUnavailableError",
    "UnsupportedError",
]
