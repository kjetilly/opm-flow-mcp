# Architecture

The server lets an AI assistant work on OPM Flow decks itself. It checks a deck, fixes it, runs
it, watches the run and reads the numbers back, without anyone switching to a terminal. The
assistant's client starts the server as a subprocess and talks to it over stdin and stdout.

Each tool does one step that is cheap to check. The model decides what to do with each result:
fix the deck and validate again, keep waiting, give up on a failed run, or compare results. The
server only runs the binaries and turns their text output into structured JSON, so it does no
reasoning itself.

## Components

```mermaid
flowchart LR
    subgraph Client["MCP client (e.g. Claude Code)"]
        LLM["LLM / agent"]
    end

    subgraph Server["opm-flow-mcp (Python, MCPServer)"]
        direction TB
        Tools["Tools<br/>validate_deck · run_deck · cancel_run<br/>simulation_status · simulation_result<br/>output_inventory · extract_* · plot_*"]
        Invoke["_invoke()<br/>logging + worker thread"]
        Runs[("RUNS registry<br/>run_id → process")]
        Parser["DBG / PRT / opmi<br/>output parsers"]
        Results["ext/output (optional)<br/>results.py + readers.py<br/>opm.io.ecl or resdata<br/>+ numpy + matplotlib"]
        Tools --> Invoke
        Invoke --> Runs
        Invoke --> Parser
        Invoke --> Results
    end

    subgraph OPM["OPM binaries (build/)"]
        OPMI["opmi<br/>(opm-common)"]
        FLOW["flow<br/>(opm-simulators)"]
    end

    subgraph Files["Output directory"]
        DBG[".DBG"]
        PRT[".PRT"]
        OUT["*.flow_stdout.log"]
        ECL["EGRID / UNRST / SMSPEC / …"]
    end

    LOG[("logs/opm_flow_mcp.log")]

    LLM <-->|JSON-RPC over stdio| Tools
    Invoke -- "subprocess.run (blocking)" --> OPMI
    Invoke -- "subprocess.Popen (background)" --> FLOW
    FLOW --> DBG & PRT & OUT & ECL
    Parser -- reads --> DBG & PRT
    Results -- reads --> ECL
    Invoke -. writes .-> LOG
```

- **Tools.** [server.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/server.py)
  registers every tool with the MCP SDK. The SDK builds each tool's description and input schema
  from the function's docstring and its `Annotated[..., Field(description=...)]` type hints.
