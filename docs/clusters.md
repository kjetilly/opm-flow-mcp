# Jobs and clusters

Use the job tools for single decks and ensembles. They submit through SLURM or LSF,
or start a background Bash process with `"scheduler": "local"`. A `hostname` runs the
commands over SSH, even with the `local` scheduler. Without a
[`cluster` section](configuration.md#the-cluster-section) the server creates a
`local` queue on this machine and uses the local Flow executable and work directory.

## Submitting jobs

1. Call `list_queues` to check the target, configured queues, core counts and limits.
   A live query adds `scheduler_info` to each known queue. If the query fails, inspect
   `scheduler_query_error` before submitting. The configured queues are still listed.
2. Use `submit_job` with `deck_path` and `cores`, or `submit_ensemble` with a nonempty
   `deck_paths` list and `cores` **per member**. Both accept `queue`, `output_dir`,
   `wall_time_minutes` and [`extra_args`](simulations.md#running-flow). Supply a queue
   when there is no default. Use `flow_options(where="cluster")` to check Flow options
   on the target.
3. Save the returned `job_id`, or the `ensemble_id` and `job_ids`. Each submitted job
   includes the queue, command, execution paths, log file and status file.

Each job uses one node. The server checks that `cores` is between 1 and
`cores_per_node` and that a requested wall time fits the queue limit. It passes the
wall time to SLURM or LSF. The background Bash submitter has no wall timer.
`memory_gb_per_node` describes the queue capacity.

For example, these `submit_ensemble` arguments submit two jobs with four MPI processes each.

```json
{
  "deck_paths": ["/reservoir/A.DATA", "/reservoir/B.DATA"],
  "cores": 4,
  "queue": "normal",
  "output_dir": "/reservoir/results"
}
```

The two members write to `/reservoir/results/A` and `/reservoir/results/B`.
Repeated deck names get a suffix with their one-based list position. Without an
explicit base, each member gets a fresh job directory. If some submissions fail,
the result includes `num_submitted`, `num_failed` and `failures` with zero-based
member indices. Only submitted jobs belong to the ensemble. If all submissions
fail, the tool reports an error.

## Checking job status

Call `job_status` with a job or ensemble ID in `job_id`. A single job has a `state`
and a nested `status` with the source, scheduler state, reason and exit code when
available. An ensemble reports `state_counts` and a `jobs` list.

- `pending`, `running` and `unknown` are nonterminal. A known job can be `unknown`
  when neither the scheduler nor the job's status file establishes its outcome.
- `completed`, `failed` and `cancelled` are terminal. The monitor caches the final
  status. For failed, cancelled or unknown jobs it tries to include the job log,
  limited to the last 6,000 bytes (`log_tail` for longer logs).
- An unrecognised ID returns `found=false`, `known_job_ids` and `active_jobs`.
  The server loads saved jobs for the current scheduler and host from the
  [job store](configuration.md#environment-variables).

The default `timeout_seconds=0` queries once. A positive timeout waits for the job or
all submitted members. The poll interval defaults to five seconds and has a floor of
0.2 seconds. A timeout returns `timed_out=true` and leaves the job running. Clients
can also [wait through an MCP task](#mcp-tasks).

## Finding job output

`list_job_output_files` takes **one job ID**, including a member ID from an ensemble.
Each entry includes `path`, `size_bytes` and `modified`. For a remote job, a matching
`path_map` adds `local_path`. The result also gives `output_dir_local` when available.

The server translates deck and output paths using the longest matching prefix.
Windows drive and UNC prefixes match case-insensitively. With a mapping from `H:`
to `/reservoir`, `H:\models\A.DATA` becomes `/reservoir/models/A.DATA`. An unmapped
absolute POSIX path passes through to the SSH host. The server rejects unmapped
relative paths for remote jobs.

Path mapping translates names without transferring files. For
[analysis](simulations.md#reading-the-output-files), give the tools a locally readable
`case_path`, such as a mapped `.UNRST` file. For a local job use `path` directly.
You can also use a shared path with the same name on both machines or a local copy.

## Layering

```mermaid
flowchart LR
    T["job tools<br/>tools/job_tools.py"] --> C["Cluster<br/>config · path map · registry · monitor"]
    C --> S{"Submitter"}
    S --> SL["SlurmSubmitter<br/>sbatch · squeue · sacct · scancel"]
    S --> LS["LsfSubmitter<br/>bsub · bjobs · bqueues · bkill"]
    S --> LO["LocalSubmitter<br/>bash, detached"]
    SL & LS & LO --> R{"Runner"}
    R --> LR["LocalRunner<br/>subprocess"]
    R --> SR["SshRunner<br/>fabric connection to &lt;hostname&gt;"]
```

- [Runners](https://github.com/kjetilly/opm-flow-mcp/tree/main/opm_flow_mcp/runners)
  execute commands. `get_runner(hostname)` chooses `LocalRunner` (using
  `subprocess.run`) or `SshRunner` (using a persistent
  [Fabric connection](configuration.md#how-the-ssh-connection-is-made)).
  Both accept `runner(cmd, input=…, timeout=…, check=…, what=…)`.
- [Submitters](https://github.com/kjetilly/opm-flow-mcp/tree/main/opm_flow_mcp/clusters)
  know the scheduler. `get_submitter(scheduler, runner)` selects the implementation.
  Calling `submitter(spec)` returns the job ID. The submitter also implements
  `status()`, `queue_info()` and `cancel()`.
- `RemoteFiles` checks the deck, creates directories, lists entries and reads log
  tails. It uses Python's `os` functions locally. Remote access uses `sh`, `mkdir -p`,
  `ls` and `tail -c`, so the remote host needs no Python installation. For directory
  listings the server prefers an existing local directory covered by `path_map`.
  Otherwise it parses GNU or BSD `ls` output with numeric owners and epoch timestamps.
- `Cluster` combines the runner, submitter and file operations with `PathMap`,
  `JobRegistry` and `JobMonitor`. Passing a runner or submitter directly lets tests
  substitute an implementation, following the pattern in
  [opm-container-scaling](https://github.com/sintefmath/opm-container-scaling).

## The job script

Every job runs the same bash script, whatever the queueing system
([job_script.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/clusters/job_script.py)).
It records `running` in `<CASE>.job_status.json`, runs the configured `setup_commands`,
changes to the **deck's directory** and starts Flow with `--output-dir` pointing to
the job directory. For more than one core it prefixes the command with `mpi_command`.
The job log is `<CASE>.job.log`.

On exit the script records `finished` and the exit code. `JobMonitor` consults this file
when the scheduler no longer lists a job, returns an unknown state, omits a final
exit code or cannot be queried. If a job disappears after starting and the script
never records an exit code, the monitor reports failure unless a cancellation
explains it.

## Machine-readable scheduler output

|  | Command | Format |
|---|---|---|
| SLURM | `squeue --me --states=all --json`, `sacct -X --json`, `scontrol show partition --json` | JSON |
| SLURM built without the JSON plugin | `squeue -o "%i\|%T\|…"`, `sacct --parsable2 -o …`, `sinfo -o "%R\|%a\|…"` | explicit `\|`-separated fields |
| SLURM | `sbatch --parsable` | numeric job ID with an optional cluster suffix |
| SLURM | `scancel <id> …` | silent on success, with a line for each job it could not cancel |
| LSF | `bjobs -a -json -o "jobid stat exit_code …"`, `bqueues -json -o "…"` | JSON |
| LSF | `bsub` | ID extracted from `Job <id>`, with a fallback lookup by unique name via `bjobs -a -json -o "jobid job_name" -J <name>` |
| LSF | `bkill <id> …` | one response per job, such as `Job <id> is being terminated` or `Job <id>: <reason>` |

For SLURM queries the submitter tries JSON first. If the first attempt exits with a
nonzero code and the delimited form succeeds, it uses delimited fields for subsequent
queries. Missing jobs from `squeue` are checked with `sacct` where available. After
an accounting query fails, the submitter relies on job status files for missing jobs.

## Cancelling

`cancel_job` accepts a job or ensemble ID in `job_id`. It checks current states and
targets only unfinished jobs.

- SLURM uses `scancel` and reports cancellations as `CANCELLED`.
- LSF uses `bkill` and reports killed jobs as `EXIT`, the same state as a failure.
- The Bash submitter starts the script, MPI launcher and Flow in a process group
  using `set -m`. It sends SIGTERM to the group and escalates to SIGKILL after ten
  seconds if needed. A finished status file prevents signalling a reused process ID.

The response includes `state_before`, `cancel_requested`, `message` and `state` for
each job. Cancellation can take time. Check `job_status` for the final outcome.

The registry records accepted requests in `cancel_requested_at`. After that,
`JobMonitor` treats `failed` or `unknown` as `cancelled` unless the status includes
a scheduler query error. A job that completes before the request takes effect stays
`completed`. An ensemble is `cancelled` when all submitted members have ended,
at least one was cancelled and none failed.

## Errors

A `CommandError` includes an explanation, the command, its return code when available,
and captured stderr and stdout. For SSH failures the command shows how to reproduce
the request in a terminal. Fabric runs the remote command over its connection.

For example, a rejected SLURM submission might return the following abbreviated error.

```text
CommandError: Could not submit the job with sbatch on cluster.example.com: the remote command 'sbatch' exited with return code 1 (through ssh on host 'cluster.example.com').
command: ssh -o BatchMode=yes -o ConnectTimeout=15 cluster.example.com 'bash -lc …'
return code: 1
--- stderr ---
sbatch: error: invalid partition specified: no_such_partition
sbatch: error: Batch job submission failed: Invalid partition name specified
--- stdout ---
<empty>
```

Connection failures, missing commands, timeouts and unreadable scheduler output have
their own explanations. Invalid queue names, excessive core counts, missing decks
and unmappable paths are checked before submission.

## MCP tasks

`job_status` with `timeout_seconds > 0` can take as long as the simulation. For clients that
declare the tasks extension (`io.modelcontextprotocol/tasks`, protocol 2026-07-28) the server
answers such a call with a task handle and serves `tasks/get` and `tasks/cancel`
([tasks/](https://github.com/kjetilly/opm-flow-mcp/tree/main/opm_flow_mcp/tasks)). All other
clients get the ordinary blocking call. The server does not implement the experimental task
form of protocol 2025-11-25. Cancelling a task stops the wait. Use `cancel_job` to stop
the job itself.

## Limitations

- A configuration specifies one execution target. An ensemble submits separate
  single-node jobs. It does not create a scheduler array.
- Remote output can be listed over SSH. The analysis tools need
  [local access to the files](#finding-job-output).
