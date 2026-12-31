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

"""Errors raised by the AI Defense 2.0 client."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from ._checks import InspectResult


class AIDefenseError(Exception):
    """Base class for every error this package raises."""


class ConfigurationError(AIDefenseError):
    """The SDK can't start with the given settings or environment."""


class NotInitializedError(AIDefenseError):
    """A module-level function was called before ``aidefense.v2.init()``."""


class UnsupportedError(AIDefenseError):
    """A call AI Defense can't check, made where checks are required (for example a
    streaming model call inside an agent with model checks on)."""


class BlockedError(AIDefenseError):
    """The step was blocked by policy. ``result`` holds the full :class:`InspectResult`."""

    def __init__(self, result: "InspectResult"):
        self.result = result
        super().__init__(f"Blocked by AI Defense: {result}")


class APIError(AIDefenseError):
    """AI Defense returned an error status."""

    def __init__(self, status_code: int, message: str, request_id: Optional[str] = None):
        self.status_code = status_code
        self.message = message
        self.request_id = request_id
        super().__init__(f"{status_code}: {message}")


class InvalidRequestError(APIError):
    """400: the request was malformed or the hook point and step type do not match."""


class AuthenticationError(APIError):
    """401: the agent API key is missing, invalid, expired or revoked."""


class PermissionDeniedError(APIError):
    """403: the key is not an agent key, or the agent is not allowed to call this API."""


class RequestTooLargeError(APIError):
    """413: the request body is over the size limit."""


class InternalServerError(APIError):
    """500: policy or configuration is broken. Always fails closed."""


class ServiceUnavailableError(APIError):
    """503 or a network failure. Fails open only when the client has ``fail_open=True``."""


_BY_STATUS = {
    400: InvalidRequestError,
    401: AuthenticationError,
    403: PermissionDeniedError,
    413: RequestTooLargeError,
    500: InternalServerError,
    503: ServiceUnavailableError,
}


def error_for_status(status_code: int, message: str, request_id: Optional[str] = None) -> APIError:
    """Map an HTTP status to its error class."""
    return _BY_STATUS.get(status_code, APIError)(status_code, message, request_id)
