# How an MCP client talks to the server

This page uses Claude Code as the example client. Three parties are involved, and the model
never talks to the server directly:

- **The model (Claude)** sees only the *descriptions* of the tools: name, docstring and input
  schema. When it wants to use one, it answers with a structured *tool-use request* and stops
  there.
- **The harness (Claude Code)** owns the connection. It starts the server, asks it which tools it
  has, checks your permission settings, sends each tool call to the server and puts the result
  back into the conversation.
- **The MCP server (the `opm_flow_mcp` package)** is an ordinary local process. It gets requests
  on **stdin**, answers on **stdout** and runs `opmi` and `flow` as child processes.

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
        S["opm-flow-mcp<br/>(uv run …)"]
    end
    S -- subprocess --> O["opmi / flow"]
```

## Transport: JSON-RPC 2.0 over stdio

MCP's *stdio transport* is very simple. Each message is one line of UTF-8 JSON in
[JSON-RPC 2.0](https://www.jsonrpc.org/specification) format:

- **Requests** have an `id` and a `method`, and get exactly one response with the same `id`:
  either a `result` or an `error`.
- **Notifications** have no `id` and get no response.
- **stdout belongs to the protocol.** One stray `print()` to stdout would corrupt the stream.
  That is why this server logs to a file, and the only thing it prints is one line to stderr when
  it starts.
- **Lifetime:** the server runs for as long as the harness keeps the pipe open. When Claude Code
  exits, it closes stdin, the server's read loop ends, and the log gets a `shutting down` line.

## Lifecycle of a session

The server follows MCP protocol revision **2026-07-28**. That revision has no `initialize`
handshake. Every request carries its own envelope in `params._meta`: the protocol version
(`io.modelcontextprotocol/protocolVersion`), the client's capabilities
(`io.modelcontextprotocol/clientCapabilities`) and, optionally, the client's name and version
(`io.modelcontextprotocol/clientInfo`). A client finds out what the server supports with
`server/discover`, which it may send first. On stdio, a client that also speaks older revisions
should send it first, and fall back to `initialize` only if the reply is not a modern one.

The server answers both kinds of client. The client's first request decides the era of the
connection, for as long as the process runs:

- A request that carries the 2026-07-28 envelope opens a 2026-07-28 connection. A later
  `initialize` on it is refused with `-32022` (unsupported protocol version), naming the versions
  served.
- `initialize` opens a 2025-11-25 connection with the usual handshake, even if the client
  proposes `2026-07-28`, because that revision has no `initialize`. Requests that carry the
  envelope are then refused.

On a 2026-07-28 connection, a request whose envelope lacks a required key is refused with
`-32602`. A protocol version the server does not know is refused with `-32022`, with
`{"supported": [...], "requested": ...}` as the error data. The checks are in
[test_protocol.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_protocol.py).

```mermaid
sequenceDiagram
    autonumber
    participant Model as Claude (model)
    participant CC as Claude Code (MCP client)
    participant Srv as opm-flow-mcp (stdio)
    participant Bin as opmi / flow

    Note over CC,Srv: 1. Startup: when Claude Code starts (or on /mcp reconnect)
    CC->>Srv: spawn: uv run --directory … opm-flow-mcp
    CC->>Srv: server/discover {_meta: protocolVersion, clientInfo, clientCapabilities}
    Srv-->>CC: {supportedVersions, capabilities.tools, instructions, _meta.serverInfo}
    CC->>Srv: tools/list {_meta: …}
    Srv-->>CC: the tools with description + inputSchema + outputSchema
    CC->>Model: tool definitions added to the model's context<br/>(mcp__opm-flow__validate_deck, …)

    Note over Model,Bin: 2. A tool call: repeated as often as the model wants
    Model->>CC: tool_use: mcp__opm-flow__validate_deck {deck_path}
    CC->>CC: permission check (prompt / allow-list)
    CC->>Srv: tools/call {name: "validate_deck", arguments: {…}}
    Srv->>Bin: opmi deck.DATA
    Bin-->>Srv: exit code + stdout/stderr
    Srv-->>CC: {content: [text], structuredContent: {…}, isError}
    CC->>Model: tool_result (the content)
    Model->>Model: decide next step (fix deck, run, poll, answer)

    Note over CC,Srv: 3. Shutdown: when Claude Code exits
    CC->>Srv: close stdin / terminate
```

## The actual messages

These messages were recorded from this server, with long values shortened. Opening a 2026-07-28
connection:

```json
// client → server
{"jsonrpc":"2.0","id":1,"method":"server/discover","params":{"_meta":{
  "io.modelcontextprotocol/protocolVersion":"2026-07-28",
  "io.modelcontextprotocol/clientInfo":{"name":"…","version":"…"},
  "io.modelcontextprotocol/clientCapabilities":{}}}}
