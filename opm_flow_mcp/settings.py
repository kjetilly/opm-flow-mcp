"""Resolve server paths and settings from the configuration file and environment variables."""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
from pathlib import Path

from .clusters.cluster_config import ConfigError
from .server_config import DEFAULT_OUTPUT_READER, ServerConfig

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PACKAGE_DIR.parent
DEFAULT_FLOW = PROJECT_DIR.parent / "build" / "opm-simulators" / "bin" / "flow"
DEFAULT_OPMI = PROJECT_DIR.parent / "build" / "opm-common" / "bin" / "opmi"
DEFAULT_OPM_PYTHON = PROJECT_DIR.parent / "build" / "opm-common" / "python"


def state_dir() -> Path:
    """Where logs and the job store go by default: OPM_MCP_DATA_DIR (set by scripts/launch.py,
    which keeps its virtual environment there too), else the project directory."""
    data = os.environ.get("OPM_MCP_DATA_DIR")
    return Path(data).expanduser() if data else PROJECT_DIR


def find_binary(configured: str | None, default: Path, name: str) -> Path:
    """An explicitly configured path wins (a bare name is looked up on PATH); else the build
    directory next to this project; else `name` on PATH. A path that does not exist is returned
    as is, so the error names it."""
    if configured:
        if os.sep not in configured and (os.altsep or os.sep) not in configured:
            found = shutil.which(configured)
            if found:
                return Path(found).resolve()
        return Path(configured).expanduser().resolve()
    if not default.is_file():
        found = shutil.which(name)
        if found:
            return Path(found).resolve()
    return default.resolve()


_config: ServerConfig | None = None
_config_lock = threading.Lock()


def config_file() -> str | None:
    """OPM_MCP_CONFIG, else config.json in OPM_MCP_DATA_DIR if there is one (for harnesses that
    cannot pass environment variables or options to the server)."""
    explicit = os.environ.get("OPM_MCP_CONFIG")
    if explicit:
        return explicit
    data = os.environ.get("OPM_MCP_DATA_DIR")
    if data:
        default = Path(data).expanduser() / "config.json"
        if default.is_file():
            return str(default)
    return None


def config() -> ServerConfig:
    """The server configuration, read on first use. A broken file raises ConfigError on every
    call, so each tool that needs the configuration reports the problem in full."""
    global _config
    with _config_lock:
        if _config is None:
            path = config_file()
            _config = ServerConfig.from_file(path) if path else ServerConfig()
        return _config


def plugin_relative(path: str) -> str:
    """A relative path with a directory part (flow/bin/flow) is taken relative to the plugin
    root, the directory that holds opm_flow_mcp/ (the project directory in a checkout); a bare
    name (flow) is left alone, for a lookup on PATH, and so is an absolute path."""
    if os.sep not in path and (os.altsep or os.sep) not in path:
        return path
    expanded = Path(path).expanduser()
    return str(expanded if expanded.is_absolute() else PROJECT_DIR / expanded)


def flow_binary() -> Path:
    """flow on this machine: local.flow_binary of the configuration file (relative to the plugin
    root, see plugin_relative), else OPM_FLOW_BINARY, else the build directory next to this
    project, else `flow` on PATH."""
    try:
        configured = config().local.flow_binary
    except ConfigError:
        configured = None
    if configured:
        configured = plugin_relative(configured)
    return find_binary(
        configured or os.environ.get("OPM_FLOW_BINARY"), DEFAULT_FLOW, "flow"
    )


def output_reader() -> str:
    """output_reader of the configuration file: "opm", "resdata" or "none". A broken file
    counts as none given (the default, as scripts/launch.py also takes it)."""
    try:
        return config().output_reader
    except ConfigError:
        return DEFAULT_OUTPUT_READER


def opmi_binary() -> Path:
    return find_binary(os.environ.get("OPM_OPMI_BINARY"), DEFAULT_OPMI, "opmi")


def work_root() -> Path:
    root = os.environ.get("OPM_MCP_WORKDIR")
    path = (
        Path(root).expanduser()
        if root
        else Path(tempfile.gettempdir()) / "opm_flow_mcp"
    )
    path.mkdir(parents=True, exist_ok=True)
    return path


def log_file() -> Path:
    default = state_dir() / "logs" / "opm_flow_mcp.log"
    return Path(os.environ.get("OPM_MCP_LOG_FILE") or default).expanduser().resolve()


def job_store() -> Path:
    default = log_file().parent / "opm_flow_mcp_jobs.json"
    return Path(os.environ.get("OPM_MCP_JOB_STORE") or default).expanduser().resolve()
