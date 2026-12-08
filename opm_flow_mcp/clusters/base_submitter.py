from __future__ import annotations

import subprocess
from collections.abc import Callable
from typing import Any

from .job import JobSpec

Runner = Callable[..., subprocess.CompletedProcess[str]]


class BaseSubmitter:
    """Submits jobs to one kind of queueing system and asks it about them.

    A submitter is given a runner and never starts a process itself, so the same class works
    on this machine and through ssh:

        submitter = SlurmSubmitter(runner)
        job_id = submitter(spec)
        states = submitter.status([job_id])
        answers = submitter.cancel({job_id: job})
    """

    #: Name used for `scheduler` in the configuration file.
    scheduler = "?"
    #: How the status-file fallback words "the scheduler does not list this job".
    not_listed = "the scheduler no longer lists this job"

    def __init__(self, runner: Runner) -> None:
        self._run = runner

    def __call__(self, spec: JobSpec) -> str:
        """Submit the job and return its id."""
        raise NotImplementedError

    def status(self, job_ids: list[str]) -> dict[str, dict[str, Any]]:
        """State of the given jobs (see `job_state`). Jobs the scheduler does not know are left out."""
        raise NotImplementedError

    def cancel(self, jobs: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Ask the scheduler to cancel the given jobs (job id -> the job's registry record).

        Returns, per job, {"requested": bool, "message": str}: whether the scheduler accepted the
        request, and what it said. Raises CommandError when the scheduler could not be asked at all.
        """
        raise NotImplementedError

    def queue_info(self) -> dict[str, Any] | None:
        """What the scheduler reports about its queues, {"source": ..., "queues": {name: info}},
        or None when there is no scheduler to ask."""
        return None
