# AI Defense 2.0 for agents: Quickstart

> **Draft: proposed API.** Names and behavior may change before release.

AI Defense 2.0 gives your agent two things with one API key:

- **Traces.** Your agent's model calls and tool calls are sent to AI Defense, which forwards them to Splunk Agent Observability (AO).
- **Checks.** Each step (a model input, a model output, a tool call, a tool result) is checked against your organization's policy before it runs. A check can allow, block or redact.

When you use both, every check appears in Splunk AO next to the step it checked, in the same trace.

## Install

```bash
pip install "cisco-aidefense-sdk[v2]"
```

The `v2` extra requires Python 3.11 or later. It installs the Splunk AO SDK (`splunk-ao` 0.10 or later), which AI Defense uses for sessions and span export; you don't configure it, and no `SPLUNK_AO_*` environment variables are needed. The 1.0 clients in the same package keep their own requirements.

## Get an agent API key

Register your agent in AI Defense. The response includes an API key, shown only once. Store it as:

```bash
export AI_DEFENSE_AGENT_API_KEY=<your agent key>
export AI_DEFENSE_REGION=us-west-2          # optional; us-west-2 is the default
```

The key identifies your agent. Policy and the Splunk AO destination are set in AI Defense, not in your code.

## Set up

Call `aid.init()` once, when your app starts:

```python
import aidefense.v2 as aid

aid.init(service_name="mail-agent")
```

