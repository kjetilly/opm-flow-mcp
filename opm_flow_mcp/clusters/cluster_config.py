from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..runners.ssh_runner import ssh_option_lines
from .path_map import PathMap, PathMapping

SCHEDULERS = ("slurm", "lsf", "local")
# The plugin root: the directory that holds opm_flow_mcp/ (the project directory in a checkout).
# A relative ssh_config is taken relative to it, as a relative local.flow_binary is
# (settings.plugin_relative), which is where package-for-dist.py puts the bundled copy.
PLUGIN_ROOT = Path(__file__).resolve().parents[2]


class ConfigError(Exception):
    """The cluster configuration file is missing, unreadable or invalid."""


@dataclass
class Queue:
    name: str
    cores_per_node: int
    memory_gb_per_node: float | None = None
    max_wall_time_minutes: int | None = None
    description: str | None = None
    submit_args: list[str] = field(default_factory=list)

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "cores_per_node": self.cores_per_node,
            "max_nodes_per_job": 1,
        }
        for key in ("memory_gb_per_node", "max_wall_time_minutes", "description"):
            if getattr(self, key) is not None:
                out[key] = getattr(self, key)
        if self.submit_args:
            out["submit_args"] = self.submit_args
        return out


@dataclass
class ClusterConfig:
    """One execution target: a host (or this machine), its queueing system and its queues."""

    scheduler: str
    queues: list[Queue]
    hostname: str | None = None
    enforce_ssh_user: bool = False
    default_queue: str | None = None
    flow_binary: str = "flow"
    mpi_command: list[str] = field(default_factory=lambda: ["mpirun", "-np", "{cores}"])
    python: str | None = None  # no longer used; accepted so older files still load
    ssh_command: str | None = None  # no longer used (fabric connects); accepted as python is
    ssh_options: list[str] | None = None
    ssh_config: str | None = None
    shell_init: str | None = None
    login_shell: bool = True
    setup_commands: list[str] = field(default_factory=list)
    work_dir: str | None = None
    command_timeout_seconds: float = 60.0
    path_map: PathMap = field(default_factory=PathMap)
    source: str = "<built-in local default>"

    @property
    def target(self) -> str:
        return f"{self.scheduler}@{self.hostname or 'localhost'}"

    def effective_default_queue(self) -> str | None:
        return self.default_queue or (
            self.queues[0].name if len(self.queues) == 1 else None
        )

    # -- loading --

    @classmethod
    def local_default(cls, flow_binary: str, work_dir: str) -> ClusterConfig:
        """Used without a configuration file: jobs run on this machine, no queueing system."""
        return cls(
            scheduler="local",
            default_queue="local",
            flow_binary=flow_binary,
            work_dir=work_dir,
            queues=[
                Queue(
                    "local",
                    os.cpu_count() or 1,
                    description="This machine, no queueing system",
                )
            ],
        )

    @classmethod
    def from_file(cls, path: str | os.PathLike[str]) -> ClusterConfig:
        p = Path(path).expanduser()
        try:
            text = p.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(
                f"Cannot read the cluster configuration file {p}: {exc}"
            ) from exc
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError(
                f"The cluster configuration file {p} is not valid JSON: {exc}"
            ) from exc
        return cls.from_dict(data, str(p))

    @classmethod
    def from_dict(cls, data: Any, source: str) -> ClusterConfig:
        return _Parser(source).parse(data)


_TOP_KEYS = {
    "hostname",
    "scheduler",
    "queues",
    "default_queue",
    "flow_binary",
    "mpi_command",
    "python",
    "ssh_command",
    "enforce_ssh_user",
    "ssh_options",
    "ssh_config",
    "shell_init",
    "login_shell",
    "setup_commands",
    "work_dir",
    "command_timeout_seconds",
    "path_map",
}
_QUEUE_KEYS = {
    "name",
    "cores_per_node",
    "memory_gb_per_node",
    "max_wall_time_minutes",
    "description",
    "submit_args",
}


