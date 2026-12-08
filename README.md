# opm-flow-mcp

A stdio MCP server for OPM Flow. It is a uv project built on the official `mcp` Python SDK (2.x, `MCPServer`).

| Tool | What it does |
|---|---|
| `validate_deck` | Runs `build/opm-common/bin/opmi` on a deck. Returns `valid`, the error message, the stage that failed (`parse_deck`, `eclipse_state`, `schedule`, `summary_config`) and log messages. |
| `run_deck` | Runs `build/opm-simulators/bin/flow` in the background and returns a `run_id` straight away. Pass `wait=true` to block until it finishes. Optional: `output_dir`, `extra_args`. |
| `simulation_status` | Reads the `.DBG` file and returns the state (`starting`/`initializing`/`running`/`completed`/`failed`), the current day and date, the report step and the progress in %. |
| `simulation_result` | Reads the `.DBG` file and returns the last well report (production, injection and cumulative tables per field/group/well), the end-of-run statistics (timesteps, iterations, timings) and the error summary. |
| `output_inventory` | Lists what the output files hold: unit system, grid dimensions (and whether the model is 2D), INIT arrays, restart report steps with dates, the cell arrays in the last restart step, wells with their connections, and summary keys (filter with `summary_pattern`, e.g. `W*:PROD`). |
| `extract_summary` | Returns summary time series (`FOPR`, `WBHP:*`, …, wildcards allowed) with days, dates, units and min/max/mean/first/last. `report_steps_only` keeps only report steps. `output_file` writes a `.csv`, `.json` or `.npz` table. |
| `extract_cell_data` | Returns per-cell values of restart arrays (`PRESSURE`, `SWAT`, `SGAS`, `RS`, …) or INIT arrays (`PORO`, `PERMX`, `DEPTH`, …) as rows of `I, J, K, ACTIVE_INDEX, X, Y, DEPTH, <arrays>`. Select `cells`, a `box` or a `slice_axis`/`slice_index`; take one `report_step`, a list, or `"all"`. `SOIL` is derived from `SWAT`/`SGAS` when it isn't stored. `output_file` writes `.csv`, `.json` or `.npz`. |
| `plot_cell_property` | Draws a cell array as a PNG: the whole model if it is 2D (detected from the dimension that is 1), or a slice of a 3D model (`k` = map of a layer, `j` = x–z section, `i` = y–z section). Uses the real corner-point geometry, blanks inactive cells, marks well connections, and supports `log_scale`, `vmin`/`vmax`, `colormap` and `equal_aspect`. Returns the image and the file path. |
| `plot_summary` | Plots summary vectors as a PNG, one panel per unit, against days or dates. |
| `flow_options` | Runs `flow --help-all` and returns every option with its type, default and description. `where="local"` asks the flow on this machine, `where="cluster"` the one jobs run with. `pattern` filters. |
| `list_queues` | Lists the configured queues with cores per node, memory and wall time limits, plus what the scheduler reports about each. |
| `submit_job` | Submits one deck to SLURM or LSF (or starts it as a local process) with `cores` MPI processes on one node. Returns the `job_id` and the full job configuration. |
| `submit_ensemble` | Submits a list of decks, one job each, and returns an `ensemble_id` and the `job_ids`. Members that cannot be submitted are listed under `failures`; the rest still go in. |
| `job_status` | State of a job or ensemble (`pending`/`running`/`completed`/`failed`/`cancelled`/`unknown`), exit code, scheduler reason, and the job log when it did not end well. `timeout_seconds` waits for the job to finish. An unknown id returns `found=false` and the jobs that are still active. |
| `list_job_output_files` | Lists the files in a job's output directory with sizes and times, as cluster paths and, where the path map covers them, as local paths. |

You can point `simulation_status` and `simulation_result` at a run in three ways: `run_id`, `dbg_path`, or `deck_path` with an optional `output_dir`. The last two also work for runs this server did not start. The output-file tools take `run_id`, `deck_path` (+ `output_dir`), or `case_path`: any output file (`/out/CASE.UNRST`), the case base path, or a directory with one `.EGRID`.

Extracted tables stay in the response up to `max_inline_values` numbers (20 000 by default). Larger results need `output_file`, so a full-field extraction doesn't flood the model's context.

## How it is meant to be used

The server lets an AI assistant work on OPM Flow decks itself. It checks a deck, fixes it, runs it, watches the run and reads the numbers back, all without anyone switching to a terminal. The assistant runs the server as a subprocess and talks to it over stdin/stdout. You keep working in plain language:

> *"Validate `opm-data/spe1/SPE1CASE1_WRONG.DATA`, fix whatever is wrong, run it, and tell me the field's cumulative oil production."*

To answer that, the assistant does the following:

1. Calls `validate_deck`. The result says the deck fails at `parse_deck` because of the unknown keyword `EQLDIMSWRONG` on line 31.
2. Opens the deck, changes the keyword to `EQLDIMS` and calls `validate_deck` again, which now passes.
3. Calls `run_deck` and gets a `run_id` back straight away.
4. Calls `simulation_status` every so often while the run goes on (`running`, 43 %, …).
5. Once the status is `completed`, calls `simulation_result` and reads `OIL PROD` for `FIELD` from the cumulative table (45 898 MSTB).

The output tools carry on from there. Ask *"Plot the gas saturation in the cross-section through the injector at the end, and give me FOPR and the well BHPs as a CSV"*, and the assistant calls `output_inventory` (INJ is connected in cell 1,1,1), then `plot_cell_property(array="SGAS", slice_axis="j", slice_index=1)`, and then `extract_summary(keys=["FOPR", "WBHP:*"], output_file="spe1.csv")`.

Each tool does one step that is cheap to check. The model decides what to do with each result: fix the deck and validate again, keep waiting, give up on a failed run, or compare results. The server only runs the binaries and turns their text output into structured JSON, so it does no reasoning itself.

