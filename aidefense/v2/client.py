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

"""AI Defense 2.0 instances.

Most apps use the module functions (``aidefense.v2.init`` and friends), which run
on a default instance. Create an instance yourself to run checks with a second
key, or to keep global state out of a test. Instances don't set up tracing:
``init`` does that once per process, and every instance's spans go there.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence

from . import _checks, _decorators
from ._checks import InspectResult, Transport
from ._settings import resolve_connection
from ._tracing import Session


@dataclass(frozen=True)
class Options:
    """Behaviour settings shared by ``init`` and instances."""

    inspect: bool = True
    raise_on_block: bool = True
    check_models: bool = False
    strict: bool = False
    capture_content: bool = True


class _Core:
    """Settings, transport and the request side of the checks. Sync and async
    instances add the public check methods on top."""

    def __init__(self, api_key, region, base_url, fail_open, timeout, http_client, async_http_client,
                 options: Options):
        self._connection = resolve_connection(api_key, region, base_url, fail_open, timeout)
        self.options = options
        self._transport = Transport(
            self._connection.base_url, self._connection.api_key, fail_open=fail_open, timeout=timeout,
            http_client=http_client, async_http_client=async_http_client,
        )

    @property
    def base_url(self) -> str:
        return self._connection.base_url

    @property
    def fail_open(self) -> bool:
        return self._connection.fail_open

    def session(self, session_id: Optional[str] = None) -> Session:
        """Open a session for one conversation. Use it with ``with`` or ``async with``."""
        return Session(session_id)

    # Decorators and recording. They resolve to this instance when the function runs.

    def agent(self, name=None, *, check_models: Optional[bool] = None):
        """Trace a function as one agent run: ``@defense.agent("mail-agent")``. Model and MCP
        calls inside it are checked automatically. See :func:`aidefense.v2.agent`."""
        return _decorators.agent(lambda: self, name, check_models=check_models)

    def tool(self, name=None, *, destination: Optional[Dict[str, Any]] = None):
        """Check and trace a tool: ``@defense.tool``. See :func:`aidefense.v2.tool`."""
        return _decorators.tool(lambda: self, name, destination=destination)

    def model(self, func=None, *, messages: Optional[str] = None, destination: Optional[Dict[str, Any]] = None):
        """Check a function that calls a model: ``@defense.model``. See :func:`aidefense.v2.model`."""
        return _decorators.model(lambda: self, func, messages=messages, destination=destination)

    def wrap_mcp(self, session: Any, server_url: str, *, server_name: Optional[str] = None) -> Any:
        """Check and trace this MCP session's tool calls, resource reads and prompts, anywhere."""
        from ._mcp import WrappedMCP

        return WrappedMCP(lambda: self, session, server_url, server_name)

    def record_model_call(self, input, response=None, **kwargs) -> None:
        """Write a model span yourself. See :func:`aidefense.v2.record_model_call`."""
        _decorators.record_model_call(self, input, response, **kwargs)

    # The two halves of every check: build the request, then decide what to do with the result.

    def _finish(self, result: InspectResult, raise_on_block: Optional[bool]) -> InspectResult:
        should_raise = self.options.raise_on_block if raise_on_block is None else raise_on_block
        if should_raise:
            result.raise_if_blocked()
        return result

    def _run(self, body: Dict[str, Any], raise_on_block: Optional[bool]) -> InspectResult:
        if not self.options.inspect:
            return InspectResult.not_checked(body["step"]["id"])
        return self._finish(self._transport.send(body), raise_on_block)

    async def _arun(self, body: Dict[str, Any], raise_on_block: Optional[bool]) -> InspectResult:
        if not self.options.inspect:
            return InspectResult.not_checked(body["step"]["id"])
        return self._finish(await self._transport.asend(body), raise_on_block)

    # Shared argument handling, so the sync and async methods can't drift apart.

    @staticmethod
    def _model_input(messages, history, tools, destination, user, step_id):
        return _checks.model_input_request(
            messages, history=history, tools=tools, destination=destination, user=user, step_id=step_id
        )

    @staticmethod
    def _model_output(reply, history, tools, destination, user, step_id):
        return _checks.model_output_request(
            reply, history=history, tools=tools, destination=destination, user=user, step_id=step_id
        )

    @staticmethod
    def _tool_call(name, arguments, call_id, history, destination, user, step_id):
        return _checks.tool_call_request(
            name, arguments, call_id=call_id, history=history, destination=destination, user=user, step_id=step_id
        )

    @staticmethod
    def _tool_result(name, result, call_id, history, destination, user, step_id):
        return _checks.tool_result_request(
            name, result, call_id=call_id, history=history, destination=destination, user=user, step_id=step_id
        )


