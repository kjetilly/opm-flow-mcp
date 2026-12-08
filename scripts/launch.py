#!/usr/bin/env python3
"""Launcher for the OPM Flow MCP server (standard library only). Any MCP client can use it as
the stdio command:  python3 /path/to/opm-flow-mcp/scripts/launch.py

Creates a virtual environment, installs requirements.txt (and, as far as possible,
requirements-optional.txt) into it with pip, and then runs the server (`python -m opm_flow_mcp`)
with that environment's Python. The installation is repeated only when a requirements file or the
Python version changes.

    launch.py                  install if needed, then run the MCP server on stdio
    launch.py --install-only   install if needed and exit
    launch.py --reinstall      throw the environment away and install again, then exit
    launch.py --data-dir DIR   where the environment, install.log and the server's logs go
    launch.py --config FILE    the server's configuration file (instead of $OPM_MCP_CONFIG)
    launch.py --quiet          print only errors

The data directory is --data-dir, else $OPM_MCP_DATA_DIR, else a per-user directory
(~/.local/share/opm-flow-mcp or $XDG_DATA_HOME/opm-flow-mcp, ~/Library/Application Support/
opm-flow-mcp on macOS, %LOCALAPPDATA%\\opm-flow-mcp on Windows). stdout belongs to the MCP
protocol, so everything this script and pip print goes to stderr and to install.log in the data
directory.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

MIN_PYTHON = (3, 12)
ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS = ROOT / "requirements.txt"
OPTIONAL = ROOT / "requirements-optional.txt"
LOCK_TIMEOUT_SECONDS = 900.0

quiet = False


def say(message: str) -> None:
    if not quiet:
        print(f"[opm-flow-mcp] {message}", file=sys.stderr, flush=True)


def fail(message: str) -> "None":
    print(f"[opm-flow-mcp] ERROR: {message}", file=sys.stderr, flush=True)
    raise SystemExit(1)


def default_data_dir() -> Path:
    home = Path.home()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
    return base / "opm-flow-mcp"


def is_set(value: str | None) -> bool:
    """A harness may pass an unset option as an empty string or as its unexpanded placeholder."""
    return bool(value and value.strip() and "${" not in value)


def data_dir(argument: str | None) -> Path:
    env = os.environ.get("OPM_MCP_DATA_DIR")
    chosen = argument if is_set(argument) else env if is_set(env) else None
    path = Path(chosen).expanduser().resolve() if chosen else default_data_dir()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        fail(f"cannot create the data directory {path}: {exc}. Choose another with --data-dir "
             f"or OPM_MCP_DATA_DIR.")
    return path


def venv_python(venv: Path) -> Path:
    if os.name == "nt":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def wanted_stamp() -> str:
    digest = hashlib.sha256(REQUIREMENTS.read_bytes() + b"\0" + OPTIONAL.read_bytes()).hexdigest()
    return f"python {sys.version_info.major}.{sys.version_info.minor} requirements {digest}\n"


def is_installed(data: Path) -> bool:
    stamp = data / "venv.stamp"
    return (venv_python(data / "venv").is_file() and stamp.is_file()
            and stamp.read_text() == wanted_stamp())


class Lock:
    """Only one process installs at a time (several sessions may start together). A lock file
    older than LOCK_TIMEOUT_SECONDS is taken to be left over from a killed installation."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __enter__(self) -> "Lock":
        waited = False
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                except FileNotFoundError:
                    continue
                if age > LOCK_TIMEOUT_SECONDS:
                    self.path.unlink(missing_ok=True)
                    continue
                if not waited:
                    say("another process is installing the dependencies, waiting for it ...")
                    waited = True
                time.sleep(0.5)

    def __exit__(self, *exc: object) -> None:
        self.path.unlink(missing_ok=True)


def run_logged(cmd: list[str], log: Path, what: str, check: bool = True) -> int:
    """Run cmd with its output appended to the log (and copied to stderr unless quiet)."""
    with log.open("a") as out:
        out.write(f"\n$ {' '.join(cmd)}\n")
        out.flush()
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, errors="replace")
        tail: list[str] = []
        assert proc.stdout is not None
        for line in proc.stdout:
            out.write(line)
            tail = (tail + [line])[-30:]
            if not quiet:
                sys.stderr.write(line)
        rc = proc.wait()
    if rc != 0 and check:
        if quiet:
            sys.stderr.write("".join(tail))
        fail(f"{what} failed with exit code {rc}. Command: {' '.join(cmd)}. Full output: {log}")
    return rc


