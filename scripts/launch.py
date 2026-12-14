#!/usr/bin/env python3
"""Launcher for the OPM Flow MCP server (standard library only). Any MCP client can use it as
the stdio command:  python3 /path/to/opm-flow-mcp/scripts/launch.py

Creates a virtual environment, installs requirements.txt (and, if all of it can be installed,
requirements-<reader>.txt for the output tools) into it with pip, and then runs the server
(`python -m opm_flow_mcp`) with that environment's Python. <reader> is "output_reader" in the
server's configuration file: "opm" (the default), "resdata", or "none" for no output tools and
nothing more to install. A plugin built without the output tools (package-for-dist.py
--no-output-tools has no opm_flow_mcp/ext/output) counts as "none", whatever the configuration
file says. The installation is repeated only when a requirements file, the reader or the Python
version changes.

A plugin built by package-for-dist.py --bundle-packages already has its packages, in
site-packages/ next to bundle.json, which says which Python and processor they were built for
(bundle.json also lists the bundled files, such as flow, that must be executable, and is written
for --flow alone too). Then nothing is installed:
the server runs with the bundled packages, either with the Python that runs this script or with
pythonX.Y from PATH (`py -X.Y` on Windows). Only when neither fits the bundle, or when the
configuration file asks for another output reader than the bundle has, does the launcher fall back
to the installation described above, with a warning.

    launch.py                  install if needed, then run the MCP server on stdio
    launch.py --install-only   install if needed and exit
    launch.py --reinstall      throw the environment away and install again, then exit
    launch.py --data-dir DIR   where the environment, install.log and the server's logs go
    launch.py --config FILE    the server's configuration file (instead of $OPM_MCP_CONFIG);
                               its "output_reader" says what to install, also for --install-only
    launch.py --quiet          suppress routine launcher and pip output on stderr

The data directory is --data-dir, else $OPM_MCP_DATA_DIR, else a per-user directory
(~/.local/share/opm-flow-mcp or $XDG_DATA_HOME/opm-flow-mcp, ~/Library/Application Support/
opm-flow-mcp on macOS, %LOCALAPPDATA%\\opm-flow-mcp on Windows). The configuration file is
--config, else $OPM_MCP_CONFIG, else config.json in the data directory if there is one, as for
the server. The launcher writes diagnostics to stderr and records installation commands and
their output in install.log. Server stdout belongs to the MCP protocol.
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
import typing
from pathlib import Path

MIN_PYTHON = (3, 12)
ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS = ROOT / "requirements.txt"
# "output_reader" in the configuration file: what reads the output files for the output tools.
# requirements-<reader>.txt has its packages; "none" installs nothing more. Keep in sync with
# OUTPUT_READERS in opm_flow_mcp/server_config.py.
OUTPUT_READERS = ("none", "opm", "resdata")
DEFAULT_OUTPUT_READER = "opm"
# The output tools are an optional part of the server; a plugin can be built without them.
OUTPUT_TOOLS = ROOT / "opm_flow_mcp" / "ext" / "output"
LOCK_TIMEOUT_SECONDS = 900.0
# Written by package-for-dist.py: the packages in BUNDLED_PACKAGES and what they were built for.
BUNDLE_MANIFEST = ROOT / "bundle.json"
BUNDLED_PACKAGES = ROOT / "site-packages"
# Runs the server on the bundled packages. The interpreter starts with -S, so neither its own
# site-packages nor the user's are on the path; site.addsitedir adds the bundle's (and runs its
# .pth files). -P keeps the current directory off the path.
BUNDLE_BOOT = (
    "import runpy, site, sys; site.addsitedir(sys.argv.pop(1)); "
    "runpy.run_module('opm_flow_mcp', run_name='__main__', alter_sys=True)"
)
MACHINE_ALIASES = {"amd64": "x86_64", "x64": "x86_64", "aarch64": "arm64"}

quiet = False


def say(message: str) -> None:
    if not quiet:
        print(f"[opm-flow-mcp] {message}", file=sys.stderr, flush=True)


def warn(message: str) -> None:
    print(f"[opm-flow-mcp] WARNING: {message}", file=sys.stderr, flush=True)


def fail(message: str) -> None:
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
        fail(
            f"cannot create the data directory {path}: {exc}. Choose another with --data-dir "
            f"or OPM_MCP_DATA_DIR."
        )
    return path


def venv_python(venv: Path) -> Path:
    if os.name == "nt":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def reader_requirements(reader: str) -> Path | None:
    """requirements-<reader>.txt, the packages of the output tools; None for "none"."""
    return None if reader == "none" else ROOT / f"requirements-{reader}.txt"


def reader_from_config(config: object) -> str:
    """Read output_reader from a JSON object. Raise TypeError for a non-object
    configuration and ValueError for an unknown reader."""
    if not isinstance(config, dict):
        raise TypeError("the top level is not a JSON object")
    reader = config.get("output_reader", DEFAULT_OUTPUT_READER)
    if reader not in OUTPUT_READERS:
        raise ValueError(
            f'"output_reader" is {reader!r}; it must be one of '
            f"{', '.join(repr(r) for r in OUTPUT_READERS)}"
        )
    return reader


def config_file(argument: str | None, data: Path) -> Path | None:
    """The configuration file the server will read: --config, else $OPM_MCP_CONFIG, else
    config.json in the data directory if there is one (see opm_flow_mcp/settings.py)."""
    env = os.environ.get("OPM_MCP_CONFIG")
    chosen = argument if is_set(argument) else env if is_set(env) else None
    if chosen:
        return Path(chosen.strip()).expanduser().resolve()
    default = data / "config.json"
    return default if default.is_file() else None


def configured_reader(argument: str | None, data: Path) -> str:
    """The output reader the configuration file asks for. A file that cannot be read or has a
    bad value gets a warning and the default (the server reports the problem in full). Without
    the output tools in this plugin there is nothing to read with: "none"."""
    if not OUTPUT_TOOLS.is_dir():
        return "none"
    path = config_file(argument, data)
    if path is None:
        return DEFAULT_OUTPUT_READER
    try:
        return reader_from_config(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError) as exc:
        warn(
            f"cannot take the output reader from the configuration file {path} ({exc}); "
            f"installing the packages for the default, {DEFAULT_OUTPUT_READER!r}"
        )
        return DEFAULT_OUTPUT_READER


def wanted_stamp(reader: str) -> str:
    optional = reader_requirements(reader)
    contents = (
        REQUIREMENTS.read_bytes() + b"\0" + (optional.read_bytes() if optional else b"")
    )
    digest = hashlib.sha256(contents).hexdigest()
    return (
        f"python {sys.version_info.major}.{sys.version_info.minor} output_reader {reader} "
        f"requirements {digest}\n"
    )


def is_installed(data: Path, reader: str) -> bool:
    stamp = data / "venv.stamp"
    return (
        venv_python(data / "venv").is_file()
        and stamp.is_file()
        and stamp.read_text() == wanted_stamp(reader)
    )


class Lock:
    """Only one process installs at a time (several sessions may start together). A lock file
    older than LOCK_TIMEOUT_SECONDS is taken to be left over from a killed installation."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __enter__(self) -> typing.Self:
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
                    say(
                        "another process is installing the dependencies, waiting for it ..."
                    )
                    waited = True
                time.sleep(0.5)

    def __exit__(self, *exc: object) -> None:
        self.path.unlink(missing_ok=True)


