from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .cluster_config import Queue

#: States after which a job does not change any more.
FINAL_STATES = ("completed", "failed", "cancelled")


class JobError(Exception):
    """A job request cannot be carried out (unknown queue, too many cores, missing deck, ...)."""


@dataclass
class JobSpec:
    """What a submitter needs to submit one job. All paths are paths on the execution host."""

    name: str
    queue: Queue
    cores: int
    script: str
    script_file: str
    log_file: str
    wall_time_minutes: int | None = None


def job_state(state: str, **extra: Any) -> dict[str, Any]:
    """A job state as submitters report it: pending | running | completed | failed | cancelled | unknown."""
    return {"state": state, **extra}