### Architecture

```mermaid
flowchart LR
    subgraph Client["MCP client (e.g. Claude Code)"]
        LLM["LLM / agent"]
    end

    subgraph Server["opm-flow-mcp (Python, MCPServer)"]
        direction TB
        Tools["Tools<br/>validate_deck · run_deck<br/>simulation_status · simulation_result<br/>output_inventory · extract_* · plot_*"]
        Invoke["_invoke()<br/>logging + worker thread"]
        Runs[("RUNS registry<br/>run_id → process")]
        Parser["DBG / PRT / opmi<br/>output parsers"]
        Results["results.py<br/>opm.io.ecl + numpy + matplotlib"]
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

### A typical session

The sequence below is the "fix, run and report" example from above, message by message. Polling is the agent's choice. The server never pushes progress to the client.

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

### Run states reported by `simulation_status`

`simulation_status` works the state out each time it is called. It looks at the DBG file (does it exist, has the main loop started, is there an `End of simulation` marker or an `Error summary`) and, for runs this server started, at the flow process (still running, or its exit code).

```mermaid
stateDiagram-v2
    direction LR
    [*] --> starting: run_deck (DBG not written yet)
    starting --> initializing: DBG exists, deck being set up
    initializing --> running: "Starting main simulation loop"
    running --> running: new report / time step
    running --> completed: "End of simulation"
    initializing --> failed: process exits rc≠0
    running --> failed: process exits rc≠0
    running --> exited: process exits rc=0 without end marker
    completed --> [*]
    failed --> [*]
    exited --> [*]

    note right of failed
        Runs looked up by dbg_path / deck_path
        (no process handle): an Error summary
        without "End of simulation" ⇒ failed,
        neither ⇒ running_or_interrupted
    end note
```

### What `validate_deck` checks

`opmi` reads the deck through the same opm-common input pipeline that flow uses, but runs no simulation. `validate_deck` reports which stage failed, so the agent can tell a syntax error (`parse_deck`) from, for example, a well defined against a cell that doesn't exist (`schedule`).

```mermaid
flowchart TD
    A([deck_path]) --> B{file exists?}
    B -- no --> E1[/ToolError: Deck file not found/]
    B -- yes --> P["parse_deck<br/>Parser::parseFile"]
    P -- ok --> S["eclipse_state<br/>grid, properties, PVT"]
    S -- ok --> SC["schedule<br/>wells, controls, events"]
    SC -- ok --> SU["summary_config<br/>SUMMARY section"]
    SU -- ok --> OK([valid = true])
    P -- error --> F
    S -- error --> F
    SC -- error --> F
    SU -- error --> F
    F([valid = false<br/>failed_stage + errors])
```

**Without opmi.** If the opmi executable is not found (it is not part of every flow installation, for example the Windows package), `validate_deck` falls back to a dry run of flow: `flow --enable-dry-run=true --output-mode=none --enable-ecl-output=false <deck>` (plus a temporary `--output-dir`, so nothing is created next to the deck). flow reads the deck and sets up the simulation without taking a time step. The result has `"validator": "flow dry run"` and a `note` saying so; it is valid when flow exits with 0, and otherwise `errors` holds the error paragraphs flow printed (or everything it printed, if none starts with "Error"). There are no per-stage results in this mode.

### Other ways to use it

- **Debugging a deck:** have the agent validate and fix in a loop, then explain each fix.
- **Parameter studies:** have the agent copy a base deck, change a keyword (a well rate, a permeability multiplier), start several `run_deck` calls in parallel, then compare `simulation_result` across the runs. Each run gets its own output directory and `run_id`.
- **Watching long runs:** start a large case with `run_deck` and keep working. Ask now and then for its status. If the server restarts, use `dbg_path` to check the same run without a `run_id`.
- **Checking runs from elsewhere:** `simulation_status` and `simulation_result` also read DBG files from runs started outside the server, such as by hand, from a script or on CI.
- **Checks in scripts or CI:** use any MCP client, such as the SDK's `Client` (see the test), to validate decks before merging, or to check a regression case's final cumulative totals.
- **Teaching:** a student asks in plain language what a deck does, what a keyword error means or why a run failed. The agent answers from the real output of opmi and flow.

### Limitations

- **Results:** `simulation_result` returns the *last* well report from the DBG file. For time series and cell data, use `extract_summary` and `extract_cell_data`, which read the binary output.
- **Output formats:** the output tools read unified, unformatted files only (`EGRID`, `INIT`, `UNRST`, `SMSPEC`/`UNSMRY` or `ESMRY`). They don't read formatted (`F*`) files, separate restart files (`.X0001`) or LGRs. `MAPAXES` is ignored, so coordinates are in the grid's local system.
- **Plot slices:** `j`/`i` sections use x/y as the horizontal axis, which suits grids aligned with the axes. A heavily rotated grid would need a distance-along-section axis.
- **Restarts:** the `run_id` registry is kept in memory and is lost when the server restarts. flow is started in its own session, so a run keeps going after the server exits; check it later with `dbg_path`.
- **Cancelling:** there is no tool to cancel a run yet. Use `kill <pid>` with the `pid` that `run_deck` returned.
- **Scope:** `run_deck`, `validate_deck` and the output tools work on the local machine. The job tools below can use a cluster. `extra_args` takes flow options (`--…`) only.

## Running on a cluster (SLURM, LSF) or locally

The job tools (`list_queues`, `submit_job`, `submit_ensemble`, `job_status`, `list_job_output_files`) run flow through a queueing system. Without a `cluster` section in the configuration file they start the same job script with bash as a background process on this machine (this needs bash), so the same calls work everywhere.

### Layering

```mermaid
flowchart LR
    T["job tools<br/>tools/job_tools.py"] --> C["Cluster<br/>config · path map · registry · monitor"]
    C --> S{"Submitter"}
    S --> SL["SlurmSubmitter<br/>sbatch · squeue · sacct"]
    S --> LS["LsfSubmitter<br/>bsub · bjobs · bqueues"]
    S --> LO["LocalSubmitter<br/>bash, detached"]
    SL & LS & LO --> R{"Runner"}
    R --> LR["LocalRunner<br/>subprocess"]
    R --> SR["SshRunner<br/>ssh &lt;hostname&gt; command"] --> LR
