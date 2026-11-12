"""
Standard-IO MCP (Model Context Protocol) server for OPM Flow, built on the official
`mcp` Python SDK (MCPServer). Run with `uv run opm-flow-mcp`.

Tools:
  validate_deck      - run `opmi` (opm-common) on a deck and report errors
  run_deck           - launch `flow` on a deck (in the background by default)
  simulation_status  - parse the .DBG file to report the current progress of a simulation
  simulation_result  - parse the .DBG file to extract the final results of a simulation
  output_inventory   - list the grid, INIT/restart arrays, report steps and summary keys
  extract_summary    - summary time series (FOPR, WBHP:PROD, ...) inline or as CSV/JSON/NPZ
  extract_cell_data  - per-cell values (PRESSURE, SWAT, PORO, ...) for cells/box/slice
  plot_cell_property - PNG map of a cell property on a 2D model or a 2D slice of a 3D model
  plot_summary       - PNG line plot of summary vectors

The output-file tools (opm_results.py) read EGRID/INIT/UNRST/SMSPEC with the opm-common
Python bindings built in ../build/opm-common/python (-DOPM_ENABLE_PYTHON=ON).

Every tool call is logged (arguments, outcome, duration) with the standard logging
module to a rotating log file, together with flow/opmi process starts and exits.
stdout is reserved for protocol messages.

Configuration (environment variables):
  OPM_FLOW_BINARY   path to the flow executable
                    (default: ../build/opm-simulators/bin/flow relative to this file)
  OPM_OPMI_BINARY   path to the opmi executable used by validate_deck
                    (default: ../build/opm-common/bin/opmi relative to this file)
  OPM_MCP_WORKDIR   directory in which per-run output directories are created when
                    no output_dir is given (default: system temp dir)
  OPM_MCP_LOG_FILE  log file path (default: logs/opm_flow_mcp.log next to this file)
  OPM_MCP_LOG_LEVEL log level, e.g. DEBUG to also log full tool results (default: INFO)
  OPM_PYTHON_PATH   directories holding the opm Python package (os.pathsep separated;
                    default: ../build/opm-common/python relative to this file)
"""

from __future__ import annotations

import base64
import json
import logging
import logging.handlers
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Annotated, Any

import anyio.to_thread
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, ImageContent, TextContent
from pydantic import Field

import opm_results

SERVER_VERSION = "0.3.0"

HERE = Path(__file__).resolve().parent
DEFAULT_FLOW = HERE.parent / "build" / "opm-simulators" / "bin" / "flow"
DEFAULT_OPMI = HERE.parent / "build" / "opm-common" / "bin" / "opmi"


DEFAULT_LOG_FILE = HERE / "logs" / "opm_flow_mcp.log"
LOG_FORMAT = "%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s"

logger = logging.getLogger("opm_flow_mcp")


def setup_logging() -> Path:
    """Attach a rotating file handler to this server's logger and the MCP SDK's logger.

    Controlled by OPM_MCP_LOG_FILE (path) and OPM_MCP_LOG_LEVEL (DEBUG/INFO/...).
    Never logs to stdout, which carries the MCP protocol.
    """
    log_file = Path(os.environ.get("OPM_MCP_LOG_FILE", str(DEFAULT_LOG_FILE))).expanduser().resolve()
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


def flow_binary() -> Path:
    return Path(os.environ.get("OPM_FLOW_BINARY", str(DEFAULT_FLOW))).expanduser().resolve()


def work_root() -> Path:
    root = os.environ.get("OPM_MCP_WORKDIR")
    path = Path(root).expanduser() if root else Path(tempfile.gettempdir()) / "opm_flow_mcp"
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------------------
# Log parsing
# ---------------------------------------------------------------------------

