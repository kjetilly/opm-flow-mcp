"""A flow simulation started by run_deck as a background process on this machine."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .dbg_parser import parse_dbg, parse_messages, read_lines

logger = logging.getLogger("opm_flow_mcp")

#: Seconds flow gets to stop after SIGTERM before it is killed.
CANCEL_GRACE_SECONDS = 10.0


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
        self.cancelled_at: float | None = None
        with self.stdout_path.open("w") as stdout:
            self.proc = subprocess.Popen(
                cmd,
                stdout=stdout,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                cwd=str(deck.parent),
                start_new_session=True,
            )
        logger.info(
            "run %s: started flow pid=%d deck=%s output_dir=%s cmd=%s",
            self.id,
            self.proc.pid,
            deck,
            output_dir,
            " ".join(cmd),
        )
        threading.Thread(target=self._reap, name=f"reap-{self.id}", daemon=True).start()

    def _reap(self) -> None:
        rc = self.proc.wait()
        self.ended = time.time()
        log_fn = logger.info if rc == 0 else logger.warning
        log_fn(
            "run %s: flow exited rc=%d after %.2f s (stdout log: %s)",
            self.id,
            rc,
            self.ended - self.started,
            self.stdout_path,
        )

    @property
    def returncode(self) -> int | None:
        return self.proc.poll()

    def _signal(self, kill: bool) -> None:
        """SIGTERM (or SIGKILL) to flow's process group: flow was started in a session of its own,
        so this also reaches anything flow started. Windows has no process groups to signal."""
        if not hasattr(os, "killpg"):
            self.proc.kill() if kill else self.proc.terminate()
            return
        try:
            os.killpg(self.proc.pid, signal.SIGKILL if kill else signal.SIGTERM)
        except ProcessLookupError:
            pass  # already gone

    def cancel(self, grace_seconds: float = CANCEL_GRACE_SECONDS) -> bool:
        """Stop the simulation: SIGTERM, then SIGKILL if flow is still running after
        `grace_seconds`. Returns False (and does nothing) if flow had already exited."""
        if self.proc.poll() is not None:
            return False
        self.cancelled_at = time.time()
        logger.info("run %s: cancelling flow pid=%d (SIGTERM)", self.id, self.proc.pid)
        self._signal(kill=False)
        try:
            self.proc.wait(timeout=grace_seconds)
        except subprocess.TimeoutExpired:
            logger.warning(
                "run %s: flow still running %g s after SIGTERM; sending SIGKILL",
                self.id,
                grace_seconds,
            )
            self._signal(kill=True)
            self.proc.wait(timeout=30)
        return True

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
            "cancelled": self.cancelled_at is not None,
        }


RUNS: dict[str, Run] = {}


def locate_run(arguments: dict[str, Any]) -> tuple[Run | None, Path]:
    """Find the DBG file from run_id, dbg_path, or deck_path (+ optional output_dir)."""
    run_id = arguments.get("run_id")
    if run_id:
        run = RUNS.get(run_id)
        if run is None:
            raise ToolError(
                f"Unknown run_id {run_id!r}. Known runs: {sorted(RUNS) or 'none'}"
            )
        return run, run.dbg_path
    dbg = arguments.get("dbg_path")
    if dbg:
        return None, Path(dbg).expanduser().resolve()
    deck_path = arguments.get("deck_path")
    if deck_path:
        deck = Path(deck_path).expanduser().resolve()
        out = (
            Path(arguments["output_dir"]).expanduser().resolve()
            if arguments.get("output_dir")
            else deck.parent
        )
        return None, out / f"{deck.stem}.DBG"
    raise ToolError(
        "Provide one of run_id, dbg_path, or deck_path (optionally with output_dir)"
    )


def status_from(run: Run | None, dbg: Path) -> dict[str, Any]:
    rc = run.returncode if run else None
    running = run is not None and rc is None
    cancelled = run is not None and run.cancelled_at is not None and not running
    if not dbg.is_file():
        if running:
            return {
                "state": "starting",
                "dbg_file": str(dbg),
                "process": run.describe(),
            }  # type: ignore[union-attr]
        if cancelled:
            return {
                "state": "cancelled",
                "dbg_file": str(dbg),
                "process": run.describe(),  # type: ignore[union-attr]
                "note": "Cancelled with cancel_run before flow wrote its DBG file.",
            }
        raise ToolError(f"DBG file not found: {dbg}")

    info = parse_dbg(dbg)
    counts = info["message_counts"] or {}
    if info["finished"]:
        state = "completed"
    elif info["dry_run"] and counts:
        state = "dry_run_completed"
    elif running:
        state = "running" if info["main_loop_started"] else "initializing"
    elif cancelled:
        state = "cancelled"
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
