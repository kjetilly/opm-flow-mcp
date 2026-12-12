from __future__ import annotations

import logging
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

from ..runners import CommandError, RemoteFileError, RemoteFiles, get_runner
from ..runners.ssh_runner import default_username
from .base_submitter import BaseSubmitter, Runner
from .cluster_config import ClusterConfig, ConfigError, Queue
from .get_submitter import get_submitter
from .job import FINAL_STATES, JobError, JobSpec
from .job_monitor import JobMonitor
from .job_registry import JobRegistry
from .job_script import JobScript
from .path_map import normalize

logger = logging.getLogger("opm_flow_mcp.clusters")


class Cluster:
    """The configured execution target, assembled from its parts:

        runner      how commands are executed (locally or through ssh)
        submitter   the queueing system (SLURM, LSF, or none)
        files       file access where the jobs run
        registry    the jobs submitted through this server
        monitor     job states from the scheduler and the jobs' status files

    Runner and submitter can be passed in (tests do); by default they follow the configuration.
    """

    def __init__(
        self,
        config: ClusterConfig,
        *,
        store: Path | None = None,
        runner: Runner | None = None,
        submitter: BaseSubmitter | None = None,
    ) -> None:
        self.config = config
        self.runner = runner or get_runner(
            config.hostname,
            timeout=config.command_timeout_seconds,
            ssh_command=config.ssh_command,
            ssh_options=config.ssh_options,
            ssh_config=config.ssh_config,
            shell_init=config.shell_init,
            login_shell=config.login_shell,
            username=self.ssh_username(config),
        )
        self.submitter = submitter or get_submitter(config.scheduler, self.runner)
        # Directories that path_map maps to this machine are listed here, not on the host.
        self.files = RemoteFiles(
            self.runner, local=config.hostname is None, to_local=self.to_local
        )
        self.registry = JobRegistry(config.target, store)
        self.monitor = JobMonitor(self.submitter, self.files, self.registry)
        self.job_script = JobScript(config.setup_commands)

    @staticmethod
    def ssh_username(config: ClusterConfig) -> str | None:
        """The user ssh logs in as: this machine's user with cluster.enforce_ssh_user (ssh
        <user>@<hostname>), else None (ssh picks the user). Raises ConfigError when the user is
        to be enforced but cannot be determined, instead of leaving ssh to guess."""
        if not config.enforce_ssh_user or not config.hostname or "@" in config.hostname:
            return None
        username = default_username()
        if username is None:
            raise ConfigError(
                f"'enforce_ssh_user' is true in {config.source}, but the user name on this "
                "machine could not be determined: none of the environment variables LOGNAME, "
                "USER, LNAME and USERNAME is set for the server, and the operating system did "
                "not give one either. Write the user into the hostname "
                f"(\"hostname\": \"<user>@{config.hostname}\"), or set 'enforce_ssh_user' to false."
            )
        return username

    # -- queues --

    def queue(self, name: str | None) -> Queue:
        names = [q.name for q in self.config.queues]
        name = name or self.config.effective_default_queue()
        if name is None:
            raise JobError(
                f"No queue given and no default_queue configured. Available queues: {names}"
            )
        for q in self.config.queues:
            if q.name == name:
                return q
        raise JobError(
            f"Unknown queue {name!r}. Queues configured in {self.config.source}: {names}"
        )

    def list_queues(self) -> dict[str, Any]:
        config = self.config
        result: dict[str, Any] = {
            "scheduler": config.scheduler,
            "hostname": config.hostname,
            "runs": self.files.where,
            "configuration_file": config.source,
            "default_queue": config.effective_default_queue(),
            "queues": [q.describe() for q in config.queues],
            "flow_binary": config.flow_binary,
            "path_map": config.path_map.describe(),
        }
        if config.ssh_config:
            result["ssh_config"] = config.ssh_config
        try:
            live = self.submitter.queue_info()
        except CommandError as exc:
            # The configured queues are still worth returning; the failure is reported in full.
            result["scheduler_query_error"] = exc.details()
            result["note"] = (
                "The queue list comes from the configuration file only: asking the scheduler "
                "failed, see scheduler_query_error."
            )
            return result
        if live is not None:
            result["scheduler_info_source"] = live["source"]
            known = live["queues"]
            for q in result["queues"]:
                q["scheduler_info"] = known.get(q["name"])
                if q["name"] not in known:
                    q["warning"] = (
                        f"The scheduler does not report a queue named {q['name']!r}; "
                        f"it reports {sorted(known)}. Submitting to it will probably fail."
                    )
            result["unconfigured_scheduler_queues"] = sorted(
                set(known) - {q["name"] for q in result["queues"]}
            )
        return result

    # -- paths --

    def to_remote(self, path: str, what: str) -> str:
        """The path on the execution host for a path given by the client."""
        mapped = self.config.path_map.to_remote(path)
        if mapped is not None:
            return mapped
        if self.config.hostname is None:
            return str(Path(path).expanduser().resolve())
        if normalize(path).startswith("/") and not normalize(path).startswith("//"):
            return normalize(
                path
            )  # already a server path, or the same path on both sides
        prefixes = [m.local for m in self.config.path_map.mappings]
        raise JobError(
            f"Cannot translate the {what} {path!r} to a path on {self.config.hostname}: it is not below any "
            f"'local' prefix of path_map in {self.config.source} (configured prefixes: {prefixes or 'none'}) "
            "and it is not an absolute server path starting with '/'."
        )

    def to_local(self, path: str) -> str | None:
        if self.config.hostname is None:
            return path
        return self.config.path_map.to_local(path)

    def _default_output_dir(self, deck: PurePosixPath) -> str:
        leaf = (
            f"{deck.stem}_job_{time.strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:6]}"
        )
        if self.config.work_dir:
            return normalize(self.config.work_dir).rstrip("/") + "/" + leaf
        return str(deck.parent / "opm_flow_mcp_runs" / leaf)

    # -- submission --

    def flow_command(
        self, cores: int, output_dir: str, deck: str, flow_args: list[str]
    ) -> list[str]:
        flow = [self.config.flow_binary, f"--output-dir={output_dir}", *flow_args, deck]
        if cores == 1:
            return flow
        return [
            a.replace("{cores}", str(cores)) for a in self.config.mpi_command
        ] + flow

    def _check_request(
        self, queue: Queue, cores: Any, wall_time_minutes: int | None
    ) -> None:
        if not isinstance(cores, int) or isinstance(cores, bool) or cores < 1:
            raise JobError(f"cores must be a positive integer, got {cores!r}")
        if cores > queue.cores_per_node:
            raise JobError(
                f"{cores} cores requested, but jobs are limited to one node and a node of queue {queue.name!r} "
                f"has {queue.cores_per_node} cores. Queues: "
                + ", ".join(
                    f"{q.name} ({q.cores_per_node} cores/node)"
                    for q in self.config.queues
                )
            )
        if wall_time_minutes is not None:
            if wall_time_minutes < 1:
                raise JobError(
                    f"wall_time_minutes must be positive, got {wall_time_minutes}"
                )
            limit = queue.max_wall_time_minutes
            if limit is not None and wall_time_minutes > limit:
                raise JobError(
                    f"wall_time_minutes={wall_time_minutes} exceeds the limit of queue "
                    f"{queue.name!r} ({limit} minutes)"
                )

    def submit(
        self,
        deck_path: str,
        cores: int,
        *,
        output_dir: str | None = None,
        queue: str | None = None,
        flow_args: list[str] | None = None,
        wall_time_minutes: int | None = None,
        ensemble_id: str | None = None,
    ) -> dict[str, Any]:
        """Submit one deck and register the job. Returns the job configuration, including job_id."""
        q = self.queue(queue)
        self._check_request(q, cores, wall_time_minutes)
        deck_path = (deck_path or "").strip()
        output_dir = (output_dir or "").strip() or None
        if not deck_path:
            raise JobError("deck_path is required")

        deck = self.to_remote(deck_path, "deck file")
        st = self.files.stat(deck)
        if not st["is_file"]:
            hint = (
                ""
                if deck == deck_path
                else f" (translated from {deck_path!r} with path_map)"
            )
            raise JobError(
                f"Deck file not found: {deck}{hint} (looked for it {self.files.where})."
                + (
                    " The path exists but is not a regular file."
                    if st["exists"]
                    else ""
                )
                + (f" ({st['error']})" if st.get("error") else "")
            )
        deck_posix = PurePosixPath(normalize(deck))
        out = (
            self.to_remote(output_dir, "output directory")
            if output_dir
            else self._default_output_dir(deck_posix)
        )
        try:
            self.files.mkdir(out)
        except RemoteFileError as exc:
            raise JobError(
                f"Cannot create the output directory {out} ({self.files.where}): "
                f"{exc.error_type}: {exc.error}"
            ) from exc

        base = out.rstrip("/\\") + "/" + deck_posix.stem
        name = f"opmflow-{deck_posix.stem}-{uuid.uuid4().hex[:8]}"
        command = self.flow_command(cores, out, deck, flow_args or [])
        status_file = base + ".job_status.json"
        spec = JobSpec(
            name=name,
            queue=q,
            cores=cores,
            wall_time_minutes=wall_time_minutes,
            script=self.job_script(
                name=name,
                command=command,
                workdir=str(deck_posix.parent),
                status_file=status_file,
            ),
            script_file=base + ".job.sh",
            log_file=base + ".job.log",
        )
        job_id = self.submitter(spec)

        job: dict[str, Any] = {
            "job_id": job_id,
            "scheduler": self.config.scheduler,
            "hostname": self.config.hostname,
            "queue": q.name,
            "cores": cores,
            "nodes": 1,
            "job_name": name,
            "deck_path": deck_path,
            "deck_on_host": deck,
            "output_dir": out,
            "output_dir_local": self.to_local(out),
            "flow_args": list(flow_args or []),
            "wall_time_minutes": wall_time_minutes,
            "command": command,
            "log_file": spec.log_file,
            "status_file": status_file,
            "dbg_file": base + ".DBG",
            "submitted_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "ensemble_id": ensemble_id,
        }
        self.registry.add(job)
        logger.info(
            "job %s submitted: queue=%s cores=%d deck=%s output_dir=%s",
            job_id,
            q.name,
            cores,
            deck,
            out,
        )
        return job

    # -- status --

    def describe_job(self, job_id: str, status: dict[str, Any]) -> dict[str, Any]:
        job = {
            k: v
            for k, v in self.registry[job_id].items()
            if k not in ("final_status", "target")
        }
        return {
            **job,
            "found": True,
            "state": status["state"],
            "finished": status["state"] in FINAL_STATES,
            "status": status,
        }

    def job_status(self, job_id: str) -> dict[str, Any]:
        """Status of a job or of all members of an ensemble; found=False (with the still active
        jobs) when the id was not issued by this server."""
        if job_id in self.registry:
            return self.describe_job(job_id, self.monitor.statuses([job_id])[job_id])
        members = self.registry.members(job_id)
        if members:
            statuses = self.monitor.statuses(members)
            jobs = [self.describe_job(j, statuses[j]) for j in members]
            counts: dict[str, int] = {}
            for j in jobs:
                counts[j["state"]] = counts.get(j["state"], 0) + 1
            finished = all(j["finished"] for j in jobs)
            if not finished:
                state = "running" if counts.get("running") else "pending"
            elif counts.get("completed") == len(jobs):
                state = "completed"
            else:
                state = "failed" if counts.get("failed") else "cancelled"
            return {
                "found": True,
                "ensemble_id": job_id,
                "state": state,
                "finished": finished,
                "state_counts": counts,
                "jobs": jobs,
            }
        return {
            "found": False,
            "job_id": job_id,
            "finished": True,  # nothing to wait for
            "explanation": (
                f"{job_id!r} is not the id of a job or ensemble submitted through this server "
                f"(target {self.config.target}). active_jobs lists the jobs submitted through "
                "this server that are still pending or running."
            ),
            "active_jobs": self.monitor.active(),
            "known_job_ids": sorted(self.registry.ids()),
        }

    # -- cancelling --

    def cancel(self, job_id: str) -> dict[str, Any]:
        """Cancel a job, or every member of an ensemble that has not ended yet. Jobs that already
        ended are left alone. A job cancelled here is reported as cancelled from then on, also
        where the scheduler calls it failed (LSF) or forgets it."""
        if job_id in self.registry:
            ids = [job_id]
        else:
            ids = self.registry.members(job_id)
            if not ids:
                active = [j["job_id"] for j in self.monitor.active()]
                raise JobError(
                    f"Unknown job or ensemble id {job_id!r}: it was not submitted through this server "
                    f"(target {self.config.target}). Jobs from this server that are still pending or "
                    f"running: {active or 'none'}"
                )
        before = self.monitor.statuses(ids)
        open_jobs = {
            j: self.registry[j] for j in ids if before[j]["state"] not in FINAL_STATES
        }
        answers = self.submitter.cancel(open_jobs) if open_jobs else {}
        requested_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        for j, answer in answers.items():
            if answer["requested"]:
                self.registry.update(j, cancel_requested_at=requested_at)
                logger.info("job %s: cancel requested (%s)", j, answer["message"])
            else:
                logger.warning("job %s: not cancelled: %s", j, answer["message"])
        after = self.monitor.statuses(ids)

        jobs = []
        for j in ids:
            answer = answers.get(j) or {
                "requested": False,
                "message": f"Not cancelled: the job had already ended ({before[j]['state']}).",
            }
            jobs.append(
                {
                    "job_id": j,
                    "state_before": before[j]["state"],
                    "cancel_requested": answer["requested"],
                    "message": answer["message"],
                    "state": after[j]["state"],
                    "finished": after[j]["state"] in FINAL_STATES,
                }
            )
        requested = [j for j in jobs if j["cancel_requested"]]
        if not requested:
            note = "Nothing was cancelled, see message."
        elif all(j["finished"] for j in requested):
            note = "Cancelled."
        else:
            note = (
                "The scheduler accepted the request; the job is reported as cancelled once it has stopped, "
                "usually within seconds. job_status with timeout_seconds waits for that."
            )
        if job_id in self.registry:
            return {**jobs[0], "note": note}
        return {
            "ensemble_id": job_id,
            "num_jobs": len(jobs),
            "num_cancel_requested": len(requested),
            "jobs": jobs,
            "note": note,
        }

    # -- output files --

    def list_output_files(self, job_id: str) -> dict[str, Any]:
        if job_id not in self.registry:
            raise JobError(
                f"Unknown job_id {job_id!r}. Jobs submitted through this server: "
                f"{sorted(self.registry.ids()) or 'none'}"
            )
        out = self.registry[job_id]["output_dir"]
        try:
            listing = self.files.list(out)
        except RemoteFileError as exc:
            raise JobError(
                f"Cannot list the output directory {out} of job {job_id} ({self.files.where}): "
                f"{exc.error_type}: {exc.error}"
            ) from exc
        local_dir = self.to_local(out)
        remote = self.config.hostname is not None
        files = []
        for f in listing:
            entry = {
                "name": f["name"],
                "size_bytes": f["size_bytes"],
                "modified": time.strftime(
                    "%Y-%m-%dT%H:%M:%S", time.localtime(f["modified"])
                ),
                "path": out.rstrip("/") + "/" + f["name"],
            }
            if f["is_dir"]:
                entry["is_dir"] = True
            if remote and local_dir is not None:
                sep = "\\" if "\\" in local_dir else "/"
                entry["local_path"] = local_dir.rstrip("/\\") + sep + f["name"]
            files.append(entry)
        result: dict[str, Any] = {
            "job_id": job_id,
            "output_dir": out,
            "hostname": self.config.hostname,
            "output_dir_local": local_dir,
            "num_files": len(files),
            "total_size_bytes": sum(f["size_bytes"] for f in files),
            "files": files,
        }
        if remote and local_dir is None:
            result["note"] = (
                f"The files are on {self.config.hostname}; no path_map entry covers {out}, so "
                "there is no local path for them."
            )
        return result