def optional_requirements() -> list[str]:
    lines = (line.split("#", 1)[0].strip() for line in OPTIONAL.read_text().splitlines())
    return [line for line in lines if line]


def install(data: Path, force: bool = False) -> None:
    venv = data / "venv"
    stamp = data / "venv.stamp"
    log = data / "install.log"
    with Lock(data / "install.lock"):
        if not force and is_installed(data):
            return
        stamp.unlink(missing_ok=True)
        say(f"creating virtual environment in {venv} (Python {sys.version.split()[0]})")
        log.write_text(f"{time.strftime('%Y-%m-%d %H:%M:%S')} installing with {sys.executable}\n")
        run_logged([sys.executable, "-m", "venv", "--clear", str(venv)], log,
                   "Creating the virtual environment (on Debian/Ubuntu, install python3-venv)")
        python = str(venv_python(venv))
        say(f"installing {REQUIREMENTS.name} with pip (log: {log})")
        run_logged([python, "-m", "pip", "install", "--disable-pip-version-check",
                    "--upgrade", "pip"], log, "Upgrading pip")
        run_logged([python, "-m", "pip", "install", "--disable-pip-version-check",
                    "-r", str(REQUIREMENTS)], log, "pip install -r requirements.txt")
        for requirement in optional_requirements():
            rc = run_logged([python, "-m", "pip", "install", "--disable-pip-version-check",
                             requirement], log, f"pip install {requirement}", check=False)
            if rc != 0:
                message = (f"WARNING: optional package {requirement!r} could not be installed for "
                           f"Python {sys.version.split()[0]} (pip exit code {rc}); the tools that "
                           f"need it will report an error. Details: {log}")
                with log.open("a") as out:
                    out.write(message + "\n")
                say(message)
        stamp.write_text(wanted_stamp())
        say("dependencies installed")


def server_environment(data: Path, config: str | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("OPM_MCP_CONFIG", "OPM_FLOW_BINARY"):
        if not is_set(env.get(key)):
            env.pop(key, None)
    if is_set(config):
        env["OPM_MCP_CONFIG"] = str(Path(config.strip()).expanduser().resolve())
    env["OPM_MCP_DATA_DIR"] = str(data)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT), env.get("PYTHONPATH", "")) if p)
    env.pop("PYTHONHOME", None)
    return env


def main() -> None:
    global quiet
    parser = argparse.ArgumentParser(description="Install the dependencies of the OPM Flow MCP "
                                     "server into a virtual environment and run the server.")
    parser.add_argument("--install-only", action="store_true", help="install if needed and exit")
    parser.add_argument("--reinstall", action="store_true", help="install from scratch and exit")
    parser.add_argument("--data-dir", help="directory for the environment and the logs")
    parser.add_argument("--config", help="the server's configuration file (JSON, see "
                        "config.example.json); wins over OPM_MCP_CONFIG")
    parser.add_argument("--quiet", action="store_true", help="print only errors")
    saved, sys.stdout = sys.stdout, sys.stderr  # argparse must not write to the MCP channel
    try:
        args = parser.parse_args()
    finally:
        sys.stdout = saved
    quiet = args.quiet
    if sys.version_info < MIN_PYTHON:
        fail(f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer is required, but {sys.executable} "
             f"is {sys.version.split()[0]}. Start this script with a newer Python.")
    data = data_dir(args.data_dir)
    if args.reinstall:
        install(data, force=True)
        return
    if not is_installed(data):
        install(data)
    if args.install_only:
        return
    python = str(venv_python(data / "venv"))
    cmd = [python, "-m", "opm_flow_mcp"]
    env = server_environment(data, args.config)
    if os.name == "nt":
        raise SystemExit(subprocess.call(cmd, env=env))
    os.execve(python, cmd, env)


if __name__ == "__main__":
    main()
