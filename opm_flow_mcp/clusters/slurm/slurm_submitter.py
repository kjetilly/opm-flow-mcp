from __future__ import annotations

import logging
import re
import shlex
from typing import Any

from ...runners import CommandError
from ...runners.json_output import parse_json, return_code_hint
from ..base_submitter import BaseSubmitter, Runner
from ..job import FINAL_STATES, JobSpec, job_state

logger = logging.getLogger("opm_flow_mcp.clusters.slurm")

STATES = {
    "PENDING": "pending",
    "CONFIGURING": "pending",
    "REQUEUED": "pending",
    "REQUEUE_HOLD": "pending",
    "REQUEUE_FED": "pending",
    "RESV_DEL_HOLD": "pending",
    "SUSPENDED": "pending",
    "RUNNING": "running",
    "COMPLETING": "running",
    "STAGE_OUT": "running",
    "SIGNALING": "running",
    "RESIZING": "running",
    "STOPPED": "running",
    "COMPLETED": "completed",
    "FAILED": "failed",
    "TIMEOUT": "failed",
    "NODE_FAIL": "failed",
    "OUT_OF_MEMORY": "failed",
    "BOOT_FAIL": "failed",
    "DEADLINE": "failed",
    "PREEMPTED": "failed",
    "SPECIAL_EXIT": "failed",
    "CANCELLED": "cancelled",
    "REVOKED": "cancelled",
}

# Field lists for installations without JSON output: (our name, format code).
SQUEUE_FIELDS = [
    ("job_id", "%i"),
    ("scheduler_state", "%T"),
    ("reason", "%r"),
    ("queue", "%P"),
    ("name", "%j"),
    ("elapsed", "%M"),
    ("cores", "%C"),
    ("nodes", "%N"),
]
SINFO_FIELDS = [
    ("name", "%R"),
    ("availability", "%a"),
    ("time_limit", "%l"),
    ("nodes", "%D"),
    ("cpus_per_node", "%c"),
    ("memory_mb_per_node", "%m"),
    ("nodes_allocated/idle/other/total", "%F"),
]


def scalar(value: Any) -> Any:
    """Newer SLURM wraps numbers as {"set": bool, "infinite": bool, "number": n}."""
    if isinstance(value, dict) and "number" in value:
        if value.get("infinite"):
            return "infinite"
        return value["number"] if value.get("set", True) else None
    return value


def state_names(value: Any) -> list[str]:
    """A job state is a string in old versions, a list of flags in new ones, and
    {"current": [...]} in sacct."""
    if isinstance(value, str):
        return [value.split()[0]] if value else []
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, dict) and "current" in value:
        return state_names(value["current"])
    return []


def exit_code(value: Any) -> int | None:
    if isinstance(value, dict):  # {"status": [...], "return_code": {...}}
        value = scalar(value.get("return_code"))
    return value if isinstance(value, int) else None


def normalize(names: list[str]) -> str:
    return next((STATES[n] for n in names if n in STATES), "unknown")