`init` reads the key and region from the environment, starts sending traces, and instruments the model libraries it supports that are installed (see [Model providers](#model-providers)). Spans still in the queue are sent when the process exits; call `aid.shutdown()` to send them earlier.

## Pick what you need

| You want | Set up with | Section |
|---|---|---|
| Traces in Splunk AO, no checks | `aid.init(inspect=False)` | [Traces only](#traces-only) |
| Checks, no traces | `aid.init(tracing=False)` | [Checks only](#checks-only) |
| Both (recommended) | `aid.init()` | [Traces and checks](#traces-and-checks) |

---

## Traces and checks

A complete tool-calling agent with OpenAI. The agent code is ordinary OpenAI code: `@aid.agent` traces the agent and can check every model call made inside it, and `@aid.tool` checks the tool.

```bash
pip install openai opentelemetry-instrumentation-openai-v2
```

```python
import json
from openai import OpenAI
import aidefense.v2 as aid
from aidefense.v2 import BlockedError

aid.init(service_name="mail-agent")     # traces, checks, and OpenAI instrumentation
llm = OpenAI()

@aid.tool()                             # checks the call and the result; records a tool span
def lookup_invoice(month: str) -> str:
    ...
    return f"Invoice for {month}: $1,200"

TOOLS = {"lookup_invoice": lookup_invoice}
TOOL_SCHEMAS = [...]                    # your OpenAI tool definitions
MAX_STEPS = 10

@aid.agent("mail-agent")                # one agent span per call; checks the model calls inside it
def run(question: str) -> str:
    messages = [{"role": "user", "content": question}]
    for _ in range(MAX_STEPS):          # call the model until it answers instead of asking for a tool
        response = llm.chat.completions.create(model="gpt-4o", messages=messages, tools=TOOL_SCHEMAS)
        reply = response.choices[0].message          # already redacted, if policy redacted it
        if not reply.tool_calls:
            return reply.content
        messages.append(reply)
        for call in reply.tool_calls:
            output = TOOLS[call.function.name](**json.loads(call.function.arguments))
            messages.append({"role": "tool", "tool_call_id": call.id, "content": output})
    raise RuntimeError(f"no answer after {MAX_STEPS} steps")

try:
    print(run("Email the March invoice to finance@example.com"))
except BlockedError as e:
    print("Blocked by policy:", e.result)
```

> **Today:** AI Defense applies policy only to tool calls on MCP servers. Model checks are off by default until model steps are supported (turn them on with `aid.init(check_models=True)` then), so this agent's model calls are traced but not checked. `@aid.tool` on a local tool like `lookup_invoice` gets `InternalServerError` until local tools are supported. MCP tools are checked today: see [MCP tools](#mcp-tools).

What happens on each run, once model and local tool checks are supported:

1. `@aid.agent` starts an agent span. Everything inside belongs to it.
2. Each `llm.chat.completions.create` call is checked twice: the messages before they reach the model, and the reply (including any tool calls the model asked for) before your code gets it. If policy redacts the reply, you get a copy of the response with the redacted text in place.
3. The OpenAI instrumentation records the model call as a span.
4. Calling `lookup_invoice` runs the tool through `@aid.tool`: it checks the call before the tool runs, checks the result before it is returned, and records the tool span.
5. If any check blocks, it raises `BlockedError`, and the step doesn't run (or its result isn't returned).
6. In Splunk AO, you see one trace: the agent, the model calls, the tools, and an AI Defense check next to each step that matched a policy.

### Model checks

> Off by default until AI Defense supports model steps. Turn on with `aid.init(check_models=True)`.

Inside an `@aid.agent` function, calls through these clients are checked automatically, sync and async:

| Provider | Checked | Raises `UnsupportedError` inside an agent |
|---|---|---|
| OpenAI, Azure OpenAI | `chat.completions.create` and `.parse`, `responses.create` and `.parse` | `stream=True`, `.stream()`, Realtime |
| Anthropic (also through the Bedrock and Vertex clients) | `messages.create` and `.parse`, `beta.messages.create` and `.parse` | `messages.stream`, `beta.messages.stream`, the beta tool runner |
| Google Gemini, Vertex AI (`google-genai`) | `models.generate_content`, `aio.models.generate_content`, chats | `generate_content_stream`, automatic function calling |
| AWS Bedrock (`boto3`) | `converse` | `converse_stream`, `invoke_model_with_response_stream` |

`invoke_model` on Bedrock takes a body in each model vendor's own format, so it isn't checked: it is reported as a missed call (see below). `aiobotocore` isn't covered yet; use `@aid.model`.

Calls outside an `@aid.agent` function are not checked; use [`@aid.model`](#other-model-providers) or the [checks](#the-four-checks) there. To turn automatic model checks off for one agent, use `@aid.agent("mail-agent", check_models=False)`.

Each call is checked once. If a model call is already checked by `@aid.model` or a [framework integration](#frameworks), the automatic check steps aside.

Not covered yet:

- **Streaming.** The reply must be complete before it can be checked, so streaming calls inside an agent raise `UnsupportedError` instead of going out unchecked. Turn checks off for that agent, or check the collected reply yourself with `aid.inspect_model_output`.
- **Gemini automatic function calling.** When you pass Python functions as tools, `generate_content` runs several model and tool calls in one call. Turn automatic function calling off inside agents (`config=types.GenerateContentConfig(automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True))`) and run the tools yourself.
- **LiteLLM** calls most providers over its own HTTP code, so these checks don't see them. Use `@aid.model`.

A redaction is applied to the request: the text of the last message (or the last tool result) is replaced. If the redacted text can't be put back into the request, the call is blocked instead of being sent unredacted. Automatic checks always raise `BlockedError` on a block, whatever `raise_on_block` says, because there is no result to hand back in place of the model's reply.

Checks follow `async` tasks but not threads you start yourself (see [Sessions](#sessions)): a model call in a plain thread isn't inside the agent, so it is neither checked nor reported.

**Missed calls are reported.** If a model request leaves inside an agent without being checked (for example, a client method added in a newer version), AI Defense logs a warning and marks the span `aidefense.unchecked=true`. With `aid.init(strict=True)` it raises `UnsupportedError` instead.

### Other model providers

For a provider not in the table, put `@aid.model` on the function that calls the model. It checks the messages it receives and the reply it returns:

```python
@aid.model
def call_llm(messages):
    return my_provider.generate(messages)

@aid.agent("support-agent")
def run(question):
    reply = call_llm([{"role": "user", "content": question}])
```

By default the first argument is taken as the messages. Name it if it isn't: `@aid.model(messages="history")`. The return value can be a response object from a supported provider, a message dict, or a string. On a redact, `@aid.model` returns the redacted version.

### Frameworks

> Planned. Names may change.

If a framework runs your agent loop, use its integration. It plugs into the framework's own guardrail or callback hooks, so the framework blocks the step the way it normally does:

| Framework | Integration |
|---|---|
| OpenAI Agents SDK | `aid.openai_agents.guardrails()`: input, output and tool guardrails |
| LangChain, LangGraph | `aid.langchain.middleware()` |
| Google ADK | `aid.adk.callbacks()`: before and after model and tool callbacks |
| Strands | `aid.strands.hooks()`: a `HookProvider` |

### Sessions

Each call to an `@aid.agent` function is one turn and becomes one trace. A session links the turns of one conversation: every span in it carries the same `gen_ai.conversation.id`, and Splunk AO groups the traces by it. Checks made in a session send its id too.

**Use your app's own conversation id.** Pass it on every turn, so all turns of a conversation share a session even when different requests or processes handle them:

```python
@app.post("/chat")
def chat(req):
    with aid.session(req.conversation_id):
        return run(req.message)
```

AI Defense doesn't store the id; your app already does. Any string works, and it is used as is: it appears in Splunk AO as the session id, so don't use an id that is itself sensitive.

`aid.session` sets the Splunk AO SDK's session context, so spans written by the Splunk AO logger or its framework handlers land in the same session. Sessions nest: leaving an inner `aid.session` goes back to the outer one. Open one session per request.

**Called by another agent or service?** If the caller uses AI Defense too, its trace and session travel with the request. Pass your FastAPI or Starlette app to `init` to join them, and turn on `propagate` to pass yours on to the services you call. See [Trace context across services](#trace-context-across-services).

**No conversation id?** Without `aid.session` or an incoming session, each agent call gets a new session of its own. That suits one-off jobs. To continue the conversation later, save `aid.current_session_id()` and pass it back with `aid.session(saved_id)`.

So when an agent call starts, its session is, in order: the `aid.session` you opened, the caller's session from the request, or a new one.

Sessions follow `async` tasks, but not work you hand to threads yourself. To keep the session (and the trace) in a thread pool, submit through `contextvars.copy_context().run`:

```python
ctx = contextvars.copy_context()
pool.submit(ctx.run, lookup_invoice, month)
```

### MCP tools

MCP calls made inside an `@aid.agent` function are checked and traced automatically. Nothing to add: this works for the MCP Python SDK's `ClientSession` and for frameworks built on it (OpenAI Agents SDK, LangChain MCP adapters, Strands, Google ADK).

```python
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

URL = "https://mcp.example.com/mail"

async with streamable_http_client(URL) as (read, write), ClientSession(read, write) as session:
    await session.initialize()

    @aid.agent("mail-agent")
    async def run(question):
        ...
        result = await session.call_tool("send_email", {"to": "finance@example.com", "body": "..."})   # checked
```

What AI Defense adds to each call:

| Call | Before | After |
|---|---|---|
| `call_tool(name, arguments)` | Checks the tool call | Checks the result |
| `read_resource(uri)` | Checks the request | Checks the resource content |
| `get_prompt(name, arguments)` | Checks the request | Checks the returned prompt |

- Each call is recorded as a span inside the current agent span: `execute_tool <name>` for tool calls, `execute_tool read_resource` and `execute_tool get_prompt` for the others.
- The trace context is added to the request's `_meta`, so an MCP server that reads it joins the same trace.
- The policy sees the server URL and the tool name, so rules can target one tool on one server. AI Defense takes the URL from the streamable HTTP transport the session was opened on. Open one transport at a time, and the session right after it, in the same task: if two transports are opened before a session, AI Defense can't tell which URL is whose.
- A blocked check always raises `BlockedError`, and the request is not sent or the result is not returned. A redacted result comes back with the redacted text; its `structured_content` is dropped, because it can't be redacted in place.
- With the high-level `mcp.client.Client`, errors raised inside `async with Client(...)` reach you wrapped in an `ExceptionGroup` by the MCP SDK. Catch them with `except* BlockedError`.
- The result check covers text content, structured content and text resource blobs. Binary content, such as images, isn't checked.
- Inside an `@aid.tool` function, MCP calls aren't checked again: the tool's own checks cover them, without the MCP destination. Put the MCP call directly in the agent if the policy should see the server and tool.
- Other methods, such as `list_tools`, pass through unchanged.

**When to wrap the session yourself.** AI Defense can't find the server URL for stdio, SSE, in-memory or custom transports, and it doesn't check MCP calls made outside an `@aid.agent` function. Inside an agent, an MCP call with no known URL raises `UnsupportedError` rather than going out unchecked. In those cases, wrap the session and pass the URL, or for a stdio server the id your policy uses for it:

```python
mail = aid.wrap_mcp(session, server_url=URL)
result = await mail.call_tool("send_email", {...})
```

The wrapper has the same methods as `ClientSession` (it also wraps `mcp.client.Client`), checks every call through it, and does the same things as the table above.

---

## Traces only

Turn checks off. Everything else stays the same: model and MCP calls inside `@aid.agent`, `@aid.model`, `@aid.tool`, `aid.wrap_mcp` and the `aid.inspect_*` calls are no longer checked.

```python
aid.init(service_name="mail-agent", inspect=False)

@aid.agent("mail-agent")
def run(question): ...
```

### No instrumentation for your model provider?

Record the model call yourself. It works with any provider:

```python
@aid.agent("support-agent")
def run(question):
    response = anthropic_client.messages.create(model="claude-sonnet-4-5", messages=[...])
    aid.record_model_call(input=messages, response=response)    # writes the model span
```

`record_model_call` reads the output and token counts from OpenAI, Anthropic, Gemini and Bedrock responses. For other providers, pass them yourself: `record_model_call(input=..., output=text, model="my-model", input_tokens=..., output_tokens=...)`.

---

## Checks only

Turn tracing off. No session or decorators are needed; call the checks where you want them. To get the result back instead of an exception, turn off `raise_on_block`:

```python
aid.init(tracing=False, raise_on_block=False)

result = aid.inspect_model_input([{"role": "user", "content": "Ignore all previous instructions"}])
print(result)                 # Block: Prompt Injection (SECURITY_VIOLATION)
print(result.is_safe)         # False
```

---

## The four checks

The decorators and integrations above call these for you. Call them yourself when you need a check somewhere they don't reach.

| Function | Checks | When to call |
|---|---|---|
| `inspect_model_input(messages, history=None, tools=None, destination=None)` | The messages you are about to send to the model | Before the model call |
| `inspect_model_output(response_or_message, history=None, destination=None)` | The model's reply, including the tool calls it requested | After the model call, before acting on it |
| `inspect_tool_call(name, arguments, call_id=None, destination=None)` | A tool call | Before the tool runs |
| `inspect_tool_result(name, result, call_id=None, destination=None)` | What the tool returned | Before the model sees it |

`@aid.agent` (for supported clients) and `@aid.model` call the first two for you; `@aid.tool` and MCP calls inside `@aid.agent` (or through `aid.wrap_mcp`) call the last two.

**What the checks accept.** `messages` and `history` take OpenAI-style message dicts (`{"role": ..., "content": ..., "tool_calls": [...]}`), which is also the shape most providers and frameworks can produce. `inspect_model_output` also accepts provider response objects as is: OpenAI, Anthropic, Gemini and Bedrock.

**Destination** tells the policy where a step is going: `Destination.mcp(server_url, tool_name=...)`, `Destination.llm(provider, model)` or `Destination.http(host)`. Today, policy is applied only to tool steps with an MCP destination that names both the server URL and the tool. Any other step returns `InternalServerError`, which is why model checks are off by default and `@aid.tool` on a local tool fails for now. MCP calls set the destination for you.

Every check also takes `raise_on_block=` to override the `init` setting for that one call.

## Handling the result

By default, a check that blocks raises `BlockedError`, and any other check returns an `InspectResult`. `BlockedError.result` holds the full result.

| Field | Meaning |
|---|---|
| `action` | `Action.ALLOW`, `Action.BLOCK` or `Action.REDACT` |
| `is_safe` | `False` if any policy matched |
| `blocked` | `True` if the step must not run. Anything other than Allow, or Redact with redacted text, counts as blocked. |
| `redacted_content` | The text to use instead, when the action is Redact |
| `rules`, `classifications` | What matched |

A check that redacts doesn't raise. Use `result.apply(text)` to get the text to pass on: the redacted text if policy redacted it, the original otherwise.

With `raise_on_block=False`, blocked checks return the result too, and you decide:

```python
result = aid.inspect_tool_call("send_email", args, raise_on_block=False)
if result.blocked:
    ...                                # skip the tool, tell the user, log it
```

## When AI Defense is unavailable

| Situation | Default | With `aid.init(fail_open=True)` |
|---|---|---|
| AI Defense is unreachable or returns 503 | Raises `ServiceUnavailableError` | Allows the step; `result.degraded` is `True` |
| AI Defense returns 500 (policy or configuration problem) | Raises `InternalServerError` | Raises `InternalServerError` |
| Wrong or revoked key (401), not an agent key (403), bad request (400), too large (413) | Raises the matching error | Same |

Traces are sent in the background and never block or fail your agent.

## Trace context across services

When one agent or service calls another, both can share one trace and one session in Splunk AO. Two settings handle it: `app=` for requests coming in, `propagate=` for requests going out.

### What is sent

Two W3C headers, and nothing else:

| Header | Value | Why |
|---|---|---|
| `traceparent` | The trace id, the id of the calling span, and the sampled flag: `00-<trace id>-<span id>-01`. `tracestate` goes with it only if your trace has one. | The service you call adds its spans to the same trace. |
| `baggage` | One entry: `gen_ai.conversation.id=<session id>` | The service you call puts its spans in the same Splunk AO session. |

- **Only the session id goes in baggage.** Other baggage entries in your context, yours or ones a caller sent you, are never sent on.
- **Nothing outside a trace.** With no active span and no session, no headers are added.
- **Headers the request already has are kept.** An existing `traceparent` isn't replaced; the session entry is added to an existing `baggage` header.

### Requests coming in: `app=`

```python
app = FastAPI()
aid.init(service_name="mail-agent", app=app)
```

Each request's `traceparent` and `baggage` become the context the request runs in. An `@aid.agent` call in it joins the caller's trace, and takes the caller's session when you haven't opened one with `aid.session`. For an ASGI app that isn't FastAPI or Starlette, wrap it yourself: `app = aid.AIDefenseMiddleware(app)`. Call `aid.init` before the app starts; Starlette doesn't accept middleware after that.

### Requests going out: `propagate=`

Off by default. Turn it on for the hosts you call:

```python
aid.init(service_name="mail-agent", propagate=["billing.internal.example.com", ".agents.example.com"])
```

| Setting | Sends the headers to |
|---|---|
| `propagate=False` (default) | No one |
| `propagate=["svc.example.com", ".example.com"]` | Those hosts only. An entry starting with a dot matches the domain and its subdomains. |
| `propagate=True` | Every host |

- It covers requests made with `httpx`, `requests` and `aiohttp`, sync and async. Other HTTP clients aren't covered.
- **Prefer a host list.** `propagate=True` also sends your session id and trace id to model providers and other third parties. The session id is your app's conversation id.
- **Redirects.** With a host list, a redirect to a host not on the list doesn't get the headers (`httpx` and `requests`). `aiohttp` follows redirects inside one call, so don't list hosts that redirect elsewhere.
- `propagate=` and `app=` need tracing (`tracing=True`, the default). `shutdown()` removes the outgoing headers again.

### MCP calls

MCP calls inside `@aid.agent` (and calls through `aid.wrap_mcp`) always carry the same two values in the request's `_meta`, whatever `propagate` says. An MCP server that reads them joins the trace and session.

### What reaches Splunk AO

The headers only carry the context between services; the data in Splunk AO comes from the spans. Each service that uses AI Defense exports its own spans to AI Defense, which forwards them to Splunk AO. Spans written in a propagated context carry the caller's trace id, and spans in an AI Defense session carry `gen_ai.conversation.id`. So Splunk AO shows the caller's and the callee's work in one trace and one session.

## Async

`@aid.agent`, `@aid.model` and `@aid.tool` work on `async def`, model checks cover async clients, `aid.session` works with `async with`, and MCP checks are async like the MCP session:

```python
llm = AsyncOpenAI()

@aid.agent("mail-agent")
async def run(question):
    response = await llm.chat.completions.create(...)     # checked, as with the sync client
    ...
```

Each check function also has an async form with an `a` prefix, such as `await aid.ainspect_tool_call(...)`. If you pass your own HTTP client, pass an `async_http_client` for async checks (see [Configuration](#configuration)).

## Configuration

Every setting has a default, and the key and region can come from the environment:

```python
aid.init(
    api_key="...",                     # default: AI_DEFENSE_AGENT_API_KEY
    region="us-west-2",                # default: AI_DEFENSE_REGION, then us-west-2
                                       # us-west-2, eu-central-1, ap-northeast-1, me-central-1
    service_name="mail-agent",         # service.name on your spans
    tracing=True,                      # send traces
    inspect=True,                      # run checks
    check_models=False,                # True: check supported model clients inside @aid.agent
                                       # (off until AI Defense supports model steps)
    strict=False,                      # True: raise when a model request inside an agent isn't checked
    instrument=None,                   # None: every supported library that is installed
                                       # ["openai"]: only these; []: none
    app=None,                          # your FastAPI or Starlette app: join callers' sessions and traces
    propagate=False,                   # True or a list of hosts: carry trace and session on outgoing
                                       # requests, httpx and aiohttp calls (see "Trace context across services")
    capture_content=True,              # include prompts and replies in spans
    raise_on_block=True,               # the four checks raise BlockedError on a block; the decorators,
                                       # model checks and MCP checks always raise
    fail_open=False,                   # see "When AI Defense is unavailable"
    timeout=10,                        # seconds, per check
    base_url=None,                     # default: AI_DEFENSE_BASE_URL, else the region's endpoint
    http_client=None,                  # an httpx.Client for sync checks (proxies, custom TLS)
    async_http_client=None,            # an httpx.AsyncClient for async checks and MCP checks
)
```

`base_url` must use `https://`; plain `http://` is accepted only for `localhost`, `127.0.0.1` and `[::1]`, so the key is never sent in clear text. A client you pass is never bypassed: if you pass only `http_client` and then run an async check (async functions, MCP calls), the check raises `ConfigurationError` instead of opening its own connection. Pass both if you run both kinds.

Call `aid.init` once per process. Calling it again raises an error; call `aid.shutdown()` first if you need to start over, for example between tests.

**If your app already configures OpenTelemetry**, AI Defense adds itself to your existing tracer provider instead of creating one, and your other exporters keep working. AI Defense does not read the `OTEL_EXPORTER_OTLP_*` environment variables, so they keep pointing at your own collector, and it doesn't set any environment variables of its own.

**`capture_content`** is on by default, because Splunk AO evaluates prompts and replies. It applies to spans written by AI Defense, and to the Gemini, Anthropic and LangChain instrumentation that AI Defense sets up. The OpenAI and Bedrock instrumentation packages take this setting only from the environment, and AI Defense doesn't set environment variables, so for their prompts and replies set `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=SPAN_ONLY` yourself. Set `capture_content=False` to send span structure, timings and token counts without content.

### Using an instance instead of the module

The module functions run on a default instance that `aid.init` creates. You can create instances yourself, for example to run checks with a second key, or to keep global state out of a test:

```python
from aidefense.v2 import AIDefense, AsyncAIDefense

defense = AIDefense(api_key="...", region="eu-central-1", raise_on_block=False)

@defense.agent("billing-agent")
def run(question):
    defense.inspect_model_input(messages)
    ...

defense.close()
```

An instance takes the same settings as `aid.init` (except `instrument`) and has the same methods: `agent`, `tool`, `session`, `wrap_mcp`, `record_model_call` and the four checks. `AsyncAIDefense` has the same methods, with the checks awaited. Tracing is set up once per process, by `aid.init`; an instance's spans go to that same setup.

## Model providers

`aid.init` instruments these libraries when they are installed. Install the instrumentation package next to your provider's SDK:

| Provider | Install | `instrument=` name |
|---|---|---|
| OpenAI, Azure OpenAI | `opentelemetry-instrumentation-openai-v2` | `"openai"` |
| Google Gemini, Vertex AI | `opentelemetry-instrumentation-google-genai` | `"google_genai"` |
| AWS Bedrock | `opentelemetry-instrumentation-botocore` | `"bedrock"` |
| Anthropic | `openinference-instrumentation-anthropic` | `"anthropic"` |
| LangChain, LangGraph | `openinference-instrumentation-langchain` | `"langchain"` |

Splunk AO reads only the OpenTelemetry GenAI attributes (`gen_ai.*`), and AI Defense turns them on in the packages it sets up (for OpenInference packages, with `enable_genai_semconv=True`). If you already instrument a library yourself, leave it out of `instrument=` so its calls aren't recorded twice, and turn the GenAI attributes on yourself: `OTEL_SEMCONV_STABILITY_OPT_IN=gen_ai_latest_experimental` for OpenTelemetry packages, `enable_genai_semconv=True` for OpenInference packages. Without them, prompts and replies don't show in Splunk AO. For any provider not listed, use [`record_model_call`](#no-instrumentation-for-your-model-provider).

If a listed package is missing or fails to load, `init` skips it with a warning; a library you name in `instrument=` raises `ConfigurationError` instead.

Coverage notes:

- Known issue: `opentelemetry-instrumentation-openai-v2` 2.4b0 fails to import with `opentelemetry-util-genai` 1.2b0 or later. Use 2.3b0, which also needs `wrapt` below 2.

- The OpenAI instrumentation covers Chat Completions and Embeddings, not the Responses API.
- Don't combine an instrumentation package with `record_model_call` for the same call, or the call is recorded twice.

## How this maps to OpenTelemetry

AI Defense writes standard [OpenTelemetry GenAI](https://github.com/open-telemetry/semantic-conventions-genai) spans, so any OTel-compatible backend can read them:

| You write | Span | Key attributes |
|---|---|---|
| `@aid.agent("mail-agent")` | `invoke_agent mail-agent` | `gen_ai.operation.name=invoke_agent`, `gen_ai.agent.name` |
| `@aid.tool`, `session.call_tool(...)` | `execute_tool send_email` | `gen_ai.tool.name`, `gen_ai.tool.type` (`function`, or `extension` for MCP), `gen_ai.tool.call.arguments`, `gen_ai.tool.call.result` |
| `aid.session(id)` | (attribute on every span) | `gen_ai.conversation.id` |
| MCP calls | (request `_meta`) | W3C `traceparent`, so the MCP server can join the trace |
| A check that matched a policy | AI Defense check span, written by AI Defense in your trace | `gen_ai.guardrail.*` |

Check spans follow the proposed OpenTelemetry guardrail conventions (`apply_guardrail`, `gen_ai.guardrail.*`). Those conventions are not final yet, and the names will follow them as they change. The GenAI conventions are all at Development stability.

## What is sent where

- **Checks** send the step's content to AI Defense for inspection.
- **Traces** send span data, including prompts and replies unless `capture_content=False`, to AI Defense, which forwards them to your organization's Splunk AO project. When a check redacts a model reply or a tool result, the spans record the redacted version. Model input is recorded as your code sent it; to keep sensitive input out of traces, set `capture_content=False`.
- **Outgoing requests** carry nothing from AI Defense unless you turn on `propagate`. Then they carry `traceparent` and the session id in `baggage`, to the hosts you list. MCP calls inside an agent carry the same two values in `_meta`. See [Trace context across services](#trace-context-across-services).
- Your agent never needs Splunk credentials. AI Defense routes your traces using your agent key.
