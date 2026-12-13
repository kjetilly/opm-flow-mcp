"""Parsing of flow's .DBG / .PRT log files: progress, well report tables, end statistics."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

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
RE_STEP_TIME = re.compile(
    r"^Time step took ([\d.eE+-]+) seconds; total solver time ([\d.eE+-]+) seconds"
)
RE_SUMMARY_LINE = re.compile(
    r"^([A-Za-z][A-Za-z /]*?):\s+([\d.eE+-]+)(?:\s*s)?(?:\s*\(Wasted:\s*([\d.eE+-]+)(?:\s*s)?;\s*([\d.eE+-]+)%\))?\s*$"
)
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


def parse_messages(
    lines: list[str], kinds: tuple[str, ...] = ("Error", "Warning", "Problem", "Bug")
) -> dict[str, list[str]]:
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

    pattern = re.compile(rf"^({'|'.join(kinds)}):\s?(.*)$")
    for line in lines:
        m = pattern.match(line)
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
                current_report = {
                    "day": _num(m.group(1)),
                    "report_step": None,
                    "date": None,
                    "tables": {},
                }
                if i + 1 < n:
                    m2 = RE_REPORT_DATE.match(lines[i + 1])
                    if m2:
                        current_report["report_step"] = int(m2.group(1))
                        current_report["date"] = m2.group(2)
                info["last_well_report"] = current_report
            elif (
                current_report is not None
                and RE_TABLE_TITLE.match(line)
                and i + 1 < n
                and lines[i + 1].lstrip().startswith(":")
            ):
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