_INSTANCE_ARGS = """
    Args:
        api_key: The agent API key. Defaults to ``AI_DEFENSE_AGENT_API_KEY``.
        region: Region of the AI Defense tenant (``us-west-2``, ``eu-central-1``,
            ``ap-northeast-1``, ``me-central-1``, or ``us``/``eu``/``apj``).
            Defaults to ``AI_DEFENSE_REGION``, then ``us-west-2``.
        base_url: Overrides the region's endpoint. Defaults to ``AI_DEFENSE_BASE_URL``.
        inspect: Run checks. With ``False`` every check returns an Allow result
            marked ``skipped`` without calling AI Defense.
        raise_on_block: Raise :class:`~aidefense.v2.errors.BlockedError` when a check
            blocks. Each check can override it.
        check_models: Check supported model clients inside agents automatically.
        strict: Raise when a model request inside an agent isn't checked.
        capture_content: Include prompts, replies and tool arguments in spans.
        fail_open: When AI Defense is unavailable (503 or a network error), allow the
            step and mark the result ``degraded``. A 500 always raises.
        timeout: Seconds per check.
        http_client: An ``httpx.Client`` for sync checks (proxies, custom TLS).
        async_http_client: An ``httpx.AsyncClient`` for async checks. Give the
            client for each kind of check you run: a given client is never
            bypassed, so a sync check with only an async client given raises
            ``ConfigurationError`` (and the other way round).
"""


