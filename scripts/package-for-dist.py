#!/usr/bin/env python3
"""Build a redistributable zip of the OPM Flow MCP plugin.

    python scripts/package-for-dist.py MCP_JSON CONFIG_JSON [-o OUT.zip] [--flow DIR]
                                       [--no-output-tools]
                                       [--bundle-packages [--python PYTHON] [--no-check]]

The zip is an Agent Plugins 1.0.0 plugin, with plugin.json and mcp.json at the top of the archive,
that a client such as Claude or Codex can install as it is. It holds:

    plugin.json, README.md, LICENSE
    mcp.json                 a copy of MCP_JSON
    <name of CONFIG_JSON>    a copy of CONFIG_JSON. MCP_JSON must pass it to the launcher as
                             ${PLUGIN_ROOT}/<name>, e.g. "--config", "${PLUGIN_ROOT}/config.json"
    scripts/launch.py        the launcher
    opm_flow_mcp/            the server; without opm_flow_mcp/ext/output, the output tools
                             (output_inventory, extract_*, plot_*), with --no-output-tools
    requirements*.txt        what the launcher installs with pip: requirements.txt and
                             requirements-<reader>.txt for the output tools, <reader> being
                             "output_reader" in CONFIG_JSON ("opm" by default, "resdata", or
                             "none" for no output tools). With --no-output-tools only
                             requirements.txt
    flow/                    with --flow DIR: a copy of DIR. local.flow_binary in the bundled
                             configuration file is set to the flow executable in it, relative to
                             the plugin root (flow/bin/flow), which is how the server reads it
    ssh_config               when CONFIG_JSON has cluster.ssh_config: a copy of the ssh
                             configuration file it names (a relative path is relative to this
                             checkout). The bundled configuration sets cluster.ssh_config to
                             "ssh_config" relative to the plugin root. The Fabric runner reads
                             that file in place of the usual user and system SSH configurations.
    site-packages/           with --bundle-packages: requirements.txt and, where pip finds a wheel,
                             requirements-<reader>.txt, installed
    bundle.json              with --bundle-packages: what site-packages/ was built for (Python
                             version, ABI, processor, output reader) and the version of every
                             package in it; with --flow: the bundled executables

By default the Python packages are not in the zip, and nothing is installed to build it: the
launcher installs them with pip into a virtual environment in the plugin's data directory at the
first start, which needs network access and can take longer than a client waits for a server to
start. This needs Python 3.12 or newer with venv and compatible packages. A bundled Flow
executable also requires a matching platform.

--bundle-packages installs the packages into the zip instead, so the first start needs neither pip
nor network access. Compiled packages (numpy, matplotlib, pydantic-core, opm, resdata, ...) work
only with the Python version and platform they were built for: those of --python (default: the
Python that runs this script). Build one such zip per platform and Python version. At start-up the
launcher uses the bundled packages with the Python that runs it if they fit, else with pythonX.Y
from PATH (`py -X.Y` on Windows). It falls back to pip if neither fits or the configuration
selects a different reader. A configuration requesting "none" accepts any bundled reader.

--no-output-tools leaves the output tools out: the code that reads, extracts and plots the output
files of a simulation (opm_flow_mcp/ext/output) is not in the zip, nor are the requirements files
of the readers, and neither the launcher nor --bundle-packages installs a reader, numpy or
matplotlib. The server from such a zip validates, runs and monitors simulations and tells the
model that it has no output tools, whatever "output_reader" in CONFIG_JSON says.

--flow DIR bundles flow. DIR must hold flow or flow.exe (under bin/, at the top level or as a
unique match elsewhere) and everything it needs that is not on every machine that uses
the plugin. Symbolic links are copied as the files they point to. The script lists the shared
libraries flow loads from outside DIR and the operating system's own directories, since those have
to be present on every such machine; a build tree usually has many, an install made relocatable
(RPATH $ORIGIN or @loader_path) none. flow is as platform-specific as the Python packages.

With --bundle-packages, building needs network access for pip (or a pip configuration that points
at a local index). Before it writes the zip, the script then starts the server from the staged
plugin the way a client would (the mcp.json entry, with --python as the interpreter) and checks
that it answers and that the configuration file loads. With --flow and local runs enabled it
also checks which Flow is used. --no-check skips these checks. Without --bundle-packages the
server is not started (it would have to install the packages first).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = ROOT / "scripts" / "launch.py"
PACKAGE = "opm_flow_mcp"
COPIED = [
    "plugin.json",
    "README.md",
    "LICENSE",
    "requirements.txt",
    "scripts/launch.py",
]
# The output tools, which --no-output-tools leaves out: their code (relative to PACKAGE) and the
# requirements files of their readers.
OUTPUT_TOOLS = "ext/output"
OUTPUT_TOOLS_COPIED = ["requirements-opm.txt", "requirements-resdata.txt"]
PLUGIN_ROOT = "${PLUGIN_ROOT}"
PLUGIN_DATA = "${PLUGIN_DATA}"
ROOT_REFERENCE = re.compile(r"\$\{PLUGIN_ROOT\}[/\\]([^\s\"']+)")
STARTUP_TIMEOUT_SECONDS = 180.0
BROKEN_CONFIG = "configuration file is broken"
NO_OUTPUT_TOOLS = "THE OUTPUT TOOLS ARE NOT AVAILABLE"
OUTPUT_TOOLS_REASON = "[opm-flow-mcp] output tools not available"
FLOW_DIR = "flow"  # where --flow DIR goes in the plugin
FLOW_NAMES = ("flow", "flow.exe")
SSH_CONFIG = "ssh_config"  # where the file of cluster.ssh_config goes in the plugin
# Shared libraries from here come with the operating system.
SYSTEM_LIBRARY_DIRS = {
    "darwin": ("/usr/lib/", "/System/"),
    "linux": ("/lib/", "/lib64/", "/usr/lib/", "/usr/lib64/"),
}


class BuildError(Exception):
    pass


def say(message: str) -> None:
    print(f"[package-for-dist] {message}", file=sys.stderr, flush=True)


def load_launcher() -> ModuleType:
    """scripts/launch.py as a module: the bundle layout and the fingerprint come from there."""
    spec = importlib.util.spec_from_file_location("opm_flow_mcp_launch", LAUNCHER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_json(path: Path, what: str) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise BuildError(f"cannot read the {what} {path}: {exc}") from exc
    except ValueError as exc:
        raise BuildError(f"the {what} {path} is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise BuildError(f"the {what} {path} is not a JSON object")
    return value


def run(
    cmd: list[str], what: str, check: bool = True, **kwargs
) -> subprocess.CompletedProcess:
    say(f"{what}: {' '.join(cmd)}")
    result = subprocess.run(cmd, stdin=subprocess.DEVNULL, check=False, **kwargs)
    if check and result.returncode != 0:
        raise BuildError(f"{what} failed with exit code {result.returncode}")
    return result


def python_output(python: str, code: str) -> str:
    result = subprocess.run(
        [python, "-c", code],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise BuildError(f"{python} -c {code!r} failed: {result.stderr.strip()}")
    return result.stdout


def target_interpreter(python: str, launch: ModuleType) -> dict:
    """The fingerprint of the interpreter to build for, as the launcher will see it."""
    found = shutil.which(python) or python
    result = subprocess.run(
        [found, str(LAUNCHER), "--fingerprint"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise BuildError(
            f"cannot run {python}: {result.stderr.strip() or result.returncode}"
        )
    target = json.loads(result.stdout)
    version = tuple(int(part) for part in target["python"].split("."))
    if version < launch.MIN_PYTHON:
        raise BuildError(
            f"{target['executable']} is Python {target['version']}; the server needs "
            f"{launch.MIN_PYTHON[0]}.{launch.MIN_PYTHON[1]} or newer. Choose another "
            f"with --python."
        )
    return target


def mcp_servers(mcp: dict, path: Path) -> dict[str, dict]:
    servers = mcp.get("mcpServers")
    if not isinstance(servers, dict) or not servers:
        raise BuildError(f'{path} has no servers in "mcpServers"')
    for name, server in servers.items():
        if not isinstance(server, dict) or not isinstance(server.get("command"), str):
            raise BuildError(f'server {name!r} in {path} has no "command"')
        if not isinstance(server.get("args", []), list):
            raise BuildError(f'"args" of server {name!r} in {path} is not a list')
    return servers


def strings_of(server: dict) -> list[str]:
    values = [
        server["command"],
        *server.get("args", []),
        *server.get("env", {}).values(),
    ]
    if "cwd" in server:
        values.append(server["cwd"])
    return [value for value in values if isinstance(value, str)]


def check_references(servers: dict[str, dict], stage: Path, config_name: str) -> None:
    """Every ${PLUGIN_ROOT}/... in mcp.json is a file of the plugin, and one of them is the
    configuration file (otherwise the server would never read it)."""
    referenced: set[str] = set()
    for name, server in servers.items():
        for value in strings_of(server):
            for relative in ROOT_REFERENCE.findall(value):
                relative = relative.replace("\\", "/")
                if not (stage / relative).exists():
                    raise BuildError(
                        f"server {name!r} in mcp.json refers to {PLUGIN_ROOT}/{relative}, which is "
                        f"not part of the plugin (the configuration file is put in as "
                        f"{config_name!r})."
                    )
                referenced.add(relative)
    if config_name not in referenced:
        raise BuildError(
            f"mcp.json never passes the configuration file to the server, so it would not be "
            f'used. Add "--config", "{PLUGIN_ROOT}/{config_name}" to the args of the server.'
        )


def stage_sources(stage: Path, mcp_json: Path, output_tools: bool = True) -> None:
    """Copy the plugin's own files to stage; without output_tools, all but the output tools."""
    for name in COPIED + (OUTPUT_TOOLS_COPIED if output_tools else []):
        (stage / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, stage / name)
    unwanted = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")
    left_out = None if output_tools else (ROOT / PACKAGE / OUTPUT_TOOLS).resolve()

    def ignore(directory: str, names: list[str]) -> set[str]:
        skipped = set(unwanted(directory, names))
        return skipped | {
            n for n in names if (Path(directory) / n).resolve() == left_out
        }

    shutil.copytree(ROOT / PACKAGE, stage / PACKAGE, ignore=ignore)
    shutil.copyfile(mcp_json, stage / "mcp.json")