// server → client
{"jsonrpc":"2.0","id":1,"result":{"resultType":"complete","supportedVersions":["2026-07-28"],
  "capabilities":{"tools":{"listChanged":false},"extensions":{"io.modelcontextprotocol/tasks":{}}},
  "instructions":"Tools for validating and running OPM Flow reservoir simulations. Typical workflow: validate_deck -> run_deck -> poll simulation_status -> simulation_result. …",
  "ttlMs":0,"cacheScope":"private",
  "_meta":{"io.modelcontextprotocol/serverInfo":{"name":"opm-flow","version":"1.0.0"}}}}
```

The capabilities name only what the server offers. `tools.listChanged` is `false` because the
tool list is settled before the first request and never changes while the server runs. So the
server does not serve `subscriptions/listen`, the 2026-07-28 channel for change notifications. It
has no prompts or resources: `prompts/*` and `resources/*` answer "Method not found". A
2025-11-25 client opens with `initialize` instead and gets
`{"protocolVersion":"2025-11-25","serverInfo":{…},"capabilities":{"tools":{"listChanged":false}},"instructions":"…"}`,
then sends `notifications/initialized`.

Tool discovery. The SDK builds `description` and `inputSchema` from the Python function's
docstring and its type hints (`Annotated[..., Field(description=...)]`). Every 2026-07-28 request
carries the same `_meta` envelope as `server/discover`, shortened to `{…}` below. Every result
carries `resultType` and the `serverInfo` stamp in its `_meta`:

```json
{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{"_meta":{…}}}
{"jsonrpc":"2.0","id":2,"result":{"resultType":"complete","ttlMs":0,"cacheScope":"private","tools":[
  {"name":"validate_deck",
   "description":"Validate an OPM Flow / ECLIPSE .DATA deck with the opmi tool from opm-common. …",
   "inputSchema":{"type":"object","required":["deck_path"],
                  "properties":{"deck_path":{"type":"string","description":"Path to the .DATA deck file."},
                                "timeout_seconds":{"type":"number","default":600}}},
   "outputSchema":{"type":"object","additionalProperties":true}},
  … run_deck, simulation_status, simulation_result …]}}
```

A tool call. The result appears twice: as human-readable `content` (pretty-printed JSON text)
and as machine-readable `structuredContent`:

```json
{"jsonrpc":"2.0","id":3,"method":"tools/call",
 "params":{"name":"validate_deck","arguments":{"deck_path":"/…/opm-data/spe1/SPE1CASE1_WRONG.DATA"}}}

{"jsonrpc":"2.0","id":3,"result":{
  "isError":false,
  "content":[{"type":"text","text":"{\n  \"valid\": false,\n  \"failed_stage\": \"parse_deck\", …}"}],
  "structuredContent":{"valid":false,"return_code":1,"failed_stage":"parse_deck",
    "errors":["Problem with keyword EQLDIMSWRONG\nIn /…/SPE1CASE1_WRONG.DATA line 31\nUnknown keyword: EQLDIMSWRONG"], …}}}
```

## Practical consequences

- **Descriptions act as instructions.** The model chooses tools from their docstrings, parameter
  descriptions and the server's `instructions` string, so those texts work like a prompt. They
  are why the model knows to poll `simulation_status` instead of waiting on `run_deck`.
- **Two kinds of failure.** A bad *input*, such as a missing deck, becomes a normal result with
  `"isError": true` and a readable message, so the model can react to it. A *protocol* problem,
  such as an unknown method or malformed JSON, becomes a JSON-RPC `error` that the harness
  handles.
- **Calls block until they return.** Every `tools/call` waits for its response, and MCP clients
  can time out long calls. That is why `run_deck` starts flow in the background and returns a
  `run_id` at once. Each poll is then a short call.
- **The server is concurrent.** Tools run in worker threads (`anyio.to_thread`), so a slow
  `validate_deck` or `run_deck(wait=true)` doesn't hold up a `simulation_status` call made in
  parallel.
- **Permissions:** Claude Code asks before it runs an MCP tool, unless you allowed it. Tool names
  follow the pattern `mcp__<server>__<tool>`, so a rule such as
  `mcp__opm-flow__simulation_status` can pre-approve the read-only tools while `run_deck` keeps
  asking.
- **Where the setup lives:** `claude mcp add` saves the command in Claude Code's configuration.
  With `--scope project` it goes into a `.mcp.json` file you can commit, so teammates get the
  same server. `claude mcp list` or `/mcp` inside Claude Code shows whether the server is
  connected.
- **Swapping clients:** nothing here is specific to Claude. Any MCP client (another IDE agent,
  the SDK's `Client` in
  [test_opm_flow_mcp.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_opm_flow_mcp.py),
  or a hand-written script that sends JSON lines) uses the same protocol.