RE_REPORT_STEP = re.compile(
    r"^Report step\s+(\d+)/(\d+) at day ([\d.eE+-]+)/([\d.eE+-]+), date = (\S+)"
)
RE_TIME_STEP = re.compile(
    r"^Starting time step (\d+), stepsize ([\d.eE+-]+) days, at day ([\d.eE+-]+)/([\d.eE+-]+), date = (\S+)"
)
RE_SIM_STEP = re.compile(r"^-+\s+Simulation step number (\d+)\s+-+")
RE_WELL_REPORT = re.compile(r"^\s*WELLS\s+AT\s+([\d.eE+-]+)\s+DAYS")
RE_REPORT_DATE = re.compile(r"^\s*REPORT\s+(\d+)\s+(\d+ \w+ \d+)")
RE_TABLE_TITLE = re.compile(r"^=+\s+([A-Z/ ]+?)\s+=+$")
RE_STEP_TIME = re.compile(r"^Time step took ([\d.eE+-]+) seconds; total solver time ([\d.eE+-]+) seconds")
RE_SUMMARY_LINE = re.compile(r"^([A-Za-z][A-Za-z /]*?):\s+([\d.eE+-]+)(?:\s*s)?(?:\s*\(Wasted:\s*([\d.eE+-]+)(?:\s*s)?;\s*([\d.eE+-]+)%\))?\s*$")
RE_ERROR_COUNT = re.compile(r"^(Warnings|Info|Errors|Bugs|Debug|Problems)\s+(\d+)\s*$")
RE_FLOW_VERSION = re.compile(r"Flow\s+[Vv]ersion\s*=?\s*(\S+)|This is flow (\S+)")


def _num(text: str) -> float | int | str:
    text = text.strip()
    if text == "":
        return text
    try:
        value = float(text)
    except ValueError:
        return text
    return int(value) if re.fullmatch(r"[+-]?\d+", text) else value


def read_lines(path: Path) -> list[str]:
    with open(path, "r", errors="replace") as fh:
        return fh.read().splitlines()


def parse_messages(lines: list[str], kinds: tuple[str, ...] = ("Error", "Warning", "Problem", "Bug")) -> dict[str, list[str]]:
    """Collect 'Error: ...' style messages (PRT / stdout format). A message continues
    until the next blank line."""
    out: dict[str, list[str]] = {k.lower() + "s": [] for k in kinds}
    current_kind: str | None = None
    current: list[str] = []

    def flush() -> None:
        nonlocal current_kind, current
        if current_kind is not None:
            out[current_kind.lower() + "s"].append("\n".join(current).strip())
        current_kind, current = None, []

    for line in lines:
        m = re.match(r"^(%s):\s?(.*)$" % "|".join(kinds), line)
        if m:
            flush()
            current_kind, current = m.group(1), [m.group(2)]
        elif current_kind is not None:
            if line.strip() == "":
                flush()
            else:
                current.append(line)
    flush()
    return out


def parse_error_summary(lines: list[str]) -> dict[str, int] | None:
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("Error summary:"):
            counts: dict[str, int] = {}
            for line in lines[i + 1 : i + 10]:
                m = RE_ERROR_COUNT.match(line)
                if m:
                    counts[m.group(1).lower()] = int(m.group(2))
            return counts
    return None


def _split_row(line: str) -> list[str]:
    # Rows look like ':FIELD   :     :  5558.1:  ...:' ; header rows start with ' :'.
    parts = line.strip().split(":")
    if parts and parts[0] == "":
        parts = parts[1:]
    if parts and parts[-1].strip() == "":
        parts = parts[:-1]
    return [p.strip() for p in parts]


def parse_table(lines: list[str], start: int) -> tuple[dict[str, Any], int]:
    """Parse a well report table whose title line is at `start`.
    Returns (table, index_after_table)."""
    title = RE_TABLE_TITLE.match(lines[start]).group(1).strip()  # type: ignore[union-attr]
    i = start + 1
    header_rows: list[list[str]] = []
    # Header rows are prefixed by ' :' (newer flow) or ':' (older flow) and end at a '=' rule.
    while i < len(lines) and lines[i].lstrip().startswith(":"):
        header_rows.append(_split_row(lines[i]))
        i += 1
    if i < len(lines) and lines[i].startswith("="):
        i += 1
    ncols = max((len(r) for r in header_rows), default=0)
    columns: list[str] = []
    units: list[str] = []
    for c in range(ncols):
        cells = [r[c] for r in header_rows if c < len(r) and r[c]]
        # Last header row holds units when there are 3 rows.
        if len(header_rows) >= 3 and c < len(header_rows[-1]) and header_rows[-1][c]:
            units.append(header_rows[-1][c])
            cells = cells[:-1]
        else:
            units.append("")
        columns.append(" ".join(cells) if cells else f"col{c}")
    rows: list[dict[str, Any]] = []
    while i < len(lines) and lines[i].startswith(":") and not lines[i].startswith(":-"):
        cells = _split_row(lines[i])
        row = {}
        for c, value in enumerate(cells):
            key = columns[c] if c < len(columns) else f"col{c}"
            if key in ("WELL NAME", "LOCATION (I,J,K)") or c < 2:
                row[key] = value
            else:
                row[key] = _num(value)
        rows.append(row)
        i += 1
    if i < len(lines) and lines[i].lstrip().startswith(":-"):
        i += 1
    return {
        "title": title,
        "columns": [{"name": n, "unit": u} for n, u in zip(columns, units)],
        "rows": rows,
    }, i