def find_flow(folder: Path) -> Path:
    """The flow executable in folder: bin/flow, else flow at its top, else the only one below."""
    for name in FLOW_NAMES:
        for candidate in (folder / "bin" / name, folder / name):
            if candidate.is_file():
                return candidate
    found = sorted(p for p in folder.rglob("*") if p.name in FLOW_NAMES and p.is_file())
    if not found:
        raise BuildError(
            f"there is no flow executable in {folder} (looked for bin/flow, flow, and "
            f"a file called flow anywhere below)"
        )
    if len(found) > 1:
        raise BuildError(
            f"{folder} has several flow executables ({', '.join(map(str, found))}); "
            f"give a folder with only one"
        )
    return found[0]


def stage_flow(folder: Path, stage: Path) -> tuple[str, list[str]]:
    """Copy folder to stage/flow, symbolic links as the files they point to (unpackers do not all
    restore links from a zip). Returns the path of flow relative to the plugin root and the
    executable files (both with / separators), whose mode the launcher restores if need be."""
    binary = find_flow(folder)
    if os.name != "nt" and not os.access(binary, os.X_OK):
        raise BuildError(f"{binary} is not executable")
    target = stage / FLOW_DIR

    def dangling(directory: str, names: list[str]) -> set[str]:
        # Not copytree's ignore_dangling_symlinks: it resolves a relative link against the
        # current directory, so it would drop every libfoo.so -> libfoo.so.1.
        broken = {
            n
            for n in names
            if os.path.islink(os.path.join(directory, n))
            and not os.path.exists(os.path.join(directory, n))
        }
        for name in sorted(broken):
            say(f"skipping the broken link {os.path.join(directory, name)}")
        return broken

    shutil.copytree(folder, target, symlinks=False, ignore=dangling)
    executables = sorted(
        p.relative_to(stage).as_posix()
        for p in target.rglob("*")
        if p.is_file() and p.stat().st_mode & 0o111
    )
    return (Path(FLOW_DIR) / binary.relative_to(folder)).as_posix(), executables


