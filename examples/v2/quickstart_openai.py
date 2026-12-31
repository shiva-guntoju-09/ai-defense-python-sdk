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

"""Quickstart: an OpenAI tool-calling agent with AI Defense 2.0.

- Traces: aid.init() sends spans to AI Defense, which forwards them to Splunk AO.
  It also turns on the OpenTelemetry OpenAI instrumentation, so each model call
  is recorded. @aid.agent records the agent run and @aid.tool the tool calls.
- Checks: @aid.tool checks each tool call before it runs and its result before
  the model sees it. With check_models=True, the OpenAI calls inside @aid.agent
  are checked too (off by default until AI Defense supports model steps).
- Sessions: every turn of one conversation shares a session in Splunk AO.

Setup:
    pip install "cisco-aidefense-sdk[v2]" openai opentelemetry-instrumentation-openai-v2
    export AI_DEFENSE_AGENT_API_KEY=...   # the key returned when the agent was created
    export OPENAI_API_KEY=...
    python quickstart_openai.py "What's the weather in Paris?"
"""

import json
import os
import sys

from openai import OpenAI

import aidefense.v2 as aid
from aidefense.v2 import BlockedError

MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
MAX_STEPS = 5

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Current weather for a city.",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        },
    }
]


@aid.tool
def get_weather(city: str) -> str:
    return f"18C and sunny in {city}"


TOOLS = {"get_weather": get_weather}


@aid.agent("weather-agent")
def run(llm: OpenAI, question: str) -> str:
    messages = [{"role": "user", "content": question}]
    for _ in range(MAX_STEPS):
        reply = llm.chat.completions.create(model=MODEL, messages=messages, tools=TOOL_SCHEMAS).choices[0].message
        if not reply.tool_calls:
            return reply.content
        messages.append(reply)
        for call in reply.tool_calls:
            output = TOOLS[call.function.name](**json.loads(call.function.arguments))
            messages.append({"role": "tool", "tool_call_id": call.id, "content": output})
    return f"No answer after {MAX_STEPS} steps."


def main() -> None:
    question = sys.argv[1] if len(sys.argv) > 1 else "What's the weather in Paris?"
    aid.init(service_name="weather-agent")
    try:
        with aid.session():  # pass your own conversation id to group turns: aid.session(conversation_id)
            print(run(OpenAI(), question))
    except BlockedError as e:
        print(f"Blocked by policy: {e.result}")
    finally:
        aid.shutdown()


if __name__ == "__main__":
    main()
