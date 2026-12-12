from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .clusters.cluster_config import ClusterConfig, ConfigError

# What reads the output files for the output tools (see ext/output/readers.py); scripts/launch.py and
# package-for-dist.py install requirements-<reader>.txt for it. Keep in sync with
# OUTPUT_READERS in scripts/launch.py.
OUTPUT_READERS = ("none", "opm", "resdata")
DEFAULT_OUTPUT_READER = "opm"


@dataclass
class LocalConfig:
    """Runs on the machine the server itself runs on."""

    enabled: bool = True
    flow_binary: str | None = None  # None: OPM_FLOW_BINARY or the built-in default


@dataclass
class ServerConfig:
    """The server's configuration file (OPM_MCP_CONFIG), with three optional keys:

        "local"          {"enabled": true|false, "flow_binary": "/path/to/flow"}
                         (a relative flow_binary such as "flow/bin/flow" is relative to the
                         plugin root, the directory that holds opm_flow_mcp/)
        "cluster"        host, scheduler, queues, path map (see ClusterConfig)
        "output_reader"  "opm" (default), "resdata" or "none": the package that reads the
                         output files for the output tools, "none" for no output tools

    Without a file, local runs are enabled, no cluster is configured and opm reads the output.
    """

    local: LocalConfig = field(default_factory=LocalConfig)
    cluster: ClusterConfig | None = None
    output_reader: str = DEFAULT_OUTPUT_READER
    source: str = "<no configuration file>"

    @classmethod
    def from_file(cls, path: str | os.PathLike[str]) -> ServerConfig:
        p = Path(path).expanduser()
        try:
            text = p.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"Cannot read the configuration file {p}: {exc}") from exc
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError(
                f"The configuration file {p} is not valid JSON: {exc}"
            ) from exc
        return cls.from_dict(data, str(p))

    @classmethod
    def from_dict(cls, data: Any, source: str) -> ServerConfig:
        def expect(cond: bool, message: str) -> None:
            if not cond:
                raise ConfigError(f"Invalid configuration {source}: {message}")

        expect(isinstance(data, dict), "the top level must be a JSON object")
        unknown = sorted(set(data) - {"local", "cluster", "output_reader"})
        hint = (
            " Cluster settings such as 'scheduler' and 'queues' belong inside a \"cluster\" object."
            if {"scheduler", "queues", "hostname"} & set(unknown)
            else ""
        )
        expect(
            not unknown,
            f"unknown top-level key(s) {unknown}; allowed are 'local', 'cluster' and "
            f"'output_reader'.{hint}",
        )
        reader = data.get("output_reader", DEFAULT_OUTPUT_READER)
        expect(
            reader in OUTPUT_READERS,
            f"'output_reader' must be one of {', '.join(repr(r) for r in OUTPUT_READERS)}, not {reader!r}",
        )

        local = LocalConfig()
        raw = data.get("local")
        if raw is not None:
            expect(isinstance(raw, dict), "'local' must be an object")
            unknown = sorted(set(raw) - {"enabled", "flow_binary"})
            expect(
                not unknown,
                f"'local' has unknown key(s) {unknown}; allowed are 'enabled' and 'flow_binary'",
            )
            expect(
                isinstance(raw.get("enabled", True), bool),
                "'local.enabled' must be true or false",
            )
            flow = raw.get("flow_binary")
            expect(
                flow is None or (isinstance(flow, str) and flow != ""),
                "'local.flow_binary' must be the path of the flow executable",
            )
            local = LocalConfig(enabled=raw.get("enabled", True), flow_binary=flow)

        cluster = None
        if data.get("cluster") is not None:
            cluster = ClusterConfig.from_dict(
                data["cluster"], f"{source} (section 'cluster')"
            )
        expect(
            local.enabled or cluster is not None,
            "local runs are disabled ('local.enabled' is false) and there is no 'cluster' section, "
            "so the server could not run anything",
        )
        return cls(local=local, cluster=cluster, output_reader=reader, source=source)

    def describe_mode(self) -> str:
        """One or two sentences on where simulations can run, for the model and for list_queues."""
        if self.cluster is not None:
            c = self.cluster
            where = f"on host {c.hostname}" if c.hostname else "on this machine"
            cluster = (
                f"A cluster is configured: {c.scheduler.upper()} {where}, queues "
                f"{[q.name for q in c.queues]}. Use list_queues, submit_job / submit_ensemble, "
                "job_status, cancel_job and list_job_output_files for it."
            )
            if self.local.enabled:
                return (
                    cluster + " Runs on this machine are also available with run_deck."
                )
            return cluster + (
                " Runs on this machine are DISABLED in the configuration: run_deck is not "
                "available and flow_options only describes the cluster's flow."
            )
        return (
            "NO CLUSTER IS CONFIGURED: every simulation runs on this machine. run_deck starts flow "
            "directly; submit_job and submit_ensemble also run on this machine, as background processes "
            "in a single pseudo-queue named 'local' with no queueing system. To use a SLURM or LSF "
            "cluster, the user must add a 'cluster' section to the configuration file (OPM_MCP_CONFIG)."
        )
