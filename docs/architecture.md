# Architecture

The harness starts the MCP server as a subprocess and exchanges JSON-RPC messages over
stdin and stdout. The assistant decides which tools to call and how to interpret each
result. For example, it can validate a deck, use a separate file editor to correct an
input error, and validate again. This server has no deck-editing tool.

The server invokes OPM binaries, tracks runs and jobs, reads logs and optionally reads
binary output. Tools return structured results and can also write tables and PNGs.

## Components

```mermaid
flowchart LR
    subgraph Client["MCP client (e.g. Claude Code)"]
        LLM["LLM / agent"]
    end

    subgraph Server["opm-flow-mcp (Python, MCPServer)"]
        direction TB
        Tools["MCP tools<br/>validation · direct runs · jobs<br/>Flow options · output analysis"]
        Invoke["invoke()<br/>logging + worker thread"]
        Jobs["Cluster<br/>runner · submitter · monitor"]
        Store[("Job registry on disk")]
        Runs[("RUNS registry<br/>run_id → process")]
        Parser["DBG / PRT / opmi<br/>output parsers"]
        Results["ext/output (optional)<br/>results.py + readers.py<br/>opm.io.ecl or resdata<br/>+ numpy + matplotlib"]
        Tools --> Invoke
        Invoke --> Runs
        Invoke --> Jobs
        Jobs --> Store
        Invoke --> Parser
        Invoke --> Results
    end

    subgraph OPM["Local OPM executables"]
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
    Jobs --> Target["Execution host<br/>SLURM · LSF · Bash"]
    Invoke -. writes .-> LOG
```

- **Tool registration.** [server.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/server.py)
  defines the core tools. The optional [output tools](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/ext/output/tools.py)
  register through `ext.output.register()`. The SDK builds tool descriptions and input
  schemas from docstrings and annotated type hints.
- **Execution.** [tools/common.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/tools/common.py)
  supplies `invoke()` (called `_invoke` in `server.py`). It runs the blocking
  implementation in a worker thread via `anyio.to_thread` and logs arguments,
  outcome and duration. Other requests can proceed during a long call.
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

At startup `main()` parses the command line and sets up logging. `apply_config()`
[checks the output extension and dependencies](configuration.md#output_reader),
removes `run_deck` and `cancel_run` if local runs are disabled and adds the execution
mode to the server instructions. The advertised tool list stays fixed until restart.

## A typical session

Suppose a copy of `SPE1CASE1.DATA` contains the misspelled keyword `EQLDIMSWRONG`,
as in the [end-to-end test](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_opm_flow_mcp.py).
A user asks the assistant to correct the error, run the deck and report cumulative
oil production. With local Flow, `opmi` and permission to edit the copy, the assistant
can follow this sequence. The harness polls for progress.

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
    MCP->>opmi: opmi SPE1CASE1.DATA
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
        MCP-->>Agent: state=running, day 1550/3650 (42.47 %)
    end

    flow->>DBG: "End of simulation" + statistics
    deactivate flow
    Agent->>MCP: simulation_status(run_id)
    MCP-->>Agent: state=completed, 100 %
    Agent->>MCP: simulation_result(run_id)
    MCP->>DBG: parse final well report + statistics
    MCP-->>Agent: tables, performance, message counts
    Agent-->>User: Report the FIELD cumulative oil production and units
```

For this deck, the cumulative table in `final_well_report.tables` gives the
`OIL PROD` value for the `FIELD` row. To plot gas saturation through the injector
and export field oil rates and well pressures, the assistant can reuse the same
`run_id` in three more calls.

1. `output_inventory` identifies well connections, arrays and summary keys.
2. `plot_cell_property` with `array="SGAS"`, `slice_axis="j"` and `slice_index=1`
   draws the section through the injector at the last saved step.
3. `extract_summary` with `keys=["FOPR", "WBHP:*"]` and `output_file="spe1.csv"`
   writes the table in the server's working directory.

## Source layout

```text
opm_flow_mcp/
  server.py              MCP server: tool registration, logging, main()
  settings.py            paths taken from environment variables and the configuration file
  server_config.py       ServerConfig (local, cluster, output_reader)
  tools/                 core tool implementations
    common.py              invoke() and shared parameters
    simulation_tools.py    validation, direct runs, log status and results
    job_tools.py           jobs, queues and flow_options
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
    deck_validator.py      DeckValidator (opmi or a local Flow dry run)
    dbg_parser.py          .DBG/.PRT parsing
    flow_options.py        FlowOptions (flow --help-all)
  tasks/                 MCP tasks extension (Task, TasksExtension)
scripts/
  launch.py              the launcher an MCP client starts (see Installation and packaging)
  package-for-dist.py    builds the redistributable plugin zip
tests/                   the pytest suite (see Development)
fake_lsf/                dummy bsub/bjobs/bqueues/bkill for the tests
docs/                    these pages
```

The [module reference](reference.md) has the docstrings of these modules.
