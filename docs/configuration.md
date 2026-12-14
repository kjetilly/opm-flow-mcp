# Configuration

The server is set up through an optional JSON configuration file and a few environment
variables. Without either, everything runs on this machine with `flow` and `opmi` from the build
tree next to the project or from `PATH`.

## The configuration file

The server uses the first applicable source in this order.

1. `--config FILE` on the command line of `scripts/launch.py` or `opm-flow-mcp`.
2. The `OPM_MCP_CONFIG` environment variable.
3. `config.json` in `OPM_MCP_DATA_DIR`, if the variable is set and the file exists.
   The [launcher](packaging.md#the-launcher) sets the variable automatically.

The [plugin manifest](packaging.md#agent-plugins-100-package) explicitly selects
`local-config.json`. Running the launcher directly without arguments uses the lookup
above. An unreadable or invalid selection produces a startup warning and an error on
tools that require the configuration. Restart the server after changing the file.

All three top-level keys are optional. For a local setup you can omit `cluster`
entirely. Adapt the following example or
[config.example.json](https://github.com/kjetilly/opm-flow-mcp/blob/main/config.example.json)
for a site with a cluster. The server rejects unknown keys.

```json
{
  "output_reader": "opm",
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

### The `local` section

`local` controls runs on the machine the server runs on.

| Key | Meaning |
|---|---|
| `enabled` | Defaults to `true`. With `false`, a `cluster` is required. The server hides `run_deck` and `cancel_run`, and `flow_options` accepts only the cluster target. Validation still runs locally and requires `opmi` because the Flow dry run is disabled. |
| `flow_binary` | Local Flow executable. Overrides `OPM_FLOW_BINARY`. The server resolves paths such as `flow/bin/flow` relative to the plugin root, the directory containing `opm_flow_mcp/`. It looks up a bare name such as `flow` on `PATH`. |

### `output_reader`

This key selects the reader for [inventory, extraction and plotting](simulations.md#reading-the-output-files).
It has no effect on `simulation_status` or `simulation_result`, which read text logs.

| Value | Meaning |
|---|---|
| `"opm"` | Default. Uses `opm.io.ecl` from an opm-common build or the `opm` package. Summary tools can read `ESMRY` when `SMSPEC` is absent. |
| `"resdata"` | Uses [resdata](https://github.com/equinor/resdata). Summaries require `SMSPEC`/`UNSMRY`. |
| `"none"` | Disables the output tools and skips their dependencies. To omit their code too, build with [`--no-output-tools`](packaging.md#leaving-out-the-output-tools). |

The [launcher](packaging.md#the-launcher) installs the selected reader, NumPy and
Matplotlib, including on `--install-only`. For a [package installation](packaging.md#install-as-a-python-package)
use the matching extra. At startup the server checks for the output extension,
imports NumPy and the reader, and checks that it can locate Matplotlib. If a check
fails, the server omits the whole group and explains why in its instructions.

### Local, cluster or both

| `local.enabled` | `cluster` section | `run_deck` | `submit_job` and `submit_ensemble` |
|---|---|---|---|
| `true` (default) | absent | Local Flow | Local background processes in the built-in `local` queue |
| `true` | present | Local Flow | Configured execution target |
| `false` | present | Unavailable | Configured execution target |

Check `list_queues` for `mode`, `cluster_configured`, `local_runs_enabled`, `hostname`
and `scheduler`. Its `configuration_file` identifies the source of the **job target**.
Without a `cluster` section this is `<built-in local default>` even if a file configures
local Flow or the output reader. The [server log](#logging) records the loaded file.

### The `cluster` section

`cluster` describes the cluster. How the server uses it is described in
[Jobs and clusters](clusters.md).

| Key | Meaning |
|---|---|
| `scheduler` | `slurm`, `lsf` or `local` (no queueing system). Required. |
| `hostname` | SSH destination as `host` or `user@host`. Omit it to run commands on the server machine. The parser rejects empty user or host parts, embedded whitespace and leading `-`. |
| `queues` | Required nonempty list. Each queue needs a unique `name` and positive integer `cores_per_node`. Optional keys are `memory_gb_per_node`, `max_wall_time_minutes`, `description` and `submit_args` (extra arguments to `sbatch` or `bsub`). |
| `default_queue` | Must name a configured queue. A single queue is the implicit default. With several queues and no default, pass `queue` on each submission. |
| `flow_binary` | Flow on the execution host. Defaults to `flow` even when `local.flow_binary` is set. |
| `mpi_command` | Prefix for more than one core. Defaults to `["mpirun", "-np", "{cores}"]`. The server substitutes the requested core count. |
| `setup_commands` | List of shell lines run before Flow in the job script and when querying cluster Flow options. |
| `work_dir` | Base directory on the execution host for jobs with no `output_dir`. Defaults to `opm_flow_mcp_runs/` next to the deck. |
| `path_map` | List of `{"local": "H:", "remote": "/reservoir"}` prefix pairs. The remote prefix must be absolute. See [Finding job output](clusters.md#finding-job-output). |
| `command_timeout_seconds` | Default timeout for individual commands on the execution host, in seconds (60 by default). Job wall time and the wait in `job_status` are separate. |
| `login_shell` | Defaults to `true`. Runs remote commands via `bash -lc` to pick up the login environment, including scheduler commands and modules. Set to `false` to use the remote shell directly. |
| `shell_init` | Shell line run before each remote command, for example `module load lsf`. |
| `enforce_ssh_user` | Defaults to `false`. Set to `true` to use the local account name for a bare hostname. An explicit `user@host` always takes precedence. |
| `ssh_config` | Existing SSH configuration file to read in place of the usual user and system files. Relative paths resolve from the plugin root. The [packaging script](packaging.md#bundling-the-ssh-configuration) copies this file into the zip. |
| `ssh_options` | List of SSH-style arguments. Defaults to `["-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]`. A supplied list replaces the defaults. |
| `python`, `ssh_command` | Accepted for compatibility with old files. Both are unused. |

### How the SSH connection is made

The server uses [Fabric](https://www.fabfile.org/) and Paramiko. It opens a connection
on the first remote command and reuses it, with a 30-second keepalive. After losing the
connection it can reconnect for the next command. The `ssh` command printed in errors
is for troubleshooting in a terminal.

**Login.** Use an SSH agent or a key that the server can use without a prompt. A user
specified in `hostname` wins. Otherwise `enforce_ssh_user` uses `getpass.getuser()`
(which checks `LOGNAME`, `USER`, `LNAME` and `USERNAME`) and falls back to `os.getlogin()`.
If both fail, cluster tools report a configuration error. Without enforcement, Fabric
uses the configured SSH user or its default user.

**Options.** The runner converts `ssh_options` to configuration lines and reads them
before `~/.ssh/config` and `/etc/ssh/ssh_config`, or before the file named by
`ssh_config`. Use `-o Key=Value`, `-p` (port), `-i` (identity file), `-l` (user),
`-J` (jump host) and `-A` or `-a` (agent forwarding). The flags `-q`, `-T`, `-x`
and `-n` have no effect. Other command-line flags are rejected.

Fabric uses `HostName`, `User`, `Port`, `IdentityFile`, `ProxyJump`, `ProxyCommand`,
`ConnectTimeout` and `ForwardAgent`. Accepting a configuration line does not guarantee
OpenSSH behaviour. For instance, `Include` files are not expanded. Use trusted
configuration files because Paramiko can evaluate `Match exec` locally.

**Host keys.** The runner accepts host keys without checking or updating `known_hosts`.
Setting `StrictHostKeyChecking` in the SSH options does not enable verification here.

## Environment variables

| Variable | Meaning |
|---|---|
| `OPM_MCP_CONFIG` | Path to the [configuration file](#the-configuration-file). An explicit `--config FILE` overrides it. |
| `OPM_FLOW_BINARY` | Local Flow executable. `local.flow_binary` takes precedence. |
| `OPM_OPMI_BINARY` | Local `opmi` executable for validation. |
| `OPM_MCP_WORKDIR` | Base for `run_deck` and built-in local job directories. Defaults to `opm_flow_mcp/` under the system temporary directory. An explicit `output_dir` wins. |
| `OPM_MCP_DATA_DIR` | Base for logs and automatic `config.json` lookup. The launcher sets it to its [data directory](packaging.md#the-launcher). Without it, direct server starts default to the directory containing `opm_flow_mcp/` for logs and skip automatic config lookup. |
| `OPM_MCP_LOG_FILE` | Defaults to `logs/opm_flow_mcp.log` under the data directory. Rotates at 10 MiB and keeps five backups. |
| `OPM_MCP_LOG_LEVEL` | Defaults to `INFO`. `DEBUG` adds abbreviated results, validator stderr and commands. |
| `OPM_MCP_JOB_STORE` | JSON job registry. Defaults to `opm_flow_mcp_jobs.json` next to the log file. |
| `OPM_PYTHON_PATH` | Directories to search for the `opm` Python package before trying an installed copy. Separate entries with `os.pathsep`. Defaults to `../build/opm-common/python` relative to the project. |

### How flow and opmi are found

For each executable the server first tries the configured path or looks up a configured
bare name on `PATH`. With no override it checks `../build/opm-simulators/bin/flow` and
`../build/opm-common/bin/opmi` relative to the project, then searches `PATH`. If an
explicit path is missing, the error identifies that path. See
[Validating a deck](simulations.md#validating-a-deck) for the fallback when `opmi`
is unavailable.

## Logging

The server writes to a rotating file and reports its location on stderr. The launcher
keeps pip output in a separate `install.log`. Stdout carries only MCP messages.

- Each tool invocation gets a call number, arguments, outcome and duration. Arguments
  and debug results are truncated after 2,000 characters. Raw PNG bytes are omitted.
- Validation logs the command, exit code and duration. An invalid deck can be a
  successful tool call with `valid=false`.
- Direct runs log the process ID, deck, output directory, command line, exit code,
  elapsed time and path to Flow's stdout log. Nonzero exits are warnings.
- The log includes configuration and lifecycle events, job submissions, MCP SDK
  diagnostics, expected tool errors and tracebacks for unexpected failures.

```text
2026-11-11 13:14:07,183 INFO    [MainThread] opm_flow_mcp: call #2 validate_deck ok after 0.065 s: valid=False failed_stage=parse_deck return_code=1
2026-11-11 13:14:14,215 INFO    [reap-9231eec0daf5] opm_flow_mcp: run 9231eec0daf5: flow exited rc=0 after 7.03 s (stdout log: …/SPE1CASE1.flow_stdout.log)
```
