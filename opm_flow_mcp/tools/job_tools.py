"""Tool implementations for jobs on the configured cluster (or local jobs without a queue)."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .. import settings
from ..clusters import Cluster, ClusterConfig, JobError
from ..runners import CommandError, LocalRunner, RemoteFileError
from ..simulation import FlowOptions, check_flow, extra_flow_args

logger = logging.getLogger("opm_flow_mcp")

_cluster: Cluster | None = None
_cluster_lock = threading.Lock()


def get_cluster() -> Cluster:
    """The configured execution target. Built on first use, so that a broken configuration file
    is reported (in full) by the tool that needs it instead of preventing the server from starting."""
    global _cluster
    with _cluster_lock:
        if _cluster is None:
            server_config = settings.config()
            # Without a cluster section, jobs run on this machine in a pseudo-queue "local".
            config = server_config.cluster or ClusterConfig.local_default(
                str(settings.flow_binary()), str(settings.work_root())
            )
            _cluster = Cluster(config, store=settings.job_store())
            logger.info(
                "cluster target: %s, commands run %s (configuration: %s, queues: %s)",
                config.target,
                _cluster.files.where,
                config.source,
                [q.name for q in config.queues],
            )
        return _cluster


def tool_list_queues(arguments: dict[str, Any]) -> dict[str, Any]:
    config = settings.config()
    result = get_cluster().list_queues()
    return {
        "cluster_configured": config.cluster is not None,
        "local_runs_enabled": config.local.enabled,
        "mode": config.describe_mode(),
        **result,
    }


def tool_submit_job(arguments: dict[str, Any]) -> dict[str, Any]:
    cluster = get_cluster()
    job = cluster.submit(
        arguments.get("deck_path", ""),
        arguments.get("cores"),  # type: ignore[arg-type]
        output_dir=arguments.get("output_dir"),
        queue=arguments.get("queue"),
        flow_args=extra_flow_args(arguments.get("extra_args")),
        wall_time_minutes=arguments.get("wall_time_minutes"),
    )
    job["note"] = (
        "Job submitted. Use job_status with this job_id, then list_job_output_files."
    )
    if settings.config().cluster is None:
        job["note"] = (
            "No cluster is configured: this job runs on this machine as a background process, "
            "not through a queueing system. " + job["note"]
        )
    return job


def tool_submit_ensemble(arguments: dict[str, Any]) -> dict[str, Any]:
    cluster = get_cluster()
    decks = arguments.get("deck_paths")
    if (
        not isinstance(decks, list)
        or not decks
        or not all(isinstance(d, str) and d for d in decks)
    ):
        raise ToolError("deck_paths must be a non-empty list of deck file paths")
    flow_args = extra_flow_args(arguments.get("extra_args"))
    base = arguments.get("output_dir")
    ensemble_id = f"ens-{uuid.uuid4().hex[:10]}"

    # One output directory per member: <output_dir>/<CASE>, numbered when case names repeat.
    stems = [Path(d.replace("\\", "/")).stem for d in decks]
    jobs: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for index, (deck, stem) in enumerate(zip(decks, stems)):
        member_dir = None
        if base:
            leaf = stem if stems.count(stem) == 1 else f"{stem}_{index + 1}"
            member_dir = base.rstrip("/\\") + "/" + leaf
        try:
            job = cluster.submit(
                deck,
                arguments.get("cores"),
                output_dir=member_dir,  # type: ignore[arg-type]
                queue=arguments.get("queue"),
                flow_args=flow_args,
                wall_time_minutes=arguments.get("wall_time_minutes"),
                ensemble_id=ensemble_id,
            )
        except (CommandError, RemoteFileError, JobError) as exc:
            logger.warning(
                "ensemble %s: member %d (%s) not submitted: %s",
                ensemble_id,
                index + 1,
                deck,
                exc,
            )
            failure: dict[str, Any] = {
                "index": index,
                "deck_path": deck,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }
            if isinstance(exc, CommandError):
                failure["details"] = exc.details()
            failures.append(failure)
            continue
        job["index"] = index
        jobs.append(job)

    if not jobs:
        raise ToolError(
            f"None of the {len(decks)} ensemble members could be submitted.\n\n"
            + "\n\n".join(
                f"[{f['index']}] {f['deck_path']}: {f['error_type']}: {f['error']}"
                for f in failures
            )
        )
    result: dict[str, Any] = {
        "ensemble_id": ensemble_id,
        "num_members": len(decks),
        "num_submitted": len(jobs),
        "num_failed": len(failures),
        "job_ids": [j["job_id"] for j in jobs],
        "jobs": jobs,
        "failures": failures,
        "note": "Use job_status with the ensemble_id (all members) or with a single job_id.",
    }
    if failures:
        result["note"] = (
            f"{len(failures)} of {len(decks)} members were NOT submitted, see failures. "
            + result["note"]
        )
    return result


def tool_job_status(arguments: dict[str, Any]) -> dict[str, Any]:
    cluster = get_cluster()
    job_id = str(arguments.get("job_id", "")).strip()
    timeout = float(arguments.get("timeout_seconds", 0) or 0)
    interval = max(0.2, float(arguments.get("poll_interval_seconds", 5) or 5))
    if timeout < 0:
        raise ToolError(f"timeout_seconds must be >= 0, got {timeout}")
    started = time.monotonic()
    while True:
        result = cluster.job_status(job_id)
        waited = time.monotonic() - started
        if result["finished"] or waited >= timeout:
            break
        time.sleep(min(interval, max(0.0, timeout - waited)))
    if result.get("found"):
        result["waited_seconds"] = round(waited, 1)
        result["timed_out"] = bool(timeout > 0 and not result["finished"])
        if result["timed_out"]:
            result["note"] = (
                f"Still {result['state']} after waiting {timeout:g} s; the job keeps going. "
                "Call job_status again."
            )
    return result


def tool_cancel_job(arguments: dict[str, Any]) -> dict[str, Any]:
    job_id = str(arguments.get("job_id", "")).strip()
    if not job_id:
        raise ToolError(
            "job_id is required: a job id from submit_job or an ensemble_id from submit_ensemble"
        )
    return get_cluster().cancel(job_id)


def tool_list_job_output_files(arguments: dict[str, Any]) -> dict[str, Any]:
    return get_cluster().list_output_files(str(arguments.get("job_id", "")).strip())


def tool_flow_options(arguments: dict[str, Any]) -> dict[str, Any]:
    local_enabled = settings.config().local.enabled
    where = arguments.get("where") or ("local" if local_enabled else "cluster")
    if where == "local" and not local_enabled:
        raise ToolError(
            "Runs on this machine are disabled in the configuration (local.enabled is false), so "
            "there is no local flow to describe. Use where='cluster'."
        )
    if where == "local":
        options = FlowOptions(LocalRunner(), str(check_flow()))
    elif where == "cluster":
        cluster = get_cluster()
        options = FlowOptions(
            cluster.runner, cluster.config.flow_binary, cluster.config.setup_commands
        )
    else:
        raise ToolError(f"where must be 'local' or 'cluster', got {where!r}")
    result = options(arguments.get("pattern"))
    result["where"] = where
    if where == "cluster":
        result["hostname"] = get_cluster().config.hostname
    return result