def parse_dbg(path: Path) -> dict[str, Any]:
    """Single pass over a .DBG file extracting progress, reports and final statistics."""
    lines = read_lines(path)
    info: dict[str, Any] = {
        "dbg_file": str(path),
        "flow_version": None,
        "main_loop_started": False,
        "finished": False,
        "dry_run": False,
        "report_step": None,
        "time_step": None,
        "last_step_wall_time_s": None,
        "total_solver_time_s": None,
        "last_well_report": None,
        "end_statistics": None,
        "message_counts": parse_error_summary(lines),
        "last_lines": lines[-15:],
    }
    current_report: dict[str, Any] | None = None
    end_index: int | None = None
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if info["flow_version"] is None:
            m = RE_FLOW_VERSION.search(line)
            if m:
                info["flow_version"] = m.group(1) or m.group(2)
        if line.startswith("================ Starting main simulation loop"):
            info["main_loop_started"] = True
        elif "Simulation turned off" in line:
            info["dry_run"] = True
        elif line.startswith("================    End of simulation"):
            info["finished"] = True
            end_index = i
        else:
            m = RE_REPORT_STEP.match(line)
            if m:
                info["report_step"] = {
                    "step": int(m.group(1)),
                    "num_steps": int(m.group(2)),
                    "day": float(m.group(3)),
                    "total_days": float(m.group(4)),
                    "date": m.group(5),
                }
            m = RE_TIME_STEP.match(line)
            if m:
                info["time_step"] = {
                    "step_in_report": int(m.group(1)),
                    "stepsize_days": float(m.group(2)),
                    "day": float(m.group(3)),
                    "report_end_day": float(m.group(4)),
                    "date": m.group(5),
                }
            m = RE_STEP_TIME.match(line)
            if m:
                info["last_step_wall_time_s"] = float(m.group(1))
                info["total_solver_time_s"] = float(m.group(2))
            m = RE_WELL_REPORT.match(line)
            if m:
                current_report = {"day": _num(m.group(1)), "report_step": None, "date": None, "tables": {}}
                if i + 1 < n:
                    m2 = RE_REPORT_DATE.match(lines[i + 1])
                    if m2:
                        current_report["report_step"] = int(m2.group(1))
                        current_report["date"] = m2.group(2)
                info["last_well_report"] = current_report
            elif current_report is not None and RE_TABLE_TITLE.match(line) and i + 1 < n and lines[i + 1].lstrip().startswith(":"):
                table, j = parse_table(lines, i)
                current_report["tables"][table["title"]] = table
                i = j
                continue
        i += 1

    if end_index is not None:
        stats: dict[str, Any] = {}
        for line in lines[end_index + 1 :]:
            if line.startswith("Error summary:"):
                break
            m = RE_SUMMARY_LINE.match(line.strip())
            if m:
                key = m.group(1).strip()
                entry: dict[str, Any] = {"value": _num(m.group(2))}
                if m.group(3) is not None:
                    entry["wasted"] = _num(m.group(3))
                    entry["wasted_percent"] = _num(m.group(4))
                stats[key] = entry if len(entry) > 1 else entry["value"]
        info["end_statistics"] = stats
    return info


# ---------------------------------------------------------------------------
# Run bookkeeping
# ---------------------------------------------------------------------------


