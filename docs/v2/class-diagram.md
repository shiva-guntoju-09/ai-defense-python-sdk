# AI Defense 2.0 SDK: class diagram

Classes in `aidefense/v2`. Module-level state and functions are shown as `<<module>>` boxes. Private helpers that are only functions are left out.

## Core, tracing and checks

```mermaid
classDiagram
  direction LR

  class runtime {
    <<module _runtime>>
    _default: AIDefense
    _tracing: Tracing
    _instrumented: Instrumented
    init(api_key, ..., tracing, inspect, check_models, propagate, app)
    shutdown()
    session(session_id) Session
    agent(name) / tool(name) / model(func)
    wrap_mcp(session, server_url) WrappedMCP
    inspect_model_input() / inspect_tool_call() ...
  }

  class _Core {
    options: Options
    _connection: Connection
    _transport: Transport
    session(session_id) Session
    agent(name, check_models)
    tool(name, destination)
    model(func, messages, destination)
    wrap_mcp(session, server_url) WrappedMCP
    record_model_call(input, response)
  }
  class AIDefense {
    inspect_model_input() InspectResult
    inspect_model_output() InspectResult
    inspect_tool_call() InspectResult
    inspect_tool_result() InspectResult
    ainspect_*() InspectResult
    close()
  }
  class AsyncAIDefense {
    async inspect_model_input() InspectResult
    async inspect_model_output() InspectResult
    async inspect_tool_call() InspectResult
    async inspect_tool_result() InspectResult
    async aclose()
  }
  class Options {
    <<dataclass>>
    inspect: bool
    raise_on_block: bool
    check_models: bool
    strict: bool
    capture_content: bool
  }
  class Connection {
    <<dataclass>>
    api_key: str
    base_url: str
    fail_open: bool
    timeout: float
  }
  class Transport {
    _url: str
    _api_key: str
    _fail_open: bool
    _timeout: float
    send(body) InspectResult
    asend(body) InspectResult
    close() / aclose()
  }
  class InspectResult {
    <<dataclass>>
    action: Action
    is_safe: bool
    step_id: str
    rules: list
    redacted_content: str
    degraded: bool
    skipped: bool
    blocked: bool
    redacted: bool
    raise_if_blocked() InspectResult
    apply(content)
  }
  class Action {
    <<enum>>
    ALLOW
    BLOCK
    REDACT
  }
  class Destination {
    mcp(server_url, tool_name, server_name)$
    llm(provider, model)$
    http(host)$
  }

  class Tracing {
    provider: TracerProvider
    _processor: _Switch
    created_provider: bool
    flush()
    shutdown()
  }
  class _Switch {
    <<SpanProcessor>>
    _inner: SpanProcessor
    _on: bool
    on_start(span)
    on_end(span)
  }
  class SplunkAO {
    <<dataclass>>
    span_processor: SplunkAOSpanProcessor
    set_session_context(session_id)
  }
  class Session {
    id: str
    _outer: list
    __enter__() / __exit__()
    __aenter__() / __aexit__()
  }

  class AgentScope {
    <<dataclass>>
    core: _Core
    name: str
    check_models: bool
  }
  class _ToolStep {
    core: _Core
    name: str
    destination: dict
    arguments: dict
    span()
    call_request()
    result_request(result)
  }
  class WrappedMCP {
    _target: ClientSession
    _url: str
    _server_name: str
    call_tool()
    read_resource()
    get_prompt()
  }
  class AIDefenseMiddleware {
    <<ASGI>>
    app
    __call__(scope, receive, send)
  }
  class Library {
    <<dataclass>>
    target: str
    module: str
    instrumentor: str
    package: str
    options: str
  }
  class Instrumented {
    _instrumentors: list
    undo()
  }

  _Core <|-- AIDefense
  _Core <|-- AsyncAIDefense
  _Core *-- Options
  _Core *-- Connection
  _Core *-- Transport
  Transport ..> InspectResult : creates
  InspectResult --> Action
  runtime --> AIDefense : default instance
  runtime --> Tracing
  runtime --> Instrumented
  runtime ..> AIDefenseMiddleware : init(app=)
  Tracing *-- _Switch
  _Switch o-- SplunkAO : wraps span_processor
  Session ..> SplunkAO : set_session_context
  AgentScope --> _Core
  _ToolStep --> _Core : tool's instance
  WrappedMCP ..> _Core : resolve()
  WrappedMCP ..> Destination : mcp()
  Instrumented ..> Library
```

## Model hooks

`_hooks` patches the provider SDK methods when an agent runs with `check_models`. Each adapter reads the messages from the call and puts redacted text back.

```mermaid
classDiagram
  class Adapter {
    unsupported(args, kwargs) str
    messages(args, kwargs) list
    redact(args, kwargs, text) tuple
  }
  class OpenAIChat
  class OpenAIResponses
  class AnthropicMessages
  class GeminiGenerate
  class BedrockConverse
  Adapter <|-- OpenAIChat
  Adapter <|-- OpenAIResponses
  Adapter <|-- AnthropicMessages
  Adapter <|-- GeminiGenerate
  Adapter <|-- BedrockConverse
```

## Errors

```mermaid
classDiagram
  class AIDefenseError
  class ConfigurationError
  class NotInitializedError
  class UnsupportedError
  class BlockedError {
    result: InspectResult
  }
  class APIError {
    status_code: int
    request_id: str
  }
  class InvalidRequestError
  class AuthenticationError
  class PermissionDeniedError
  class RequestTooLargeError
  class InternalServerError
  class ServiceUnavailableError
  AIDefenseError <|-- ConfigurationError
  AIDefenseError <|-- NotInitializedError
  AIDefenseError <|-- UnsupportedError
  AIDefenseError <|-- BlockedError
  AIDefenseError <|-- APIError
  APIError <|-- InvalidRequestError
  APIError <|-- AuthenticationError
  APIError <|-- PermissionDeniedError
  APIError <|-- RequestTooLargeError
  APIError <|-- InternalServerError
  APIError <|-- ServiceUnavailableError
```
