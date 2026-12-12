from __future__ import annotations

from .base_submitter import BaseSubmitter, Runner
from .local import LocalSubmitter
from .lsf import LsfSubmitter
from .slurm import SlurmSubmitter

SUBMITTERS: dict[str, type[BaseSubmitter]] = {
    "slurm": SlurmSubmitter,
    "lsf": LsfSubmitter,
    "local": LocalSubmitter,
}


def get_submitter(scheduler: str, runner: Runner) -> BaseSubmitter:
    """The submitter for a queueing system ("slurm", "lsf") or for none ("local")."""
    if scheduler not in SUBMITTERS:
        raise ValueError(
            f"Unknown scheduler {scheduler!r}; known: {sorted(SUBMITTERS)}"
        )
    return SUBMITTERS[scheduler](runner)
