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

"""Several agents in one process: nested agents, parallel agents, forked sessions,
and agents that belong to different AI Defense instances."""

import asyncio

import pytest

pytest.importorskip("splunk_ao")

import aidefense.v2 as aid  # noqa: E402
from aidefense.v2 import AIDefense  # noqa: E402
from aidefense.v2._tracing import API_KEY_HEADER  # noqa: E402

from .conftest import BASE, CONV, KEY, Inspector  # noqa: E402


def _init(spans, inspector, **kw):
    return aid.init(KEY, base_url=BASE, tracer_provider=spans.provider, http_client=inspector.sync_client(), **kw)


def _ainit(spans, inspector, **kw):
    return aid.init(KEY, base_url=BASE, tracer_provider=spans.provider, http_client=inspector.async_client(), **kw)


def _sessions(inspector):
    """(hook_point, session id) for every check, in order."""
    return [(b["hook_point"], (b.get("session") or {}).get("session_id")) for b in inspector.bodies]


def test_child_agent_nests_under_parent_and_shares_its_session(spans, inspector):
    _init(spans, inspector)

    @aid.tool
    def lookup(q):
        return f"found {q}"

    @aid.agent("child")
    def child(q):
        return lookup(q), aid.current_session_id()

    @aid.agent("parent")
    def parent(q):
        sid = aid.current_session_id()
        return sid, child(q), aid.current_session_id()

    with aid.session("conv-1"):
        before, (_, in_child), after = parent("x")
    assert before == in_child == after == "conv-1"
    assert _sessions(inspector) == [("pre_tool", "conv-1"), ("post_tool", "conv-1")]

    by_name = spans.by_name()
    p, c, t = by_name["invoke_agent parent"], by_name["invoke_agent child"], by_name["execute_tool lookup"]
    assert c.parent.span_id == p.context.span_id
    assert t.parent.span_id == c.context.span_id
    assert p.context.trace_id == c.context.trace_id == t.context.trace_id
    assert {s.attributes[CONV] for s in (p, c, t)} == {"conv-1"}
    assert p.attributes["gen_ai.agent.name"] == "parent" and c.attributes["gen_ai.agent.name"] == "child"


def test_parallel_agents_keep_their_own_sessions(spans, inspector):
    _ainit(spans, inspector)

    @aid.tool
    async def step(n):
        await asyncio.sleep(0)
        return n

    @aid.agent("worker")
    async def worker(n):
        await asyncio.sleep(0)
        await step(n)
        return aid.current_session_id()

    async def turn(sid, n):
        async with aid.session(sid):
            return await worker(n)

    async def main():
        return await asyncio.gather(turn("conv-a", 1), turn("conv-b", 2))

    assert asyncio.run(main()) == ["conv-a", "conv-b"]
    assert aid.current_session_id() is None

    # each check carries the session of the turn that made it
    calls = {b["session"]["session_id"]: b["step"]["tool"]["arguments"] for b in inspector.bodies
             if b["hook_point"] == "pre_tool"}
    assert calls == {"conv-a": {"n": 1}, "conv-b": {"n": 2}}
    per_turn = {}
    for hook, sid in _sessions(inspector):
        per_turn.setdefault(sid, []).append(hook)
    assert per_turn == {"conv-a": ["pre_tool", "post_tool"], "conv-b": ["pre_tool", "post_tool"]}
    results = {b["session"]["session_id"]: b["step"]["tool"]["result"] for b in inspector.bodies
               if b["hook_point"] == "post_tool"}
    assert results == {"conv-a": 1, "conv-b": 2}  # each result check belongs to its own turn

    finished = spans.finished()
    workers = [s for s in finished if s.name == "invoke_agent worker"]
    assert sorted(w.attributes[CONV] for w in workers) == ["conv-a", "conv-b"]
    assert workers[0].context.trace_id != workers[1].context.trace_id  # separate turns, separate traces
    tools = [s for s in finished if s.name == "execute_tool step"]
    assert len(tools) == 2
    for tool in tools:
        (owner,) = [w for w in workers if w.context.span_id == tool.parent.span_id]
        assert tool.attributes[CONV] == owner.attributes[CONV]


