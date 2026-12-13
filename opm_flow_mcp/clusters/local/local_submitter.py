from __future__ import annotations

import re
import uuid
from typing import Any

from ...runners import CommandError
from ..base_submitter import BaseSubmitter
from ..job import JobSpec, job_state

# Writes the job script (from stdin) next to the log, starts it in the background with all its
# streams redirected and hang-ups ignored (what nohup does, without needing nohup), and prints
# the process id. Job control (set -m) puts the job in a process group of its own, whose id is
# that process id, so that cancelling reaches flow and mpirun and not only the script.
START = 'set -m; cat > "$0"; (trap "" HUP; exec bash "$0" > "$1" 2>&1 < /dev/null) & echo $!'

#: Seconds a cancelled job gets to stop after SIGTERM before it is killed.
CANCEL_GRACE_SECONDS = 10

# Cancels jobs. Arguments: the grace period in seconds, then a process id and a status file per
# job. Prints "<pid> <outcome>" for each job. A job whose status file says it finished is left
# alone: its process id may already belong to another process.
CANCEL = r"""
grace=$1; shift
signalled=
while [ $# -gt 1 ]; do
    pid=$1; status=$2; shift 2
    if grep -q '"state": "finished"' "$status" 2>/dev/null; then
        echo "$pid finished"
    elif kill -TERM -- "-$pid" 2>/dev/null; then
        echo "$pid terminated"; signalled="$signalled $pid"
    elif kill -0 "$pid" 2>/dev/null; then
        # Started before jobs had a process group of their own: the script's children, then the script.
        pkill -TERM -P "$pid" 2>/dev/null; kill -TERM "$pid" 2>/dev/null
        echo "$pid terminated"; signalled="$signalled $pid"
    else
        echo "$pid gone"
    fi
done
alive() { kill -0 -- "-$1" 2>/dev/null || kill -0 "$1" 2>/dev/null; }
ticks=0
while :; do
    left=
    for pid in $signalled; do alive "$pid" && left="$left $pid"; done
    if [ -z "$left" ] || [ "$ticks" -ge $((grace * 2)) ]; then break; fi
    sleep 0.5; ticks=$((ticks + 1))
done
for pid in $left; do
    kill -KILL -- "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null
    echo "$pid killed"
done
"""


class LocalSubmitter(BaseSubmitter):
    """No queueing system: the job script is started with bash as a background process on the
    machine the runner runs on (this machine, or the ssh host).

    The job id carries the process id. A job is running while its process exists; how it
    ended is read from the job's status file by the caller.
    """

    scheduler = "local"
    not_listed = "the job's process is no longer running"

    def __call__(self, spec: JobSpec) -> str:
        what = "start the job with bash"
        result = self._run(
            ["bash", "-c", START, spec.script_file, spec.log_file],
            input=spec.script,
            what=what,
        )
        pid = result.stdout.strip()
        if not re.fullmatch(r"\d+", pid):
            raise CommandError.from_result(
                f"Could not {what}: the process id of the started job was expected on stdout.",
                result,
            )
        return f"local-{pid}-{uuid.uuid4().hex[:6]}"

    @staticmethod
    def pid(job_id: str) -> str:
        return job_id.split("-")[1]

    def status(self, job_ids: list[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for job_id in job_ids:
            pid = self.pid(job_id)
            # `kill -0` sends no signal; its return code tells whether the process exists.
            alive = (
                self._run(
                    ["kill", "-0", pid], check=False, what="check the job's process"
                ).returncode
                == 0
            )
            if alive:
                out[job_id] = job_state(
                    "running",
                    scheduler_state="process running",
                    exit_code=None,
                    reason=None,
                    source="process id",
                    pid=int(pid),
                )
        return out

    def cancel(self, jobs: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        args = [str(CANCEL_GRACE_SECONDS)]
        for job_id, job in jobs.items():
            args += [self.pid(job_id), job["status_file"]]
        result = self._run(
            ["bash", "-c", CANCEL, "cancel", *args],
            timeout=CANCEL_GRACE_SECONDS + 30,
            what="stop the job's processes",
        )
        outcomes: dict[str, set[str]] = {}
        for line in result.stdout.splitlines():
            pid, _, outcome = line.strip().partition(" ")
            outcomes.setdefault(pid, set()).add(outcome)
        messages = {
            "finished": (
                False,
                "Not cancelled: the job's status file says it has already finished.",
            ),
            "gone": (False, "Not cancelled: the job's process is no longer running."),
            "terminated": (
                True,
                "The job's processes were sent SIGTERM and have stopped.",
            ),
            "killed": (
                True,
                (
                    "The job's processes were sent SIGTERM and, still running "
                    f"{CANCEL_GRACE_SECONDS} s later, SIGKILL."
                ),
            ),
        }
        out: dict[str, dict[str, Any]] = {}
        for job_id in jobs:
            seen = outcomes.get(self.pid(job_id), set())
            key = next(
                (k for k in ("killed", "terminated", "finished", "gone") if k in seen),
                None,
            )
            if key is None:
                raise CommandError.from_result(
                    f"Could not stop the job's processes: no outcome was reported for process {self.pid(job_id)}.",
                    result,
                )
            requested, message = messages[key]
            out[job_id] = {"requested": requested, "message": message}
        return out