class Run:
    def __init__(self, deck: Path, output_dir: Path, cmd: list[str]):
        self.id = uuid.uuid4().hex[:12]
        self.deck = deck
        self.output_dir = output_dir
        self.cmd = cmd
        self.stdout_path = output_dir / f"{deck.stem}.flow_stdout.log"
        self.dbg_path = output_dir / f"{deck.stem}.DBG"
        self.prt_path = output_dir / f"{deck.stem}.PRT"
        self.started = time.time()
        self.ended: float | None = None
        self._fh = open(self.stdout_path, "w")
        self.proc = subprocess.Popen(
            cmd,
            stdout=self._fh,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            cwd=str(deck.parent),
            start_new_session=True,
        )
        logger.info("run %s: started flow pid=%d deck=%s output_dir=%s cmd=%s",
                    self.id, self.proc.pid, deck, output_dir, " ".join(cmd))
        threading.Thread(target=self._reap, name=f"reap-{self.id}", daemon=True).start()

    def _reap(self) -> None:
        rc = self.proc.wait()
        self.ended = time.time()
        self._fh.close()
        log_fn = logger.info if rc == 0 else logger.warning
        log_fn("run %s: flow exited rc=%d after %.2f s (stdout log: %s)",
               self.id, rc, self.ended - self.started, self.stdout_path)

    @property
    def returncode(self) -> int | None:
        return self.proc.poll()

    def describe(self) -> dict[str, Any]:
        rc = self.returncode
        return {
            "run_id": self.id,
            "deck": str(self.deck),
            "output_dir": str(self.output_dir),
            "dbg_file": str(self.dbg_path),
            "stdout_log": str(self.stdout_path),
            "command": self.cmd,
            "pid": self.proc.pid,
            "process_state": "running" if rc is None else "exited",
            "return_code": rc,
            "wall_time_s": round((self.ended or time.time()) - self.started, 3),
        }


RUNS: dict[str, Run] = {}


def resolve_deck(deck_path: str) -> Path:
    if not deck_path:
        raise ToolError("deck_path is required")
    deck = Path(deck_path).expanduser()
    if not deck.is_absolute():
        deck = (Path.cwd() / deck)
    deck = deck.resolve()
    if not deck.is_file():
        raise ToolError(f"Deck file not found: {deck}")
    return deck


def make_output_dir(deck: Path, output_dir: str | None, tag: str) -> Path:
    if output_dir:
        out = Path(output_dir).expanduser().resolve()
    else:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out = work_root() / f"{deck.stem}_{tag}_{stamp}_{uuid.uuid4().hex[:6]}"
    out.mkdir(parents=True, exist_ok=True)
    return out


def check_flow() -> Path:
    flow = flow_binary()
    if not flow.is_file() or not os.access(flow, os.X_OK):
        raise ToolError(f"flow executable not found or not executable: {flow} (set OPM_FLOW_BINARY)")
    return flow


def extra_flow_args(args: Any) -> list[str]:
    if args is None:
        return []
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ToolError("extra_args must be a list of strings, e.g. [\"--threads-per-process=2\"]")
    for a in args:
        if not a.startswith("--"):
            raise ToolError(f"extra_args entries must be flow options starting with '--': {a!r}")
        if a.startswith("--output-dir"):
            raise ToolError("Use the output_dir argument instead of --output-dir in extra_args")
    return list(args)


def locate_run(arguments: dict[str, Any]) -> tuple[Run | None, Path]:
    """Find the DBG file from run_id, dbg_path, or deck_path (+ optional output_dir)."""
    run_id = arguments.get("run_id")
    if run_id:
        run = RUNS.get(run_id)
        if run is None:
            raise ToolError(f"Unknown run_id {run_id!r}. Known runs: {sorted(RUNS) or 'none'}")
        return run, run.dbg_path
    dbg = arguments.get("dbg_path")
    if dbg:
        return None, Path(dbg).expanduser().resolve()
    deck_path = arguments.get("deck_path")
    if deck_path:
        deck = Path(deck_path).expanduser().resolve()
        out = Path(arguments["output_dir"]).expanduser().resolve() if arguments.get("output_dir") else deck.parent
        return None, out / f"{deck.stem}.DBG"
    raise ToolError("Provide one of run_id, dbg_path, or deck_path (optionally with output_dir)")


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


# Stages opmi reports on stdout, in order (see opm-common/examples/opmi.cpp).
OPMI_STAGES = [
    ("Loading deck:", "parse_deck"),
    ("parse complete - creating EclipseState", "eclipse_state"),
    ("creating Schedule", "schedule"),
    ("creating SummaryConfig", "summary_config"),
    ("complete.", "complete"),
]
# Strip stage markers, which share lines with log output (e.g. "Loading deck: X .....     0 Reading RUNSPEC").
RE_OPMI_MARKERS = re.compile(
    r"Loading deck: .*? \.+ |parse complete - creating EclipseState \.+ |creating Schedule \.+ |"
    r"creating SummaryConfig \.+ |complete\.$"
)
RE_OPMI_TIME = re.compile(r"^\s+(deck|state|schedule|summary)\.+:\s+([\d.eE+-]+) seconds")
# Progress chatter from the parser / schedule builder that is not a diagnostic.
RE_OPMI_NOISE = re.compile(
    r"^\s*(\d+\s+Reading \S+|Initializing report step|Complete report step|Processing grid|"
    r"Total number of active cells|Time:|(deck|state|schedule|summary)\.+:)"
)