```

- A **runner** ([opm_flow_mcp/runners/](opm_flow_mcp/runners/)) is a callable with the signature of `subprocess.run`: `runner(cmd, input=…, timeout=…, check=…)`. `LocalRunner` calls `subprocess.run`. `SshRunner` wraps another runner and turns each command into `ssh <hostname> <command>`. `get_runner(hostname)` returns the right one. Nothing else in the server calls `subprocess` for these commands, so a test can pass any callable in its place.
- A **submitter** ([opm_flow_mcp/clusters/](opm_flow_mcp/clusters/)) knows one queueing system and is given a runner: `SlurmSubmitter(runner)`. Calling it submits a job (`job_id = submitter(spec)`); `status()` and `queue_info()` ask the scheduler. `get_submitter(scheduler, runner)` picks the class by name.
- `RemoteFiles(runner)` does file access where the jobs run (checking the deck, creating the output directory, listing files, reading the log): a small Python helper runs there and answers in JSON.
- `Cluster` puts these together with the configuration, the `PathMap`, the `JobRegistry` and the `JobMonitor`, and is what the tools call.

The design follows [opm-container-scaling](https://github.com/sintefmath/opm-container-scaling): small callable classes, one per file, that receive their runner, and `get_…` functions that choose the implementation.

### Source layout

```
opm_flow_mcp/
  server.py              MCP server: tool registration, logging, main()
  settings.py            paths taken from environment variables and the configuration file
  server_config.py       ServerConfig: the "local" and "cluster" sections of the configuration file
  results.py             reading EGRID/INIT/UNRST/SMSPEC, extraction, plots
  runners/               how commands are executed
    local_runner.py        LocalRunner (subprocess.run)
    ssh_runner.py          SshRunner (ssh <hostname> command)
    get_runner.py          get_runner(hostname)
    command_error.py       CommandError: explanation + command, return code, stdout, stderr
    json_output.py         run_json / parse_json
    remote_files.py        RemoteFiles: mkdir, stat, list, tail through a runner
  clusters/              queueing systems
    cluster.py             Cluster: submit, job_status, list_output_files, list_queues
    cluster_config.py      ClusterConfig, Queue (the JSON configuration file)
    path_map.py            PathMap (local path <-> cluster path)
    base_submitter.py      BaseSubmitter
    slurm/ lsf/ local/     SlurmSubmitter, LsfSubmitter, LocalSubmitter
    get_submitter.py       get_submitter(scheduler, runner)
    job.py job_script.py   JobSpec, the bash job script
    job_registry.py        JobRegistry (job id -> configuration, persisted)
    job_monitor.py         JobMonitor (scheduler state + job status file)
  simulation/            flow on this machine
    run.py                 Run: a background flow process started by run_deck
    deck.py                argument checks (deck, output dir, flow options)
    deck_validator.py      DeckValidator (opmi)
    dbg_parser.py          .DBG/.PRT parsing
    flow_options.py        FlowOptions (flow --help-all)
  tasks/                 MCP tasks extension (Task, TasksExtension)
  tools/                 the blocking implementations behind the MCP tools
