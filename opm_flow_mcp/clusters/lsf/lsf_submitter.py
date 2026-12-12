from __future__ import annotations

import logging
import re
import shlex
import time
from typing import Any

from ...runners import CommandError
from ...runners.json_output import parse_json, return_code_hint
from ..base_submitter import BaseSubmitter
from ..job import JobSpec, job_state

logger = logging.getLogger("opm_flow_mcp.clusters.lsf")

STATES = {
    "PEND": "pending",
    "PROV": "pending",
    "WAIT": "pending",
    "PSUSP": "pending",
    "RUN": "running",
    "USUSP": "running",
    "SSUSP": "running",
    "DONE": "completed",
    "EXIT": "failed",
    "UNKWN": "unknown",
    "ZOMBI": "unknown",
}
BJOBS_FIELDS = "jobid stat exit_code exit_reason pend_reason queue job_name exec_host submit_time start_time finish_time"
BQUEUES_FIELDS = "queue_name status priority max njobs pend run"
RE_BSUB_JOB = re.compile(r"Job <(\d+)>")
# bkill answers each job on a line of its own: "Job <12> is being terminated" when it accepts,
# "Job <12>: Job has already finished" (with a colon) when it does not.
RE_BKILL_JOB = re.compile(r"Job <(\d+)>(:?)\s*(.*)")


class LsfSubmitter(BaseSubmitter):
    """IBM Spectrum LSF: bsub, bjobs -json, bqueues -json, bkill.

    bsub has no machine-readable output: the job id is taken from the "Job <id>" in its
    message. Every job also gets a unique name, so if that pattern is ever missing the id is
    looked up with `bjobs -json -J <name>` instead.
    """

    scheduler = "lsf"

    def _records(self, cmd: list[str], what: str) -> list[dict[str, Any]]:
        # bjobs returns non-zero when a job is not found but still prints its JSON (with an
        # ERROR entry for that job), so the output decides, not the return code.
        result = self._run(cmd, check=False, what=what)
        data = parse_json(result, what, return_code_hint(self._run, result))
        records = data.get("RECORDS") if isinstance(data, dict) else None
        if not isinstance(records, list):
            raise CommandError.from_result(
                f"Could not {what}: {cmd[0]} -json returned JSON without a RECORDS list.",
                result,
            )
        return [r for r in records if isinstance(r, dict)]

    def __call__(self, spec: JobSpec) -> str:
        cmd = [
            "bsub",
            "-q",
            spec.queue.name,
            "-n",
            str(spec.cores),
            "-R",
            "span[hosts=1]",
            "-J",
            spec.name,
            "-o",
            spec.log_file,
        ]
        if spec.wall_time_minutes is not None:
            cmd += ["-W", str(spec.wall_time_minutes)]
        cmd += spec.queue.submit_args
        submitted = self._run(cmd, input=spec.script, what="submit the job with bsub")
        # "Job <123> is submitted to queue <q>." / "... to default queue <q>."
        match = RE_BSUB_JOB.search(submitted.stdout)
        if match:
            return match.group(1)
        logger.warning(
            "no 'Job <id>' in bsub output %r; looking the job up by name %s",
            submitted.stdout.strip(),
            spec.name,
        )
        return self._id_by_name(spec.name, submitted)

    def _id_by_name(self, name: str, submitted: Any) -> str:
        what = "look up the id of the submitted job with bjobs"
        records: list[dict[str, Any]] = []
        for attempt in range(5):
            records = [
                r
                for r in self._records(
                    ["bjobs", "-a", "-json", "-o", "jobid job_name", "-J", name], what
                )
                if r.get("JOBID") and "ERROR" not in r
            ]
            if records:
                break
            time.sleep(
                0.5 * (attempt + 1)
            )  # mbatchd may need a moment to list a new job
        if len(records) != 1:
            raise CommandError.from_result(
                "bsub accepted the job, but its output has no 'Job <id>' and looking the job up by its "
                f"unique name {name!r} returned {len(records)} jobs instead of 1, so the job id could not "
                "be determined. The job may well be running; bsub's own message is in stdout below.",
                submitted,
            )
        return str(records[0]["JOBID"])

    @staticmethod
    def _exit_code(record: dict[str, Any]) -> int | None:
        code = str(record.get("EXIT_CODE") or "").strip()
        if re.fullmatch(r"-?\d+", code):
            return int(code)
        return 0 if record.get("STAT") == "DONE" else None

    def status(self, job_ids: list[str]) -> dict[str, dict[str, Any]]:
        records = self._records(
            ["bjobs", "-a", "-json", "-o", BJOBS_FIELDS, *job_ids],
            "query job states with bjobs",
        )
        out: dict[str, dict[str, Any]] = {}
        for rec in records:
            job_id = str(rec.get("JOBID", ""))
            if (
                "ERROR" in rec or job_id not in job_ids
            ):  # {"JOBID": "9", "ERROR": "Job <9> is not found"}
                continue
            stat = str(rec.get("STAT", ""))
            out[job_id] = job_state(
                STATES.get(stat, "unknown"),
                scheduler_state=stat,
                reason=rec.get("EXIT_REASON") or rec.get("PEND_REASON") or None,
                exit_code=self._exit_code(rec),
                nodes=rec.get("EXEC_HOST") or None,
                source="bjobs -json",
                submit_time=rec.get("SUBMIT_TIME") or None,
                start_time=rec.get("START_TIME") or None,
                finish_time=rec.get("FINISH_TIME") or None,
            )
        return out

    def cancel(self, jobs: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        ids = list(jobs)
        result = self._run(
            ["bkill", *ids], check=False, what="cancel the job with bkill"
        )
        answers: dict[str, dict[str, Any]] = {}
        for line in (result.stdout + "\n" + result.stderr).splitlines():
            match = RE_BKILL_JOB.search(line)
            if match and match.group(1) in jobs:
                answers[match.group(1)] = {
                    "requested": not match.group(2),
                    "message": line.strip(),
                }
        if (
            result.returncode != 0 and not answers
        ):  # a failure that is not about a particular job
            raise CommandError.from_result(
                f"Could not cancel the job with bkill: it exited with return code {result.returncode}.",
                result,
            )
        accepted = {"requested": True, "message": "bkill accepted the request."}
        return {
            j: answers.get(
                j,
                accepted
                if result.returncode == 0
                else {
                    "requested": False,
                    "message": "bkill did not report on this job.",
                },
            )
            for j in ids
        }

    def queue_info(self) -> dict[str, Any] | None:
        cmd = ["bqueues", "-json", "-o", BQUEUES_FIELDS]
        records = self._records(cmd, "query the queues with bqueues")
        return {
            "source": shlex.join(cmd),
            "queues": {str(r["QUEUE_NAME"]): r for r in records if r.get("QUEUE_NAME")},
        }
