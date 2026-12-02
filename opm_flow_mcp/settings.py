"""Locations the server takes from environment variables (see the package docstring)."""

from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path

from .clusters.cluster_config import ConfigError
from .server_config import ServerConfig

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PACKAGE_DIR.parent
DEFAULT_FLOW = PROJECT_DIR.parent / "build" / "opm-simulators" / "bin" / "flow"
DEFAULT_OPMI = PROJECT_DIR.parent / "build" / "opm-common" / "bin" / "opmi"
DEFAULT_OPM_PYTHON = PROJECT_DIR.parent / "build" / "opm-common" / "python"
DEFAULT_LOG_FILE = PROJECT_DIR / "logs" / "opm_flow_mcp.log"


_config: ServerConfig | None = None
_config_lock = threading.Lock()


def config_file() -> str | None:
    return os.environ.get("OPM_MCP_CONFIG") or None


def config() -> ServerConfig:
    """The server configuration, read on first use. A broken file raises ConfigError on every
    call, so each tool that needs the configuration reports the problem in full."""
    global _config
    with _config_lock:
        if _config is None:
            path = config_file()
            _config = ServerConfig.from_file(path) if path else ServerConfig()
        return _config


def flow_binary() -> Path:
    """flow on this machine: local.flow_binary of the configuration file, else OPM_FLOW_BINARY,
    else the build directory next to this project."""
    try:
        configured = config().local.flow_binary
    except ConfigError:
        configured = None
    return Path(configured or os.environ.get("OPM_FLOW_BINARY", str(DEFAULT_FLOW))).expanduser().resolve()


def opmi_binary() -> Path:
    return Path(os.environ.get("OPM_OPMI_BINARY", str(DEFAULT_OPMI))).expanduser().resolve()


def work_root() -> Path:
    root = os.environ.get("OPM_MCP_WORKDIR")
    path = Path(root).expanduser() if root else Path(tempfile.gettempdir()) / "opm_flow_mcp"
    path.mkdir(parents=True, exist_ok=True)
    return path


def log_file() -> Path:
    return Path(os.environ.get("OPM_MCP_LOG_FILE", str(DEFAULT_LOG_FILE))).expanduser().resolve()


def job_store() -> Path:
    default = log_file().parent / "opm_flow_mcp_jobs.json"
    return Path(os.environ.get("OPM_MCP_JOB_STORE", str(default))).expanduser().resolve()