fake_lsf/                dummy bsub/bjobs/bqueues for the tests
```

### Machine-readable scheduler output

| | Command | Format |
|---|---|---|
| SLURM | `squeue --me --states=all --json`, `sacct -X --json`, `scontrol show partition --json` | JSON |
| SLURM built without the JSON plugin | `squeue -o "%i\|%T\|…"`, `sacct --parsable2 -o …`, `sinfo -o "%R\|%a\|…"` | explicit `\|`-separated fields |
| SLURM | `sbatch --parsable` | the bare job id |
| LSF | `bjobs -json -o "jobid stat exit_code …"`, `bqueues -json -o "…"` | JSON |
| LSF | `bsub` | no structured output: the id is taken from `Job <id>` in its message; if that is missing, the job is looked up by its unique name with `bjobs -json -J <name>` |

JSON is always tried first. Some SLURM installations are built without the JSON serializer (`--json` fails with `serializer_required`); the server notices this on the first query, logs it, and uses the delimited field form from then on. It never reads the human-readable tables.

Every job script also writes `<CASE>.job_status.json` in the output directory when it starts and when flow exits. Schedulers forget finished jobs after a few minutes (and SLURM accounting is often off), so this file is what supplies the exit code afterwards.

The only free text that is read is the `Job <id>` in bsub's message and `flow --help-all`; neither has a structured form.

### Configuration file

Point `OPM_MCP_CONFIG` at a JSON file; see [config.example.json](config.example.json). It has two optional sections:

```json
{
  "local": {
    "enabled": true,
    "flow_binary": "/usr/bin/flow"
  },
  "cluster": {
    "hostname": "cluster.example.com",
    "scheduler": "slurm",
    "default_queue": "normal",
    "flow_binary": "flow",
    "setup_commands": ["module load opm-simulators"],
    "work_dir": "/reservoir/opm_flow_mcp_runs",
    "queues": [
      {"name": "normal", "cores_per_node": 32, "memory_gb_per_node": 128, "max_wall_time_minutes": 2880},
      {"name": "bigmem", "cores_per_node": 64, "submit_args": ["--account=reservoir"]}
    ],
    "path_map": [{"local": "H:", "remote": "/reservoir"}]
  }
}
```

**`local`** controls runs on the machine the server runs on.

| Key | Meaning |
|---|---|
| `enabled` | `true` by default. With `false` only cluster runs are possible: the `run_deck` tool is not offered at all, and `flow_options` describes the cluster's flow. Needs a `cluster` section. |
| `flow_binary` | Path of flow on this machine. Takes precedence over `OPM_FLOW_BINARY`. A relative path with a directory part, such as `flow/bin/flow`, is relative to the plugin root (the directory that holds `opm_flow_mcp/`; that is how a [bundled flow](#redistributable-zip-with-the-packages-installed) is found); a bare name such as `flow` is looked up on `PATH`. |

What the three combinations mean:

| `local.enabled` | `cluster` section | Result |
|---|---|---|
| true (or no file) | absent | Everything runs on this machine. `submit_job`/`submit_ensemble` also run here, as background processes in a pseudo-queue `local`. |
| true | present | `run_deck` runs here; `submit_job`/`submit_ensemble` go to the cluster. |
| false | present | Cluster only. |

The server tells the model which of these applies: the sentence is appended to the server instructions the client reads at startup, and `list_queues` returns it as `mode` together with `cluster_configured` and `local_runs_enabled`. Without a cluster the instructions say so in capitals, and each `submit_job` result notes that the job ran on this machine.

**`cluster`** describes the cluster.

| Key | Meaning |
|---|---|
| `scheduler` | `slurm`, `lsf` or `local` (no queueing system). Required. |
| `hostname` | Host to reach with ssh. Leave it out to run the scheduler commands on this machine. One host per file. |
| `queues` | One entry per queue/partition: `name`, `cores_per_node` (required), and optionally `memory_gb_per_node`, `max_wall_time_minutes`, `description`, `submit_args` (extra `sbatch`/`bsub` arguments). |
| `default_queue` | Queue used when a call names none. |
| `flow_binary` | flow on the execution host. Default `flow`. |
| `mpi_command` | Launcher prefix for more than one core. Default `["mpirun", "-np", "{cores}"]`. |
| `setup_commands` | Shell lines run in the job script before flow, e.g. `module load …`. |
| `work_dir` | Where output directories go when a call gives no `output_dir`. Default: `opm_flow_mcp_runs/` next to the deck. |
| `path_map` | Optional `{"local", "remote"}` prefixes. A deck or output path below a `local` prefix is rewritten to the `remote` one; the longest prefix wins; drive letters compare case-insensitively and `\` becomes `/`. A path that is already absolute on the server passes through. |
| `python` | Python 3 on the execution host for the file helper. Default `python3`. |
| `login_shell` | `true` (default): every command on the host runs as `ssh <hostname> bash -lc '<command>'`, i.e. in a bash login shell. The shell ssh starts for a command is not a login shell, and on many clusters it has neither the scheduler (`bsub`, `bqueues`, `sbatch`, …) nor the module system on its `PATH` (`ssh host bqueues` says "command not found" while `ssh host 'bash -lc "bqueues"'` works). It also makes the commands independent of the account's own shell (csh/tcsh). `false`: pass the command to the remote shell as it is. |
| `ssh_command`, `ssh_options`, `shell_init` | ssh executable, its options (default `-o BatchMode=yes -o ConnectTimeout=15`), and a shell line run before every remote command, inside the login shell (e.g. `module load lsf`). |
| `command_timeout_seconds` | Timeout for each scheduler/ssh command. Default 60. |

ssh must work without a password prompt (key or agent); `BatchMode=yes` makes it fail at once otherwise.

### Jobs

`cores` is the number of MPI processes. Jobs are fixed to one node, so `cores` cannot exceed the queue's `cores_per_node`. The server keeps a dictionary `job_id → job configuration` (queue, cores, paths, command line, log file) and saves it to `OPM_MCP_JOB_STORE`, so job ids stay valid after a restart.

### Errors

A failed command is reported with a one-sentence explanation followed by the exact command, its return code and its complete stderr and stdout:

```
CommandError: Could not submit the job with sbatch on pilatusslurm: the remote command exited with return code 1 (through ssh on host 'pilatusslurm').
command: ssh -o BatchMode=yes -o ConnectTimeout=15 pilatusslurm 'sbatch --parsable --partition=no_such_partition …'
return code: 1
--- stderr ---
sbatch: error: invalid partition specified: no_such_partition
sbatch: error: Batch job submission failed: Invalid partition name specified
--- stdout ---
<empty>
```

ssh connection failures (return code 255), missing executables, timeouts, output that is not valid JSON, an invalid configuration file and bad requests (unknown queue, too many cores, missing deck, untranslatable path) each get their own explanation. A broken configuration file does not stop the server: the instructions carry a warning, and every tool that would run something reports the error.

### MCP tasks

`job_status` with `timeout_seconds > 0` can take as long as the simulation. For clients that declare the tasks extension (`io.modelcontextprotocol/tasks`, protocol 2026-07-28) the server answers such a call with a task handle and serves `tasks/get` and `tasks/cancel` ([opm_flow_mcp/tasks/](opm_flow_mcp/tasks/)). All other clients get the ordinary blocking call. The earlier experimental task form of protocol 2025-11-25 is not served, because the MCP SDK does not deliver it.

### Limitations of the job tools

- One host, one node per job. No job arrays: an ensemble is one job per member.
- No cancel tool yet; use `scancel`/`bkill` with the job id.
- The local output tools (`extract_summary`, plots, …) need the output files on a path this machine can read, i.e. a shared file system covered by `path_map`.

## How an MCP client talks to the server (Claude Code as the example)

Three parties are involved, and the model never talks to the server directly:

- **The model (Claude)** sees only the *descriptions* of the tools: name, docstring and input schema. When it wants to use one, it answers with a structured *tool-use request* and stops there.
- **The harness (Claude Code)** owns the connection. It starts the server, asks it which tools it has, checks your permission settings, sends each tool call to the server and puts the result back into the conversation.
- **The MCP server (the `opm_flow_mcp` package)** is an ordinary local process. It gets requests on **stdin**, answers on **stdout** and runs `opmi`/`flow` as child processes.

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

### Transport: JSON-RPC 2.0 over stdio

MCP's *stdio transport* is very simple. Each message is one line of UTF-8 JSON in [JSON-RPC 2.0](https://www.jsonrpc.org/specification) format:

- **Requests** have an `id` and a `method`, and get exactly one response with the same `id`: either a `result` or an `error`.
- **Notifications** have no `id` and get no response.
- **stdout belongs to the protocol.** One stray `print()` to stdout would corrupt the stream. That is why this server logs to a file, and the only thing it prints is one line to stderr when it starts.
- **Lifetime:** the server runs for as long as the harness keeps the pipe open. When Claude Code exits, it closes stdin, the server's read loop ends, and the log gets a `shutting down` line.

### Lifecycle of a session

The server follows MCP protocol revision **2026-07-28**. That revision has no `initialize` handshake. Every request carries its own envelope in `params._meta`: the protocol version (`io.modelcontextprotocol/protocolVersion`), the client's capabilities (`io.modelcontextprotocol/clientCapabilities`) and, optionally, the client's name and version (`io.modelcontextprotocol/clientInfo`). A client finds out what the server supports with `server/discover`, which it may send first. On stdio, a client that also speaks older revisions should send it first, and fall back to `initialize` only if the reply is not a modern one.

The server answers both kinds of client. The client's first request decides the era of the connection, for as long as the process runs:

- A request that carries the 2026-07-28 envelope opens a 2026-07-28 connection. A later `initialize` on it is refused with `-32022` (unsupported protocol version), naming the versions served.
- `initialize` opens a 2025-11-25 connection with the usual handshake, even if the client proposes `2026-07-28`, because that revision has no `initialize`. Requests that carry the envelope are then refused.

On a 2026-07-28 connection, a request whose envelope lacks a required key is refused with `-32602`. A protocol version the server does not know is refused with `-32022`, with `{"supported": [...], "requested": ...}` as the error data. The checks are in [test_protocol.py](test_protocol.py).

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

### The actual messages

These messages were recorded from this server, with long values shortened. Opening a 2026-07-28 connection:

```jsonc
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

