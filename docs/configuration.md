# Configuration

The server is set up through an optional JSON configuration file and a few environment
variables. Without either, everything runs on this machine with `flow` and `opmi` from the build
tree next to the project or from `PATH`.

## The configuration file

The server reads the first of:

1. `--config FILE` on the command line (of `scripts/launch.py` or of `opm-flow-mcp`),
2. the `OPM_MCP_CONFIG` environment variable,
3. `config.json` in the data directory (`OPM_MCP_DATA_DIR`, which the launcher sets), if there
   is one. This is for clients that cannot pass options or environment variables to a server.

`list_queues` reports which file is in use. The file is read when the server starts. A broken
file does not stop the server: its instructions carry a warning, and every tool that needs the configuration
reports the error in full.

[config.example.json](https://github.com/kjetilly/opm-flow-mcp/blob/main/config.example.json)
has every key. The file has three optional top-level keys:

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
| `enabled` | `true` by default. With `false` only cluster runs are possible: the `run_deck` and `cancel_run` tools are not offered at all, and `flow_options` describes the cluster's flow. Needs a `cluster` section. |
| `flow_binary` | Path of flow on this machine. Takes precedence over `OPM_FLOW_BINARY`. A relative path with a directory part, such as `flow/bin/flow`, is relative to the plugin root (the directory that holds `opm_flow_mcp/`; that is how a [bundled flow](packaging.md#bundling-flow) is found); a bare name such as `flow` is looked up on `PATH`. |

### `output_reader`

`output_reader` says which Python package reads flow's output files for the output tools
(`output_inventory`, `extract_*`, `plot_*`; see
[Reading the output files](simulations.md#reading-the-output-files)):

| Value | Meaning |
|---|---|
| `"opm"` | The default. `opm.io.ecl` from the opm-common Python bindings: the `opm` package, or a build tree (`OPM_PYTHON_PATH`). Reads `ESMRY` summaries too. |
| `"resdata"` | [resdata](https://github.com/equinor/resdata). Has wheels where `opm` has none and needs no Homebrew libraries on macOS; reads `SMSPEC`/`UNSMRY` summaries, not `ESMRY`. |
| `"none"` | No output tools: the server does not offer them, and the launcher installs no packages for them. Their code is still in the plugin; [`package-for-dist.py --no-output-tools`](packaging.md#leaving-out-the-output-tools) leaves that out too. |

The [launcher](packaging.md#the-launcher) reads the same file and installs
`requirements-<reader>.txt` (the reader, numpy and matplotlib) with `--install-only` as well as
on a normal start, and installs again when the value changes. `package-for-dist.py
--bundle-packages` bundles the packages of the reader the bundled configuration file names. When the reader or numpy or
matplotlib cannot be imported, the server does not offer the output tools, and its instructions
say why. A broken configuration file counts as `"opm"`.

### Local, cluster or both

| `local.enabled` | `cluster` section | Result |
|---|---|---|
| true (or no file) | absent | Everything runs on this machine. `submit_job` and `submit_ensemble` also run here, as background processes in a pseudo-queue `local`. |
| true | present | `run_deck` runs here; `submit_job` and `submit_ensemble` go to the cluster. |
| false | present | Cluster only. |

The server tells the model which of these applies: the sentence is appended to the server
instructions the client reads at startup, and `list_queues` returns it as `mode` together with
`cluster_configured` and `local_runs_enabled`. Without a cluster the instructions say so in
capitals, and each `submit_job` result notes that the job ran on this machine.

### The `cluster` section

`cluster` describes the cluster. How the server uses it is described in
[Jobs and clusters](clusters.md).

| Key | Meaning |
|---|---|
| `scheduler` | `slurm`, `lsf` or `local` (no queueing system). Required. |
| `hostname` | Host to reach with ssh, `host` or `user@host`. Leave it out to run the scheduler commands on this machine. One host per file. A hostname that ssh would only answer with its usage text (`@host`, `user@`, a leading `-`, blanks inside) is rejected when the configuration is read. |
| `enforce_ssh_user` | `true`: ssh is run as `ssh <user>@<hostname>`, with the name of the user running the server on this machine: Python's `getpass.getuser()` (the environment variables `LOGNAME`, `USER`, `LNAME`, `USERNAME`), else what the operating system reports (`os.getlogin()`, which on Windows works without those variables). If neither gives a name, the cluster tools report a configuration error instead of running ssh without a user. The user name on the command line takes precedence over a `User` line in `ssh_config` or `~/.ssh/config`. `false` (default): ssh is given the hostname alone and picks the user as usual (a `User` line, else the local user name). Either way, a `hostname` of the form `user@host` is used as it is. |
| `queues` | One entry per queue/partition: `name`, `cores_per_node` (required), and optionally `memory_gb_per_node`, `max_wall_time_minutes`, `description`, `submit_args` (extra `sbatch`/`bsub` arguments). |
| `default_queue` | Queue used when a call names none. |
| `flow_binary` | flow on the execution host. Default `flow`. |
| `mpi_command` | Launcher prefix for more than one core. Default `["mpirun", "-np", "{cores}"]`. |
| `setup_commands` | Shell lines run in the job script before flow, e.g. `module load …`. |
| `work_dir` | Where output directories go when a call gives no `output_dir`. Default: `opm_flow_mcp_runs/` next to the deck. |
| `path_map` | Optional `{"local", "remote"}` prefixes. A deck or output path below a `local` prefix is rewritten to the `remote` one; the longest prefix wins; drive letters compare case-insensitively and `\` becomes `/`. A path that is already absolute on the server passes through. |
| `python` | No longer used: file access on the host uses `ls`, `tail` and `mkdir`, not Python. Still accepted so older configuration files load. |
| `login_shell` | `true` (default): every command on the host runs as `bash -lc '<command>'`, i.e. in a bash login shell. The shell sshd starts for a command is not a login shell, and on many clusters it has neither the scheduler (`bsub`, `bqueues`, `sbatch`, …) nor the module system on its `PATH` (`ssh host bqueues` says "command not found" while `ssh host 'bash -lc "bqueues"'` works). It also makes the commands independent of the account's own shell (csh/tcsh). `false`: pass the command to the remote shell as it is. |
| `shell_init` | A shell line run before every remote command, inside the login shell (e.g. `module load lsf`). |
| `ssh_options` | Options for the connection, written as on the ssh command line; default `["-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]`. They take precedence over the ssh configuration files. Supported are `-o Key=Value` (any key of an ssh configuration file), `-p` (Port), `-i` (IdentityFile), `-l` (User), `-J` (ProxyJump), `-A`/`-a` (ForwardAgent) and, without effect, `-q`, `-T`, `-x`, `-n`. Any other option is rejected when the configuration is read: there is no ssh command line it could go on (see below). |
| `ssh_config` | Optional ssh configuration file, for example with the `Host` entry of the cluster (`HostName`, `User`, `ProxyJump`, …; `User` is overridden by `enforce_ssh_user`). A relative path is relative to the plugin root (the folder that holds `opm_flow_mcp/`, the project directory in a checkout), like `local.flow_binary`. The file must exist, otherwise the configuration is rejected. It is read instead of `~/.ssh/config` and `/etc/ssh/ssh_config` (as with `ssh -F <file>`). [package-for-dist.py](packaging.md#bundling-the-ssh-configuration) puts the file into the plugin. |
| `ssh_command` | No longer used: the server does not run the ssh program. Still accepted so older configuration files load. |
| `command_timeout_seconds` | Timeout for each scheduler/ssh command. Default 60. |

### How the ssh connection is made

The server connects with the Python package [fabric](https://www.fabfile.org/) (paramiko
underneath); the `ssh` program is not run and need not be installed. One connection is opened
for the first command and used for all the following ones, and it is opened again when it was
lost. The `command: ssh …` line of an error message is the ssh command that does the same, to
try by hand in a terminal.

- **Configuration.** `~/.ssh/config` and `/etc/ssh/ssh_config` are read (or `ssh_config`
  instead). Of the keys in them, these have an effect:
  `HostName`, `User`, `Port`, `IdentityFile`, `ProxyJump`, `ProxyCommand`, `ConnectTimeout`,
  `ForwardAgent`, `StrictHostKeyChecking` and `UserKnownHostsFile`. Other keys (for example
  `Include`, `IdentitiesOnly`, `ControlMaster`, `HostKeyAlias`, `Match exec`) are read and
  ignored.
- **Login.** With a key: an ssh agent, a key named with `IdentityFile`, or a default key file
  (`~/.ssh/id_ed25519`, …). Nobody can type a password or the passphrase of a key, and none is
  asked for; the connection fails at once instead (what `BatchMode=yes` does for ssh).
- **Host keys.** The host, and every `ProxyJump` host, must be in `~/.ssh/known_hosts` (or
  `/etc/ssh/ssh_known_hosts`), else the connection is refused: log in once with `ssh <hostname>`
  in a terminal and accept the key. With `"-o", "StrictHostKeyChecking=accept-new"` in
  `ssh_options` the key of an unknown host is accepted and appended to `known_hosts`. A key
  that differs from the known one is always refused.

## Environment variables

| Variable | Meaning |
|---|---|
| `OPM_MCP_CONFIG` | The configuration file (see [above](#the-configuration-file)). `--config FILE` on the command line wins. Default: none, everything runs on this machine. |
| `OPM_FLOW_BINARY` | The flow executable. `local.flow_binary` in the configuration file takes precedence. Default: `../build/opm-simulators/bin/flow`, relative to this project, and if that does not exist, `flow` on `PATH`. |
| `OPM_OPMI_BINARY` | The opmi executable. Default: `../build/opm-common/bin/opmi`, and if that does not exist, `opmi` on `PATH`. |
| `OPM_MCP_WORKDIR` | Where run directories go when `run_deck` gets no `output_dir`. Default: `$TMPDIR/opm_flow_mcp`. |
| `OPM_MCP_DATA_DIR` | Default place for the log file, the job store and `config.json`. `scripts/launch.py` sets it to its data directory. Unset: the project directory. |
| `OPM_MCP_LOG_FILE` | The log file. Default: `logs/opm_flow_mcp.log` in the data directory. It rotates at 10 MB and keeps 5 old files. |
| `OPM_MCP_LOG_LEVEL` | `INFO` by default. `DEBUG` also logs full tool results and opmi's stderr. |
| `OPM_MCP_JOB_STORE` | Where submitted jobs are remembered. Default: `opm_flow_mcp_jobs.json` next to the log file. |
| `OPM_PYTHON_PATH` | Where to find the `opm` Python package (with `output_reader` `"opm"`), as a list separated by `os.pathsep`. Default: `../build/opm-common/python`. |

### How flow and opmi are found

An explicitly configured path wins; a bare name in it is looked up on `PATH`. Without one, the
server uses the build directory next to the project (`../build/opm-simulators/bin/flow`,
`../build/opm-common/bin/opmi`), and if that does not exist, `flow` or `opmi` on `PATH`. A path
that does not exist is kept as it is, so the error message names it.

## Logging

The server uses Python's standard `logging` module. It writes to the log file only, because
stdout carries the MCP protocol. It logs:

- **Each tool call:** a numbered line with the arguments, then one line with the outcome and
  duration. Outcomes are `valid=…`, `state=… progress_percent=…`, `run_id=…` and similar.
  Failures are logged at WARNING, and unexpected crashes with a traceback.
- **opmi:** each run, with its exit code and duration.
- **flow:** each start, with pid, deck, output directory and command line, and each exit, with
  exit code, wall time and the path to flow's stdout log. Non-zero exits are logged at WARNING.
- **The MCP SDK:** its warnings and errors.
- **The server:** when it starts and when it shuts down, and the configuration it uses.

```text
2026-11-11 13:14:07,183 INFO    [MainThread] opm_flow_mcp: call #2 validate_deck ok after 0.065 s: valid=False failed_stage=parse_deck return_code=1
2026-11-11 13:14:14,215 INFO    [reap-9231eec0daf5] opm_flow_mcp: run 9231eec0daf5: flow exited rc=0 after 7.03 s (stdout log: …/SPE1CASE1.flow_stdout.log)
```
