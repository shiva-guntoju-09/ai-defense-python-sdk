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

"""Settings for the AI Defense 2.0 SDK: arguments first, then environment, then defaults."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit

from ..config import Config
from .errors import ConfigurationError

API_KEY_ENV = "AI_DEFENSE_AGENT_API_KEY"
REGION_ENV = "AI_DEFENSE_REGION"
BASE_URL_ENV = "AI_DEFENSE_BASE_URL"
DEFAULT_REGION = "us-west-2"


@dataclass(frozen=True)
class Connection:
    """Where and how to reach AI Defense."""

    api_key: str
    base_url: str
    fail_open: bool
    timeout: float

    def __repr__(self) -> str:  # keep the key out of logs and tracebacks
        return f"Connection(base_url={self.base_url!r}, fail_open={self.fail_open}, timeout={self.timeout})"


_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _is_local_http(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.scheme.lower() == "http" and (parsed.hostname or "") in _LOOPBACK_HOSTS


def resolve_connection(
    api_key: Optional[str] = None,
    region: Optional[str] = None,
    base_url: Optional[str] = None,
    fail_open: bool = False,
    timeout: float = 10.0,
) -> Connection:
    api_key = api_key or os.environ.get(API_KEY_ENV)
    if not api_key:
        raise ConfigurationError(f"An agent API key is required: pass api_key or set {API_KEY_ENV}.")
    base_url = base_url or os.environ.get(BASE_URL_ENV)
    if not base_url:
        region = region or os.environ.get(REGION_ENV) or DEFAULT_REGION
        region = Config._SHORT_REGION_MAP.get(region, region)
        if region not in Config.RUNTIME_REGION_ENDPOINTS:
            regions = ", ".join(sorted(Config.RUNTIME_REGION_ENDPOINTS))
            raise ConfigurationError(f"Unknown region {region!r}. Use one of: {regions}.")
        base_url = Config.RUNTIME_REGION_ENDPOINTS[region]
    if urlsplit(base_url).scheme.lower() != "https" and not _is_local_http(base_url):
        raise ConfigurationError(
            "base_url must use https:// (plain http:// is only allowed for localhost, so the API key "
            "is never sent in clear text)"
        )
    if timeout <= 0:
        raise ConfigurationError("timeout must be greater than 0")
    return Connection(api_key=api_key, base_url=base_url.rstrip("/"), fail_open=fail_open, timeout=timeout)