class _Parser:
    """Validates the decoded JSON; every problem is reported with the file name and the key."""

    def __init__(self, source: str) -> None:
        self.source = source

    def expect(self, cond: bool, message: str) -> None:
        if not cond:
            raise ConfigError(f"Invalid cluster configuration {self.source}: {message}")

    def str_list(self, value: Any, key: str) -> list[str]:
        self.expect(
            isinstance(value, list) and all(isinstance(v, str) for v in value),
            f"{key!r} must be a list of strings, got {value!r}",
        )
        return list(value)

    def ssh_config(self, value: Any) -> str:
        """The ssh configuration file (read instead of ~/.ssh/config, as with `ssh -F`), as an
        absolute path. A relative path is relative to the plugin root; the file must exist."""
        self.expect(
            isinstance(value, str) and value.strip() != "",
            f"'ssh_config' must be the path of an ssh configuration file, got {value!r}",
        )
        path = Path(value.strip()).expanduser()
        if not path.is_absolute():
            path = PLUGIN_ROOT / path
        self.expect(
            path.is_file(),
            f"'ssh_config' is {value!r}, but there is no file {path}"
            + (
                ""
                if Path(value.strip()).expanduser().is_absolute()
                else f" (a relative path is relative to the plugin root {PLUGIN_ROOT})"
            ),
        )
        return str(path)

    def hostname(self, value: str) -> str:
        """The ssh destination `host` or `user@host`, without surrounding blanks. Checked here
        because a bad one (e.g. "@host", whose user name is empty, or "-host", which ssh takes
        for an option) otherwise fails later, as a connection error that does not name it."""
        host = value.strip()
        user, at, name = host.rpartition("@")
        self.expect(
            not host.startswith("-"),
            f"'hostname' {value!r} starts with '-', which ssh takes for an option",
        )
        self.expect(
            all(ch.isprintable() and not ch.isspace() for ch in host),
            f"'hostname' {value!r} contains blanks or invisible characters",
        )
        self.expect(
            not at or (user != "" and name != ""),
            f"'hostname' {value!r} has an empty "
            + ("user name before" if user == "" else "host name after")
            + " '@'. Write \"host\" or "
            "\"user@host\"; to log in as the user running this server, write the host alone "
            "and set 'enforce_ssh_user' to true.",
        )
        return host

    def queue(self, q: Any, where: str, names: list[str]) -> Queue:
        self.expect(isinstance(q, dict), f"{where} must be an object")
        unknown = sorted(set(q) - _QUEUE_KEYS)
        self.expect(
            not unknown,
            f"{where} has unknown key(s) {unknown}; allowed keys are {sorted(_QUEUE_KEYS)}",
        )
        self.expect(
            isinstance(q.get("name"), str) and q["name"] != "",
            f"{where}.name must be a non-empty string",
        )
        cores = q.get("cores_per_node")
        self.expect(
            isinstance(cores, int) and not isinstance(cores, bool) and cores >= 1,
            f"{where}.cores_per_node must be a positive integer, got {cores!r}",
        )
        mem = q.get("memory_gb_per_node")
        self.expect(
            mem is None or (isinstance(mem, (int, float)) and mem > 0),
            f"{where}.memory_gb_per_node must be a positive number",
        )
        wall = q.get("max_wall_time_minutes")
        self.expect(
            wall is None or (isinstance(wall, int) and wall > 0),
            f"{where}.max_wall_time_minutes must be a positive integer",
        )
        desc = q.get("description")
        self.expect(
            desc is None or isinstance(desc, str),
            f"{where}.description must be a string",
        )
        self.expect(q["name"] not in names, f"queue name {q['name']!r} is used twice")
        return Queue(
            q["name"],
            cores,
            mem,
            wall,
            desc,
            self.str_list(q.get("submit_args", []), f"{where}.submit_args"),
        )

    def parse(self, data: Any) -> ClusterConfig:
        self.expect(isinstance(data, dict), "the top level must be a JSON object")
        unknown = sorted(set(data) - _TOP_KEYS)
        self.expect(
            not unknown,
            f"unknown key(s) {unknown}; allowed keys are {sorted(_TOP_KEYS)}",
        )
        scheduler = data.get("scheduler")
        self.expect(
            scheduler in SCHEDULERS,
            f"'scheduler' must be one of {list(SCHEDULERS)}, got {scheduler!r}",
        )
        hostname = data.get("hostname")
        self.expect(
            hostname is None or (isinstance(hostname, str) and hostname.strip() != ""),
            "'hostname' must be a non-empty string, or null/absent to run the commands on this machine",
        )
        if hostname is not None:
            hostname = self.hostname(hostname)

        raw_queues = data.get("queues")
        self.expect(
            isinstance(raw_queues, list) and len(raw_queues) > 0,
            "'queues' must be a non-empty list",
        )
        queues: list[Queue] = []
        for i, q in enumerate(raw_queues):
            queues.append(self.queue(q, f"queues[{i}]", [x.name for x in queues]))
        names = [q.name for q in queues]
        default_queue = data.get("default_queue")
        self.expect(
            default_queue is None or default_queue in names,
            f"'default_queue' {default_queue!r} is not one of the configured queues {names}",
        )

        config = ClusterConfig(
            scheduler=scheduler,
            queues=queues,
            hostname=hostname,
            default_queue=default_queue,
            source=self.source,
        )
        for key in ("flow_binary", "python", "ssh_command", "shell_init", "work_dir"):
            if data.get(key) is not None:
                self.expect(
                    isinstance(data[key], str) and data[key].strip() != "",
                    f"{key!r} must be a non-empty string",
                )
                # A stray blank around a path (" /reservoir/runs") would become part of every path.
                setattr(config, key, data[key].strip())
        for key in ("mpi_command", "ssh_options", "setup_commands"):
            if data.get(key) is not None:
                setattr(config, key, self.str_list(data[key], key))
        if config.ssh_options is not None:
            try:  # there is no ssh command line: each option must have a configuration line
                ssh_option_lines(config.ssh_options)
            except ValueError as exc:
                self.expect(False, f"'ssh_options': {exc}")
        if data.get("ssh_config") is not None:
            config.ssh_config = self.ssh_config(data["ssh_config"])
        for key in ("login_shell", "enforce_ssh_user"):
            if data.get(key) is not None:
                self.expect(
                    isinstance(data[key], bool), f"{key!r} must be true or false"
                )
                setattr(config, key, data[key])
        if data.get("command_timeout_seconds") is not None:
            t = data["command_timeout_seconds"]
            self.expect(
                isinstance(t, (int, float)) and t > 0,
                "'command_timeout_seconds' must be a positive number",
            )
            config.command_timeout_seconds = float(t)

        raw_map = data.get("path_map", [])
        self.expect(
            isinstance(raw_map, list),
            '\'path_map\' must be a list of {"local": ..., "remote": ...} objects',
        )
        mappings: list[PathMapping] = []
        for i, m in enumerate(raw_map):
            self.expect(
                isinstance(m, dict)
                and set(m) == {"local", "remote"}
                and all(isinstance(v, str) and v != "" for v in m.values()),
                f"path_map[{i}] must be an object with non-empty string keys 'local' and 'remote', got {m!r}",
            )
            self.expect(
                m["remote"].strip().startswith("/"),
                f"path_map[{i}].remote must be an absolute path, got {m['remote']!r}",
            )
            mappings.append(PathMapping(m["local"].strip(), m["remote"].strip()))
        config.path_map = PathMap(mappings)
        return config