The capabilities name only what the server offers. `tools.listChanged` is `false` because the tool list is settled before the first request and never changes while the server runs. So the server does not serve `subscriptions/listen`, the 2026-07-28 channel for change notifications. It has no prompts or resources: `prompts/*` and `resources/*` answer "Method not found". A 2025-11-25 client opens with `initialize` instead and gets `{"protocolVersion":"2025-11-25","serverInfo":{…},"capabilities":{"tools":{"listChanged":false}},"instructions":"…"}`, then sends `notifications/initialized`.

Tool discovery. The SDK builds `description` and `inputSchema` from the Python function's docstring and its type hints (`Annotated[..., Field(description=...)]`). Every 2026-07-28 request carries the same `_meta` envelope as `server/discover`, shortened to `{…}` below. Every result carries `resultType` and the `serverInfo` stamp in its `_meta`:

```jsonc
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

A tool call. The result appears twice: as human-readable `content` (pretty-printed JSON text) and as machine-readable `structuredContent`:

```jsonc
{"jsonrpc":"2.0","id":3,"method":"tools/call",
 "params":{"name":"validate_deck","arguments":{"deck_path":"/…/opm-data/spe1/SPE1CASE1_WRONG.DATA"}}}

{"jsonrpc":"2.0","id":3,"result":{
  "isError":false,
  "content":[{"type":"text","text":"{\n  \"valid\": false,\n  \"failed_stage\": \"parse_deck\", …}"}],
  "structuredContent":{"valid":false,"return_code":1,"failed_stage":"parse_deck",
    "errors":["Problem with keyword EQLDIMSWRONG\nIn /…/SPE1CASE1_WRONG.DATA line 31\nUnknown keyword: EQLDIMSWRONG"], …}}}
