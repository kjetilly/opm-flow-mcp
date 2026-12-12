"""Running flow through a queueing system.

    Cluster            the configured target: submit jobs, ask for their state, list their output
    ClusterConfig      host, scheduler, queues and path map, read from a JSON file
    get_submitter      SlurmSubmitter | LsfSubmitter | LocalSubmitter for a scheduler name
    PathMap            local path <-> cluster path
    JobRegistry        job id -> job configuration, kept across restarts
    JobMonitor         job state from the scheduler and from the job's own status file

Submitters are given a runner (see ..runners) and never start processes themselves.
"""

from .base_submitter import BaseSubmitter
from .cluster import Cluster
from .cluster_config import ClusterConfig, ConfigError, Queue
from .get_submitter import get_submitter
from .job import FINAL_STATES, JobError, JobSpec
from .job_monitor import JobMonitor
from .job_registry import JobRegistry
from .job_script import JobScript
from .local import LocalSubmitter
from .lsf import LsfSubmitter
from .path_map import PathMap, PathMapping
from .slurm import SlurmSubmitter

__all__ = [
    "FINAL_STATES",
    "BaseSubmitter",
    "Cluster",
    "ClusterConfig",
    "ConfigError",
    "JobError",
    "JobMonitor",
    "JobRegistry",
    "JobScript",
    "JobSpec",
    "LocalSubmitter",
    "LsfSubmitter",
    "PathMap",
    "PathMapping",
    "Queue",
    "SlurmSubmitter",
    "get_submitter",
]