def run_logged(cmd: list[str], log: Path, what: str, check: bool = True) -> int:
    """Run cmd with its output appended to the log (and copied to stderr unless quiet)."""
    with log.open("a") as out:
        out.write(f"\n$ {' '.join(cmd)}\n")
        out.flush()
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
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
        fail(
            f"{what} failed with exit code {rc}. Command: {' '.join(cmd)}. Full output: {log}"
        )
    return rc


def optional_requirements(reader: str) -> list[str]:
    """The lines of requirements-<reader>.txt, which are installed together or not at all (none
    for the reader "none")."""
    path = reader_requirements(reader)
    if path is None:
        return []
    lines = (line.split("#", 1)[0].strip() for line in path.read_text().splitlines())
    return [line for line in lines if line]


def install(data: Path, reader: str, force: bool = False) -> None:
    venv = data / "venv"
    stamp = data / "venv.stamp"
    log = data / "install.log"
    with Lock(data / "install.lock"):
        if not force and is_installed(data, reader):
            return
        stamp.unlink(missing_ok=True)
        say(f"creating virtual environment in {venv} (Python {sys.version.split()[0]})")
        log.write_text(
            f"{time.strftime('%Y-%m-%d %H:%M:%S')} installing with {sys.executable}\n"
        )
        run_logged(
            [sys.executable, "-m", "venv", "--clear", str(venv)],
            log,
            "Creating the virtual environment (on Debian/Ubuntu, install python3-venv)",
        )
        python = str(venv_python(venv))
        say(f"installing {REQUIREMENTS.name} with pip (log: {log})")
        run_logged(
            [
                python,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--upgrade",
                "pip",
            ],
            log,
            "Upgrading pip",
        )
        run_logged(
            [
                python,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "-r",
                str(REQUIREMENTS),
            ],
            log,
            "pip install -r requirements.txt",
        )
        optional = optional_requirements(reader)
        if not OUTPUT_TOOLS.is_dir():
            say("this plugin has no output tools: no packages to install for them")
        elif not optional:
            say(
                f"output_reader is {reader!r}: no packages for the output tools to install"
            )
        else:
            say(
                f"installing the packages of the output reader {reader!r}: {' '.join(optional)}"
            )
            # One pip command: pip installs nothing unless it can install all of them.
            rc = run_logged(
                [
                    python,
                    "-m",
                    "pip",
                    "install",
                    "--disable-pip-version-check",
                    *optional,
                ],
                log,
                f"pip install {' '.join(optional)}",
                check=False,
            )
            if rc != 0:
                message = (
                    f"WARNING: the optional packages {', '.join(optional)} could not be "
                    f"installed for Python {sys.version.split()[0]} (pip exit code {rc}), "
                    f"so none of them is; the server will not offer the output tools that "
                    f"need them. Details: {log}"
                )
                with log.open("a") as out:
                    out.write(message + "\n")
                say(message)
        stamp.write_text(wanted_stamp(reader))
        say("dependencies installed")