def test_forked_session_inside_an_agent_restores_the_parent_session(spans, inspector):
    """A side chat: the parent opens its own session for a child agent, and gets its
    session back when the child finishes. One trace, two conversations."""
    _init(spans, inspector)

    @aid.tool
    def note(text):
        return text

    @aid.agent("side-chat")
    def side_chat():
        note("in side chat")
        return aid.current_session_id()

    @aid.agent("main")
    def main_agent():
        note("before")
        with aid.session("side-1"):
            forked = side_chat()
        note("after")
        return forked, aid.current_session_id()

    with aid.session("conv-main"):
        forked, resumed = main_agent()
    assert (forked, resumed) == ("side-1", "conv-main")
    assert _sessions(inspector) == [
        ("pre_tool", "conv-main"), ("post_tool", "conv-main"),
        ("pre_tool", "side-1"), ("post_tool", "side-1"),
        ("pre_tool", "conv-main"), ("post_tool", "conv-main"),
    ]

    finished = spans.finished()
    main_span = next(s for s in finished if s.name == "invoke_agent main")
    side_span = next(s for s in finished if s.name == "invoke_agent side-chat")
    notes = [s for s in finished if s.name == "execute_tool note"]
    assert main_span.attributes[CONV] == "conv-main" and side_span.attributes[CONV] == "side-1"
    assert side_span.parent.span_id == main_span.context.span_id
    assert {s.context.trace_id for s in finished} == {main_span.context.trace_id}
    assert sorted(n.attributes[CONV] for n in notes) == ["conv-main", "conv-main", "side-1"]


def test_agents_of_different_instances_check_with_their_own_keys(spans):
    """A tool's checks go out with the key of the instance the tool belongs to, whichever
    agent calls it, in either direction of nesting. Tracing is per process today: every
    span goes to the one export set up by init, whatever instance the agent belongs to,
    and a nested agent of another instance stays in the caller's trace."""
    key_a, key_b = "a" * 64, "b" * 64
    module_insp, insp_a, insp_b = Inspector(), Inspector(), Inspector()
    _init(spans, module_insp)
    billing = AIDefense(key_a, base_url=BASE, http_client=insp_a.sync_client())
    support = AIDefense(key_b, base_url=BASE, http_client=insp_b.sync_client())

    @billing.tool
    def refund(amount):
        return "ok"

    @support.tool
    def open_ticket(subject):
        return "T-1"

    @support.agent("support-agent")
    def support_agent(subject):
        refund(0)  # another instance's tool, called inside this instance's agent
        return open_ticket(subject)

    @billing.agent("billing-agent")
    def billing_agent(amount):
        refund(amount)
        return support_agent("refund issued")

    with aid.session("conv-1"):
        assert billing_agent(10) == "T-1"
    billing.close()
    support.close()

    assert module_insp.requests == []
    assert insp_a.hooks() == ["pre_tool", "post_tool"] * 2  # refund from billing-agent, then from support-agent
    assert [b["step"]["tool"]["name"] for b in insp_a.bodies] == ["refund"] * 4
    assert insp_b.hooks() == ["pre_tool", "post_tool"]
    assert [b["step"]["tool"]["name"] for b in insp_b.bodies] == ["open_ticket"] * 2
    assert {r.headers[API_KEY_HEADER] for r in insp_a.requests} == {key_a}
    assert {r.headers[API_KEY_HEADER] for r in insp_b.requests} == {key_b}
    assert [b["session"]["session_id"] for b in insp_a.bodies + insp_b.bodies] == ["conv-1"] * 6

    finished = spans.finished()
    assert sorted(s.name for s in finished) == sorted([
        "invoke_agent billing-agent", "execute_tool refund",
        "invoke_agent support-agent", "execute_tool refund", "execute_tool open_ticket",
    ])
    billing_span = next(s for s in finished if s.name == "invoke_agent billing-agent")
    support_span = next(s for s in finished if s.name == "invoke_agent support-agent")
    assert support_span.parent.span_id == billing_span.context.span_id
    assert {s.context.trace_id for s in finished} == {billing_span.context.trace_id}
