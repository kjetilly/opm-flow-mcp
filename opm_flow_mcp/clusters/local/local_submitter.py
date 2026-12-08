from __future__ import annotations

import re
import uuid
from typing import Any

from ...runners import CommandError
from ..base_submitter import BaseSubmitter
from ..job import JobSpec, job_state

# Writes the job script (from stdin) next to the log, starts it in the background with all its
# streams redirected and hang-ups ignored (what nohup does, without needing nohup), and prints
# the process id.
START = 'cat > "$0"; (trap "" HUP; exec bash "$0" > "$1" 2>&1 < /dev/null) & echo $!'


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
        result = self._run(["bash", "-c", START, spec.script_file, spec.log_file], input=spec.script, what=what)
        pid = result.stdout.strip()
        if not re.fullmatch(r"\d+", pid):
            raise CommandError.from_result(
                f"Could not {what}: the process id of the started job was expected on stdout.", result)
        return f"local-{pid}-{uuid.uuid4().hex[:6]}"

    def status(self, job_ids: list[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for job_id in job_ids:
            pid = job_id.split("-")[1]
            # `kill -0` sends no signal; its return code tells whether the process exists.
            alive = self._run(["kill", "-0", pid], check=False, what="check the job's process").returncode == 0
            if alive:
                out[job_id] = job_state("running", scheduler_state="process running", exit_code=None,
                                        reason=None, source="process id", pid=int(pid))
        return out
