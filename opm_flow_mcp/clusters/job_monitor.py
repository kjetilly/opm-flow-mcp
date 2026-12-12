from __future__ import annotations

import json
import logging
from typing import Any

from ..runners import CommandError, RemoteFileError, RemoteFiles
from .base_submitter import BaseSubmitter
from .job import FINAL_STATES
from .job_registry import JobRegistry

logger = logging.getLogger("opm_flow_mcp.clusters")


class JobMonitor:
    """Works out the state of registered jobs from two sources: the submitter (the queueing
    system) and the JSON status file every job writes itself, plus whether the job was cancelled
    through this server.

    The scheduler is asked first. The status file fills in what the scheduler cannot say:
    the exit code, and the outcome of jobs the scheduler has already forgotten. Final states
    are stored in the registry, so finished jobs are not asked about again.
    """

    def __init__(
        self, submitter: BaseSubmitter, files: RemoteFiles, registry: JobRegistry
    ) -> None:
        self.submitter = submitter
        self.files = files
        self.registry = registry

    def statuses(self, job_ids: list[str]) -> dict[str, dict[str, Any]]:
        jobs = {j: self.registry[j] for j in job_ids}
        open_ids = [j for j, job in jobs.items() if not self._is_final(job)]
        scheduler: dict[str, dict[str, Any]] = {}
        scheduler_error: CommandError | None = None
        if open_ids:
            try:
                scheduler = self.submitter.status(open_ids)
            except CommandError as exc:
                scheduler_error = exc
                logger.warning("scheduler status query failed: %s", exc.explanation)

        out: dict[str, dict[str, Any]] = {}
        for job_id, job in jobs.items():
            if job_id not in open_ids:
                out[job_id] = {**job["final_status"], "cached": True}
                continue
            st = scheduler.get(job_id)
            if (
                st is None
                or st["state"] == "unknown"
                or (st["state"] in FINAL_STATES and st.get("exit_code") is None)
            ):
                st = self._with_status_file(job, st, scheduler_error)
            if (
                job.get("cancel_requested_at")
                and st["state"] in ("failed", "unknown")
                and "scheduler_query_error" not in st
            ):
                # Cancelled through this server. A cancelled job looks failed to LSF and to the local
                # submitter (killed, no exit code), and unknown once a scheduler has forgotten it.
                # (Unknown because the scheduler could not be asked says nothing: it is left as it is.)
                st = {
                    **st,
                    "state": "cancelled",
                    "scheduler_reported_state": st["state"],
                    "explanation": f"Cancelled with cancel_job at {job['cancel_requested_at']}.",
                }
            if st["state"] in ("failed", "cancelled", "unknown"):
                st.update(self._log(job))
            if st["state"] in FINAL_STATES:
                self.registry.update(job_id, final_status=st)
            out[job_id] = st
        return out

    def active(self) -> list[dict[str, Any]]:
        """Registered jobs that are still pending or running, with fresh states."""
        ids = [j for j in self.registry.ids() if not self._is_final(self.registry[j])]
        if not ids:
            return []
        statuses = self.statuses(ids)
        keys = (
            "job_id",
            "queue",
            "cores",
            "deck_path",
            "output_dir",
            "submitted_at",
            "ensemble_id",
        )
        return [
            {
                **{k: self.registry[j].get(k) for k in keys},
                "state": statuses[j]["state"],
                "scheduler_state": statuses[j].get("scheduler_state"),
            }
            for j in ids
            if statuses[j]["state"] not in FINAL_STATES
        ]

    # -- helpers --

    @staticmethod
    def _is_final(job: dict[str, Any]) -> bool:
        return (job.get("final_status") or {}).get("state") in FINAL_STATES

    def _read_status_file(self, job: dict[str, Any]) -> dict[str, Any] | None:
        """What the job script recorded, or None if the script has not started."""
        try:
            text = self.files.tail(job["status_file"], max_bytes=4096)["text"]
        except RemoteFileError as exc:
            if exc.error_type == "FileNotFoundError":
                return None
            raise
        try:
            rec = json.loads(text)
        except json.JSONDecodeError:
            return None
        return rec if isinstance(rec, dict) else None

    def _log(self, job: dict[str, Any], max_bytes: int = 6000) -> dict[str, Any]:
        try:
            data = self.files.tail(job["log_file"], max_bytes=max_bytes)
        except (RemoteFileError, CommandError) as exc:
            return {"log_file": job["log_file"], "log_error": str(exc)}
        key = "log_tail" if data["size_bytes"] > max_bytes else "log"
        return {
            "log_file": job["log_file"],
            "log_size_bytes": data["size_bytes"],
            key: data["text"],
        }

    def _with_status_file(
        self,
        job: dict[str, Any],
        st: dict[str, Any] | None,
        scheduler_error: CommandError | None,
    ) -> dict[str, Any]:
        """Complete or replace the scheduler's answer `st` with what the job script recorded."""
        try:
            rec = self._read_status_file(job)
        except (CommandError, RemoteFileError) as exc:
            if scheduler_error is not None:
                raise scheduler_error from exc  # neither source works: report the scheduler failure
            if st is not None:
                return {**st, "status_file_error": str(exc)}
            raise
        finished = (
            bool(rec)
            and rec.get("state") == "finished"
            and isinstance(rec.get("exit_code"), int)
        )

        if st is not None and st["state"] != "unknown":
            # The scheduler knows the job is over, but not with which exit code.
            if finished:
                st["exit_code"] = rec["exit_code"]
                if st["state"] == "completed" and rec["exit_code"] != 0:
                    st["state"] = "failed"
            return st

        base: dict[str, Any] = {
            "scheduler_state": (st or {}).get("scheduler_state"),
            "reason": None,
        }
        if scheduler_error is not None:
            base["scheduler_query_error"] = scheduler_error.details()
        gone = (
            self.submitter.not_listed
            if scheduler_error is None
            else "the scheduler query failed"
        )
        if (
            rec is None
            and self.submitter.scheduler == "local"
            and scheduler_error is None
        ):
            # No queue to wait in: a process that is gone without a status file never ran the job.
            return {
                **base,
                "state": "failed",
                "exit_code": None,
                "source": "process id",
                "explanation": f"The job's process ended without writing its status file "
                f"{job['status_file']}: the job script did not start or was killed "
                "at once. See the job log.",
            }
        if rec is None:
            return {
                **base,
                "state": "unknown",
                "exit_code": None,
                "source": "none",
                "explanation": f"State unknown: {gone} and the job never wrote its status file "
                f"{job['status_file']}, so it did not start (rejected or cancelled while "
                "pending), or the output directory is not visible from the compute node.",
            }
        if finished:
            rc = rec["exit_code"]
            return {
                **base,
                "state": "completed" if rc == 0 else "failed",
                "exit_code": rc,
                "source": "job status file",
                "finished_at": rec.get("time"),
                "nodes": rec.get("host"),
                "explanation": f"From the job's own status file ({gone}).",
            }
        if scheduler_error is not None:
            return {
                **base,
                "state": "running",
                "exit_code": None,
                "source": "job status file",
                "nodes": rec.get("host"),
                "started_at": rec.get("time"),
                "explanation": "The job script reported that it started; the scheduler could not be asked.",
            }
        return {
            **base,
            "state": "failed",
            "exit_code": None,
            "source": "job status file",
            "nodes": rec.get("host"),
            "started_at": rec.get("time"),
            "explanation": f"The job started but never recorded an exit code, and {gone}: it was most "
            "likely killed (cancelled, wall time limit, out of memory, node failure). "
            "See the log.",
        }
