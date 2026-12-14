"""
Standard-IO MCP (Model Context Protocol) server for OPM Flow, built on the official
`mcp` Python SDK (MCPServer). Run with `uv run opm-flow-mcp`.

Tools:
  validate_deck      - validate locally with `opmi` or, if allowed, a Flow dry run
  run_deck           - launch `flow` on a deck (in the background by default)
  simulation_status  - parse the .DBG file to report the current progress of a simulation
  simulation_result  - read the latest report and available statistics from the .DBG file
  cancel_run         - stop a simulation started by run_deck
  output_inventory   - list the grid, INIT/restart arrays, report steps and summary keys
  extract_summary    - summary time series (FOPR, WBHP:PROD, ...) inline or as CSV/JSON/NPZ
  extract_cell_data  - per-cell values (PRESSURE, SWAT, PORO, ...) for cells/box/slice
  plot_cell_property - PNG map of a cell property on a 2D model or a 2D slice of a 3D model
  plot_summary       - PNG line plot of summary vectors
  plot_well_curves   - PNG of well vectors, one panel per vector and one line per well
  plot_well_placement - PNG map of the wells: heads, paths, types and status
  plot_cell_slices   - PNG of several slices and/or report steps on one colour scale
  plot_grid_3d       - PNG 3D view of the grid, cut by index ranges and value cutoffs
  flow_options       - the command line options flow supports (flow --help-all), locally or on the cluster

Jobs through a queueing system (SLURM or LSF, on this machine or through ssh) or as plain
local processes (packages clusters/ and runners/):
  list_queues           - queues and their CPU configuration
  submit_job            - submit one deck with a number of cores (one node); returns a job id
  submit_ensemble       - submit a list of decks, one job each
  job_status            - state of a job or ensemble, optionally waiting for it to finish
  cancel_job            - cancel a job or every unfinished member of an ensemble
  list_job_output_files - files in the output directory of a job

The output tools (output_inventory, extract_*, plot_*) are an optional extension, the package
ext/output. They read EGRID/INIT/UNRST/SMSPEC with the package that output_reader in the
configuration file names: the opm-common Python bindings (the `opm` package, or a build tree in
../build/opm-common/python, -DOPM_ENABLE_PYTHON=ON) or resdata, and use numpy and matplotlib.
The server offers them only when ext/output is part of the installation (a plugin can be built
without it), these packages are installed and output_reader is not "none".

Every tool call is logged (arguments, outcome, duration) with the standard logging
module to a rotating log file, together with flow/opmi process starts and exits.
stdout is reserved for protocol messages.

Configuration (environment variables):
  OPM_FLOW_BINARY   local Flow executable, overridden by local.flow_binary
                    (default ../build/opm-simulators/bin/flow relative to the project, then PATH)
  OPM_OPMI_BINARY   path to the opmi executable used by validate_deck
                    (default ../build/opm-common/bin/opmi relative to the project, then PATH)
  OPM_MCP_WORKDIR   base for direct runs and built-in local jobs without output_dir
                    (default opm_flow_mcp/ under the system temporary directory)
  OPM_MCP_DATA_DIR  data directory set by the launcher, also searched for config.json
  OPM_MCP_LOG_FILE  defaults to logs/opm_flow_mcp.log under the data directory or project root
  OPM_MCP_LOG_LEVEL log level (default INFO). DEBUG adds abbreviated tool results.
  OPM_PYTHON_PATH   directories holding the opm Python package (os.pathsep separated;
                    default: ../build/opm-common/python relative to the project)
  OPM_MCP_CONFIG    (or --config FILE on the command line, which wins)
                    JSON configuration file with three optional keys (see config.example.json):
                    "local" {"enabled": true|false, "flow_binary": path}, "cluster" (host,
                    scheduler, queues, path mapping) and "output_reader" ("opm", "resdata" or
                    "none"). Without an explicit file the server checks OPM_MCP_DATA_DIR/config.json.
                    With no configuration, runs and jobs are local and the default reader is opm.
  OPM_MCP_JOB_STORE JSON file in which submitted jobs are remembered across restarts
                    (default: opm_flow_mcp_jobs.json next to the log file)
"""

