"""
Standard-IO MCP (Model Context Protocol) server for OPM Flow, built on the official
`mcp` Python SDK (MCPServer). Run with `uv run opm-flow-mcp`.

Tools:
  validate_deck      - run `opmi` (opm-common) on a deck and report errors
  run_deck           - launch `flow` on a deck (in the background by default)
  simulation_status  - parse the .DBG file to report the current progress of a simulation
  simulation_result  - parse the .DBG file to extract the final results of a simulation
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

The output-file tools (results.py) read EGRID/INIT/UNRST/SMSPEC with the package that
output_reader in the configuration file names (readers.py): the opm-common Python bindings
(the `opm` package, or a build tree in ../build/opm-common/python, -DOPM_ENABLE_PYTHON=ON) or
resdata, and use numpy and matplotlib. These packages are optional: without them, or with
output_reader "none", the output tools are not offered.

Every tool call is logged (arguments, outcome, duration) with the standard logging
module to a rotating log file, together with flow/opmi process starts and exits.
stdout is reserved for protocol messages.

Configuration (environment variables):
  OPM_FLOW_BINARY   path to the flow executable (local.flow_binary in the configuration file
                    takes precedence; a relative one there is relative to the plugin root)
                    (default: ../build/opm-simulators/bin/flow relative to this file)
  OPM_OPMI_BINARY   path to the opmi executable used by validate_deck
                    (default: ../build/opm-common/bin/opmi relative to this file)
  OPM_MCP_WORKDIR   directory in which per-run output directories are created when
                    no output_dir is given (default: system temp dir)
  OPM_MCP_LOG_FILE  log file path (default: logs/opm_flow_mcp.log next to this file)
  OPM_MCP_LOG_LEVEL log level, e.g. DEBUG to also log full tool results (default: INFO)
  OPM_PYTHON_PATH   directories holding the opm Python package (os.pathsep separated;
                    default: ../build/opm-common/python relative to the project)
  OPM_MCP_CONFIG    (or --config FILE on the command line, which wins)
                    JSON configuration file with three optional keys (see config.example.json):
                    "local" {"enabled": true|false, "flow_binary": path}, "cluster" (host,
                    scheduler, queues, path mapping) and "output_reader" ("opm", "resdata" or
                    "none"). Default: none = local runs only, output read with opm.
  OPM_MCP_JOB_STORE JSON file in which submitted jobs are remembered across restarts
                    (default: opm_flow_mcp_jobs.json next to the log file)
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import logging.handlers
import os
import sys
import threading
import time
from pathlib import Path
from typing import Annotated, Any

import anyio.to_thread
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, ImageContent, TextContent
from pydantic import Field

from . import plots, readers, results, settings
from .clusters import ConfigError, JobError
from .runners import CommandError, RemoteFileError
from .simulation import RUNS
from .tasks import TasksExtension
from .tools import job_tools, simulation_tools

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


def _summarize(value: Any, limit: int = 2000) -> str:
    """Compact JSON for log lines, truncated so huge payloads don't flood the log."""
    if isinstance(value, dict):
        value = {k: v for k, v in value.items() if not k.startswith("_")}  # e.g. raw PNG bytes
    try:
        text = json.dumps(value, default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        text = repr(value)
    return text if len(text) <= limit else text[:limit] + f"... <{len(text) - limit} more chars>"


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

INSTRUCTIONS = (
    "Tools for validating and running OPM Flow reservoir simulations. Typical workflow: "
    "validate_deck -> run_deck -> poll simulation_status -> simulation_result; cancel_run stops a run. "
    "To work with the output files of a finished (or running) simulation: output_inventory "
    "lists what is available, extract_summary / extract_cell_data return the numbers "
    "(or write CSV/JSON/NPZ files), and the plot tools make PNG plots: plot_summary "
    "(summary vectors), plot_well_curves (wells compared, one panel per vector), "
    "plot_well_placement (map of the wells), plot_cell_property (one slice of a cell array), "
    "plot_cell_slices (several slices or report steps on one colour scale) and plot_grid_3d "
    "(3D view, cut open with a box or value cutoffs). "
    "Point them at a run with run_id, case_path, or deck_path (+ output_dir). "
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
UNOFFERED_METHODS = ("prompts/list", "prompts/get", "resources/list", "resources/read",
                     "resources/templates/list", "resources/subscribe", "resources/unsubscribe")


def withdraw_unoffered_methods() -> None:
    handlers = mcp._lowlevel_server._request_handlers  # no public API to unregister a method
    for method in UNOFFERED_METHODS:
        handlers.pop(method, None)


withdraw_unoffered_methods()

RunLocator = Annotated[str | None, Field(description="Run id returned by run_deck.")]
DbgPath = Annotated[str | None, Field(description="Path to a .DBG file (alternative to run_id).")]
DeckLocator = Annotated[
    str | None,
    Field(description="Path to the .DATA deck; the DBG is looked up as <output_dir or deck dir>/<DECK>.DBG "
                      "(alternative to run_id)."),
]
OutputDirLocator = Annotated[str | None, Field(description="Output directory used for the run (used with deck_path).")]
ExtraArgs = Annotated[
    list[str] | None,
    Field(description='Additional flow command line options, e.g. ["--threads-per-process=2"].'),
]


def _drop_none(**kwargs: Any) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if v is not None}


def _outcome(result: dict[str, Any]) -> str:
    """Short, tool-specific summary of a result for the log line."""
    keys = ("valid", "failed_stage", "run_id", "job_id", "ensemble_id", "found", "state", "progress_percent", "complete", "return_code",
            "cancel_requested", "num_cancel_requested", "num_points", "num_cells", "image_file",
            "output_file")
    parts = [f"{k}={result[k]}" for k in keys if k in result and result[k] is not None]
    if isinstance(result.get("status"), dict):
        parts.append(f"status.state={result['status'].get('state')}")
    return " ".join(parts) or "ok"


_call_counter = 0
_call_lock = threading.Lock()


async def _invoke(tool: str, impl: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Run a blocking tool implementation in a worker thread, logging call, outcome and timing."""
    global _call_counter
    with _call_lock:
        _call_counter += 1
        call_id = _call_counter
    logger.info("call #%d %s args=%s", call_id, tool, _summarize(args))
    started = time.monotonic()
    try:
        result = await anyio.to_thread.run_sync(impl, args)
    except ToolError as exc:
        logger.warning("call #%d %s failed after %.3f s: %s", call_id, tool, time.monotonic() - started, exc)
        raise
    except (CommandError, RemoteFileError, ConfigError, JobError) as exc:
        # Expected failures of the cluster layer: pass the explanation and the complete
        # command output on to the client instead of a generic "internal error".
        logger.warning("call #%d %s failed after %.3f s: %s", call_id, tool, time.monotonic() - started, exc)
        raise ToolError(f"{type(exc).__name__}: {exc}") from exc
    except Exception:
        logger.exception("call #%d %s crashed after %.3f s", call_id, tool, time.monotonic() - started)
        raise
    logger.info("call #%d %s ok after %.3f s: %s", call_id, tool, time.monotonic() - started, _outcome(result))
    logger.debug("call #%d %s result=%s", call_id, tool, _summarize(result))
    return result


@mcp.tool()
async def validate_deck(
    deck_path: Annotated[str, Field(description="Path to the .DATA deck file.")],
    timeout_seconds: float = 600,
) -> dict[str, Any]:
    """Validate an OPM Flow / ECLIPSE .DATA deck with the opmi tool from opm-common.

    The deck is parsed and the EclipseState, Schedule and SummaryConfig are built, without
    running a simulation. Returns valid=true/false, the error message, the stage at which
    validation failed and any log messages. If opmi is not installed, the deck is validated
    with a dry run of flow instead (`validator` in the result says which one was used).
    """
    args = _drop_none(deck_path=deck_path, timeout_seconds=timeout_seconds)
    return await _invoke("validate_deck", simulation_tools.tool_validate_deck, args)


@mcp.tool()
async def run_deck(
    deck_path: Annotated[str, Field(description="Path to the .DATA deck file.")],
    output_dir: Annotated[
        str | None,
        Field(description="Directory for output files (default: a fresh directory under "
                          "OPM_MCP_WORKDIR or the system temp dir)."),
    ] = None,
    wait: Annotated[bool, Field(description="Block until the simulation finishes.")] = False,
    timeout_seconds: Annotated[
        float, Field(description="Max seconds to wait when wait=true (the run keeps going after a timeout).")
    ] = 3600,
    extra_args: ExtraArgs = None,
) -> dict[str, Any]:
    """Run an OPM Flow simulation of a .DATA deck with the flow executable.

    By default the simulation is started in the background and a run_id is returned
    immediately; use simulation_status and simulation_result with that run_id.
    Set wait=true to block until the run finishes.
    """
    args = _drop_none(deck_path=deck_path, output_dir=output_dir, wait=wait,
                      timeout_seconds=timeout_seconds, extra_args=extra_args)
    return await _invoke("run_deck", simulation_tools.tool_run_deck, args)


@mcp.tool()
async def simulation_status(
    run_id: RunLocator = None,
    dbg_path: DbgPath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
) -> dict[str, Any]:
    """Report the current status of an OPM Flow simulation by parsing its .DBG file.

    Returns the state (starting/initializing/running/completed/failed), current simulated
    day and date, report step, progress percentage and message counts.
    """
    args = _drop_none(run_id=run_id, dbg_path=dbg_path, deck_path=deck_path, output_dir=output_dir)
    return await _invoke("simulation_status", simulation_tools.tool_simulation_status, args)


@mcp.tool()
async def simulation_result(
    run_id: RunLocator = None,
    dbg_path: DbgPath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
) -> dict[str, Any]:
    """Extract the final results of an OPM Flow simulation from its .DBG file.

    Returns the last well report (production, injection and cumulative totals per
    field/group/well), end-of-simulation performance statistics (timesteps, Newton/linear
    iterations, timings) and the error summary.
    """
    args = _drop_none(run_id=run_id, dbg_path=dbg_path, deck_path=deck_path, output_dir=output_dir)
    return await _invoke("simulation_result", simulation_tools.tool_simulation_result, args)


@mcp.tool()
async def cancel_run(
    run_id: Annotated[str, Field(description="Run id returned by run_deck.")],
) -> dict[str, Any]:
    """Stop a simulation started by run_deck.

    flow gets SIGTERM and, if it is still running 10 s later, SIGKILL. Returns the run's process
    information and its status, which is then 'cancelled'. Output written before it stopped stays
    in the output directory. A run that has already ended is left as it is.
    """
    return await _invoke("cancel_run", simulation_tools.tool_cancel_run, {"run_id": run_id})


# ---------------------------------------------------------------------------
# Output files: inventory, data extraction and plots (see results.py and plots.py)
# ---------------------------------------------------------------------------

CasePath = Annotated[
    str | None,
    Field(description="Output case: any output file (e.g. /out/CASE.EGRID or CASE.UNRST), the case base "
                      "path without suffix, or an output directory holding one EGRID "
                      "(alternative to run_id).")]
ReportStep = Annotated[
    int | None,
    Field(description="Restart report step (see output_inventory); default: the last one. "
                      "Negative values count from the end (-1 = last).")]
SliceAxis = Annotated[
    str | None,
    Field(description="'k' = x-y map of layer K, 'j' = x-z section of row J, 'i' = y-z section of column I.")]
SliceIndex = Annotated[int | None, Field(description="1-based index of the slice along slice_axis.")]
OutputFile = Annotated[str | None, Field(description="Write the data to this file (.csv, .json or .npz).")]
MaxInline = Annotated[
    int, Field(description="Largest number of values returned in the response; bigger results need output_file.")]


def _with_runs(impl: Any) -> Any:
    return lambda args: impl(args, RUNS)


def _image_result(result: dict[str, Any], png: bytes, include_image: bool) -> CallToolResult:
    content: list[Any] = [TextContent(text=json.dumps(result, indent=2, default=str))]
    if include_image:
        content.append(ImageContent(data=base64.b64encode(png).decode("ascii"), mime_type="image/png"))
    return CallToolResult(content=content, structured_content=result)


def _plot_impl(impl: Any) -> Any:
    """Plot implementations return (metadata, png); keep the bytes out of the logged result."""
    def run(args: dict[str, Any]) -> dict[str, Any]:
        meta, png = impl(args, RUNS)
        meta["image_bytes"] = len(png)
        meta["_png"] = png
        return meta
    return run


@mcp.tool()
async def output_inventory(
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    summary_pattern: Annotated[
        str | None, Field(description="Only list summary keys matching this pattern, e.g. 'F*', 'W*:PROD'.")
    ] = None,
    max_keys: Annotated[int, Field(description="Maximum number of summary keys to list.")] = 300,
) -> dict[str, Any]:
    """List what a simulation's output files contain, before extracting or plotting.

    Returns the output files found, the unit system, grid dimensions (and whether the model
    is 2D, with the slice to plot), static INIT arrays (PORO, PERMX, DEPTH, ...), restart
    report steps with dates and days, the cell arrays in the last restart step (PRESSURE,
    SWAT, SGAS, RS, ...), the wells and their connections, and the summary keys.
    """
    args = _drop_none(run_id=run_id, case_path=case_path, deck_path=deck_path, output_dir=output_dir,
                      summary_pattern=summary_pattern, max_keys=max_keys)
    return await _invoke("output_inventory", _with_runs(results.tool_output_inventory), args)


@mcp.tool()
async def extract_summary(
    keys: Annotated[
        list[str],
        Field(description="Summary keys; wildcards allowed, e.g. [\"FOPR\", \"FOPT\", \"WBHP:*\", \"WOPR:PROD\"]."),
    ],
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    report_steps_only: Annotated[
        bool, Field(description="Only values at report steps instead of every time step.")] = False,
    output_file: OutputFile = None,
    max_inline_values: MaxInline = results.DEFAULT_MAX_INLINE_VALUES,
) -> dict[str, Any]:
    """Extract summary time series (field/group/well/region vectors) from SMSPEC/UNSMRY.

    Returns time in days, ISO dates, units, values and per-key statistics (min/max/mean/
    first/last). With output_file, also writes a table with TIME, DATE and one column per
    key (.csv, .json or .npz) for use in other tools.
    """
    args = _drop_none(keys=keys, run_id=run_id, case_path=case_path, deck_path=deck_path,
                      output_dir=output_dir, report_steps_only=report_steps_only,
                      output_file=output_file, max_inline_values=max_inline_values)
    return await _invoke("extract_summary", _with_runs(results.tool_extract_summary), args)


@mcp.tool()
async def extract_cell_data(
    arrays: Annotated[
        list[str],
        Field(description="Cell arrays, e.g. [\"PRESSURE\", \"SWAT\", \"SOIL\", \"PORO\", \"PERMX\"]. "
                          "Restart (UNRST) arrays are used when present, otherwise INIT arrays; SOIL is "
                          "derived from SWAT/SGAS if not stored."),
    ],
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    report_step: ReportStep = None,
    report_steps: Annotated[
        list[int] | str | None,
        Field(description="Several report steps (list) or \"all\"; columns become NAME@STEP."),
    ] = None,
    cells: Annotated[
        list[list[int]] | None, Field(description="Cells as [[i, j, k], ...], 1-based.")] = None,
    box: Annotated[
        list[int] | None, Field(description="Box [i1, i2, j1, j2, k1, k2], 1-based and inclusive.")] = None,
    slice_axis: SliceAxis = None,
    slice_index: SliceIndex = None,
    include_inactive: Annotated[
        bool, Field(description="Include inactive cells (as empty values) in box/slice selections.")] = False,
    include_coordinates: Annotated[
        bool, Field(description="Add cell centre X, Y and DEPTH columns.")] = True,
    output_file: OutputFile = None,
    max_inline_values: MaxInline = results.DEFAULT_MAX_INLINE_VALUES,
) -> dict[str, Any]:
    """Extract per-cell simulation results (restart or INIT arrays) as a table.

    Select cells with cells, box, or slice_axis/slice_index; by default all active cells are
    returned. Each row has I, J, K, ACTIVE_INDEX, the cell centre coordinates and one column
    per array. Also returns units, the report step/date/day of each array and statistics.
    With output_file, the table is written as .csv, .json or .npz.
    """
    args = _drop_none(arrays=arrays, run_id=run_id, case_path=case_path, deck_path=deck_path,
                      output_dir=output_dir, report_step=report_step, report_steps=report_steps,
                      cells=cells, box=box, slice_axis=slice_axis, slice_index=slice_index,
                      include_inactive=include_inactive, include_coordinates=include_coordinates,
                      output_file=output_file, max_inline_values=max_inline_values)
    return await _invoke("extract_cell_data", _with_runs(results.tool_extract_cell_data), args)


@mcp.tool()
async def plot_cell_property(
    array: Annotated[str, Field(description="Cell array to plot, e.g. PRESSURE, SWAT, SGAS, SOIL, PORO, PERMX.")],
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    report_step: ReportStep = None,
    slice_axis: SliceAxis = None,
    slice_index: SliceIndex = None,
    output_file: Annotated[
        str | None,
        Field(description="PNG path; default <output dir>/<CASE>_<ARRAY>_<STEP>_<AXIS><INDEX>.png."),
    ] = None,
    colormap: Annotated[str | None, Field(description="Matplotlib colormap name (default viridis).")] = None,
    vmin: Annotated[float | None, Field(description="Lower colour limit (default: data minimum).")] = None,
    vmax: Annotated[float | None, Field(description="Upper colour limit (default: data maximum).")] = None,
    log_scale: Annotated[bool, Field(description="Logarithmic colour scale (e.g. for permeability).")] = False,
    equal_aspect: Annotated[bool, Field(description="Use true 1:1 geometry instead of a stretched axis.")] = False,
    show_grid: Annotated[bool, Field(description="Draw cell outlines.")] = True,
    show_wells: Annotated[bool, Field(description="Mark well connections that lie in the slice.")] = True,
    title: Annotated[str | None, Field(description="Plot title (default: case, array, slice and date).")] = None,
    include_image: Annotated[
        bool, Field(description="Return the PNG in the response as well as writing it to disk.")] = True,
) -> CallToolResult:
    """Plot a cell property on a 2D simulation, or on a 2D slice of a 3D simulation, as a PNG.

    For 2D models (NX, NY or NZ equal to 1) the flat direction is detected automatically.
    For 3D models choose slice_axis 'k' (map of a layer), 'j' (x-z cross-section) or 'i'
    (y-z cross-section) and a 1-based slice_index; without them layer K=1 is plotted.
    Cells are drawn with their real corner-point geometry, inactive cells are left blank
    and depth increases downwards in cross-sections. Returns the image and its file path.
    """
    args = _drop_none(array=array, run_id=run_id, case_path=case_path, deck_path=deck_path,
                      output_dir=output_dir, report_step=report_step, slice_axis=slice_axis,
                      slice_index=slice_index, output_file=output_file, colormap=colormap, vmin=vmin,
                      vmax=vmax, log_scale=log_scale, equal_aspect=equal_aspect, show_grid=show_grid,
                      show_wells=show_wells, title=title)
    result = await _invoke("plot_cell_property", _plot_impl(results.tool_plot_cell_property), args)
    png = result.pop("_png")
    return _image_result(result, png, include_image)


@mcp.tool()
async def plot_summary(
    keys: Annotated[
        list[str], Field(description="Summary keys to plot; wildcards allowed, e.g. [\"FOPR\", \"WBHP:*\"].")],
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    report_steps_only: Annotated[bool, Field(description="Only plot values at report steps.")] = False,
    x_axis_dates: Annotated[bool, Field(description="Use calendar dates on the x axis instead of days.")] = False,
    output_file: Annotated[str | None, Field(description="PNG path; default <output dir>/<CASE>_summary_<KEYS>.png.")] = None,
    title: Annotated[str | None, Field(description="Plot title.")] = None,
    include_image: Annotated[
        bool, Field(description="Return the PNG in the response as well as writing it to disk.")] = True,
) -> CallToolResult:
    """Plot summary time series as a PNG, one panel per unit (rates, pressures, ratios, ...)."""
    args = _drop_none(keys=keys, run_id=run_id, case_path=case_path, deck_path=deck_path,
                      output_dir=output_dir, report_steps_only=report_steps_only,
                      x_axis_dates=x_axis_dates, output_file=output_file, title=title)
    result = await _invoke("plot_summary", _plot_impl(results.tool_plot_summary), args)
    png = result.pop("_png")
    return _image_result(result, png, include_image)


Colormap = Annotated[str | None, Field(description="Matplotlib colormap name (default viridis).")]
VMin = Annotated[float | None, Field(description="Lower colour limit (default: data minimum).")]
VMax = Annotated[float | None, Field(description="Upper colour limit (default: data maximum).")]
LogScale = Annotated[bool, Field(description="Logarithmic colour scale (e.g. for permeability).")]
IncludeImage = Annotated[
    bool, Field(description="Return the PNG in the response as well as writing it to disk.")]
WellPatterns = Annotated[
    list[str] | None, Field(description="Well names; wildcards allowed, e.g. [\"PROD*\", \"INJ1\"]. Default: all.")]
PlotTitle = Annotated[str | None, Field(description="Plot title.")]


async def _plot(tool: str, impl: Any, args: dict[str, Any], include_image: bool) -> CallToolResult:
    result = await _invoke(tool, _plot_impl(impl), args)
    png = result.pop("_png")
    return _image_result(result, png, include_image)


@mcp.tool()
async def plot_well_curves(
    vectors: Annotated[
        list[str] | None,
        Field(description="Well summary vectors without the well name, e.g. [\"WOPR\", \"WWCT\", \"WBHP\"]. "
                          "Default: the rates WOPR, WWPR, WGPR, WWIR, WGIR and WBHP, leaving out those "
                          "that are zero for every well."),
    ] = None,
    wells: WellPatterns = None,
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    report_steps_only: Annotated[bool, Field(description="Only plot values at report steps.")] = False,
    x_axis_dates: Annotated[bool, Field(description="Use calendar dates on the x axis instead of days.")] = False,
    log_scale: Annotated[bool, Field(description="Logarithmic y axes.")] = False,
    output_file: Annotated[
        str | None, Field(description="PNG path; default <output dir>/<CASE>_wells_<VECTORS>.png.")] = None,
    title: PlotTitle = None,
    include_image: IncludeImage = True,
) -> CallToolResult:
    """Plot well curves as a PNG: one panel per summary vector, one line per well.

    Compares wells with each other (rates, bottom hole pressure, water cut, ...): every well
    keeps its colour in all panels. Use plot_summary instead for arbitrary summary keys.
    Returns the image, its file path, the units and the last value of every curve.
    """
    args = _drop_none(vectors=vectors, wells=wells, run_id=run_id, case_path=case_path, deck_path=deck_path,
                      output_dir=output_dir, report_steps_only=report_steps_only, x_axis_dates=x_axis_dates,
                      log_scale=log_scale, output_file=output_file, title=title)
    return await _plot("plot_well_curves", plots.tool_plot_well_curves, args, include_image)


@mcp.tool()
async def plot_well_placement(
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    report_step: ReportStep = None,
    wells: WellPatterns = None,
    array: Annotated[
        str | None,
        Field(description="Cell array to colour the map with, e.g. PERMX, PORO, SOIL, PRESSURE "
                          "(default: none, a plain outline of the grid)."),
    ] = None,
    layer: Annotated[
        int | None,
        Field(description="1-based layer K whose cells make up the map (default: the topmost active cell "
                          "of each column)."),
    ] = None,
    colormap: Colormap = None,
    vmin: VMin = None,
    vmax: VMax = None,
    log_scale: LogScale = False,
    equal_aspect: Annotated[
        bool | None, Field(description="True 1:1 geometry (default: yes for a map, no for a section).")] = None,
    show_grid: Annotated[bool, Field(description="Draw cell outlines.")] = True,
    show_labels: Annotated[bool, Field(description="Write the well names.")] = True,
    output_file: Annotated[
        str | None, Field(description="PNG path; default <output dir>/<CASE>_wells_<STEP>[_<ARRAY>].png.")] = None,
    title: PlotTitle = None,
    include_image: IncludeImage = True,
) -> CallToolResult:
    """Plot where the wells are, as a PNG map of the grid seen from above.

    Every well with connections at the report step (default: the last) is drawn at its well
    head, with its path through the connected cells (so deviated and horizontal wells show),
    its name, its type (producer, water / gas / oil injector) and whether it is open or shut.
    The map can be coloured with a cell array. For a 2D cross-section model (NY or NX equal
    to 1) the section is drawn instead, with the wells coming down from the top. Returns the
    image, its file path and the type, status, head cell and position of every well.
    """
    args = _drop_none(run_id=run_id, case_path=case_path, deck_path=deck_path, output_dir=output_dir,
                      report_step=report_step, wells=wells, array=array, layer=layer, colormap=colormap,
                      vmin=vmin, vmax=vmax, log_scale=log_scale, equal_aspect=equal_aspect, show_grid=show_grid,
                      show_labels=show_labels, output_file=output_file, title=title)
    return await _plot("plot_well_placement", plots.tool_plot_well_placement, args, include_image)


@mcp.tool()
async def plot_cell_slices(
    array: Annotated[str, Field(description="Cell array to plot, e.g. PRESSURE, SWAT, SGAS, SOIL, PORO, PERMX.")],
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    slice_axis: SliceAxis = None,
    slice_indices: Annotated[
        list[int] | None,
        Field(description="1-based indices of the slices along slice_axis. Default: up to six spread over "
                          "the axis, or one slice when several report steps are given."),
    ] = None,
    report_step: ReportStep = None,
    report_steps: Annotated[
        list[int] | str | None,
        Field(description="Several report steps (list) or \"all\", to follow a slice through time."),
    ] = None,
    colormap: Colormap = None,
    vmin: VMin = None,
    vmax: VMax = None,
    log_scale: LogScale = False,
    equal_aspect: Annotated[bool, Field(description="Use true 1:1 geometry instead of stretched axes.")] = False,
    show_grid: Annotated[bool, Field(description="Draw cell outlines.")] = True,
    show_wells: Annotated[bool, Field(description="Mark well connections that lie in each slice.")] = True,
    columns: Annotated[int | None, Field(description="Number of panels per row.", ge=1)] = None,
    output_file: Annotated[
        str | None, Field(description="PNG path; default <output dir>/<CASE>_<ARRAY>_slices_<...>.png.")] = None,
    title: PlotTitle = None,
    include_image: IncludeImage = True,
) -> CallToolResult:
    """Plot several slices of a cell property in one PNG, all on the same colour scale.

    Give slice_indices to compare layers or cross-sections at one report step, report_steps
    to follow one slice through time (a flood front, a gas cap), or both for a grid of panels
    with one row per report step and one column per slice (at most 24 panels). slice_axis is
    'k' (maps of layers), 'j' (x-z sections) or 'i' (y-z sections), as in plot_cell_property.
    Returns the image, its file path, and the value and colour ranges.
    """
    args = _drop_none(array=array, run_id=run_id, case_path=case_path, deck_path=deck_path,
                      output_dir=output_dir, slice_axis=slice_axis, slice_indices=slice_indices,
                      report_step=report_step, report_steps=report_steps, colormap=colormap, vmin=vmin,
                      vmax=vmax, log_scale=log_scale, equal_aspect=equal_aspect, show_grid=show_grid,
                      show_wells=show_wells, columns=columns, output_file=output_file, title=title)
    return await _plot("plot_cell_slices", plots.tool_plot_cell_slices, args, include_image)


@mcp.tool()
async def plot_grid_3d(
    array: Annotated[str, Field(description="Cell array to colour the cells with, e.g. PRESSURE, SOIL, PERMX.")],
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    report_step: ReportStep = None,
    box: Annotated[
        list[int] | None,
        Field(description="Only the cells in the box [i1, i2, j1, j2, k1, k2], 1-based and inclusive: cuts "
                          "the model open."),
    ] = None,
    min_value: Annotated[
        float | None, Field(description="Cutoff: only cells whose value is at least this.")] = None,
    max_value: Annotated[
        float | None, Field(description="Cutoff: only cells whose value is at most this.")] = None,
    filter_array: Annotated[
        str | None,
        Field(description="Apply min_value / max_value to this cell array instead of to the plotted one, "
                          "e.g. plot PRESSURE where SGAS >= 0.1."),
    ] = None,
    colormap: Colormap = None,
    vmin: VMin = None,
    vmax: VMax = None,
    log_scale: LogScale = False,
    elevation: Annotated[float, Field(description="Camera angle above the horizontal, in degrees.")] = 25.0,
    azimuth: Annotated[float, Field(description="Camera rotation about the vertical axis, in degrees.")] = -60.0,
    z_exaggeration: Annotated[
        float | None,
        Field(description="Vertical stretch (default: chosen so that the model is about a third as high "
                          "as it is wide; 1 = true scale).", gt=0),
    ] = None,
    show_grid: Annotated[bool, Field(description="Draw cell outlines.")] = True,
    show_wells: Annotated[bool, Field(description="Draw the wells and their names.")] = True,
    wells: WellPatterns = None,
    output_file: Annotated[
        str | None, Field(description="PNG path; default <output dir>/<CASE>_<ARRAY>_<STEP>_3D.png.")] = None,
    title: PlotTitle = None,
    include_image: IncludeImage = True,
) -> CallToolResult:
    """Plot a 3D view of the grid, coloured by a cell property, as a PNG.

    Shows the outer faces of the selected cells with their real corner-point geometry. Without
    a selection that is the whole model; box cuts it open by index ranges, and min_value /
    max_value keep only the cells in a value range (of filter_array when given), e.g. the gas
    cap (SGAS >= 0.1) or the high-permeability bodies. Turn the view with elevation and
    azimuth. Depth increases downwards and is stretched by z_exaggeration. Wells are drawn on
    top of the cells. Returns the image, its file path, the number of cells shown and the view.
    """
    args = _drop_none(array=array, run_id=run_id, case_path=case_path, deck_path=deck_path,
                      output_dir=output_dir, report_step=report_step, box=box, min_value=min_value,
                      max_value=max_value, filter_array=filter_array, colormap=colormap, vmin=vmin, vmax=vmax,
                      log_scale=log_scale, elevation=elevation, azimuth=azimuth, z_exaggeration=z_exaggeration,
                      show_grid=show_grid, show_wells=show_wells, wells=wells, output_file=output_file,
                      title=title)
    return await _plot("plot_grid_3d", plots.tool_plot_grid_3d, args, include_image)


# ---------------------------------------------------------------------------
# Jobs on a queueing system or as local processes (see clusters/)
# ---------------------------------------------------------------------------

JobCores = Annotated[int, Field(description="Number of CPU cores (MPI processes) for the job; all on one node, "
                                            "so at most cores_per_node of the queue (see list_queues).", ge=1)]
JobQueue = Annotated[str | None, Field(description="Queue / partition name from list_queues (default: the "
                                                   "configured default queue).")]
WallTime = Annotated[int | None, Field(description="Wall time limit in minutes (default: the queue's default).", ge=1)]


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
    deck_path: Annotated[str, Field(description="Path to the .DATA deck as seen from this machine; it is "
                                                "translated to the cluster's path with the configured path map.")],
    cores: JobCores,
    output_dir: Annotated[
        str | None,
        Field(description="Output directory (path as seen from this machine, or a path on the cluster). "
                          "Default: a fresh directory under the configured work_dir."),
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
    args = _drop_none(deck_path=deck_path, cores=cores, output_dir=output_dir, queue=queue,
                      extra_args=extra_args, wall_time_minutes=wall_time_minutes)
    return await _invoke("submit_job", job_tools.tool_submit_job, args)


@mcp.tool()
async def submit_ensemble(
    deck_paths: Annotated[list[str], Field(description="The .DATA decks of the ensemble members, one job each.")],
    cores: Annotated[int, Field(description="Number of CPU cores (MPI processes) per member; one node per member.",
                                ge=1)],
    output_dir: Annotated[
        str | None,
        Field(description="Base output directory; each member writes to <output_dir>/<CASE>. "
                          "Default: a fresh directory per member under the configured work_dir."),
    ] = None,
    queue: JobQueue = None,
    extra_args: ExtraArgs = None,
    wall_time_minutes: WallTime = None,
) -> dict[str, Any]:
    """Submit an ensemble: one job per deck, all with the same cores, queue and flow options.

    Returns an ensemble_id, the job_ids and the configuration of every submitted member.
    Members that could not be submitted are listed under failures with the full error; the
    others are still submitted. job_status accepts the ensemble_id as well as single job ids.
    """
    args = _drop_none(deck_paths=deck_paths, cores=cores, output_dir=output_dir, queue=queue,
                      extra_args=extra_args, wall_time_minutes=wall_time_minutes)
    return await _invoke("submit_ensemble", job_tools.tool_submit_ensemble, args)


@mcp.tool()
async def job_status(
    job_id: Annotated[str, Field(description="Job id from submit_job, or ensemble_id from submit_ensemble.")],
    timeout_seconds: Annotated[
        float,
        Field(description="Wait up to this many seconds for the job (or all ensemble members) to finish "
                          "before answering. 0 = answer immediately.", ge=0),
    ] = 0,
    poll_interval_seconds: Annotated[
        float, Field(description="How often the scheduler is asked while waiting.", gt=0)] = 5,
) -> dict[str, Any]:
    """Report the state of a submitted job: pending, running, completed, failed, cancelled or unknown.

    Includes the scheduler's own state and reason, the exit code, and for jobs that did not end
    well the job log. If job_id is not a job submitted through this server, found=false is
    returned together with the list of jobs from this server that are still pending or running.
    With timeout_seconds > 0 the call waits for the job to finish (timed_out=true if it did
    not). Clients that support MCP tasks can run a waiting call as a task and poll it.
    """
    args = _drop_none(job_id=job_id, timeout_seconds=timeout_seconds, poll_interval_seconds=poll_interval_seconds)
    return await _invoke("job_status", job_tools.tool_job_status, args)


@mcp.tool()
async def cancel_job(
    job_id: Annotated[str, Field(description="Job id from submit_job, or ensemble_id from submit_ensemble "
                                             "(cancels every member that has not ended).")],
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
    job_id: Annotated[str, Field(description="Job id from submit_job or submit_ensemble.")],
) -> dict[str, Any]:
    """List the files in the output directory of a submitted job, with sizes and modification times.

    Paths are given as they are on the cluster and, where the path map covers them, as they
    appear on this machine (local_path), ready for output_inventory / extract_* / plot_*.
    """
    return await _invoke("list_job_output_files", job_tools.tool_list_job_output_files, {"job_id": job_id})


@mcp.tool()
async def flow_options(
    where: Annotated[
        str | None,
        Field(description="'local' = the flow executable on this machine, 'cluster' = the flow executable "
                          "used by submit_job (they can be different versions). Default: 'local', or "
                          "'cluster' when local runs are disabled.")] = None,
    pattern: Annotated[
        str | None,
        Field(description="Only options whose name or description contains this text (case-insensitive), "
                          "e.g. 'tolerance' or 'threads'. Without it all options (about 300) are returned."),
    ] = None,
) -> dict[str, Any]:
    """List the command line options the flow executable supports, from `flow --help-all`.

    Each option has its name (as used in extra_args: "--name=value"), value type, default and
    description.
    """
    args = _drop_none(where=where, pattern=pattern)
    return await _invoke("flow_options", job_tools.tool_flow_options, args)


OUTPUT_TOOLS = ("output_inventory", "extract_summary", "extract_cell_data", "plot_cell_property", "plot_summary",
                "plot_well_curves", "plot_well_placement", "plot_cell_slices", "plot_grid_3d")


def withdraw_output_tools() -> str:
    """The output tools read the result files with the package output_reader names (opm or
    resdata, see readers.py), and compute and plot with numpy and matplotlib. All are optional;
    without them, or with output_reader "none", the tools are not offered at all, instead of
    failing on every call. Returns the sentence to add to the instructions ("" when the tools
    are there)."""
    name = settings.output_reader()
    try:
        results.require_packages()
    except ToolError as exc:
        for tool in OUTPUT_TOOLS:
            mcp.remove_tool(tool)
        logger.warning("output tools %s removed: %s", list(OUTPUT_TOOLS), exc)
        print(f"[opm-flow-mcp] output tools not available: {exc}", file=sys.stderr, flush=True)
        if name not in readers.PACKAGES:
            return (" THE OUTPUT TOOLS ARE NOT AVAILABLE in this installation (" + ", ".join(OUTPUT_TOOLS)
                    + f"): the configuration file switches them off (\"output_reader\": \"{name}\"). "
                    "Simulations can still be validated, run and monitored.")
        return (" THE OUTPUT TOOLS ARE NOT AVAILABLE in this installation (" + ", ".join(OUTPUT_TOOLS)
                + f"): they need {readers.PACKAGES[name]}, which reads the result files, with numpy "
                "and matplotlib, and these are not all installed in the server's Python environment. "
                "Simulations can still be validated, run and monitored.")
    logger.info("output tools read the result files with %s", name)
    return ""


def apply_config() -> None:
    """Shape the server to the installation and the configuration before it starts answering:
    tell the model where simulations can run, and withdraw the tools that cannot work or that
    the configuration switches off."""
    instructions = INSTRUCTIONS + withdraw_output_tools()
    try:
        config = settings.config()
    except ConfigError as exc:
        # Keep the other tools; those that need the configuration report this error in full.
        logger.error("configuration problem: %s", exc)
        print(f"[opm-flow-mcp] configuration problem: {exc}", file=sys.stderr, flush=True)
        mcp._lowlevel_server.instructions = (
            instructions + f" WARNING: the server's configuration file is broken, so running simulations "
            f"will fail until the user fixes it: {exc}")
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
    parser = argparse.ArgumentParser(prog="opm-flow-mcp", description="MCP server (stdio) for "
                                     "OPM Flow. Everything else is set through environment "
                                     "variables, see docs/configuration.md.")
    parser.add_argument("--config", help="configuration file (JSON, see config.example.json); "
                        "wins over OPM_MCP_CONFIG")
    saved, sys.stdout = sys.stdout, sys.stderr  # stdout is the MCP channel
    try:
        args = parser.parse_args(argv)
    finally:
        sys.stdout = saved
    if args.config and args.config.strip():
        os.environ["OPM_MCP_CONFIG"] = str(Path(args.config.strip()).expanduser().resolve())


def main() -> None:
    parse_arguments()
    log_file = setup_logging()
    apply_config()
    logger.info("starting opm-flow-mcp %s (pid %d); flow=%s opmi=%s workdir=%s",
                SERVER_VERSION, os.getpid(), settings.flow_binary(),
                settings.opmi_binary(), settings.work_root())
    print(f"[opm-flow-mcp] logging to {log_file}", file=sys.stderr, flush=True)
    try:
        mcp.run("stdio")
    finally:
        logger.info("shutting down (pid %d)", os.getpid())


if __name__ == "__main__":
    main()