def foreign_libraries(binary: Path, bundled: Path) -> list[str]:
    """The shared libraries flow loads from outside the bundled folder and the operating system's
    own directories (otool -L on macOS, ldd on Linux; nothing elsewhere)."""
    system = (
        "darwin"
        if sys.platform == "darwin"
        else "linux"
        if sys.platform.startswith("linux")
        else None
    )
    if system is None:
        return []
    cmd = ["otool", "-L", str(binary)] if system == "darwin" else ["ldd", str(binary)]
    try:
        result = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"(could not run {cmd[0]}: {exc})"]
    libraries = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if system == "darwin":
            path = line.split(" (compatibility", 1)[0].strip()
        elif "=> not found" in line:
            libraries.append(f"{line.split()[0]} (not found on this machine either)")
            continue
        else:
            path = (
                line.split("=>", 1)[1].split(" (", 1)[0].strip() if "=>" in line else ""
            )
        # @rpath/@loader_path names (macOS) and the kernel's vDSO (Linux) are not files to check.
        if (
            not path.startswith("/")
            or path.endswith(":")
            or path.startswith(SYSTEM_LIBRARY_DIRS[system])
            or Path(path).resolve().is_relative_to(bundled.resolve())
        ):
            continue
        libraries.append(path)
    return libraries