from __future__ import annotations

import argparse
import importlib
import logging
import logging.handlers
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from . import settings
from .clusters import ConfigError
from .tasks import TasksExtension
from .tools import job_tools, simulation_tools
from .tools.common import DbgPath, DeckLocator, ExtraArgs, OutputDirLocator, RunLocator
from .tools.common import drop_none as _drop_none
from .tools.common import invoke as _invoke

SERVER_VERSION = "1.0.0"
LOG_FORMAT = "%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s"

logger = logging.getLogger("opm_flow_mcp")


def setup_logging() -> Path:
    """Attach a rotating file handler to this server's logger and the MCP SDK's logger.

    Controlled by OPM_MCP_LOG_FILE (path) and OPM_MCP_LOG_LEVEL (DEBUG/INFO/...).
    Never logs to stdout, which carries the MCP protocol.
    """
    log_file = settings.log_file()
    log_file.parent.mkdir(parents=True, exist_ok=True)
    level = os.environ.get("OPM_MCP_LOG_LEVEL", "INFO").upper()

    handler = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter(LOG_FORMAT))

    logger.setLevel(level)
    logger.addHandler(handler)
    # SDK messages (protocol errors, failed tool calls) also go to the file.
    sdk_logger = logging.getLogger("mcp")
    sdk_logger.addHandler(handler)
    if sdk_logger.level == logging.NOTSET or sdk_logger.level > logging.WARNING:
        sdk_logger.setLevel(logging.WARNING)
    return log_file


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

INSTRUCTIONS = (
    "Tools for validating and running OPM Flow reservoir simulations. Typical workflow: "
    "validate_deck -> run_deck -> poll simulation_status -> simulation_result; cancel_run stops a run. "
    "Jobs (on a cluster if one is configured, see below): list_queues -> submit_job or "
    "submit_ensemble (returns job ids) -> job_status -> list_job_output_files; cancel_job stops a job "
    "or a whole ensemble. "
    "flow_options lists the command line options flow accepts."
)

mcp = MCPServer(
    name="opm-flow",
    version=SERVER_VERSION,
    instructions=INSTRUCTIONS,
    extensions=[TasksExtension(task_tools={"job_status"})],
    # Protocol 2026-07-28 delivers change notifications only on subscriptions/listen streams,
    # and server/discover derives every listChanged flag (and resources.subscribe) from whether
    # that method is served. The tool list is settled before the first request (apply_config)
    # and never changes afterwards, so there is nothing to notify: not serving the method makes
    # server/discover say listChanged: false instead of promising notifications.
    subscriptions=False,
)

# Methods of features this server does not offer. MCPServer always serves them (with empty
# lists), which makes both server/discover (2026-07-28) and the initialize result (2025-11-25)
# advertise the prompts and resources capabilities. The schema says a capability is present only
# if the server offers that feature, so the methods are withdrawn and answer "Method not found".
UNOFFERED_METHODS = (
    "prompts/list",
    "prompts/get",
    "resources/list",
    "resources/read",
    "resources/templates/list",
    "resources/subscribe",
    "resources/unsubscribe",
)


def withdraw_unoffered_methods() -> None:
    handlers = (
        mcp._lowlevel_server._request_handlers
    )  # no public API to unregister a method
    for method in UNOFFERED_METHODS:
        handlers.pop(method, None)


withdraw_unoffered_methods()