class AIDefense(_Core):
    __doc__ = "Synchronous AI Defense 2.0 instance. Async checks have an ``a`` prefix.\n" + _INSTANCE_ARGS

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        region: Optional[str] = None,
        base_url: Optional[str] = None,
        inspect: bool = True,
        raise_on_block: bool = True,
        check_models: bool = False,
        strict: bool = False,
        capture_content: bool = True,
        fail_open: bool = False,
        timeout: float = 10.0,
        http_client: Any = None,
        async_http_client: Any = None,
    ):
        super().__init__(api_key, region, base_url, fail_open, timeout, http_client, async_http_client,
                         Options(inspect, raise_on_block, check_models, strict, capture_content))

    def inspect_model_input(self, messages, history: Optional[Sequence] = None, tools: Optional[Sequence] = None,
                            destination: Optional[Dict] = None, *, raise_on_block: Optional[bool] = None,
                            user: Optional[str] = None, step_id: Optional[str] = None) -> InspectResult:
        """Check the messages about to be sent to the model. A string is one user message."""
        return self._run(self._model_input(messages, history, tools, destination, user, step_id), raise_on_block)

    def inspect_model_output(self, response_or_message, history: Optional[Sequence] = None,
                             destination: Optional[Dict] = None, *, tools: Optional[Sequence] = None,
                             raise_on_block: Optional[bool] = None, user: Optional[str] = None,
                             step_id: Optional[str] = None) -> InspectResult:
        """Check the model's reply, including the tool calls it asked for. Takes a message
        dict, a string, or an OpenAI, Anthropic, Gemini or Bedrock response as is."""
        body = self._model_output(response_or_message, history, tools, destination, user, step_id)
        return self._run(body, raise_on_block)

    def inspect_tool_call(self, name: str, arguments: Any = None, call_id: Optional[str] = None,
                          destination: Optional[Dict] = None, *, history: Optional[Sequence] = None,
                          raise_on_block: Optional[bool] = None, user: Optional[str] = None,
                          step_id: Optional[str] = None) -> InspectResult:
        """Check a tool call before the tool runs."""
        body = self._tool_call(name, arguments, call_id, history, destination, user, step_id)
        return self._run(body, raise_on_block)

    def inspect_tool_result(self, name: str, result: Any, call_id: Optional[str] = None,
                            destination: Optional[Dict] = None, *, history: Optional[Sequence] = None,
                            raise_on_block: Optional[bool] = None, user: Optional[str] = None,
                            step_id: Optional[str] = None) -> InspectResult:
        """Check what a tool returned, before the model sees it."""
        body = self._tool_result(name, result, call_id, history, destination, user, step_id)
        return self._run(body, raise_on_block)

    async def ainspect_model_input(self, messages, history=None, tools=None, destination=None, *,
                                   raise_on_block=None, user=None, step_id=None) -> InspectResult:
        return await self._arun(self._model_input(messages, history, tools, destination, user, step_id),
                                raise_on_block)

    async def ainspect_model_output(self, response_or_message, history=None, destination=None, *, tools=None,
                                    raise_on_block=None, user=None, step_id=None) -> InspectResult:
        return await self._arun(self._model_output(response_or_message, history, tools, destination, user, step_id),
                                raise_on_block)

    async def ainspect_tool_call(self, name, arguments=None, call_id=None, destination=None, *, history=None,
                                 raise_on_block=None, user=None, step_id=None) -> InspectResult:
        return await self._arun(self._tool_call(name, arguments, call_id, history, destination, user, step_id),
                                raise_on_block)

    async def ainspect_tool_result(self, name, result, call_id=None, destination=None, *, history=None,
                                   raise_on_block=None, user=None, step_id=None) -> InspectResult:
        return await self._arun(self._tool_result(name, result, call_id, history, destination, user, step_id),
                                raise_on_block)

    def close(self) -> None:
        """Release connections."""
        self._transport.close()

    def __enter__(self) -> "AIDefense":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class AsyncAIDefense(_Core):
    __doc__ = "Async AI Defense 2.0 instance: the same methods as :class:`AIDefense`, with checks awaited.\n" \
        + _INSTANCE_ARGS

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        region: Optional[str] = None,
        base_url: Optional[str] = None,
        inspect: bool = True,
        raise_on_block: bool = True,
        check_models: bool = False,
        strict: bool = False,
        capture_content: bool = True,
        fail_open: bool = False,
        timeout: float = 10.0,
        http_client: Any = None,
        async_http_client: Any = None,
    ):
        super().__init__(api_key, region, base_url, fail_open, timeout, http_client, async_http_client,
                         Options(inspect, raise_on_block, check_models, strict, capture_content))

    async def inspect_model_input(self, messages, history=None, tools=None, destination=None, *,
                                  raise_on_block=None, user=None, step_id=None) -> InspectResult:
        """Check the messages about to be sent to the model."""
        return await self._arun(self._model_input(messages, history, tools, destination, user, step_id),
                                raise_on_block)

    async def inspect_model_output(self, response_or_message, history=None, destination=None, *, tools=None,
                                   raise_on_block=None, user=None, step_id=None) -> InspectResult:
        """Check the model's reply, including the tool calls it asked for."""
        return await self._arun(self._model_output(response_or_message, history, tools, destination, user, step_id),
                                raise_on_block)

    async def inspect_tool_call(self, name, arguments=None, call_id=None, destination=None, *, history=None,
                                raise_on_block=None, user=None, step_id=None) -> InspectResult:
        """Check a tool call before the tool runs."""
        return await self._arun(self._tool_call(name, arguments, call_id, history, destination, user, step_id),
                                raise_on_block)

    async def inspect_tool_result(self, name, result, call_id=None, destination=None, *, history=None,
                                  raise_on_block=None, user=None, step_id=None) -> InspectResult:
        """Check what a tool returned, before the model sees it."""
        return await self._arun(self._tool_result(name, result, call_id, history, destination, user, step_id),
                                raise_on_block)

    async def aclose(self) -> None:
        """Release connections."""
        await self._transport.aclose()

    async def __aenter__(self) -> "AsyncAIDefense":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()