```

### Practical consequences

- **Descriptions act as instructions.** The model chooses tools from their docstrings, parameter descriptions and the server's `instructions` string, so those texts work like a prompt. They are why the model knows to poll `simulation_status` instead of waiting on `run_deck`.
- **Two kinds of failure.** A bad *input*, such as a missing deck, becomes a normal result with `"isError": true` and a readable message, so the model can react to it. A *protocol* problem, such as an unknown method or malformed JSON, becomes a JSON-RPC `error` that the harness handles.
- **Calls block until they return.** Every `tools/call` waits for its response, and MCP clients can time out long calls. That is why `run_deck` starts flow in the background and returns a `run_id` at once. Each poll is then a short call.
- **The server is concurrent.** Tools run in worker threads (`anyio.to_thread`), so a slow `validate_deck` or `run_deck(wait=true)` doesn't hold up a `simulation_status` call made in parallel.
- **Permissions:** Claude Code asks before it runs an MCP tool, unless you allowed it. Tool names follow the pattern `mcp__<server>__<tool>`, so a rule such as `mcp__opm-flow__simulation_status` can pre-approve the read-only tools while `run_deck` keeps asking.
- **Where the setup lives:** `claude mcp add` saves the command (`uv run --directory … opm-flow-mcp`) in Claude Code's configuration. With `--scope project` it goes into a `.mcp.json` file you can commit, so teammates get the same server. `claude mcp list` or `/mcp` inside Claude Code shows whether the server is connected.
- **Swapping clients:** nothing here is specific to Claude. Any MCP client (another IDE agent, the SDK's `Client` in [test_opm_flow_mcp.py](test_opm_flow_mcp.py), or a hand-written script that sends JSON lines) uses the same protocol.

## Install

The server is a plain stdio MCP server, so it works with any MCP client (harness). Nothing in the server or its launcher is specific to one of them.

**Requirements:** Python 3.12 or newer with the `venv` module, and network access to PyPI the first time. Job scripts and local jobs need `bash`.

### The launcher: dependencies through venv + pip

Get the code (`git clone`, or unpack an archive) and use this as the server command in your MCP client:

```sh
python3 /path/to/opm-flow-mcp/scripts/launch.py
```

[scripts/launch.py](scripts/launch.py) uses only the standard library. It:

1. creates a virtual environment in a data directory,
2. runs `pip install -r requirements.txt` in it ([requirements.txt](requirements.txt): `mcp`, `numpy`, `matplotlib`), then tries each line of [requirements-optional.txt](requirements-optional.txt) (`opm`, for the output tools) and only warns if one cannot be installed,
3. starts `python -m opm_flow_mcp` with that environment.

Steps 1 and 2 run only when a requirements file or the Python version has changed. Everything the launcher and pip print goes to stderr and to `install.log` in the data directory, never to stdout, which belongs to the MCP protocol.

| Option | Meaning |
| --- | --- |
| `--data-dir DIR` | Where the environment, `install.log` and the server's `logs/` go. Default: `$OPM_MCP_DATA_DIR`, else a per-user directory: `~/.local/share/opm-flow-mcp` (or `$XDG_DATA_HOME/opm-flow-mcp`), `~/Library/Application Support/opm-flow-mcp` on macOS, `%LOCALAPPDATA%\opm-flow-mcp` on Windows. |
| `--install-only` | Install if needed and exit. |
| `--reinstall` | Throw the environment away, install again and exit. |
| `--quiet` | Print only errors. |

A first installation with a cold pip cache can take longer than a client waits for a server to start (often 30 to 60 s). To avoid a failed first connection, install once by hand before you register the server:

```sh
python3 /path/to/opm-flow-mcp/scripts/launch.py --install-only
```

The server is configured through environment variables (see [Configuration](#configuration-environment-variables)); the two you are most likely to set are `OPM_MCP_CONFIG` (the JSON file with the `local` and `cluster` sections) and `OPM_FLOW_BINARY`. The configuration file can also be given on the command line, `launch.py --config /path/to/config.json` (or `opm-flow-mcp --config ...` without the launcher), which wins over `OPM_MCP_CONFIG`. If neither is given, the server uses `config.json` in the data directory when there is one. Without them, everything runs on this machine with `flow` and `opmi` from `PATH`.

### Registering the server in a client

Every client needs the same three things: the command (`python3`), the argument (the path of `scripts/launch.py`) and, optionally, environment variables. Only the file they go in differs; check your client's documentation for where it is.

Most clients (Claude Desktop, Cursor, Windsurf, Gemini CLI, Cline and others) use a JSON file with an `mcpServers` map:

```json
{
  "mcpServers": {
    "opm-flow": {
      "command": "python3",
      "args": ["/path/to/opm-flow-mcp/scripts/launch.py", "--config", "/path/to/config.json"]
    }
  }
}
```

VS Code (`.vscode/mcp.json`) uses the same entry under `"servers"` instead of `"mcpServers"`. Codex uses TOML (`~/.codex/config.toml`):

```toml
[mcp_servers.opm-flow]
command = "python3"
args = ["/path/to/opm-flow-mcp/scripts/launch.py", "--config", "/path/to/config.json"]
```

Clients with a command line usually have a one-liner, for example `claude mcp add opm-flow -- python3 /path/to/opm-flow-mcp/scripts/launch.py --config /path/to/config.json`.

Of these, only Claude Code (`claude mcp add`) has been tested from the client side; the others are the same stdio command, exercised here with the MCP SDK's own client.

### Without the launcher

The project is also an ordinary Python package, so any environment manager works:

```sh
python3 -m venv .venv && .venv/bin/pip install ".[results]"    # then run: .venv/bin/opm-flow-mcp
uv run --directory /path/to/opm-flow-mcp opm-flow-mcp          # uv creates the environment
```

### Agent Plugins 1.0.0 package

The repository root is a plugin in the vendor-neutral [Agent Plugins 1.0.0](https://agent-plugins.org/specification) format, so a client that implements that specification can load the directory as it is:

- [plugin.json](plugin.json): the manifest (`$schema`, name `opm-flow-mcp`, version, description, author, repository, license, keywords).
- [mcp.json](mcp.json): one stdio server, `python3 ${PLUGIN_ROOT}/scripts/launch.py --data-dir ${PLUGIN_DATA}`. The virtual environment, `install.log` and the server's logs therefore go to the data directory the client keeps for the plugin, which survives updates.

Both files validate against the published 1.0.0 JSON Schemas. Version 1.0.0 of the specification has no user settings, hooks or install step, which has two consequences:

- **Configuration:** the packaged `mcp.json` cannot carry a path that is yours, so do one of three things: add `"--config", "/path/to/config.json"` to the `args` in the installed copy of `mcp.json` (an update of the plugin may overwrite it); set `OPM_MCP_CONFIG` in the environment the client starts servers with; or put the file at `config.json` in the plugin's data directory (the launcher's `--data-dir`), which the server reads when neither of the other two is given. `list_queues` reports which file is in use.
- **First start:** the dependencies are installed when the server is first started, which may exceed the client's start-up timeout once. Start the server again afterwards, or run `launch.py --install-only --data-dir <data directory>` by hand first. A bundled plugin (next section) avoids this.

### Redistributable zip with the packages installed

[package-for-dist.py](package-for-dist.py) builds a zip of the plugin that a client such as Claude or Codex can install as it is. Its Python packages are already installed, so the first start does not need pip, network access, or the time either takes. You give it the `mcp.json` and the configuration file to ship:

```bash
python3.13 package-for-dist.py mcp.json local-config.json
```

The zip goes to `dist/opm-flow-mcp-<version>-py<X.Y>-<os>-<machine>.zip` (or `-o FILE`). Its top level is the plugin root: `plugin.json`, the given `mcp.json`, the configuration file under its own name, `scripts/launch.py`, `opm_flow_mcp/`, and `site-packages/` with everything from `requirements.txt` and, where pip finds a wheel, `requirements-optional.txt`. `bundle.json` records what `site-packages/` was built for and the version of every package. `mcp.json` must pass the configuration file to the launcher as `${PLUGIN_ROOT}/<its name>`, for example `"--config", "${PLUGIN_ROOT}/local-config.json"`. The script refuses an `mcp.json` that does not, or that refers to any other `${PLUGIN_ROOT}/...` file the plugin does not have.

Compiled packages (numpy, matplotlib, pydantic-core, opm and others) only work with the Python version and platform they were built for. The script builds for the Python that runs it, or for `--python PYTHON`, so build one zip per operating system, processor and Python version you hand out. At start-up the launcher uses the bundled packages with the Python that runs it if they fit. Otherwise it looks for `pythonX.Y` on `PATH` (`py -X.Y` on Windows), so a `python3` of another version still works when the right one is installed. Only when neither fits does it warn and fall back to installing with pip, as without a bundle. The server then runs with `python -S`, on the bundled packages only, unaffected by whatever else that Python has installed.

`--flow DIR` bundles flow as well. The folder is copied into the plugin as `flow/`, with symbolic links copied as the files they point to, because not every unpacker restores links from a zip. The flow executable must be in it as `bin/flow`, as `flow`, or as the only file called `flow` somewhere below. In the bundled copy of the configuration file, `local.flow_binary` is set to that executable relative to the plugin root, for example `flow/bin/flow`, which the server resolves against the folder that holds `opm_flow_mcp/`. The rest of the configuration is unchanged; the cluster's `flow_binary` is the cluster's own flow and stays as it is. The launcher makes the bundled executables executable again if the unpacker dropped their mode.

```bash
python3.13 package-for-dist.py mcp.json local-config.json --flow /path/to/opm-install
```

flow is as platform-specific as the Python packages, and it needs its shared libraries. The folder must therefore hold everything flow needs that is not on every machine that uses the plugin. The script lists the libraries flow loads from outside the folder and the operating system's own directories (`otool -L` on macOS, `ldd` on Linux), since those must exist at the same place on every such machine. A build tree usually links to many, such as Homebrew's boost, suite-sparse and MPI on macOS; an installation made relocatable (RPATH `$ORIGIN` or `@loader_path`) links to none. The smoke test also checks that the server uses the bundled flow, by asking it for flow's options, and reports whether flow runs on the build machine.

The script installs the packages into a scratch virtual environment, which needs network access for pip. It copies them into the plugin without pip itself and precompiles them (hash-checked `.pyc`, so nothing is written into the installed plugin at run time). Before it writes the zip, it starts the server from the staged plugin with the `mcp.json` entry and checks that the server answers and that the configuration file loads; `--no-check` skips this. The summary lists the bundled packages and warns when the output tools would be missing. On macOS, `brew install cjson fmt` is still needed on every Mac that uses the plugin, for the reason in the next section.

### The output tools and the `opm` package

`output_inventory`, `extract_*` and `plot_*` need `opm.io.ecl` from the `opm` package. When that package cannot be imported at start-up, the server does not offer these five tools at all, and its instructions tell the model that they are unavailable and why; validation, runs and jobs are unaffected. Install the package and restart the server to get them back. PyPI has no `opm` wheel for every Python version (none for 3.15 at the time of writing, 3.12 works); if your `python3` is such a version, start the launcher with a Python that has a wheel and run it once with `--reinstall`, or point `OPM_PYTHON_PATH` at a build tree. On macOS the `opm` wheel from PyPI links against Homebrew libraries, so it also needs `brew install cjson fmt`. On Linux the wheel is self-contained. The other tools work without it.

## Setup (development checkout)

```sh
cd opm-flow-mcp
uv sync
```

The output tools need the opm-common Python bindings (`opm.io.ecl`) in `build/opm-common/python`, compiled for the **same Python as this venv** (3.12 or newer; the example uses 3.13). If that import fails, the server falls back to an installed `opm` package (`uv sync --extra results`, or `pip install opm`):

```sh
cd build
cmake . -DOPM_ENABLE_PYTHON=ON -DPython3_EXECUTABLE=/opt/homebrew/opt/python@3.13/bin/python3.13
ninja opmcommon_python          # -> build/opm-common/python/opm/opmcommon_python.cpython-313-darwin.so
```

This also enables the opm-simulators bindings (`ninja BlackOil GasWater OnePhase` → `build/opm-simulators/python/opm/simulators`). The server finds the opm package by itself. You don't need to set `PYTHONPATH`.

## Register a development checkout

Use `uv run --directory /path/to/opm-flow-mcp opm-flow-mcp` as the server command in your client (see [Registering the server in a client](#registering-the-server-in-a-client)), for example:

```sh
claude mcp add opm-flow -- uv run --directory /path/to/opm-flow-mcp opm-flow-mcp
```

## Configuration (environment variables)

- `OPM_FLOW_BINARY`: the flow executable (`local.flow_binary` in the configuration file takes precedence). Default: `../build/opm-simulators/bin/flow`, relative to this project, and if that does not exist, `flow` on `PATH` (the same rule applies to `opmi` and `OPM_OPMI_BINARY`).
- `OPM_OPMI_BINARY`: the opmi executable. Default: `../build/opm-common/bin/opmi`.
- `OPM_MCP_WORKDIR`: where run directories go when you don't give `output_dir`. Default: `$TMPDIR/opm_flow_mcp`.
- `OPM_MCP_LOG_FILE`: the log file. Default: `logs/opm_flow_mcp.log` in this directory (`logs/opm_flow_mcp.log` in the launcher's data directory when started through `scripts/launch.py`). It rotates at 10 MB and keeps 5 old files.
- `OPM_MCP_DATA_DIR`: default place for the log file and the job store. `scripts/launch.py` sets it to its data directory. Unset: this directory.
- `OPM_MCP_LOG_LEVEL`: `INFO` by default. Set it to `DEBUG` to also log full tool results and opmi's stderr.
- `OPM_PYTHON_PATH`: where to find the `opm` Python package, as a list separated by `os.pathsep`. Default: `../build/opm-common/python`.
- `OPM_MCP_CONFIG` (or `--config FILE` on the command line, which wins): the configuration file with the `local` and `cluster` sections (see above). Default: none, everything runs on this machine.
- `OPM_MCP_JOB_STORE`: where submitted jobs are remembered. Default: `opm_flow_mcp_jobs.json` next to the log file.

## Logging

The server uses Python's standard `logging` module. It writes to the log file only, because stdout carries the MCP protocol. It logs:

- **Each tool call:** a numbered line with the arguments, then one line with the outcome and duration. Outcomes are `valid=…`, `state=… progress_percent=…`, `run_id=…` and similar. Failures are logged at WARNING, and unexpected crashes with a traceback.
- **opmi:** each run, with its exit code and duration.
- **flow:** each start, with pid, deck, output directory and command line, and each exit, with exit code, wall time and the path to flow's stdout log. Non-zero exits are logged at WARNING.
- **The MCP SDK:** its warnings and errors.
- **The server:** when it starts and when it shuts down.

```
2026-11-11 13:14:07,183 INFO    [MainThread] opm_flow_mcp: call #2 validate_deck ok after 0.065 s: valid=False failed_stage=parse_deck return_code=1
2026-11-11 13:14:14,215 INFO    [reap-9231eec0daf5] opm_flow_mcp: run 9231eec0daf5: flow exited rc=0 after 7.03 s (stdout log: …/SPE1CASE1.flow_stdout.log)
```

## Test

```sh
uv run pytest -s
```

The test starts the server as a stdio subprocess with the SDK's `Client` and calls all nine tools. It runs `SPE1CASE1.DATA` and a broken copy of it (with `EQLDIMSWRONG`, written to a temp directory), then extracts and plots its output. It also plots `PERMX` on a dry run of the 2D corner-point cross-section `spe10model1/SPE10_MODEL1_CP.DATA` (100×1×20).

### Testing a deployment

[test_deployment.py](test_deployment.py) tests the real setup: it starts the server the way a client does (through `scripts/launch.py`), with your configuration, and calls every MCP tool once on SPE1CASE1 from opm-data. It submits real jobs: one single job and an ensemble of two. Run it as a script with the server's Python (it needs only the `mcp` package), or with pytest, where it is skipped unless asked for:

```sh
OPM_MCP_CONFIG=/path/to/config.json python test_deployment.py
OPM_MCP_DEPLOYMENT_TEST=1 pytest -s test_deployment.py
```

| Variable | Meaning |
| --- | --- |
| `OPM_MCP_TEST_DECK` | `SPE1CASE1.DATA` as seen from this machine (translated with `path_map`), or its path on the cluster. Default: `../opm-data/spe1/SPE1CASE1.DATA`. |
| `OPM_MCP_TEST_OUTPUT_DIR` | Base directory for the jobs' output, writable from the cluster. Default: the configured `work_dir`. |
| `OPM_MCP_TEST_QUEUE`, `OPM_MCP_TEST_CORES` | Queue (default: the default queue) and cores per job (default 1). |
| `OPM_MCP_TEST_TIMEOUT` | Seconds to wait for the jobs, pending time included. Default 900. |
| `OPM_MCP_TEST_SERVER` | `launcher` (default) or `module` (`python -m opm_flow_mcp` with this Python). |

Each step ends as PASS, FAIL (with the tool's full error text) or SKIP with the reason. Steps are skipped when the setup rules them out: `run_deck` and `validate_deck` when local runs are disabled or the deck is not on this machine, and the output tools (`output_inventory`, `extract_*`, `plot_*`) when the server does not offer them (no `opm` package) or when no finished run has its files visible here, i.e. the cluster's output directory is not covered by `path_map`. The exit code is 1 if a step failed.

### Unit and end-to-end tests

[test_protocol.py](test_protocol.py) checks how a connection opens, with raw JSON lines over stdio: `server/discover` and the per-request envelope of protocol 2026-07-28, the capabilities advertised, the `-32602`/`-32022` refusals, and the 2025-11-25 `initialize` handshake for older clients. [test_setup.py](test_setup.py) checks how the server adapts to what is installed: validation with a dry run of flow when opmi is missing, and no output tools without the `opm` package (flow is a stand-in script there). [test_plugin.py](test_plugin.py) checks the packaging: the Agent Plugins manifests against the rules of the 1.0.0 specification, that all version numbers agree, that the launcher keeps stdout clean, that it runs a bundled plugin without installing anything (and restores the mode of bundled executables), and that `package-for-dist.py` checks the `mcp.json` it is given and bundles a flow folder with the configuration pointed at it. [test_cluster.py](test_cluster.py) covers the job tools. LSF is tested against a dummy LSF in [fake_lsf/](fake_lsf/) (`bsub`, `bjobs`, `bqueues` that run the job with bash and answer in LSF's JSON), on this machine and without ssh. The SLURM test needs a real host and is skipped unless you name one:

```sh
OPM_MCP_TEST_SLURM_HOST=pilatusslurm uv run pytest -s test_cluster.py -k slurm
```

Not tested: reading cluster output through a mapped local path, which needs a file system shared between this machine and the cluster.

## License

GPL-3.0-or-later, the same as OPM. See [LICENSE](LICENSE).
