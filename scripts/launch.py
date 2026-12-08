#!/usr/bin/env python3
"""Launcher for the OPM Flow MCP server (standard library only). Any MCP client can use it as
the stdio command:  python3 /path/to/opm-flow-mcp/scripts/launch.py

Creates a virtual environment, installs requirements.txt (and, if all of it can be installed,
requirements-optional.txt) into it with pip, and then runs the server (`python -m opm_flow_mcp`)
with that environment's Python. The installation is repeated only when a requirements file or the
Python version changes.

A plugin built by package-for-dist.py already has its packages, in site-packages/ next to
bundle.json, which says which Python and processor they were built for (and which bundled files,
such as flow, must be executable). Then nothing is installed:
the server runs with the bundled packages, either with the Python that runs this script or with
pythonX.Y from PATH (`py -X.Y` on Windows). Only when neither fits the bundle does the launcher
fall back to the installation described above, with a warning.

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
import json
import os
import platform
import shutil
import subprocess
import sys
import sysconfig
import time
from pathlib import Path

MIN_PYTHON = (3, 12)
ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS = ROOT / "requirements.txt"
OPTIONAL = ROOT / "requirements-optional.txt"
LOCK_TIMEOUT_SECONDS = 900.0
# Written by package-for-dist.py: the packages in BUNDLED_PACKAGES and what they were built for.
BUNDLE_MANIFEST = ROOT / "bundle.json"
BUNDLED_PACKAGES = ROOT / "site-packages"
# Runs the server on the bundled packages. The interpreter starts with -S, so neither its own
# site-packages nor the user's are on the path; site.addsitedir adds the bundle's (and runs its
# .pth files). -P keeps the current directory off the path.
BUNDLE_BOOT = ("import runpy, site, sys; site.addsitedir(sys.argv.pop(1)); "
               "runpy.run_module('opm_flow_mcp', run_name='__main__', alter_sys=True)")
MACHINE_ALIASES = {"amd64": "x86_64", "x64": "x86_64", "aarch64": "arm64"}

quiet = False


def say(message: str) -> None:
    if not quiet:
        print(f"[opm-flow-mcp] {message}", file=sys.stderr, flush=True)


def warn(message: str) -> None:
    print(f"[opm-flow-mcp] WARNING: {message}", file=sys.stderr, flush=True)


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
    """The lines of requirements-optional.txt, which are installed together or not at all."""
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
        optional = optional_requirements()
        if optional:
            # One pip command: pip installs nothing unless it can install all of them.
            rc = run_logged([python, "-m", "pip", "install", "--disable-pip-version-check",
                             *optional], log, f"pip install {' '.join(optional)}", check=False)
            if rc != 0:
                message = (f"WARNING: the optional packages {', '.join(optional)} could not be "
                           f"installed for Python {sys.version.split()[0]} (pip exit code {rc}), "
                           f"so none of them is; the server will not offer the output tools that "
                           f"need them. Details: {log}")
                with log.open("a") as out:
                    out.write(message + "\n")
                say(message)
        stamp.write_text(wanted_stamp())
        say("dependencies installed")


def fingerprint() -> dict[str, str]:
    """What compiled packages depend on: the Python version and ABI (EXT_SUFFIX, for example
    .cpython-313-darwin.so or .cp313-win_amd64.pyd) and the processor."""
    return {"python": f"{sys.version_info[0]}.{sys.version_info[1]}",
            "version": sys.version.split()[0],
            "ext_suffix": sysconfig.get_config_var("EXT_SUFFIX") or "",
            "platform": sys.platform,
            "machine": platform.machine(),
            "executable": sys.executable}


def same_machine(a: str, b: str) -> bool:
    return MACHINE_ALIASES.get(a.lower(), a.lower()) == MACHINE_ALIASES.get(b.lower(), b.lower())


def fits(bundle: dict, interpreter: dict) -> bool:
    return (interpreter.get("ext_suffix") == bundle["ext_suffix"]
            and same_machine(interpreter.get("machine", ""), bundle["machine"]))


def read_bundle() -> dict | None:
    """The manifest of the bundled packages, or None if this plugin has none."""
    if not BUNDLE_MANIFEST.is_file() or not BUNDLED_PACKAGES.is_dir():
        return None
    try:
        bundle = json.loads(BUNDLE_MANIFEST.read_text())
        for key in ("python", "ext_suffix", "machine"):
            if not isinstance(bundle[key], str):
                raise TypeError(f"{key} is not a string")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        warn(f"ignoring the bundled packages: {BUNDLE_MANIFEST} is unreadable ({exc})")
        return None
    return bundle


def restore_executables(bundle: dict) -> None:
    """Make the bundled executables (flow, see package-for-dist.py --flow) executable again:
    not every unpacker keeps the mode a zip records."""
    if os.name == "nt":
        return
    for relative in bundle.get("executables", []):
        path = ROOT / relative
        try:
            mode = path.stat().st_mode
            if not mode & 0o100:
                path.chmod(mode | (mode & 0o444) >> 2)  # x wherever there is r
        except OSError as exc:
            warn(f"cannot make {path} executable: {exc}")


def fingerprint_of(command: list[str]) -> dict | None:
    """The fingerprint of another interpreter (this script run with it), or None if it fails."""
    try:
        out = subprocess.run([*command, str(Path(__file__).resolve()), "--fingerprint"],
                             stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        return json.loads(out.stdout) if out.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def bundle_python(bundle: dict) -> str | None:
    """An interpreter the bundled packages fit: this one, else pythonX.Y from PATH (or the py
    launcher on Windows)."""
    if fits(bundle, fingerprint()):
        return sys.executable
    version = bundle["python"]
    candidates = [[f"python{version}"]]
    if os.name == "nt":
        candidates.append(["py", f"-{version}"])
    for command in candidates:
        found = shutil.which(command[0])
        if found is None:
            continue
        other = fingerprint_of([found, *command[1:]])
        if other is not None and fits(bundle, other):
            return other["executable"]
    return None


def mismatch_warning(bundle: dict) -> str:
    here = fingerprint()
    return (f"the packages bundled with this plugin were built for Python {bundle['python']} "
            f"({bundle['ext_suffix']}, {bundle['machine']}), but {sys.executable} is Python "
            f"{here['version']} ({here['ext_suffix']}, {here['machine']}) and no python"
            f"{bundle['python']} on PATH fits them. Falling back to installing the dependencies "
            f"with pip, which needs network access. To use the bundled packages, install Python "
            f"{bundle['python']}, or build the plugin for this platform with package-for-dist.py.")


def run_server(cmd: list[str], env: dict[str, str]) -> None:
    if os.name == "nt":
        raise SystemExit(subprocess.call(cmd, env=env))
    os.execve(cmd[0], cmd, env)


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
    # For package-for-dist.py and bundle_python(): print this interpreter's fingerprint (JSON).
    parser.add_argument("--fingerprint", action="store_true", help=argparse.SUPPRESS)
    saved, sys.stdout = sys.stdout, sys.stderr  # argparse must not write to the MCP channel
    try:
        args = parser.parse_args()
    finally:
        sys.stdout = saved
    quiet = args.quiet
    if args.fingerprint:
        print(json.dumps(fingerprint()))
        return
    # Before the version check: an older python3 can still hand over to a bundled pythonX.Y.
    bundle = read_bundle()
    if bundle is not None:
        restore_executables(bundle)
        python = bundle_python(bundle)
        if python is not None:
            if args.install_only or args.reinstall:
                say("the dependencies are bundled with this plugin: nothing to install")
                return
            say(f"running the server with the bundled packages and {python}")
            env = server_environment(data_dir(args.data_dir), args.config)
            run_server([python, "-S", "-P", "-c", BUNDLE_BOOT, str(BUNDLED_PACKAGES)], env)
            return
        warn(mismatch_warning(bundle))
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
    run_server([python, "-m", "opm_flow_mcp"], server_environment(data, args.config))


if __name__ == "__main__":
    main()