@mcp.tool()
async def validate_deck(
    deck_path: Annotated[str, Field(description="Path to the .DATA deck file.")],
    timeout_seconds: float = 600,
) -> dict[str, Any]:
    """Validate an OPM Flow / ECLIPSE .DATA deck with the opmi tool from opm-common.

    The deck is parsed and the EclipseState, Schedule and SummaryConfig are built, without
    running a simulation. Returns valid=true/false, the error message, the stage at which
    validation failed and any log messages. Validation needs a locally readable deck.
    If opmi is unavailable and local runs are enabled, the server tries a Flow dry run.
    The `validator` field identifies which executable performed the check.
    """
    args = _drop_none(deck_path=deck_path, timeout_seconds=timeout_seconds)
    return await _invoke("validate_deck", simulation_tools.tool_validate_deck, args)


@mcp.tool()
async def run_deck(
    deck_path: Annotated[str, Field(description="Path to the .DATA deck file.")],
    output_dir: Annotated[
        str | None,
        Field(
            description="Directory for output files (default: a fresh directory under "
            "OPM_MCP_WORKDIR or the system temp dir)."
        ),
    ] = None,
    wait: Annotated[
        bool, Field(description="Block until the simulation finishes.")
    ] = False,
    timeout_seconds: Annotated[
        float,
        Field(
            description="Max seconds to wait when wait=true (the run keeps going after a timeout)."
        ),
    ] = 3600,
    extra_args: ExtraArgs = None,
) -> dict[str, Any]:
    """Run an OPM Flow simulation of a .DATA deck with the flow executable.

    By default the simulation is started in the background and a run_id is returned
    immediately; use simulation_status and simulation_result with that run_id.
    Set wait=true to block until the run finishes.
    """
    args = _drop_none(
        deck_path=deck_path,
        output_dir=output_dir,
        wait=wait,
        timeout_seconds=timeout_seconds,
        extra_args=extra_args,
    )
    return await _invoke("run_deck", simulation_tools.tool_run_deck, args)


@mcp.tool()
async def simulation_status(
    run_id: RunLocator = None,
    dbg_path: DbgPath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
) -> dict[str, Any]:
    """Report the current status of an OPM Flow simulation by parsing its .DBG file.

    Poll while the state is starting, initializing or running. Other states are completed,
    dry_run_completed, failed, exited and cancelled. A log without a process handle may
    give running_or_interrupted. Progress, step dates and message counts depend on the log.
    """
    args = _drop_none(
        run_id=run_id, dbg_path=dbg_path, deck_path=deck_path, output_dir=output_dir
    )
    return await _invoke(
        "simulation_status", simulation_tools.tool_simulation_status, args
    )


@mcp.tool()
async def simulation_result(
    run_id: RunLocator = None,
    dbg_path: DbgPath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
) -> dict[str, Any]:
    """Read the latest results of an OPM Flow simulation from its .DBG file.

    Returns the last well report (production, injection and cumulative totals per
    field/group/well), end-of-simulation performance statistics (timesteps, Newton/linear
    iterations, timings) and the error summary when available. Check complete for the
    end-of-simulation marker before treating the report as final.
    """
    args = _drop_none(
        run_id=run_id, dbg_path=dbg_path, deck_path=deck_path, output_dir=output_dir
    )
    return await _invoke(
        "simulation_result", simulation_tools.tool_simulation_result, args
    )


@mcp.tool()
async def cancel_run(
    run_id: Annotated[str, Field(description="Run id returned by run_deck.")],
) -> dict[str, Any]:
    """Stop a simulation started by run_deck.

    On POSIX, Flow's process group gets SIGTERM and, if Flow is still running 10 s later,
    SIGKILL. On Windows the server targets the Flow process directly. Returns the process
    information and status. Existing output and already finished runs are left in place.
    """
    return await _invoke(
        "cancel_run", simulation_tools.tool_cancel_run, {"run_id": run_id}
    )


# ---------------------------------------------------------------------------
# Jobs on a queueing system or as local processes (see clusters/)
# ---------------------------------------------------------------------------