def opmi_binary() -> Path:
    opmi = Path(os.environ.get("OPM_OPMI_BINARY", str(DEFAULT_OPMI))).expanduser().resolve()
    if not opmi.is_file() or not os.access(opmi, os.X_OK):
        raise ToolError(f"opmi executable not found or not executable: {opmi} (set OPM_OPMI_BINARY)")
    return opmi


def tool_validate_deck(arguments: dict[str, Any]) -> dict[str, Any]:
    opmi = opmi_binary()
    deck = resolve_deck(arguments.get("deck_path", ""))
    timeout = float(arguments.get("timeout_seconds", 600))
    cmd = [str(opmi), str(deck)]
    logger.info("opmi: running %s", " ".join(cmd))
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
            cwd=str(deck.parent), timeout=timeout, text=True, errors="replace",
        )
    except subprocess.TimeoutExpired:
        logger.warning("opmi: timed out after %s s on %s", timeout, deck)
        raise ToolError(f"Validation timed out after {timeout} s")
    logger.info("opmi: exited rc=%d after %.2f s", proc.returncode, time.monotonic() - started)
    if proc.stderr.strip():
        logger.debug("opmi stderr: %s", proc.stderr.strip())

    stdout, stderr = proc.stdout, proc.stderr
    # opmi prints its stage markers on one line, interleaved with OpmLog output.
    stages = [name for marker, name in OPMI_STAGES if marker in stdout]
    last_stage = stages[-1] if stages else None

    errors: list[str] = []
    m = re.search(r"Opm input error thrown:\s*(.*)", stderr, re.S)
    if m:
        errors.append(m.group(1).strip())
    elif proc.returncode != 0:
        # Non-input exceptions (e.g. std::exception) abort opmi; report whatever it printed.
        errors.append(stderr.strip() or f"opmi exited with return code {proc.returncode}")

    timings: dict[str, float] = {}
    messages: list[str] = []
    for line in stdout.splitlines():
        t = RE_OPMI_TIME.match(line)
        if t:
            timings[t.group(1)] = float(t.group(2))
            continue
        line = RE_OPMI_MARKERS.sub("", line)
        if line.strip() and not RE_OPMI_NOISE.match(line):
            messages.append(line.strip())

    valid = proc.returncode == 0 and last_stage == "complete"
    result: dict[str, Any] = {
        "valid": valid,
        "deck": str(deck),
        "return_code": proc.returncode,
        "errors": errors,
        "log_messages": messages,
        "stages_completed": stages if valid else stages[:-1],
        "failed_stage": None if valid else last_stage,
        "timings_s": timings,
        "command": cmd,
    }
    return result


def tool_run_deck(arguments: dict[str, Any]) -> dict[str, Any]:
    flow = check_flow()
    deck = resolve_deck(arguments.get("deck_path", ""))
    out = make_output_dir(deck, arguments.get("output_dir"), "run")
    cmd = [str(flow), f"--output-dir={out}", *extra_flow_args(arguments.get("extra_args")), str(deck)]
    run = Run(deck, out, cmd)
    RUNS[run.id] = run

    if arguments.get("wait", False):
        timeout = float(arguments.get("timeout_seconds", 3600))
        try:
            run.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            result = run.describe()
            result["note"] = f"Still running after {timeout} s; poll simulation_status with run_id."
            return result
        while run.ended is None:  # let the reaper close the log file
            time.sleep(0.01)
        result = run.describe()
        result["status"] = status_from(run, run.dbg_path)
        return result

    result = run.describe()
    result["note"] = "Simulation started in background. Use simulation_status / simulation_result with this run_id."
    return result