def bundle_config(config: dict, flow: str) -> str | None:
    """Point local.flow_binary of the configuration at the bundled flow. Returns the old value."""
    local = config.setdefault("local", {})
    if not isinstance(local, dict):
        raise BuildError('"local" in the configuration file is not a JSON object')
    previous = local.get("flow_binary")
    local["flow_binary"] = flow
    return previous


def stage_ssh_config(config: dict, stage: Path) -> tuple[str, str] | None:
    """Copy the ssh configuration file that cluster.ssh_config names into the plugin as
    ssh_config, and point cluster.ssh_config at that copy, relative to the plugin root (which is
    how the server reads it). The file is found as the server in this checkout would find it: a
    relative path is relative to ROOT. Returns the old value and the file copied, or None when
    the configuration has no ssh_config."""
    cluster = config.get("cluster")
    if not isinstance(cluster, dict) or cluster.get("ssh_config") is None:
        return None
    value = cluster["ssh_config"]
    if not isinstance(value, str) or not value.strip():
        raise BuildError(
            f'"cluster.ssh_config" in the configuration file must be the path of an '
            f"ssh configuration file, not {value!r}"
        )
    source = Path(value.strip()).expanduser()
    if not source.is_absolute():
        source = ROOT / source
    if not source.is_file():
        raise BuildError(
            f'"cluster.ssh_config" in the configuration file is {value!r}, but there is '
            f"no file {source} (a relative path is relative to {ROOT}, the plugin root "
            f"of a server that runs from this checkout)"
        )
    shutil.copyfile(source, stage / SSH_CONFIG)
    cluster["ssh_config"] = SSH_CONFIG
    return value, str(source)


def output_reader(config: dict, path: Path, launch: ModuleType) -> str:
    """ "output_reader" of the configuration file, which says what the output tools need."""
    try:
        return launch.reader_from_config(config)
    except (ValueError, TypeError) as exc:
        raise BuildError(f"the server configuration {path}: {exc}") from None


def install_packages(
    python: str, site_dir: Path, work: Path, launch: ModuleType, reader: str
) -> tuple[dict[str, str], list[str]]:
    """Install the requirements as the launcher does (requirements.txt, then all of
    requirements-<reader>.txt in one pip command, skipped as a whole when it fails) into a
    scratch virtual environment, and copy that environment's site-packages to site_dir. Returns
    the installed distributions and the optional requirements that could not be installed."""
    venv = work / "venv"
    run([python, "-m", "venv", str(venv)], "creating a build environment")
    vpython = str(launch.venv_python(venv))
    pip = [
        vpython,
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--no-compile",
    ]
    run([*pip, "-r", str(ROOT / "requirements.txt")], "installing requirements.txt")
    missing = []
    optional = launch.optional_requirements(reader)
    if (
        optional
        and run(
            [*pip, *optional], f"installing {' '.join(optional)}", check=False
        ).returncode
        != 0
    ):
        say(
            f"WARNING: the optional packages {', '.join(optional)} could not be installed for this "
            f"Python and platform; the plugin will work without the output tools that need them"
        )
        missing = optional

    paths = json.loads(
        python_output(
            vpython,
            "import json, sysconfig; print(json.dumps("
            "[sysconfig.get_path('purelib'), sysconfig.get_path('platlib')]))",
        )
    )
    sources = list(dict.fromkeys(Path(p).resolve() for p in paths))
    unwanted = shutil.ignore_patterns("__pycache__", "*.pyc")

    def ignore(directory: str, names: list[str]) -> set[str]:
        skipped = set(unwanted(directory, names))
        if Path(directory).resolve() in sources:  # pip itself is not needed at run time
            skipped |= {
                n for n in names if n == "pip" or re.fullmatch(r"pip-.*\.dist-info", n)
            }
        return skipped

    for source in sources:
        shutil.copytree(source, site_dir, ignore=ignore, dirs_exist_ok=True)

    installed = json.loads(
        python_output(
            vpython,
            (
                "import importlib.metadata as m, json; "
                "print(json.dumps({d.metadata['Name']: d.version for d in m.distributions()}))"
            ),
        )
    )
    installed.pop("pip", None)
    return dict(sorted(installed.items(), key=lambda item: item[0].lower())), missing