def fingerprint() -> dict[str, str]:
    """What compiled packages depend on: the Python version and ABI (EXT_SUFFIX, for example
    .cpython-313-darwin.so or .cp313-win_amd64.pyd) and the processor."""
    return {
        "python": f"{sys.version_info[0]}.{sys.version_info[1]}",
        "version": sys.version.split()[0],
        "ext_suffix": sysconfig.get_config_var("EXT_SUFFIX") or "",
        "platform": sys.platform,
        "machine": platform.machine(),
        "executable": sys.executable,
    }


def same_machine(a: str, b: str) -> bool:
    return MACHINE_ALIASES.get(a.lower(), a.lower()) == MACHINE_ALIASES.get(
        b.lower(), b.lower()
    )


def fits(bundle: dict, interpreter: dict) -> bool:
    return interpreter.get("ext_suffix") == bundle["ext_suffix"] and same_machine(
        interpreter.get("machine", ""), bundle["machine"]
    )


def read_manifest() -> dict | None:
    """bundle.json, which package-for-dist.py writes when it bundles packages or flow, or None if
    this plugin has none."""
    if not BUNDLE_MANIFEST.is_file():
        return None
    try:
        manifest = json.loads(BUNDLE_MANIFEST.read_text())
        if not isinstance(manifest, dict):
            raise TypeError("the top level is not a JSON object")
    except (OSError, ValueError, TypeError) as exc:
        warn(f"ignoring {BUNDLE_MANIFEST}: it is unreadable ({exc})")
        return None
    return manifest