def status_from(run: Run | None, dbg: Path) -> dict[str, Any]:
    rc = run.returncode if run else None
    running = run is not None and rc is None
    if not dbg.is_file():
        if running:
            return {"state": "starting", "dbg_file": str(dbg), "process": run.describe()}  # type: ignore[union-attr]
        raise ToolError(f"DBG file not found: {dbg}")

    info = parse_dbg(dbg)
    counts = info["message_counts"] or {}
    if info["finished"]:
        state = "completed"
    elif info["dry_run"] and counts:
        state = "dry_run_completed"
    elif running:
        state = "running" if info["main_loop_started"] else "initializing"
    elif run is not None and rc is not None:
        state = "failed" if rc != 0 else "exited"
    elif counts:
        # Error summary is written at shutdown; no "End of simulation" means it aborted.
        state = "failed"
    else:
        state = "running_or_interrupted"

    progress = None
    rs, ts = info["report_step"], info["time_step"]
    total = rs["total_days"] if rs else None
    day = rs["day"] if rs else None
    if ts and (day is None or ts["day"] >= day):
        day = ts["day"]
    if state == "completed" and total is not None:
        day = total
    if total:
        progress = round(100.0 * (day or 0.0) / total, 2)

    status: dict[str, Any] = {
        "state": state,
        "dbg_file": str(dbg),
        "flow_version": info["flow_version"],
        "current_day": day,
        "total_days": total,
        "progress_percent": progress,
        "report_step": rs,
        "time_step": ts,
        "last_step_wall_time_s": info["last_step_wall_time_s"],
        "total_solver_time_s": info["total_solver_time_s"],
        "message_counts": info["message_counts"],
    }
    if run is not None:
        status["process"] = run.describe()
    if state in ("failed", "exited", "running_or_interrupted"):
        prt = dbg.with_suffix(".PRT")
        src = read_lines(prt) if prt.is_file() else read_lines(dbg)
        status["errors"] = parse_messages(src)["errors"][-10:]
        status["last_lines"] = info["last_lines"]
    return status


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


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

mcp = MCPServer(
    name="opm-flow",
    version=SERVER_VERSION,
    instructions=(
        "Tools for validating and running OPM Flow reservoir simulations. Typical workflow: "
        "validate_deck -> run_deck -> poll simulation_status -> simulation_result. "
        "To work with the output files of a finished (or running) simulation: output_inventory "
        "lists what is available, extract_summary / extract_cell_data return the numbers "
        "(or write CSV/JSON/NPZ files), plot_cell_property and plot_summary make PNG plots. "
        "Point them at a run with run_id, case_path, or deck_path (+ output_dir)."
    ),
)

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
    keys = ("valid", "failed_stage", "run_id", "state", "progress_percent", "complete", "return_code",
            "num_points", "num_cells", "image_file", "output_file")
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
    validation failed and any log messages.
    """
    args = _drop_none(deck_path=deck_path, timeout_seconds=timeout_seconds)
    return await _invoke("validate_deck", tool_validate_deck, args)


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
    return await _invoke("run_deck", tool_run_deck, args)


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
    return await _invoke("simulation_status", tool_simulation_status, args)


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
    return await _invoke("simulation_result", tool_simulation_result, args)


# ---------------------------------------------------------------------------
# Output files: inventory, data extraction and plots (see opm_results.py)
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
    return await _invoke("output_inventory", _with_runs(opm_results.tool_output_inventory), args)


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
    max_inline_values: MaxInline = opm_results.DEFAULT_MAX_INLINE_VALUES,
) -> dict[str, Any]:
    """Extract summary time series (field/group/well/region vectors) from SMSPEC/UNSMRY.

    Returns time in days, ISO dates, units, values and per-key statistics (min/max/mean/
    first/last). With output_file, also writes a table with TIME, DATE and one column per
    key (.csv, .json or .npz) for use in other tools.
    """
    args = _drop_none(keys=keys, run_id=run_id, case_path=case_path, deck_path=deck_path,
                      output_dir=output_dir, report_steps_only=report_steps_only,
                      output_file=output_file, max_inline_values=max_inline_values)
    return await _invoke("extract_summary", _with_runs(opm_results.tool_extract_summary), args)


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
    max_inline_values: MaxInline = opm_results.DEFAULT_MAX_INLINE_VALUES,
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
    return await _invoke("extract_cell_data", _with_runs(opm_results.tool_extract_cell_data), args)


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
    result = await _invoke("plot_cell_property", _plot_impl(opm_results.tool_plot_cell_property), args)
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
    result = await _invoke("plot_summary", _plot_impl(opm_results.tool_plot_summary), args)
    png = result.pop("_png")
    return _image_result(result, png, include_image)


def main() -> None:
    log_file = setup_logging()
    logger.info("starting opm-flow-mcp %s (pid %d); flow=%s opmi=%s workdir=%s",
                SERVER_VERSION, os.getpid(), flow_binary(),
                os.environ.get("OPM_OPMI_BINARY", DEFAULT_OPMI), work_root())
    print(f"[opm-flow-mcp] logging to {log_file}", file=sys.stderr, flush=True)
    try:
        mcp.run("stdio")
    finally:
        logger.info("shutting down (pid %d)", os.getpid())


if __name__ == "__main__":
    main()
