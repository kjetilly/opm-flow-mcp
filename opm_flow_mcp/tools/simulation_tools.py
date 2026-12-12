"""Tool implementations for simulations run directly on this machine (run_deck and friends)."""

from __future__ import annotations

import subprocess
import time
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .. import settings
from ..simulation import (
    RUNS,
    DeckValidator,
    Run,
    check_flow,
    extra_flow_args,
    locate_run,
    make_output_dir,
    resolve_deck,
    status_from,
)
from ..simulation.dbg_parser import parse_dbg


def tool_validate_deck(arguments: dict[str, Any]) -> dict[str, Any]:
    return DeckValidator()(
        arguments.get("deck_path", ""), float(arguments.get("timeout_seconds", 600))
    )


def tool_run_deck(arguments: dict[str, Any]) -> dict[str, Any]:
    if (
        not settings.config().local.enabled
    ):  # the tool is not even registered then; this guards direct calls
        raise ToolError(
            "Runs on this machine are disabled in the configuration (local.enabled is false). "
            "Use submit_job to run on the cluster."
        )
    flow = check_flow()
    deck = resolve_deck(arguments.get("deck_path", ""))
    out = make_output_dir(deck, arguments.get("output_dir"), "run")
    cmd = [
        str(flow),
        f"--output-dir={out}",
        *extra_flow_args(arguments.get("extra_args")),
        str(deck),
    ]
    run = Run(deck, out, cmd)
    RUNS[run.id] = run

    if arguments.get("wait", False):
        timeout = float(arguments.get("timeout_seconds", 3600))
        try:
            run.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            result = run.describe()
            result["note"] = (
                f"Still running after {timeout} s; poll simulation_status with run_id."
            )
            return result
        while run.ended is None:  # let the reaper close the log file
            time.sleep(0.01)
        result = run.describe()
        result["status"] = status_from(run, run.dbg_path)
        return result

    result = run.describe()
    result["note"] = (
        "Simulation started in background. Use simulation_status / simulation_result with this run_id."
    )
    return result


def tool_cancel_run(arguments: dict[str, Any]) -> dict[str, Any]:
    run_id = arguments.get("run_id")
    run = RUNS.get(run_id) if run_id else None
    if run is None:
        raise ToolError(
            f"Unknown run_id {run_id!r}. Known runs: {sorted(RUNS) or 'none'}. Runs started before "
            "the server last restarted cannot be cancelled with this tool."
        )
    cancelled = run.cancel()
    while run.ended is None:  # let the reaper close the log file
        time.sleep(0.01)
    result = run.describe()
    if cancelled:
        result["note"] = (
            "flow was stopped. Results written before it stopped stay in output_dir."
        )
    else:
        result["note"] = (
            f"Nothing to cancel: flow had already exited with return code {run.returncode}."
        )
    result["status"] = status_from(run, run.dbg_path)
    return result


def tool_simulation_status(arguments: dict[str, Any]) -> dict[str, Any]:
    run, dbg = locate_run(arguments)
    return status_from(run, dbg)


def tool_simulation_result(arguments: dict[str, Any]) -> dict[str, Any]:
    run, dbg = locate_run(arguments)
    if not dbg.is_file():
        raise ToolError(f"DBG file not found: {dbg}")
    info = parse_dbg(dbg)
    status = status_from(run, dbg)
    result: dict[str, Any] = {
        "state": status["state"],
        "complete": info["finished"],
        "dbg_file": str(dbg),
        "flow_version": info["flow_version"],
        "simulated_days": status["current_day"],
        "total_days": status["total_days"],
        "final_report_step": info["report_step"],
        "performance": info["end_statistics"],
        "message_counts": info["message_counts"],
        "final_well_report": info["last_well_report"],
    }
    if not info["finished"]:
        result["note"] = (
            "Simulation has not finished (no 'End of simulation' marker); "
            "results reflect the last report written so far."
        )
        if "errors" in status:
            result["errors"] = status["errors"]
    if run is not None:
        result["process"] = run.describe()
    return result
