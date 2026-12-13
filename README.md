# opm-flow-mcp

[![Documentation](https://github.com/kjetilly/opm-flow-mcp/actions/workflows/docs.yml/badge.svg)](https://github.com/kjetilly/opm-flow-mcp/actions/workflows/docs.yml)

An [MCP](https://modelcontextprotocol.io) server for [OPM Flow](https://opm-project.org). It lets
an AI assistant (Claude Code, Claude Desktop, Codex, Cursor, VS Code and other MCP clients)
validate decks, run simulations on your machine or on a SLURM or LSF cluster, follow their
progress, and extract and plot the results. You work in plain language:

> *"Validate `opm-data/spe1/SPE1CASE1_WRONG.DATA`, fix whatever is wrong, run it, and tell me the
> field's cumulative oil production."*

The assistant calls `validate_deck`, fixes the unknown keyword it reports, validates again,
starts the run with `run_deck`, polls `simulation_status`, and reads the answer from
`simulation_result`. Then *"Plot the gas saturation through the injector at the end, and give
me FOPR and the well BHPs as a CSV"* becomes `output_inventory`, `plot_cell_property` and
`extract_summary`.

This README covers installing, registering and configuring the server. How it works inside is
described in the [documentation](docs/index.md).

## Tools

| Tool | What it does |
|---|---|
| `validate_deck` | Runs `opmi` on a deck (or a dry run of flow, if opmi is missing). Returns `valid`, the error message, the stage that failed (`parse_deck`, `eclipse_state`, `schedule`, `summary_config`) and log messages. |
| `run_deck` | Runs `flow` in the background and returns a `run_id` straight away. Pass `wait=true` to block until it finishes. Optional: `output_dir`, `extra_args`. |
| `simulation_status` | Reads the `.DBG` file and returns the state (`starting`/`initializing`/`running`/`completed`/`failed`), the current day and date, the report step and the progress in %. |
| `simulation_result` | Reads the `.DBG` file and returns the last well report (production, injection and cumulative tables per field/group/well), the end-of-run statistics (timesteps, iterations, timings) and the error summary. |
| `cancel_run` | Stops a `run_deck` run: SIGTERM to flow, SIGKILL if it is still running 10 s later. Its state becomes `cancelled`; the output written so far stays. |
| `output_inventory` | Lists what the output files hold: unit system, grid dimensions (and whether the model is 2D), INIT arrays, restart report steps with dates, the cell arrays in the last restart step, wells with their connections, and summary keys (filter with `summary_pattern`, e.g. `W*:PROD`). |
| `extract_summary` | Returns summary time series (`FOPR`, `WBHP:*`, …, wildcards allowed) with days, dates, units and min/max/mean/first/last. `report_steps_only` keeps only report steps. `output_file` writes a `.csv`, `.json` or `.npz` table. |
| `extract_cell_data` | Returns per-cell values of restart arrays (`PRESSURE`, `SWAT`, `SGAS`, `RS`, …) or INIT arrays (`PORO`, `PERMX`, `DEPTH`, …) as rows of `I, J, K, ACTIVE_INDEX, X, Y, DEPTH, <arrays>`. Select `cells`, a `box` or a `slice_axis`/`slice_index`; take one `report_step`, a list, or `"all"`. `SOIL` is derived from `SWAT`/`SGAS` when it isn't stored. `output_file` writes `.csv`, `.json` or `.npz`. |
| `plot_cell_property` | Draws a cell array as a PNG: the whole model if it is 2D (detected from the dimension that is 1), or a slice of a 3D model (`k` = map of a layer, `j` = x–z section, `i` = y–z section). Uses the real corner-point geometry, blanks inactive cells, marks well connections, and supports `log_scale`, `vmin`/`vmax`, `colormap` and `equal_aspect`. Returns the image and the file path. |
| `plot_summary` | Plots summary vectors as a PNG, one panel per unit, against days or dates. |
| `plot_well_curves` | Compares wells in a PNG: one panel per well vector (`WOPR`, `WWCT`, `WBHP`, …), one line per well, each well in the same colour throughout. `wells` takes wildcards; without `vectors` it shows the rates and BHP that are not zero everywhere. |
| `plot_well_placement` | Draws a PNG map of the wells at a report step: well heads, paths through the connected cells (deviated and horizontal wells show), names, type (producer, water/gas/oil injector) and open or shut. `array` colours the map with a cell property (`layer`, or the top active cell of each column). A 2D cross-section model is drawn as its section. |
| `plot_cell_slices` | Draws several slices of a cell array in one PNG on a shared colour scale: `slice_indices` compares layers or sections, `report_steps` follows one slice through time, both give a grid of panels (rows = report steps). |
| `plot_grid_3d` | Draws a 3D view of the grid coloured by a cell array, with the real corner-point geometry. `box` cuts the model open by index ranges; `min_value`/`max_value` keep the cells in a value range (of `filter_array` if given, e.g. pressure where `SGAS >= 0.1`). `elevation`, `azimuth` and `z_exaggeration` set the view; wells are drawn with their names. |
| `flow_options` | Runs `flow --help-all` and returns every option with its type, default and description. `where="local"` asks the flow on this machine, `where="cluster"` the one jobs run with. `pattern` filters. |
| `list_queues` | Lists the configured queues with cores per node, memory and wall time limits, plus what the scheduler reports about each. |
| `submit_job` | Submits one deck to SLURM or LSF (or starts it as a local process) with `cores` MPI processes on one node. Returns the `job_id` and the full job configuration. |
| `submit_ensemble` | Submits a list of decks, one job each, and returns an `ensemble_id` and the `job_ids`. Members that cannot be submitted are listed under `failures`; the rest still go in. |
| `job_status` | State of a job or ensemble (`pending`/`running`/`completed`/`failed`/`cancelled`/`unknown`), exit code, scheduler reason, and the job log when it did not end well. `timeout_seconds` waits for the job to finish. An unknown id returns `found=false` and the jobs that are still active. |
| `cancel_job` | Cancels a job, or every unfinished member of an ensemble, with `scancel` (SLURM), `bkill` (LSF), or SIGTERM and then SIGKILL to a local job's processes. Jobs that already ended are left alone. Returns per job the state before, whether the scheduler accepted the request, its message, and the state now. |
| `list_job_output_files` | Lists the files in a job's output directory with sizes and times, as cluster paths and, where the path map covers them, as local paths. |

`simulation_status` and `simulation_result` find a run by `run_id`, by `dbg_path`, or by
`deck_path` with an optional `output_dir`; the last two also work for runs this server did not
start. The output tools take `run_id`, `deck_path` (+ `output_dir`), or `case_path`: any output
file (`/out/CASE.UNRST`), the case base path, or a directory with one `.EGRID`. Extracted tables
stay in the response up to `max_inline_values` numbers (20 000 by default); larger results need
`output_file`.

## Install

**Requirements:** Python 3.12 or newer with the `venv` module, and network access to PyPI the
first time. For local runs, flow (and preferably opmi) on this machine. Job scripts and local
jobs need `bash`.

1. Get the code:

   ```sh
   git clone https://github.com/kjetilly/opm-flow-mcp.git
   ```

2. Install the dependencies. The launcher, `scripts/launch.py`, creates its own virtual
   environment and installs into it; it also does this on its first start, but that can take
   longer than a client waits for a server, so do it once by hand, with the
   [configuration file](#configure) the server will use, if you have one (its `output_reader`
   says which package [reads the output files](#the-output-tools-need-a-reader-opm-or-resdata)):

   ```sh
   python3 /path/to/opm-flow-mcp/scripts/launch.py --install-only --config /path/to/config.json
   ```

3. Register the server with your MCP client, as below.

### Register the server with your MCP client

The server command is `python3 /path/to/opm-flow-mcp/scripts/launch.py`, with
`--config /path/to/config.json` if you have a [configuration file](#configure). With Claude Code:

```sh
claude mcp add opm-flow -- python3 /path/to/opm-flow-mcp/scripts/launch.py --config /path/to/config.json
```

Most other clients (Claude Desktop, Cursor, Windsurf, Gemini CLI, Cline and others) read a JSON
file with an `mcpServers` map:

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

VS Code (`.vscode/mcp.json`) uses the same entry under `"servers"` instead of `"mcpServers"`.
Codex uses TOML (`~/.codex/config.toml`):

```toml
[mcp_servers.opm-flow]
command = "python3"
args = ["/path/to/opm-flow-mcp/scripts/launch.py", "--config", "/path/to/config.json"]
```

Only Claude Code has been tested from the client side; the others start the same stdio command.

### Launcher options

| Option | Meaning |
| --- | --- |
| `--config FILE` | The server's [configuration file](#configure). Wins over `OPM_MCP_CONFIG`. Its `output_reader` also says what the launcher installs for the output tools. |
| `--data-dir DIR` | Where the virtual environment, `install.log`, the server's `logs/` and the job store go. Default: `$OPM_MCP_DATA_DIR`, else `~/.local/share/opm-flow-mcp` (or `$XDG_DATA_HOME/opm-flow-mcp`), `~/Library/Application Support/opm-flow-mcp` on macOS, `%LOCALAPPDATA%\opm-flow-mcp` on Windows. |
| `--install-only` | Install if needed and exit. |
| `--reinstall` | Throw the environment away, install again and exit. |
| `--quiet` | Print only errors. |

The launcher installs again by itself when a requirements file, the output reader or the Python
version changes. It reads the configuration file the server will read (`--config`, else
`OPM_MCP_CONFIG`, else `config.json` in the data directory).

### The output tools need a reader: `opm` or `resdata`

`output_inventory`, `extract_*` and `plot_*` read the result files with a Python package and use
numpy and matplotlib. Which package is `output_reader` in the [configuration file](#configure):

| `output_reader` | Reads the output files with | The launcher installs |
|---|---|---|
| `"opm"` (default) | `opm.io.ecl`, the opm-common Python bindings | [requirements-opm.txt](requirements-opm.txt): `opm`, numpy, matplotlib |
| `"resdata"` | [resdata](https://github.com/equinor/resdata) | [requirements-resdata.txt](requirements-resdata.txt): `resdata`, numpy, matplotlib |
| `"none"` | nothing: the output tools are not offered | nothing more than `requirements.txt` |

The launcher installs the three packages together, and none of them if it cannot install all.
If it cannot, the server leaves these tools out and tells the model why; everything else
works. PyPI has no `opm` wheel for every Python version (3.12 works, 3.15 had none at the time of
writing), and on macOS the `opm` wheel also needs `brew install cjson fmt`; resdata has no such
needs, but brings pandas and scipy along. With `opm` you can also point `OPM_PYTHON_PATH` at an
opm-common build tree (and install numpy and matplotlib into the server's environment yourself).
resdata cannot read `ESMRY` summary files, only `SMSPEC`/`UNSMRY`, which flow writes by default.

### Other ways to install

- **Without the launcher**, as an ordinary Python package:

  ```sh
  python3 -m venv .venv && .venv/bin/pip install ".[opm]"        # or ".[resdata]"; then run: .venv/bin/opm-flow-mcp
  uv run --directory /path/to/opm-flow-mcp opm-flow-mcp          # uv creates the environment
  ```

- **As an Agent Plugin:** the repository root is a plugin in the
  [Agent Plugins 1.0.0](https://agent-plugins.org/specification) format ([plugin.json](plugin.json),
  [mcp.json](mcp.json)), so a client that implements that specification can load the directory as
  it is. The specification has no user settings, so give the server its configuration through
  `OPM_MCP_CONFIG` or `config.json` in the plugin's data directory (see [Configure](#configure)).
- **As a ready-to-install zip** of the plugin with your `mcp.json` and configuration file (and
  optionally flow) inside:

  ```sh
  python3 scripts/package-for-dist.py mcp.json local-config.json                          # -> dist/opm-flow-mcp-<version>.zip
  python3 scripts/package-for-dist.py mcp.json local-config.json --flow /path/to/opm-install
  python3.13 scripts/package-for-dist.py mcp.json local-config.json --bundle-packages     # -> dist/opm-flow-mcp-<version>-py3.13-<os>-<machine>.zip
  python3 scripts/package-for-dist.py mcp.json local-config.json --no-output-tools        # without the extraction and plotting code
  ```

  `mcp.json` must pass the configuration file as `${PLUGIN_ROOT}/<its name>`. By default the zip
  has no Python packages: the launcher installs them with pip at the first start, as for a
  checkout. `--bundle-packages` puts them in the zip, so the first start needs neither pip nor
  network access; `output_reader` in the configuration file then decides which reader goes in.
  `--no-output-tools` leaves the output tools (`output_inventory`, `extract_*`, `plot_*`) out
  of the zip altogether, with the packages they need.
  Compiled packages only work on the platform and Python version they were built for, so build
  one such zip per operating system, processor and Python version. See
  [Installation and packaging](docs/packaging.md) for what goes into the zip.

## Configure

Without any configuration, everything runs on this machine, with `flow` and `opmi` from `PATH`
(or from `../build` next to the checkout), and the job tools run jobs as local background
processes.

To use a cluster, or to point at a particular flow, write a JSON configuration file
([config.example.json](config.example.json) has every key) and give it to the server. The first
of these wins:

1. `--config /path/to/config.json` in the server command,
2. the environment variable `OPM_MCP_CONFIG`,
3. `config.json` in the launcher's data directory.

```json
{
  "output_reader": "resdata",
  "local": {
    "flow_binary": "/usr/bin/flow"
  },
  "cluster": {
    "hostname": "cluster.example.com",
    "scheduler": "slurm",
    "default_queue": "normal",
    "setup_commands": ["module load opm-simulators"],
    "queues": [
      {"name": "normal", "cores_per_node": 32, "memory_gb_per_node": 128, "max_wall_time_minutes": 2880}
    ],
    "path_map": [{"local": "H:", "remote": "/reservoir"}]
  }
}
```

- `output_reader` is the package that reads the output files for the output tools: `opm`
  (the default), `resdata`, or `none` for no output tools (see
  [above](#the-output-tools-need-a-reader-opm-or-resdata)). The launcher installs what it names.
- `local` is about runs on this machine: `flow_binary`, and `enabled: false` to allow cluster
  runs only.
- `cluster` describes one cluster: the `scheduler` (`slurm`, `lsf` or `local`), the `hostname` to
  reach with ssh (leave it out to run the scheduler commands here; `enforce_ssh_user: true` logs
  in as `<local user>@<hostname>`, the user from `getpass.getuser()`), the `queues`, the commands to
  run before flow, a `path_map` from local paths to cluster paths and, optionally, an
  `ssh_config` file that is read instead of `~/.ssh/config` (and bundled into the plugin by
  `package-for-dist.py`). ssh must work without a password prompt (key or agent).

| `local.enabled` | `cluster` section | Result |
|---|---|---|
| true (or no file) | absent | Everything runs on this machine. `submit_job`/`submit_ensemble` start background processes in a pseudo-queue `local`. |
| true | present | `run_deck` runs here; `submit_job`/`submit_ensemble` go to the cluster. |
| false | present | Cluster only: `run_deck` and `cancel_run` are not offered. |

`list_queues` shows which file is in use and which of these modes applies. Every key, the
environment variables (`OPM_FLOW_BINARY`, `OPM_OPMI_BINARY`, `OPM_MCP_WORKDIR`,
`OPM_MCP_LOG_LEVEL`, …) and the log file are described in [Configuration](docs/configuration.md).
Each tool call is logged to `logs/opm_flow_mcp.log` in the data directory.

## Limitations

- `run_id`s are forgotten when the server restarts, but the runs keep going; follow them with
  `dbg_path` or `deck_path`. Job ids are kept. A run from before a restart can't be cancelled
  with `cancel_run`: use `kill` with the `pid` that `run_deck` returned.
- The output tools read unified, unformatted output (`EGRID`, `INIT`, `UNRST`,
  `SMSPEC`/`UNSMRY`, or `ESMRY` with the `opm` reader), not formatted or separate restart files
  or LGRs.
- Cluster jobs run on one node each, on one host. To use the output tools on a job's results, its
  output directory must be on a file system this machine can read, covered by `path_map`.

More in [Simulations on this machine](docs/simulations.md#limitations) and
[Jobs and clusters](docs/clusters.md#limitations).

## Development

```sh
uv sync
uv run pytest -s
```

The end-to-end tests expect an OPM build in `../build` and
[opm-data](https://github.com/OPM/opm-data) in `../opm-data`. [Development](docs/development.md) describes the Python bindings, every test suite,
testing a deployment, and building the documentation.

## Documentation

The [docs/](docs/index.md) folder describes how the server works. Every push builds it with the
[Documentation workflow](.github/workflows/docs.yml), which publishes it to GitHub Pages from
`main`.

- [Architecture](docs/architecture.md): the parts of the server, a session from prompt to answer,
  and the source layout.
- [Simulations on this machine](docs/simulations.md): validation, runs and their states, reading
  the output files.
- [Jobs and clusters](docs/clusters.md): runners and submitters, the job script, scheduler output,
  errors and MCP tasks.
- [Configuration](docs/configuration.md): the configuration file, the environment variables and
  the log.
- [How an MCP client talks to the server](docs/protocol.md): the stdio transport, protocol
  versions and the actual messages.
- [Installation and packaging](docs/packaging.md): the launcher, the Agent Plugins package and the
  redistributable zip.
- [Development](docs/development.md): a development checkout, the tests and building the docs.

## License

GPL-3.0-or-later, the same as OPM. See [LICENSE](LICENSE).