JobCores = Annotated[
    int,
    Field(
        description="Number of CPU cores (MPI processes) for the job; all on one node, "
        "so at most cores_per_node of the queue (see list_queues).",
        ge=1,
    ),
]
JobQueue = Annotated[
    str | None,
    Field(
        description="Queue / partition name from list_queues (default: the "
        "configured default queue)."
    ),
]
WallTime = Annotated[
    int | None,
    Field(
        description="Wall time limit in minutes (default: the queue's default).", ge=1
    ),
]


@mcp.tool()
async def list_queues() -> dict[str, Any]:
    """List the queues jobs can be submitted to, with their CPU configuration.

    Returns the scheduler (slurm, lsf or local), the host, and per queue the number of cores per
    node (the upper limit for `cores` in submit_job, since jobs use one node), memory and wall
    time limits where configured, plus what the scheduler itself reports about the queue.
    """
    return await _invoke("list_queues", job_tools.tool_list_queues, {})


@mcp.tool()
async def submit_job(
    deck_path: Annotated[
        str,
        Field(
            description="Path to the .DATA deck on this machine (translated with path_map) "
            "or an absolute path on the execution host."
        ),
    ],
    cores: JobCores,
    output_dir: Annotated[
        str | None,
        Field(
            description="Output directory (path as seen from this machine, or a path on the cluster). "
            "Default: a fresh directory under the configured work_dir."
        ),
    ] = None,
    queue: JobQueue = None,
    extra_args: ExtraArgs = None,
    wall_time_minutes: WallTime = None,
) -> dict[str, Any]:
    """Submit one OPM Flow simulation to the configured queueing system (SLURM or LSF) or run it
    as a local background process when no queueing system is configured.

    The job uses one node and `cores` MPI processes. Returns the job_id and the complete job
    configuration (queue, cores, paths on the cluster, command line, log file); the same
    configuration is kept by the server under that job_id. Follow up with job_status.
    """
    args = _drop_none(
        deck_path=deck_path,
        cores=cores,
        output_dir=output_dir,
        queue=queue,
        extra_args=extra_args,
        wall_time_minutes=wall_time_minutes,
    )
    return await _invoke("submit_job", job_tools.tool_submit_job, args)


@mcp.tool()
async def submit_ensemble(
    deck_paths: Annotated[
        list[str],
        Field(description="The .DATA decks of the ensemble members, one job each."),
    ],
    cores: Annotated[
        int,
        Field(
            description="Number of CPU cores (MPI processes) per member; one node per member.",
            ge=1,
        ),
    ],
    output_dir: Annotated[
        str | None,
        Field(
            description="Base output directory. Members write to <output_dir>/<CASE>, "
            "with a numbered suffix for repeated case names. "
            "Default: a fresh directory per member under the configured work_dir."
        ),
    ] = None,
    queue: JobQueue = None,
    extra_args: ExtraArgs = None,
    wall_time_minutes: WallTime = None,
) -> dict[str, Any]:
    """Submit an ensemble: one job per deck, all with the same cores, queue and flow options.

    Returns an ensemble_id, the job_ids and the configuration of every submitted member.
    Members that could not be submitted are listed under failures with the full error; the
    others are still submitted. If none succeed the tool reports an error. job_status
    accepts the ensemble_id as well as single job ids.
    """
    args = _drop_none(
        deck_paths=deck_paths,
        cores=cores,
        output_dir=output_dir,
        queue=queue,
        extra_args=extra_args,
        wall_time_minutes=wall_time_minutes,
    )
    return await _invoke("submit_ensemble", job_tools.tool_submit_ensemble, args)