class SlurmSubmitter(BaseSubmitter):
    """SLURM: sbatch --parsable, squeue --json, sacct --json, scontrol show partition --json, scancel.

    Some installations are built without the JSON serializer plugin (`--json` fails with
    "serializer_required"). That is detected on the first query and remembered; the same
    information is then requested as an explicit '|' separated field list (squeue/sinfo -o,
    sacct --parsable2). The human-readable tables are never read.
    """

    scheduler = "slurm"

    def __init__(self, runner: Runner) -> None:
        super().__init__(runner)
        self._json: bool | None = None  # does this installation produce JSON?
        self._sacct: bool | None = None  # is job accounting available?

    # -- queries --

    def _delimited(self, cmd: list[str], what: str) -> list[list[str]]:
        result = self._run(cmd, what=what)
        return [line.split("|") for line in result.stdout.splitlines() if line.strip()]

    def _query(
        self, json_cmd: list[str], text_cmd: list[str], what: str
    ) -> tuple[str, Any, list[str]]:
        """Run the JSON form of a query, or its delimited form when this SLURM has no JSON.
        Returns ("json", document, command) or ("delimited", rows, command)."""
        if self._json is False:
            return "delimited", self._delimited(text_cmd, what), text_cmd
        result = self._run(json_cmd, check=False, what=what)
        if result.returncode == 0:
            self._json = True
            return (
                "json",
                parse_json(result, what, return_code_hint(self._run, result)),
                json_cmd,
            )
        if self._json is True:
            raise CommandError.from_result(
                f"Could not {what}: {json_cmd[0]!r} exited with return code {result.returncode}.",
                result,
            )
        # The first JSON attempt failed. Whether that is missing JSON support or a real
        # problem is decided by running the delimited form of the same query.
        logger.info(
            "%s --json failed (rc=%d: %s); trying delimited output",
            json_cmd[0],
            result.returncode,
            result.stderr.strip(),
        )
        try:
            rows = self._delimited(text_cmd, what)
        except CommandError as exc:
            raise exc.with_explanation(
                exc.explanation
                + f" The JSON form of the command failed as well (return code "
                f"{result.returncode}): {result.stderr.strip() or '<no stderr>'}"
            ) from exc
        self._json = False
        logger.warning(
            "this SLURM cannot produce JSON (%s); using '|' separated field output instead",
            result.stderr.strip(),
        )
        return "delimited", rows, text_cmd

    # -- interface --

    def __call__(self, spec: JobSpec) -> str:
        cmd = [
            "sbatch",
            "--parsable",
            f"--partition={spec.queue.name}",
            "--nodes=1",
            f"--ntasks={spec.cores}",
            f"--job-name={spec.name}",
            f"--output={spec.log_file}",
        ]
        if spec.wall_time_minutes is not None:
            cmd.append(f"--time={spec.wall_time_minutes}")
        cmd += spec.queue.submit_args
        what = "submit the job with sbatch"
        result = self._run(cmd, input=spec.script, what=what)
        job_id = result.stdout.strip().split(";")[0]  # "<jobid>" or "<jobid>;<cluster>"
        if not re.fullmatch(r"\d+", job_id):
            raise CommandError.from_result(
                f"Could not {what}: sbatch --parsable succeeded but did not print a numeric job id.",
                result,
            )
        return job_id

    def status(self, job_ids: list[str]) -> dict[str, dict[str, Any]]:
        wanted = set(job_ids)
        # All of this user's jobs, filtered here: `--jobs=<id>` makes squeue fail for a single
        # id it no longer knows, which could not be told apart from a real error.
        fmt = "|".join(code for _, code in SQUEUE_FIELDS)
        mode, data, _ = self._query(
            ["squeue", "--me", "--states=all", "--json"],
            ["squeue", "--me", "--states=all", "--noheader", "-o", fmt],
            "query job states with squeue",
        )
        out: dict[str, dict[str, Any]] = {}
        if mode == "json":
            for job in (data.get("jobs") or []) if isinstance(data, dict) else []:
                job_id = str(job.get("job_id"))
                if job_id in wanted:
                    names = state_names(job.get("job_state"))
                    state = normalize(names)
                    out[job_id] = job_state(
                        state,
                        scheduler_state=" ".join(names),
                        reason=job.get("state_reason"),
                        # squeue reports exit code 0 for jobs that are still running
                        exit_code=exit_code(job.get("exit_code"))
                        if state in FINAL_STATES
                        else None,
                        nodes=job.get("nodes"),
                        source="squeue --json",
                    )
        else:
            for row in data:
                rec = dict(zip([name for name, _ in SQUEUE_FIELDS], row))
                if rec.get("job_id") in wanted:
                    out[rec["job_id"]] = job_state(
                        normalize([rec["scheduler_state"]]),
                        scheduler_state=rec["scheduler_state"],
                        reason=rec.get("reason"),
                        exit_code=None,
                        nodes=rec.get("nodes"),
                        elapsed=rec.get("elapsed"),
                        source="squeue -o (this SLURM has no JSON output)",
                    )
        missing = sorted(wanted - set(out))
        if missing and self._sacct is not False:
            out.update(self._accounting(missing))
        return out

    def cancel(self, jobs: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        # scancel is silent when it succeeds. With several ids it reports each one it could not
        # cancel on a line of its own ("Kill job error on job id 12: ...") and exits non-zero.
        ids = list(jobs)
        result = self._run(
            ["scancel", *ids], check=False, what="cancel the job with scancel"
        )
        if result.returncode == 0:
            return {
                j: {"requested": True, "message": "scancel accepted the request."}
                for j in ids
            }
        lines = (result.stderr + result.stdout).splitlines()
        errors = {
            j: [line.strip() for line in lines if re.search(rf"\b{j}\b", line)]
            for j in ids
        }
        if not any(errors.values()):  # a failure that is not about a particular job
            raise CommandError.from_result(
                f"Could not cancel the job with scancel: it exited with return code {result.returncode}.",
                result,
            )
        return {
            j: {"requested": False, "message": " ".join(errors[j])}
            if errors[j]
            else {"requested": True, "message": "scancel accepted the request."}
            for j in ids
        }

    def _accounting(self, job_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Finished jobs leave squeue after a few minutes; job accounting, if enabled, remembers them."""
        ids = ",".join(job_ids)
        try:
            mode, data, _ = self._query(
                ["sacct", "-X", "--json", "-j", ids],
                [
                    "sacct",
                    "-X",
                    "--noheader",
                    "--parsable2",
                    "-j",
                    ids,
                    "-o",
                    "JobIDRaw,State,ExitCode",
                ],
                "query finished jobs with sacct",
            )
        except CommandError as exc:
            # Accounting is optional in SLURM; without it the job's own status file is used.
            logger.info(
                "sacct is not usable, job status files are used instead: %s",
                exc.explanation,
            )
            logger.debug("sacct failure: %s", exc)
            self._sacct = False
            return {}
        self._sacct = True
        out: dict[str, dict[str, Any]] = {}
        if mode == "json":
            for job in (data.get("jobs") or []) if isinstance(data, dict) else []:
                names = state_names(job.get("state"))
                out[str(job.get("job_id"))] = job_state(
                    normalize(names),
                    scheduler_state=" ".join(names),
                    reason=None,
                    exit_code=exit_code(job.get("exit_code")),
                    source="sacct --json",
                )
        else:
            for row in data:
                if len(row) >= 3:
                    name = row[1].split()[0] if row[1] else ""  # "CANCELLED by 1000"
                    code = row[2].split(":")[0]
                    out[row[0]] = job_state(
                        normalize([name]),
                        scheduler_state=row[1],
                        reason=None,
                        exit_code=int(code) if code.isdigit() else None,
                        source="sacct --parsable2 (this SLURM has no JSON output)",
                    )
        return {k: v for k, v in out.items() if k in set(job_ids)}

    @staticmethod
    def _partition_summary(part: dict[str, Any]) -> dict[str, Any]:
        """The handful of fields worth showing from scontrol's large partition record."""

        def get(*path: str) -> Any:
            value: Any = part
            for key in path:
                value = value.get(key) if isinstance(value, dict) else None
            return scalar(value)

        return {
            "state": get("partition", "state"),
            "total_cpus": get("cpus", "total"),
            "total_nodes": get("nodes", "total"),
            "nodes": get("nodes", "configured"),
            "resources": get("tres", "configured"),
            "max_time_minutes": get("maximums", "time"),
            "max_cpus_per_node": get("maximums", "cpus_per_node"),
        }

    def queue_info(self) -> dict[str, Any] | None:
        fmt = "|".join(code for _, code in SINFO_FIELDS)
        mode, data, command = self._query(
            ["scontrol", "show", "partition", "--json"],
            ["sinfo", "--noheader", "-o", fmt],
            "query the partitions",
        )
        queues: dict[str, Any] = {}
        if mode == "json":
            for part in (
                (data.get("partitions") or []) if isinstance(data, dict) else []
            ):
                if isinstance(part, dict) and part.get("name"):
                    queues[str(part["name"])] = self._partition_summary(part)
        else:
            for row in data:
                rec = dict(zip([name for name, _ in SINFO_FIELDS], row))
                queues.setdefault(rec["name"], []).append(
                    rec
                )  # one row per group of equal nodes
        return {"source": shlex.join(command), "queues": queues}