- **`_invoke()`.** Each tool hands its arguments to a blocking implementation in
  [tools/](https://github.com/kjetilly/opm-flow-mcp/tree/main/opm_flow_mcp/tools). `_invoke()`
  runs it in a worker thread (`anyio.to_thread`), so a slow `validate_deck` doesn't hold up a
  `simulation_status` call made in parallel, and logs the call, its outcome and its duration.
- **Run registry.** `RUNS` maps each `run_id` to the flow process `run_deck` started. It lives in
  memory only; see [Simulations on this machine](simulations.md#running-flow).
- **Parsers.** [simulation/](https://github.com/kjetilly/opm-flow-mcp/tree/main/opm_flow_mcp/simulation)
  reads what opmi prints and flow's `.DBG` and `.PRT` log files.
- **Results.** The output tools are an optional extension, the package
  [ext/output](https://github.com/kjetilly/opm-flow-mcp/tree/main/opm_flow_mcp/ext/output): the
  server imports it only if it is there, and a plugin can be
  [built without it](packaging.md#leaving-out-the-output-tools). In it, [results.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/ext/output/results.py)
  reads the binary output files through
  [readers.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/ext/output/readers.py), with
  `opm.io.ecl` or resdata as `output_reader` in the configuration says, and draws plots with
  matplotlib. [plots.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/ext/output/plots.py)
  has the well, multi-slice and 3D plots.
- **Jobs.** The job tools go through `Cluster`, which is described in [Jobs and clusters](clusters.md).

At start-up `main()` reads the command line and the configuration, sets up logging, and shapes
the server to what it finds: it adds the output tools if `ext/output` is part of the installation
and the configured output reader, numpy and matplotlib can be imported (not with `output_reader`
`"none"`), with local
runs switched off it withdraws `run_deck` and `cancel_run`, and it appends a sentence to the server's instructions
that tells the model where simulations run. Only then does it start answering on stdio.

## A typical session

A user asks: *"Validate `opm-data/spe1/SPE1CASE1_WRONG.DATA`, fix whatever is wrong, run it, and
tell me the field's cumulative oil production."* To answer that, the assistant does the
following:

1. Calls `validate_deck`. The result says the deck fails at `parse_deck` because of the unknown
   keyword `EQLDIMSWRONG` on line 31.
2. Opens the deck, changes the keyword to `EQLDIMS` and calls `validate_deck` again, which now
   passes.
3. Calls `run_deck` and gets a `run_id` back straight away.
4. Calls `simulation_status` every so often while the run goes on (`running`, 43 %, …).
5. Once the status is `completed`, calls `simulation_result` and reads `OIL PROD` for `FIELD`
   from the cumulative table (45 898 MSTB).

The same session, message by message. Polling is the agent's choice; the server never pushes
progress to the client.

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant Agent as LLM agent (MCP client)
    participant MCP as opm-flow-mcp
    participant opmi
    participant flow
    participant DBG as SPE1CASE1.DBG

    User->>Agent: "Validate, fix, run and report cumulative oil"
    Agent->>MCP: validate_deck(deck_path)
    MCP->>opmi: opmi SPE1CASE1_WRONG.DATA
    opmi-->>MCP: rc=1, "Unknown keyword: EQLDIMSWRONG"
    MCP-->>Agent: valid=false, failed_stage=parse_deck, errors=[…line 31…]

    Note over Agent: Agent edits the deck<br/>(EQLDIMSWRONG → EQLDIMS)
    Agent->>MCP: validate_deck(deck_path)
    MCP->>opmi: opmi SPE1CASE1.DATA
    opmi-->>MCP: rc=0, all stages complete
    MCP-->>Agent: valid=true

    Agent->>MCP: run_deck(deck_path)
    MCP->>flow: Popen flow --output-dir=… (background)
    MCP-->>Agent: run_id=9231eec0daf5
    activate flow
    flow->>DBG: report steps, time steps, well reports …

    loop until state ∉ {starting, initializing, running}
        Agent->>MCP: simulation_status(run_id)
        MCP->>DBG: parse
        MCP-->>Agent: state=running, day 1550/3650 (42 %)
    end

    flow->>DBG: "End of simulation" + statistics
    deactivate flow
    Agent->>MCP: simulation_status(run_id)
    MCP-->>Agent: state=completed, 100 %
    Agent->>MCP: simulation_result(run_id)
    MCP->>DBG: parse final well report + statistics
    MCP-->>Agent: tables, performance, message counts
    Agent-->>User: "FIELD cumulative oil: 45 898 MSTB after 123 timesteps"
```

The output tools carry on from there. Asked *"Plot the gas saturation in the cross-section
through the injector at the end, and give me FOPR and the well BHPs as a CSV"*, the assistant
calls `output_inventory` (INJ is connected in cell 1,1,1), then
`plot_cell_property(array="SGAS", slice_axis="j", slice_index=1)`, and then
`extract_summary(keys=["FOPR", "WBHP:*"], output_file="spe1.csv")`.

## Source layout

```text
opm_flow_mcp/
  server.py              MCP server: tool registration, logging, main()
  settings.py            paths taken from environment variables and the configuration file
  server_config.py       ServerConfig: the "local" and "cluster" sections of the configuration file
  tools/                 blocking tool implementations; common.py: invoke() and shared parameters
  ext/                   optional parts of the server, one package each
    output/                the output tools (left out by package-for-dist.py --no-output-tools)
      tools.py               the tools as the server offers them, register()
      readers.py             opm.io.ecl or resdata behind one interface
      results.py             reading EGRID/INIT/UNRST/SMSPEC, extraction, plots
      plots.py               well curves, well placement, several slices, 3D view
  runners/               how commands are executed
    local_runner.py        LocalRunner (subprocess.run)
    ssh_runner.py          SshRunner (fabric connection to <hostname>)
    get_runner.py          get_runner(hostname)
    command_error.py       CommandError: explanation + command, return code, stdout, stderr
    json_output.py         run_json / parse_json
    remote_files.py        RemoteFiles: mkdir, stat, list, tail (os here, ls/tail/mkdir on the host)
  clusters/              queueing systems
    cluster.py             Cluster: submit, job_status, cancel, list_output_files, list_queues
    cluster_config.py      ClusterConfig, Queue (the JSON configuration file)
    path_map.py            PathMap (local path <-> cluster path)
    base_submitter.py      BaseSubmitter
    slurm/ lsf/ local/     SlurmSubmitter, LsfSubmitter, LocalSubmitter
    get_submitter.py       get_submitter(scheduler, runner)
    job.py job_script.py   JobSpec, the bash job script
    job_registry.py        JobRegistry (job id -> configuration, persisted)
    job_monitor.py         JobMonitor (scheduler state + job status file + cancel requests)
  simulation/            flow on this machine
    run.py                 Run: a background flow process started by run_deck
    deck.py                argument checks (deck, output dir, flow options)
    deck_validator.py      DeckValidator (opmi)
    dbg_parser.py          .DBG/.PRT parsing
    flow_options.py        FlowOptions (flow --help-all)
  tasks/                 MCP tasks extension (Task, TasksExtension)
  tools/                 the blocking implementations behind the MCP tools
scripts/
  launch.py              the launcher an MCP client starts (see Installation and packaging)
  package-for-dist.py    builds the redistributable plugin zip
tests/                   the pytest suite (see Development)
fake_lsf/                dummy bsub/bjobs/bqueues for the tests
docs/                    these pages
```

The [module reference](reference.md) has the docstrings of these modules.