@mcp.tool()
async def job_status(
    job_id: Annotated[
        str,
        Field(
            description="Job id from submit_job, or ensemble_id from submit_ensemble."
        ),
    ],
    timeout_seconds: Annotated[
        float,
        Field(
            description="Wait up to this many seconds for the job (or all ensemble members) to finish "
            "before answering. 0 = answer immediately.",
            ge=0,
        ),
    ] = 0,
    poll_interval_seconds: Annotated[
        float,
        Field(description="How often the scheduler is asked while waiting.", gt=0),
    ] = 5,
) -> dict[str, Any]:
    """Report the state of a submitted job: pending, running, completed, failed, cancelled or unknown.

    Includes the scheduler state, reason and exit code when available. For failed, cancelled
    or unknown jobs the server tries to include the last 6000 bytes of the job log.
    An unrecognised ID returns found=false with known IDs and jobs without a final state.
    With timeout_seconds > 0 the call waits for the job to finish (timed_out=true if it did
    not). Clients that support MCP tasks can run a waiting call as a task and poll it.
    """
    args = _drop_none(
        job_id=job_id,
        timeout_seconds=timeout_seconds,
        poll_interval_seconds=poll_interval_seconds,
    )
    return await _invoke("job_status", job_tools.tool_job_status, args)


@mcp.tool()
async def cancel_job(
    job_id: Annotated[
        str,
        Field(
            description="Job id from submit_job, or ensemble_id from submit_ensemble "
            "(cancels every member that has not ended)."
        ),
    ],
) -> dict[str, Any]:
    """Cancel a submitted job, or all unfinished members of an ensemble.

    Uses the scheduler's own command (scancel for SLURM, bkill for LSF); a local job's processes
    get SIGTERM and, if they are still running 10 s later, SIGKILL. Jobs that have already ended
    are left alone. Returns per job the state before, whether the cancellation was requested,
    the scheduler's message and the state now. A cancelled job is reported as 'cancelled' by
    job_status; the scheduler may need a few seconds to stop it.
    """
    return await _invoke("cancel_job", job_tools.tool_cancel_job, {"job_id": job_id})


@mcp.tool()
async def list_job_output_files(
    job_id: Annotated[
        str, Field(description="One job ID, including a single ensemble member.")
    ],
) -> dict[str, Any]:
    """List the files in the output directory of a submitted job, with sizes and modification times.

    Each entry gives the execution host's path. Remote entries also give local_path when
    path_map covers the directory. Output tools need a locally readable file.
    """
    return await _invoke(
        "list_job_output_files",
        job_tools.tool_list_job_output_files,
        {"job_id": job_id},
    )


@mcp.tool()
async def flow_options(
    where: Annotated[
        str | None,
        Field(
            description="'local' = the flow executable on this machine, 'cluster' = the flow executable "
            "used by submit_job (they can be different versions). Default: 'local', or "
            "'cluster' when local runs are disabled."
        ),
    ] = None,
    pattern: Annotated[
        str | None,
        Field(
            description="Only options whose name or description contains this text (case-insensitive), "
            "e.g. 'tolerance' or 'threads'. Without it all options (about 300) are returned."
        ),
    ] = None,
) -> dict[str, Any]:
    """List the command line options the flow executable supports, from `flow --help-all`.

    Returns the name and description, plus type, default and short form where available.
    Pass options with values in extra_args as "--name=value".
    """
    args = _drop_none(where=where, pattern=pattern)
    return await _invoke("flow_options", job_tools.tool_flow_options, args)


OUTPUT_EXTENSION = "ext.output"
NO_OUTPUT_TOOLS = " THE OUTPUT TOOLS ARE NOT AVAILABLE in this installation"
WITHOUT_OUTPUT_TOOLS = " Simulations can still be validated, run and monitored."


def output_extension() -> ModuleType | None:
    """The package ext/output, or None when this installation does not have it (a plugin built
    with package-for-dist.py --no-output-tools). Importing it needs no optional package."""
    name = f"{__package__}.{OUTPUT_EXTENSION}"
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name not in (name, name.rpartition(".")[0]):
            raise  # the extension is there, but something it needs from the server is not
        return None


