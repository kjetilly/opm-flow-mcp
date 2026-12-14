# How an MCP client talks to the server

The harness owns the MCP connection. It starts the server, lists its tools,
applies the harness's permission settings and passes tool results back to the model.
The model can then choose the next call. The diagram uses Claude Code as an example
of a harness running the [launcher](packaging.md#the-launcher).

```mermaid
flowchart LR
    U(["You"]) -- prompt --> M
    subgraph CC["Claude Code (harness)"]
        M["Claude model<br/>sees tool descriptions,<br/>emits tool-use requests"]
        H["MCP client<br/>process mgmt · permissions ·<br/>JSON-RPC framing"]
        M -- "tool_use<br/>mcp__opm-flow__run_deck {…}" --> H
        H -- "tool_result {…}" --> M
    end
    H -- "stdin: JSON-RPC request<br/>(one JSON object per line)" --> S
    S -- "stdout: JSON-RPC response" --> H
    S -. "stderr: free text<br/>(not protocol)" .-> H
    subgraph P["Child process started by Claude Code"]
        S["opm-flow-mcp<br/>(scripts/launch.py)"]
    end
    S -- subprocess --> O["opmi / flow"]
```

## Transport: JSON-RPC 2.0 over stdio

Each message is a single line of UTF-8 [JSON-RPC 2.0](https://www.jsonrpc.org/specification).
Requests have an `id` and a `method`. The response has the same `id` and either a
`result` or an `error`. Notifications have no `id` and get no response.

Reserve stdout for protocol messages. The launcher sends installation progress to
stderr. The server can also report its [log location](configuration.md#logging),
configuration problems and missing dependencies on stderr. Closing stdin ends the
stdio session.

## Lifecycle of a session

The first request selects one of two ways of talking to the server. Keep using
the same one for the lifetime of the process.

- **Per-request metadata (2026-07-28).** Each request includes a `params._meta`
  object with the protocol version and client capabilities. Client name and version
  are optional. Use `server/discover` to read capabilities and instructions. No
  `initialize` handshake is needed. A missing required key gives `-32602`. An
  unsupported version or a later `initialize` gives `-32022` with the requested
  and supported versions.
- **Handshake.** Send `initialize`, read the negotiated version, then send
  `notifications/initialized`. The SDK can negotiate older revisions, including
  `2025-06-18` used by the packaging smoke test. With the SDK tested here,
  proposing `2026-07-28` in `initialize` selects `2025-11-25`, the newest handshake
  revision. Subsequent requests carrying the newer envelope return `-32600`.

The [protocol tests](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_protocol.py)
exercise both paths. The sequence below illustrates a client using per-request metadata.

```mermaid
sequenceDiagram
    autonumber
    participant Model as Claude (model)
    participant CC as Claude Code (MCP client)
    participant Srv as opm-flow-mcp (stdio)
    participant Bin as opmi / flow

    Note over CC,Srv: 1. Startup: when Claude Code starts (or on /mcp reconnect)
    CC->>Srv: spawn: python3 …/scripts/launch.py
    CC->>Srv: server/discover {_meta: protocolVersion, clientInfo, clientCapabilities}
    Srv-->>CC: {supportedVersions, capabilities.tools, instructions, _meta.serverInfo}
    CC->>Srv: tools/list {_meta: …}
    Srv-->>CC: tools with description, inputSchema and optional outputSchema
    CC->>Model: tool definitions added to the model's context<br/>(mcp__opm-flow__validate_deck, …)

    Note over Model,Bin: 2. A tool call: repeated as often as the model wants
    Model->>CC: tool_use: mcp__opm-flow__validate_deck {deck_path}
    CC->>CC: permission check (prompt / allow-list)
    CC->>Srv: tools/call {_meta: …, name: "validate_deck", arguments: {…}}
    Srv->>Bin: opmi deck.DATA
    Bin-->>Srv: exit code + stdout/stderr
    Srv-->>CC: {content: [text], structuredContent: {…}, isError}
    CC->>Model: tool_result (the content)
    Model->>Model: decide next step (fix deck, run, poll, answer)

    Note over CC,Srv: 3. Shutdown: when Claude Code exits
    CC->>Srv: close stdin / terminate
```

## The actual messages

These examples show a session with protocol `2026-07-28`. Requests are complete,
with an example path to replace. Responses are abbreviated. Each message is
formatted for readability here. Send each as one line on the wire.

### Discover the server

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "server/discover",
  "params": {
    "_meta": {
      "io.modelcontextprotocol/protocolVersion": "2026-07-28",
      "io.modelcontextprotocol/clientInfo": {"name": "example", "version": "1"},
      "io.modelcontextprotocol/clientCapabilities": {}
    }
  }
}
```

The response advertises tools and the tasks extension. The server sets the tool list
before its first request, so `listChanged` is false. It does not serve
`subscriptions/listen`, prompts or resources.

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "result": {
    "resultType": "complete",
    "supportedVersions": ["2026-07-28"],
    "capabilities": {
      "tools": {"listChanged": false},
      "extensions": {"io.modelcontextprotocol/tasks": {}}
    },
    "instructions": "Tools for validating and running OPM Flow reservoir simulations. …",
    "ttlMs": 0,
    "cacheScope": "private",
    "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "opm-flow", "version": "1.0.0"}}
  }
}
```

### List tools

```json
{
  "jsonrpc": "2.0",
  "id": 2,
  "method": "tools/list",
  "params": {
    "_meta": {
      "io.modelcontextprotocol/protocolVersion": "2026-07-28",
      "io.modelcontextprotocol/clientCapabilities": {}
    }
  }
}
```

The SDK builds descriptions and input schemas from Python docstrings and type
annotations. The following excerpt shows the `validate_deck` entry in `result.tools`.
Dictionary-returning tools also have an `outputSchema`. Plot tools return mixed
content without declaring an output schema.

```json
{
  "name": "validate_deck",
  "description": "Validate an OPM Flow / ECLIPSE .DATA deck with the opmi tool from opm-common. …",
  "inputSchema": {
    "type": "object",
    "required": ["deck_path"],
    "properties": {
      "deck_path": {"type": "string", "description": "Path to the .DATA deck file."},
      "timeout_seconds": {"type": "number", "default": 600}
    }
  },
  "outputSchema": {"type": "object", "additionalProperties": true}
}
```

### Call a tool

This example assumes a local copy of a deck with a misspelled keyword.

```json
{
  "jsonrpc": "2.0",
  "id": 3,
  "method": "tools/call",
  "params": {
    "_meta": {
      "io.modelcontextprotocol/protocolVersion": "2026-07-28",
      "io.modelcontextprotocol/clientCapabilities": {}
    },
    "name": "validate_deck",
    "arguments": {"deck_path": "/models/SPE1CASE1_WRONG.DATA"}
  }
}
```

The reply includes readable text in `content` and fields for the harness in
`structuredContent`. In this case the tool ran successfully and found a deck error.

```json
{
  "jsonrpc": "2.0",
  "id": 3,
  "result": {
    "resultType": "complete",
    "isError": false,
    "content": [{"type": "text", "text": "{\n  \"valid\": false, …}"}],
    "structuredContent": {
      "valid": false,
      "validator": "opmi",
      "return_code": 1,
      "failed_stage": "parse_deck",
      "errors": ["Problem with keyword EQLDIMSWRONG\nIn /models/SPE1CASE1_WRONG.DATA line 31\nUnknown keyword: EQLDIMSWRONG"]
    },
    "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "opm-flow", "version": "1.0.0"}}
  }
}
```

## Practical consequences

- **Check both levels of the result.** A missing deck produces a tool result with
  `isError=true`. A protocol problem such as an unknown method gives a JSON-RPC
  `error`. A successful validation call can still report `valid=false`.
- **Keep long runs independent of the request.** By default `run_deck` returns a
  `run_id` immediately. Poll with `simulation_status` to avoid a harness timeout.
  For [jobs](clusters.md#checking-job-status), use `job_status` with a job or ensemble ID.
- **Distinguish tasks from jobs.** With the [tasks extension](clusters.md#mcp-tasks)
  declared in `clientCapabilities.extensions`, a waiting `job_status` call returns
  `resultType="task"`. Poll `tasks/get` with `taskId` to retrieve the result.
  `tasks/cancel` cancels the wait. To stop the simulation use `cancel_job`.
- **Handle mixed content.** A plot result includes an image by default.
  `include_image=false` keeps the PNG on disk and returns its path and metadata.
- **Concurrent calls are possible.** The server uses worker threads, so a client
  can check one run while another call waits. See the
  [Python client example in the test suite](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_opm_flow_mcp.py).