def read_bundle(manifest: dict | None) -> dict | None:
    """The manifest of the bundled packages, or None if this plugin has none (it was built
    without package-for-dist.py --bundle-packages)."""
    if manifest is None or not BUNDLED_PACKAGES.is_dir():
        return None
    for key in ("python", "ext_suffix", "machine"):
        if not isinstance(manifest.get(key), str):
            warn(
                f"ignoring the bundled packages: {key!r} in {BUNDLE_MANIFEST} is not a string"
            )
            return None
    return manifest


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
        out = subprocess.run(
            [*command, str(Path(__file__).resolve()), "--fingerprint"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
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


def bundle_reader(bundle: dict) -> str:
    """The output reader the bundled packages were built for (bundles from before there was a
    choice have opm)."""
    return bundle.get("output_reader", "opm")


def reader_mismatch_warning(bundle: dict, reader: str) -> str:
    return (
        f"the packages bundled with this plugin read the output files with "
        f"{bundle_reader(bundle)!r}, but the configuration file asks for {reader!r} "
        f'("output_reader"). Falling back to installing the dependencies with pip, which '
        f'needs network access. To use the bundled packages, set "output_reader" to '
        f"{bundle_reader(bundle)!r}, or build the plugin with this configuration file."
    )


def mismatch_warning(bundle: dict) -> str:
    here = fingerprint()
    return (
        f"the packages bundled with this plugin were built for Python {bundle['python']} "
        f"({bundle['ext_suffix']}, {bundle['machine']}), but {sys.executable} is Python "
        f"{here['version']} ({here['ext_suffix']}, {here['machine']}) and no python"
        f"{bundle['python']} on PATH fits them. Falling back to installing the dependencies "
        f"with pip, which needs network access. To use the bundled packages, install Python "
        f"{bundle['python']}, or build the plugin for this platform with package-for-dist.py."
    )


def use_bundle(bundle: dict, reader: str) -> str | None:
    """The interpreter to run the server with on the bundled packages, or None, with a warning,
    when they do not fit it or do not have the output reader the configuration file asks for
    (reader "none" makes do with any bundle)."""
    if reader not in ("none", bundle_reader(bundle)):
        warn(reader_mismatch_warning(bundle, reader))
        return None
    python = bundle_python(bundle)
    if python is None:
        warn(mismatch_warning(bundle))
    return python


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
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(ROOT), env.get("PYTHONPATH", "")) if p
    )
    env.pop("PYTHONHOME", None)
    return env


def main() -> None:
    global quiet
    parser = argparse.ArgumentParser(
        description="Install the dependencies of the OPM Flow MCP "
        "server into a virtual environment and run the server."
    )
    parser.add_argument(
        "--install-only", action="store_true", help="install if needed and exit"
    )
    parser.add_argument(
        "--reinstall", action="store_true", help="install from scratch and exit"
    )
    parser.add_argument("--data-dir", help="directory for the environment and the logs")
    parser.add_argument(
        "--config",
        help="the server's configuration file (JSON, see "
        'config.example.json); wins over OPM_MCP_CONFIG. Its "output_reader" '
        "(opm, resdata or none) says what to install for the output tools",
    )
    parser.add_argument(
        "--quiet", action="store_true", help="suppress routine launcher and pip output"
    )
    # For package-for-dist.py and bundle_python(): print this interpreter's fingerprint (JSON).
    parser.add_argument("--fingerprint", action="store_true", help=argparse.SUPPRESS)
    saved, sys.stdout = (
        sys.stdout,
        sys.stderr,
    )  # argparse must not write to the MCP channel
    try:
        args = parser.parse_args()
    finally:
        sys.stdout = saved
    quiet = args.quiet
    if args.fingerprint:
        print(json.dumps(fingerprint()))
        return
    data = data_dir(args.data_dir)
    reader = configured_reader(args.config, data)
    # Before the version check: an older python3 can still hand over to a bundled pythonX.Y.
    manifest = read_manifest()
    if manifest is not None:
        restore_executables(manifest)
    bundle = read_bundle(manifest)
    if bundle is not None:
        python = use_bundle(bundle, reader)
        if python is not None:
            if args.install_only or args.reinstall:
                say("the dependencies are bundled with this plugin: nothing to install")
                return
            say(f"running the server with the bundled packages and {python}")
            env = server_environment(data, args.config)
            run_server(
                [python, "-S", "-P", "-c", BUNDLE_BOOT, str(BUNDLED_PACKAGES)], env
            )
            return
    if sys.version_info < MIN_PYTHON:
        fail(
            f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer is required, but {sys.executable} "
            f"is {sys.version.split()[0]}. Start this script with a newer Python."
        )
    if args.reinstall:
        install(data, reader, force=True)
        return
    if not is_installed(data, reader):
        install(data, reader)
    if args.install_only:
        say(f"installed for the output reader {reader!r} in {data / 'venv'}")
        return
    python = str(venv_python(data / "venv"))
    run_server([python, "-m", "opm_flow_mcp"], server_environment(data, args.config))


if __name__ == "__main__":
    main()