def compile_bytecode(python: str, stage: Path, site_dir: Path) -> None:
    """Precompile everything so that the first start is fast and nothing has to be written into
    the installed plugin. checked-hash .pyc files stay valid whatever time stamps the files get
    when the zip is unpacked."""
    base = ["-m", "compileall", "-q", "--invalidation-mode", "checked-hash"]
    run([python, *base, str(stage / PACKAGE)], "compiling the server")
    # Old third-party code is full of invalid escape sequences: not this script's business.
    if run(
        [python, "-W", "ignore::SyntaxWarning", *base, str(site_dir)],
        "compiling the bundled packages",
        check=False,
    ).returncode:
        say(
            "WARNING: some files of the bundled packages could not be compiled (see above); "
            "they are compiled when they are imported, if they ever are"
        )


class StdioSession:
    """Just enough of an MCP client (newline-delimited JSON-RPC on stdio) for a smoke test."""

    def __init__(
        self, cmd: list[str], env: dict[str, str], cwd: str | None, stderr
    ) -> None:
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            env=env,
            cwd=cwd,
            text=True,
            encoding="utf-8",
        )
        self.lines: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def send(self, message: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def request(
        self, request_id: int, method: str, params: dict, timeout: float
    ) -> dict:
        self.send(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        deadline = time.monotonic() + timeout
        while True:
            try:
                line = self.lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise BuildError(
                    f"the server did not answer {method} within {timeout:.0f} s"
                ) from None
            if line is None:
                raise BuildError(
                    f"the server exited (code {self.proc.wait()}) before it answered "
                    f"{method}"
                )
            try:
                message = json.loads(line)
            except ValueError:
                raise BuildError(
                    f"the server wrote something other than JSON-RPC to stdout: "
                    f"{line.rstrip()!r}"
                ) from None
            if message.get("id") == request_id:
                if "error" in message:
                    raise BuildError(f"{method} failed: {message['error']}")
                return message["result"]

    def close(self) -> None:
        if self.proc.stdin is not None:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


def substitute(value: str, stage: Path, data: Path) -> str:
    return value.replace(PLUGIN_ROOT, str(stage)).replace(PLUGIN_DATA, str(data))


def check_flow(session: StdioSession, stage: Path, flow: str) -> str:
    """Ask the server for the options of its local flow: it must be the bundled one. Whether flow
    also runs on this machine is only reported (MPI, for one, may not start everywhere)."""
    result = session.request(
        3,
        "tools/call",
        {"name": "flow_options", "arguments": {"where": "local", "pattern": "threads"}},
        300.0,
    )
    text = " ".join(item.get("text", "") for item in result.get("content", []))
    bundled = (stage / flow).resolve()
    if result.get("isError"):
        if str(bundled) not in text:
            raise BuildError(
                f"the server does not use the bundled flow {bundled}: {text[:1000]}"
            )
        return f"WARNING: the bundled flow does not run on this machine: {text[:600]}"
    answer = result.get("structuredContent") or json.loads(text)
    used = Path(answer["flow_binary"]).resolve()
    if used != bundled:
        raise BuildError(f"the server uses {used} as flow, not the bundled {bundled}")
    return f"the server runs the bundled flow ({answer['num_options_total']} options)"


def smoke_test(
    python: str,
    stage: Path,
    servers: dict[str, dict],
    work: Path,
    reader: str,
    flow: str | None = None,
) -> list[str]:
    """Start every server of mcp.json that runs the launcher, as a client would but with
    `python` as the interpreter, list its tools and, if flow is bundled (and local runs are on),
    check that it is the flow the server uses. Returns notes for the summary."""
    notes = []
    launcher = str(stage / "scripts" / "launch.py")
    tested = 0
    for name, server in servers.items():
        data = work / f"data-{tested}"
        data.mkdir()
        args = [substitute(a, stage, data) for a in server.get("args", [])]
        if not args or Path(args[0]).resolve() != Path(launcher).resolve():
            notes.append(
                f"server {name!r} does not start scripts/launch.py: not tested"
            )
            continue
        tested += 1
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("OPM_") and k not in ("PYTHONPATH", "PYTHONHOME")
        }
        env.update(
            {k: substitute(v, stage, data) for k, v in server.get("env", {}).items()}
        )
        env.setdefault("OPM_MCP_DATA_DIR", str(data))
        cwd = substitute(server["cwd"], stage, data) if "cwd" in server else str(work)
        log = work / f"server-{tested}.stderr"
        say(f"starting server {name!r} from the staged plugin with {python}")
        with log.open("w") as stderr:
            session = StdioSession([python, *args], env, cwd, stderr)
            try:
                init = session.request(
                    1,
                    "initialize",
                    {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "package-for-dist", "version": "1"},
                    },
                    STARTUP_TIMEOUT_SECONDS,
                )
                session.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                tools = session.request(2, "tools/list", {}, 60.0)["tools"]
                flow_note = (
                    check_flow(session, stage, flow) if flow is not None else None
                )
            except BuildError as exc:
                session.close()
                raise BuildError(
                    f"smoke test of server {name!r}: {exc}. Its stderr:\n"
                    f"{log.read_text(errors='replace')[-4000:]}"
                ) from None
            session.close()
        instructions = init.get("instructions") or ""
        if BROKEN_CONFIG in instructions:
            raise BuildError(
                f"the server cannot use the configuration file: "
                f"{instructions.split(BROKEN_CONFIG, 1)[1].lstrip(' ,:')}"
            )
        stderr_text = log.read_text(errors="replace")
        if "running the server with the bundled packages" not in stderr_text:
            raise BuildError(
                f"server {name!r} did not run on the bundled packages. Its stderr:\n"
                f"{stderr_text[-4000:]}"
            )
        names = sorted(tool["name"] for tool in tools)
        notes.append(
            f"server {name!r} started and offers {len(names)} tools: {', '.join(names)}"
        )
        if flow_note:
            notes.append(flow_note)
        if not (stage / PACKAGE / OUTPUT_TOOLS).is_dir():
            if NO_OUTPUT_TOOLS not in instructions:
                raise BuildError(
                    f"server {name!r} offers output tools, although the plugin was "
                    f"built without them: {instructions}"
                )
            notes.append(f"server {name!r} offers no output tools: the plugin has none")
        elif NO_OUTPUT_TOOLS in instructions and reader == "none":
            notes.append(
                f'server {name!r} offers no output tools: "output_reader" is "none"'
            )
        elif NO_OUTPUT_TOOLS in instructions:
            reason = next(
                (
                    line.split(":", 1)[1].strip()
                    for line in stderr_text.splitlines()
                    if line.startswith(OUTPUT_TOOLS_REASON)
                ),
                "see the server's log",
            )
            notes.append(
                f"WARNING: server {name!r} cannot offer the output tools, because "
                f"{reader} does not import: {reason[:600]}"
            )
            if reader == "opm" and "Library not loaded: /opt/homebrew" in reason:
                notes.append(
                    "The opm wheel for macOS links against Homebrew libraries: run "
                    "`brew install cjson fmt` here and on every Mac that uses the plugin."
                )
    if tested == 0:
        raise BuildError(
            "no server in mcp.json starts ${PLUGIN_ROOT}/scripts/launch.py, so "
            "nothing would use the bundled packages"
        )
    return notes