def add_output_tools() -> str:
    """Offer the output tools if they can work: the extension ext/output is part of this
    installation, output_reader in the configuration file names a reader (opm or resdata), and
    that reader, numpy and matplotlib can be imported. Otherwise the tools are not offered at
    all, instead of failing on every call. Returns the sentence to add to the instructions."""
    output = output_extension()
    if output is None:
        logger.info(
            "output tools not offered: this installation does not have %s",
            OUTPUT_EXTENSION,
        )
        return (
            NO_OUTPUT_TOOLS
            + " (reading, extracting and plotting the output files of a simulation): "
            "it was built without them." + WITHOUT_OUTPUT_TOOLS
        )
    name = settings.output_reader()
    try:
        output.require_packages()
    except ToolError as exc:
        tools = ", ".join(output.TOOL_NAMES)
        logger.warning("output tools %s not offered: %s", list(output.TOOL_NAMES), exc)
        print(
            f"[opm-flow-mcp] output tools not available: {exc}",
            file=sys.stderr,
            flush=True,
        )
        if name not in output.PACKAGES:
            return (
                NO_OUTPUT_TOOLS
                + f" ({tools}): the configuration file switches them off "
                f'("output_reader": "{name}").' + WITHOUT_OUTPUT_TOOLS
            )
        return (
            NO_OUTPUT_TOOLS
            + f" ({tools}): they need {output.PACKAGES[name]}, which reads the "
            "result files, with numpy and matplotlib, and these are not all installed in the "
            "server's Python environment." + WITHOUT_OUTPUT_TOOLS
        )
    output.register(mcp)
    logger.info("output tools read the result files with %s", name)
    return " " + output.INSTRUCTIONS


def apply_config() -> None:
    """Shape the server to the installation and the configuration before it starts answering:
    add the output tools if they can work, tell the model where simulations can run, and withdraw
    the tools that the configuration switches off."""
    instructions = INSTRUCTIONS + add_output_tools()
    try:
        config = settings.config()
    except ConfigError as exc:
        # Keep the other tools; those that need the configuration report this error in full.
        logger.error("configuration problem: %s", exc)
        print(
            f"[opm-flow-mcp] configuration problem: {exc}", file=sys.stderr, flush=True
        )
        mcp._lowlevel_server.instructions = (
            instructions
            + f" WARNING: the server's configuration file is broken, so running simulations "
            f"will fail until the user fixes it: {exc}"
        )
        return
    mode = config.describe_mode()
    mcp._lowlevel_server.instructions = instructions + " " + mode
    logger.info("configuration %s: %s", config.source, mode)
    if not config.local.enabled:
        mcp.remove_tool("run_deck")
        mcp.remove_tool("cancel_run")
        logger.info("local runs are disabled: tools run_deck and cancel_run removed")


def parse_arguments(argv: list[str] | None = None) -> None:
    """--config FILE on the command line does the same as OPM_MCP_CONFIG, and wins over it."""
    parser = argparse.ArgumentParser(
        prog="opm-flow-mcp",
        description="MCP server (stdio) for "
        "OPM Flow. Everything else is set through environment "
        "variables, see docs/configuration.md.",
    )
    parser.add_argument(
        "--config",
        help="configuration file (JSON, see config.example.json); "
        "wins over OPM_MCP_CONFIG",
    )
    saved, sys.stdout = sys.stdout, sys.stderr  # stdout is the MCP channel
    try:
        args = parser.parse_args(argv)
    finally:
        sys.stdout = saved
    if args.config and args.config.strip():
        os.environ["OPM_MCP_CONFIG"] = str(
            Path(args.config.strip()).expanduser().resolve()
        )


def main() -> None:
    parse_arguments()
    log_file = setup_logging()
    apply_config()
    logger.info(
        "starting opm-flow-mcp %s (pid %d); flow=%s opmi=%s workdir=%s",
        SERVER_VERSION,
        os.getpid(),
        settings.flow_binary(),
        settings.opmi_binary(),
        settings.work_root(),
    )
    print(f"[opm-flow-mcp] logging to {log_file}", file=sys.stderr, flush=True)
    try:
        mcp.run("stdio")
    finally:
        logger.info("shutting down (pid %d)", os.getpid())


if __name__ == "__main__":
    main()
