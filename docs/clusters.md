# Jobs and clusters

The job tools (`list_queues`, `submit_job`, `submit_ensemble`, `job_status`, `cancel_job`,
`list_job_output_files`) run flow through a queueing system: SLURM or LSF, on this machine or on
a host reached with ssh. Without a `cluster` section in the
[configuration file](configuration.md) they start the same job script with bash as a background
process on this machine, so the same calls work everywhere.

## Layering

```mermaid
flowchart LR
    T["job tools<br/>tools/job_tools.py"] --> C["Cluster<br/>config · path map · registry · monitor"]
    C --> S{"Submitter"}
    S --> SL["SlurmSubmitter<br/>sbatch · squeue · sacct"]
    S --> LS["LsfSubmitter<br/>bsub · bjobs · bqueues"]
    S --> LO["LocalSubmitter<br/>bash, detached"]
    SL & LS & LO --> R{"Runner"}
    R --> LR["LocalRunner<br/>subprocess"]
    R --> SR["SshRunner<br/>fabric connection to &lt;hostname&gt;"]
```

- A **runner** ([runners/](https://github.com/kjetilly/opm-flow-mcp/tree/main/opm_flow_mcp/runners))
  is a callable with the signature of `subprocess.run`: `runner(cmd, input=…, timeout=…, check=…)`.
  `LocalRunner` calls `subprocess.run`. `SshRunner` runs each command on `<hostname>` over an
  ssh connection that it makes with the Python package fabric and keeps open (as
  `<user>@<hostname>` with the local user name when `enforce_ssh_user` is set); see
  [how the ssh connection is made](configuration.md#how-the-ssh-connection-is-made).
  `get_runner(hostname)` returns the right one. Nothing else in the server calls `subprocess`
  or fabric for these commands, so a test can pass any callable in its place.
- A **submitter** ([clusters/](https://github.com/kjetilly/opm-flow-mcp/tree/main/opm_flow_mcp/clusters))
  knows one queueing system and is given a runner: `SlurmSubmitter(runner)`. Calling it submits a
  job (`job_id = submitter(spec)`); `status()` and `queue_info()` ask the scheduler, and
  `cancel()` asks it to cancel jobs.
  `get_submitter(scheduler, runner)` picks the class by name.
- `RemoteFiles(runner)` does file access where the jobs run (checking the deck, creating the
  output directory, listing files, reading the log). No Python runs on the execution host. Without
  a `hostname` everything is done on this machine with `os`. On an ssh host the operations are
  `mkdir -p`, `ls -ld` and `tail -c`, and their output is parsed. A directory that `path_map`
  maps to this machine is listed here (falling back to the host when the local directory is
  missing); any other directory is listed with `ls -al` on the host (numeric owners, times in
  epoch seconds; GNU and BSD `ls` both work).
- `Cluster` puts these together with the configuration, the `PathMap`, the `JobRegistry` and the
  `JobMonitor`, and is what the tools call.

The design follows [opm-container-scaling](https://github.com/sintefmath/opm-container-scaling):
small callable classes, one per file, that receive their runner, and `get_…` functions that
choose the implementation.

## The job script

Every job runs the same bash script, whatever the queueing system
([job_script.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/clusters/job_script.py)).
It runs the configured `setup_commands` (such as `module load opm-simulators`), changes to the
output directory and runs flow, through `mpi_command` when the job has more than one core.

The script also writes `<CASE>.job_status.json` in the output directory: `running` when it
starts and `finished` with flow's exit code when flow exits. Schedulers forget finished jobs
after a few minutes (and SLURM accounting is often off), so this file is what supplies the exit
code afterwards. `JobMonitor` combines it with what the scheduler reports.

## Machine-readable scheduler output

|  | Command | Format |
|---|---|---|
| SLURM | `squeue --me --states=all --json`, `sacct -X --json`, `scontrol show partition --json` | JSON |
| SLURM built without the JSON plugin | `squeue -o "%i\|%T\|…"`, `sacct --parsable2 -o …`, `sinfo -o "%R\|%a\|…"` | explicit `\|`-separated fields |
| SLURM | `sbatch --parsable` | the bare job id |
| SLURM | `scancel <id> …` | silent when it succeeds; a line per job it could not cancel |
| LSF | `bjobs -json -o "jobid stat exit_code …"`, `bqueues -json -o "…"` | JSON |
| LSF | `bsub` | no structured output: the id is taken from `Job <id>` in its message; if that is missing, the job is looked up by its unique name with `bjobs -json -J <name>` |
| LSF | `bkill <id> …` | a line per job: `Job <id> is being terminated`, or `Job <id>: <reason>` when it refuses |

JSON is always tried first. Some SLURM installations are built without the JSON serializer
(`--json` fails with `serializer_required`); the server notices this on the first query, logs it,
and uses the delimited field form from then on. It never reads the human-readable tables.

The only free text that is read is the `Job <id>` in the messages of bsub and bkill, the job ids
in scancel's errors, and `flow --help-all`; none of them has a structured form.

## Jobs

`cores` is the number of MPI processes. Jobs are fixed to one node, so `cores` cannot exceed the
queue's `cores_per_node`. The server keeps a dictionary `job_id → job configuration` (queue,
cores, paths, command line, log file) and saves it to `OPM_MCP_JOB_STORE`, so job ids stay valid
after a restart.

Deck and output paths given in a call are translated with the configured `path_map` before they
go to the cluster, and the files `list_job_output_files` finds are translated back where the map
covers them.

## Cancelling

`cancel_job` takes a job id or an ensemble id. It first asks for the jobs' states and leaves
alone those that have already ended, then asks the scheduler to cancel the rest in one command:

- **SLURM:** `scancel`. SLURM then reports the job as `CANCELLED`.
- **LSF:** `bkill`. LSF reports a killed job as `EXIT`, the same as a failed one.
- **No queueing system:** a local job is started with bash's job control on (`set -m`), so it is
  a process group of its own: the job script, mpirun and flow. That group gets SIGTERM, and
  SIGKILL if anything in it is still running 10 s later. A job whose status file says it has
  finished is not signalled, because its process id may by then belong to another process.

The time of every request the scheduler accepted is stored in the job registry
(`cancel_requested_at`). From then on `JobMonitor` reports the job as `cancelled` whenever it
would otherwise be `failed` or `unknown`: LSF's `EXIT`, a local job killed before it could write
its exit code, or a job the scheduler has already forgotten. A job that completes before the
cancel takes effect stays `completed`. An ensemble is `cancelled` when all its members have ended,
at least one was cancelled, and none failed.

The answer lists per job the state before, whether the scheduler accepted the request
(`cancel_requested`), its message, and the state now. SLURM and LSF stop a job a few seconds
after they accept the request, so the state may still be `running`; `job_status` with
`timeout_seconds` waits until the job is reported as `cancelled`. Cancelling a `job_status` task
(`tasks/cancel`) only stops the waiting, not the job.

## Errors

A failed command is reported with a one-sentence explanation followed by the exact command, its
return code and its complete stderr and stdout:

```text
CommandError: Could not submit the job with sbatch on pilatusslurm: the remote command exited with return code 1 (through ssh on host 'pilatusslurm').
command: ssh -o BatchMode=yes -o ConnectTimeout=15 pilatusslurm 'sbatch --parsable --partition=no_such_partition …'
return code: 1
--- stderr ---
sbatch: error: invalid partition specified: no_such_partition
sbatch: error: Batch job submission failed: Invalid partition name specified
--- stdout ---
<empty>
```

For a command on an ssh host, the `command:` line is the ssh command that does the same as
what the server sent over its fabric connection, so it can be tried in a terminal.

ssh connection failures (unknown or unreachable host, refused login, host key not in
`known_hosts`; these have no return code), missing executables, timeouts, output that is not
valid JSON, an invalid configuration file and bad requests (unknown queue, too many cores,
missing deck, untranslatable path) each get their own explanation. A broken configuration file
does not stop the server: the instructions carry a warning, and every tool that would run
something reports the error.

## MCP tasks

`job_status` with `timeout_seconds > 0` can take as long as the simulation. For clients that
declare the tasks extension (`io.modelcontextprotocol/tasks`, protocol 2026-07-28) the server
answers such a call with a task handle and serves `tasks/get` and `tasks/cancel`
([tasks/](https://github.com/kjetilly/opm-flow-mcp/tree/main/opm_flow_mcp/tasks)). All other
clients get the ordinary blocking call. The earlier experimental task form of protocol
2025-11-25 is not served, because the MCP SDK does not deliver it.

## Limitations

- One host, one node per job. No job arrays: an ensemble is one job per member.
- The local output tools (`extract_summary`, the plots, …) need the output files on a path this
  machine can read, that is, a shared file system covered by `path_map`.