def write_zip(files: list[Path], stage: Path, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_name(output.name + ".part")
    with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, path.relative_to(stage).as_posix())
    partial.replace(output)


def default_output(
    plugin: dict, target: dict | None, flow: bool, launch: ModuleType
) -> Path:
    """dist/<name>-<version>.zip, which works anywhere; with bundled packages
    dist/<name>-<version>-py<X.Y>-<os>-<machine>.zip, and with bundled flow alone
    dist/<name>-<version>-<os>-<machine>.zip (flow is taken to be for the machine that builds)."""
    name = f"{plugin['name']}-{plugin['version']}"
    where = target or (launch.fingerprint() if flow else None)
    if where is None:
        return ROOT / "dist" / f"{name}.zip"
    system = {"darwin": "macos", "win32": "windows"}.get(
        where["platform"], where["platform"]
    )
    machine = where["machine"].lower()
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    python = f"-py{target['python']}" if target is not None else ""
    return ROOT / "dist" / f"{name}{python}-{system}-{machine}.zip"


def build(args: argparse.Namespace) -> None:
    launch = load_launcher()
    plugin = read_json(ROOT / "plugin.json", "plugin manifest")
    mcp = read_json(args.mcp_json, "MCP configuration")
    servers = mcp_servers(mcp, args.mcp_json)
    config = read_json(args.config, "server configuration")
    reader = output_reader(config, args.config, launch)  # also checks the value
    if args.no_output_tools:
        reader = "none"
    reserved = {
        *(name.split("/")[0] for name in COPIED + OUTPUT_TOOLS_COPIED),
        "mcp.json",
        PACKAGE,
        FLOW_DIR,
        SSH_CONFIG,
        launch.BUNDLE_MANIFEST.name,
        launch.BUNDLED_PACKAGES.name,
    }
    if args.config.name in reserved:
        raise BuildError(
            f"the configuration file cannot be called {args.config.name!r} (the plugin "
            f"has a file of that name); rename it, e.g. to config.json"
        )
    target = target_interpreter(args.python, launch) if args.bundle_packages else None
    output = (
        args.output or default_output(plugin, target, args.flow is not None, launch)
    ).resolve()
    tools = (
        "without the output tools"
        if args.no_output_tools
        else f"with the output reader {reader!r}"
    )
    if target is not None:
        say(
            f"building for Python {target['version']} ({target['ext_suffix']}, "
            f"{target['machine']}) from {target['executable']}, {tools}"
        )
    else:
        say(
            f"building without the Python packages: the launcher installs them at the first "
            f"start, {tools}"
        )

    with tempfile.TemporaryDirectory(prefix="opm-flow-mcp-dist-") as tmp:
        work = Path(tmp)
        stage = work / "plugin"
        stage.mkdir()
        stage_sources(stage, args.mcp_json, output_tools=not args.no_output_tools)
        flow, executables, local_runs, bundled_lines = None, [], True, []
        if args.flow is not None:
            folder = args.flow.expanduser().resolve()
            if not folder.is_dir():
                raise BuildError(f"--flow {args.flow}: not a folder")
            say(f"copying {folder} to {FLOW_DIR}/")
            flow, executables = stage_flow(folder, stage)
            previous = bundle_config(config, flow)
            flow_size = sum(
                f.stat().st_size for f in (stage / FLOW_DIR).rglob("*") if f.is_file()
            )
            bundled_lines.append(
                f"flow: {flow} ({flow_size / 2**20:.0f} MiB from {folder}); "
                f"local.flow_binary in {args.config.name} was {previous!r}, "
                f"is {flow!r}"
            )
            local_runs = config["local"].get("enabled", True) is not False
            if not local_runs:
                bundled_lines.append(
                    "NOTE: local.enabled is false. Direct runs and Flow dry-run validation "
                    "are disabled. validate_deck requires local opmi."
                )
            foreign = foreign_libraries(stage / flow, stage / FLOW_DIR)
            if foreign:
                bundled_lines.append(
                    f"WARNING: flow loads {len(foreign)} shared libraries from "
                    f"outside {FLOW_DIR}/ and the system's own directories; every "
                    f"machine that uses the plugin needs them at the same place:"
                )
                bundled_lines += [f"    {library}" for library in foreign]
        ssh = stage_ssh_config(config, stage)
        if ssh is not None:
            say(f"copying {ssh[1]} to {SSH_CONFIG}")
            bundled_lines.append(
                f"ssh config: {SSH_CONFIG} (from {ssh[1]}); cluster.ssh_config "
                f"in {args.config.name} was {ssh[0]!r}, is {SSH_CONFIG!r}"
            )
        if flow is None and ssh is None:
            shutil.copyfile(args.config, stage / args.config.name)
        else:  # with the paths changed to the bundled files
            (stage / args.config.name).write_text(
                json.dumps(config, indent=2) + "\n", encoding="utf-8"
            )
        check_references(servers, stage, args.config.name)
        manifest = {
            "name": plugin["name"],
            "version": plugin["version"],
            "built": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        packages, missing = {}, []
        if target is not None:
            python = target["executable"]
            site_dir = stage / launch.BUNDLED_PACKAGES.name
            site_dir.mkdir()
            packages, missing = install_packages(python, site_dir, work, launch, reader)
            compile_bytecode(python, stage, site_dir)
            manifest.update(
                {
                    "python": target["python"],
                    "python_version": target["version"],
                    "ext_suffix": target["ext_suffix"],
                    "platform": target["platform"],
                    "machine": target["machine"],
                    "output_reader": reader,
                    "packages": packages,
                    "missing_optional": missing,
                }
            )
        if (
            target is not None or flow is not None
        ):  # the launcher reads it at every start
            manifest.update({"flow": flow, "executables": executables})
            (stage / launch.BUNDLE_MANIFEST.name).write_text(
                json.dumps(manifest, indent=2) + "\n"
            )
        files = sorted(
            p for p in stage.rglob("*") if p.is_file()
        )  # before the server runs in it
        checked_flow = flow if local_runs else None
        notes = (
            []
            if target is None or args.no_check
            else smoke_test(
                target["executable"], stage, servers, work, reader, checked_flow
            )
        )
        say(f"writing {output}")
        write_zip(files, stage, output)

    size = output.stat().st_size / 2**20
    print(f"{output} ({size:.1f} MiB, {len(files)} files)")
    if target is not None:
        print(
            f"  for Python {target['python']} ({target['ext_suffix']}) on {target['platform']} "
            f"{target['machine']}"
        )
    if args.no_output_tools:
        print(
            f"  output tools: left out (--no-output-tools); no {PACKAGE}/{OUTPUT_TOOLS}, no reader, "
            f"numpy or matplotlib"
        )
    else:
        print(f'  output reader: {reader} ("output_reader" in {args.config.name})')
    if target is not None:
        print(f"  packages: {', '.join(f'{n} {v}' for n, v in packages.items())}")
    else:
        print(
            "  packages: not bundled; the launcher installs them with pip at the first start "
            "(--bundle-packages bundles them)"
        )
    for requirement in missing:
        print(
            f"  NOT bundled: {requirement} (the packages of the output reader {reader!r} could not "
            f"all be installed for this Python and platform)"
        )
    for line in bundled_lines:
        print(f"  {line}")
    for note in notes:
        print(f"  {note}")
    if target is None:
        print("  not tested: the server is started only with --bundle-packages")
    elif args.no_check:
        print("  not tested (--no-check)")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build a zip of the OPM Flow MCP plugin with the given mcp.json and "
        "configuration file. By default its Python packages are not in it: the "
        "launcher installs them with pip at the first start.",
        epilog="With --bundle-packages the zip is for one platform and Python version: those of "
        "--python.",
    )
    parser.add_argument("mcp_json", type=Path, help="the mcp.json to put in the plugin")
    parser.add_argument(
        "config",
        type=Path,
        help="the server configuration file to put in the "
        "plugin, under its own name; mcp.json must refer to it as "
        '${PLUGIN_ROOT}/<name>. Its "output_reader" (opm, resdata or none) '
        "says which packages the output tools get",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="the zip to write (default: dist/"
        "<name>-<version>-py<X.Y>-<os>-<machine>.zip)",
    )
    parser.add_argument(
        "--flow",
        type=Path,
        metavar="DIR",
        help="a folder with flow (as bin/flow "
        "or flow) and what it needs, to bundle as flow/; local.flow_binary in the "
        "bundled configuration file is set to it, relative to the plugin root",
    )
    parser.add_argument(
        "--no-output-tools",
        action="store_true",
        help="leave out the output "
        "tools (output_inventory, extract_*, plot_*): their code is not in the "
        "zip, and no reader, numpy or matplotlib is installed or bundled",
    )
    parser.add_argument(
        "--bundle-packages",
        action="store_true",
        help="install the Python "
        "packages into the plugin (site-packages/), so that the first start needs "
        "neither pip nor network access; the zip is then for one platform and "
        "Python version",
    )
    parser.add_argument(
        "--python",
        help="with --bundle-packages: the Python to build for "
        "(default: the one running this script)",
    )
    parser.add_argument(
        "--no-check",
        action="store_true",
        help="with --bundle-packages: do not "
        "start the server from the staged plugin before writing the zip",
    )
    args = parser.parse_args()
    if not args.bundle_packages:
        for option, value in (("--python", args.python), ("--no-check", args.no_check)):
            if value:
                parser.error(f"{option} only applies with --bundle-packages")
    elif args.python is None:
        args.python = sys.executable
    try:
        build(args)
    except BuildError as exc:
        print(f"[package-for-dist] ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
