"""The packaging: the Agent Plugins 1.0.0 manifests (plugin.json, mcp.json) and the launcher
they start (scripts/launch.py).

The structural rules below are those of the Agent Plugins 1.0.0 specification
(https://agent-plugins.org/specification); no network is needed.
"""

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCHEMAS = "https://agent-plugins.org/schemas/1.0.0/"
PLUGIN_FIELDS = {
    "$schema",
    "name",
    "version",
    "description",
    "author",
    "homepage",
    "repository",
    "license",
    "keywords",
    "extensions",
}
STDIO_FIELDS = {"type", "command", "args", "env", "cwd"}
RE_NAME = re.compile(r"^(?!.*(?:--|\.\.))[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")


def load(name: str) -> dict:
    return json.loads((ROOT / name).read_text())


def test_agent_plugin_manifest() -> None:
    plugin = load("plugin.json")
    assert plugin["$schema"] == SCHEMAS + "plugin.schema.json"
    assert set(plugin) <= PLUGIN_FIELDS, set(plugin) - PLUGIN_FIELDS
    assert RE_NAME.match(plugin["name"]) and len(plugin["name"]) <= 64
    assert set(plugin["author"]) <= {"name", "email", "url"}
    assert all(isinstance(k, str) for k in plugin["keywords"])


def test_agent_plugin_mcp_config() -> None:
    mcp = load("mcp.json")
    assert set(mcp) == {"$schema", "mcpServers"}
    assert mcp["$schema"] == SCHEMAS + "mcp.schema.json"
    for name, server in mcp["mcpServers"].items():
        assert server["type"] == "stdio" and set(server) <= STDIO_FIELDS, name
        # command: one executable token, no placeholders; placeholders only in args/env/cwd.
        assert (
            server["command"]
            and " " not in server["command"]
            and "$" not in server["command"]
        )
        assert not {"PLUGIN_ROOT", "PLUGIN_DATA"} & set(server.get("env", {}))
        placeholders = re.findall(r"\$\{[^}]*\}", json.dumps(server))
        assert set(placeholders) <= {"${PLUGIN_ROOT}", "${PLUGIN_DATA}"}, placeholders
        script = server["args"][0].replace("${PLUGIN_ROOT}", str(ROOT))
        assert Path(script).is_file(), script


def test_versions_agree() -> None:
    with (ROOT / "pyproject.toml").open("rb") as f:
        version = tomllib.load(f)["project"]["version"]
    assert load("plugin.json")["version"] == version
    server = (ROOT / "opm_flow_mcp" / "server.py").read_text()
    assert f'SERVER_VERSION = "{version}"' in server


def test_launcher_keeps_stdout_clean(tmp_path: Path) -> None:
    """Whatever the launcher has to say goes to stderr: stdout is the MCP channel."""
    launcher = str(ROOT / "scripts" / "launch.py")
    for args in (["--help"], ["--no-such-option"]):
        r = subprocess.run(
            [sys.executable, launcher, *args],
            capture_output=True,
            text=True,
            check=False,
        )
        assert r.stdout == "" and r.stderr, (args, r)


def test_config_option(tmp_path: Path, monkeypatch) -> None:
    """--config names the configuration file, for the launcher and for the server itself, and
    wins over OPM_MCP_CONFIG."""
    import importlib.util
    import os

    spec = importlib.util.spec_from_file_location(
        "launch", ROOT / "scripts" / "launch.py"
    )
    launch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launch)
    wanted = tmp_path / "mine.json"
    monkeypatch.setenv("OPM_MCP_CONFIG", "/from/the/environment.json")
    assert launch.server_environment(tmp_path, str(wanted))["OPM_MCP_CONFIG"] == str(
        wanted.resolve()
    )
    assert (
        launch.server_environment(tmp_path)["OPM_MCP_CONFIG"]
        == "/from/the/environment.json"
    )
    # an unexpanded placeholder or an empty value counts as not given
    for unset in ("", "${CONFIG}"):
        env = launch.server_environment(tmp_path, unset)
        assert env["OPM_MCP_CONFIG"] == "/from/the/environment.json"

    from opm_flow_mcp import server, settings

    server.parse_arguments(["--config", str(wanted)])
    assert os.environ["OPM_MCP_CONFIG"] == str(wanted.resolve())
    assert settings.config_file() == str(wanted.resolve())


def load_module(name: str, path: Path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_launcher_fingerprint() -> None:
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "launch.py"), "--fingerprint"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    fingerprint = json.loads(r.stdout)
    assert fingerprint["python"] == f"{sys.version_info[0]}.{sys.version_info[1]}"
    assert (
        fingerprint["ext_suffix"]
        and fingerprint["machine"]
        and fingerprint["executable"]
    )


def test_launcher_picks_an_interpreter_for_the_bundle(
    tmp_path: Path, monkeypatch
) -> None:
    """The bundled packages run with this Python if they fit it, else with pythonX.Y from PATH,
    else not at all (and the launcher falls back to installing)."""
    import os

    launch = load_module("launch", ROOT / "scripts" / "launch.py")
    real = launch.fingerprint()
    assert launch.bundle_python(dict(real)) == sys.executable
    assert launch.same_machine("AMD64", "x86_64") and launch.same_machine(
        "aarch64", "arm64"
    )

    monkeypatch.setenv("PATH", str(tmp_path))
    foreign = {
        "python": "3.99",
        "ext_suffix": ".cpython-399-nowhere.so",
        "machine": "z80",
    }
    assert launch.bundle_python(foreign) is None
    assert "Python 3.99" in launch.mismatch_warning(foreign)

    if os.name != "nt":  # pythonX.Y from PATH, when this interpreter does not fit
        shim = tmp_path / f"python{real['python']}"
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        shim.chmod(0o755)
        monkeypatch.setattr(
            launch, "fingerprint", lambda: {**real, "ext_suffix": ".other.so"}
        )
        assert launch.bundle_python(dict(real)) == real["executable"]


async def list_tools_through_launcher(root: Path, data: Path) -> set[str]:
    from mcp import Client, StdioServerParameters

    params = StdioServerParameters(
        command=sys.executable,
        cwd=str(data),
        args=[str(root / "scripts" / "launch.py"), "--data-dir", str(data)],
    )
    async with Client(params) as client:
        return {t.name for t in (await client.list_tools()).tools}


def test_launcher_runs_a_bundle(tmp_path: Path) -> None:
    """A plugin with bundle.json runs the server on its site-packages/ and installs nothing. The
    bundle here borrows the site-packages of the Python that runs the tests."""
    import asyncio
    import shutil
    import sysconfig

    import pytest

    root = tmp_path / "plugin"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "launch.py", root / "scripts")
    for name in (
        "requirements.txt",
        "requirements-opm.txt",
        "requirements-resdata.txt",
    ):
        shutil.copy(ROOT / name, root)
    shutil.copytree(
        ROOT / "opm_flow_mcp",
        root / "opm_flow_mcp",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    try:
        (root / "site-packages").symlink_to(
            sysconfig.get_path("purelib"), target_is_directory=True
        )
    except OSError as exc:
        pytest.skip(f"cannot make a symbolic link here: {exc}")
    launch = load_module("launch", ROOT / "scripts" / "launch.py")
    (root / "bundle.json").write_text(json.dumps(launch.fingerprint()))
    data = tmp_path / "data"
    data.mkdir()

    tools = asyncio.run(list_tools_through_launcher(root, data))
    assert {"validate_deck", "run_deck", "submit_job"} <= tools
    assert not (data / "venv").exists()  # nothing was installed

    r = subprocess.run(
        [
            sys.executable,
            str(root / "scripts" / "launch.py"),
            "--install-only",
            "--data-dir",
            str(data),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0 and "bundled" in r.stderr and not (data / "venv").exists()

    # The bundle has opm (bundles without "output_reader" do): a configuration that switches the
    # output tools off makes do with it, one that wants resdata installs instead.
    bundle = launch.fingerprint()
    assert (
        launch.use_bundle(bundle, "opm")
        == launch.use_bundle(bundle, "none")
        == sys.executable
    )
    assert (
        launch.use_bundle({**bundle, "output_reader": "resdata"}, "resdata")
        == sys.executable
    )
    assert launch.use_bundle(bundle, "resdata") is None
    assert "asks for 'resdata'" in launch.reader_mismatch_warning(bundle, "resdata")


def test_launcher_installs_for_the_output_reader(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """The launcher takes "output_reader" from the configuration file the server will read
    (--config, else OPM_MCP_CONFIG, else config.json in the data directory) and installs
    requirements-<reader>.txt; a change of reader means a new installation."""
    launch = load_module("launch", ROOT / "scripts" / "launch.py")
    from opm_flow_mcp.server_config import DEFAULT_OUTPUT_READER, OUTPUT_READERS

    assert (
        launch.OUTPUT_READERS == OUTPUT_READERS
        and launch.DEFAULT_OUTPUT_READER == DEFAULT_OUTPUT_READER
    )
    with (ROOT / "pyproject.toml").open("rb") as f:
        extras = tomllib.load(f)["project"]["optional-dependencies"]
    assert set(extras) == set(OUTPUT_READERS) - {"none"}
    for reader in extras:  # the extra and the requirements file have the same packages
        assert sorted(extras[reader]) == sorted(launch.optional_requirements(reader)), (
            reader
        )
        assert any(
            line.startswith(reader) for line in launch.optional_requirements(reader)
        )
    assert (
        launch.optional_requirements("none") == []
        and launch.reader_requirements("none") is None
    )
    assert len({launch.wanted_stamp(reader) for reader in OUTPUT_READERS}) == 3

    monkeypatch.delenv("OPM_MCP_CONFIG", raising=False)
    data = tmp_path / "data"
    data.mkdir()

    def config(name: str, content: object) -> Path:
        path = tmp_path / name
        path.write_text(json.dumps(content))
        return path

    assert launch.configured_reader(None, data) == "opm"  # no configuration file at all
    assert (
        launch.configured_reader(
            str(config("r.json", {"output_reader": "resdata"})), data
        )
        == "resdata"
    )
    assert launch.configured_reader(str(config("o.json", {"local": {}})), data) == "opm"
    monkeypatch.setenv(
        "OPM_MCP_CONFIG", str(config("n.json", {"output_reader": "none"}))
    )
    assert launch.configured_reader(None, data) == "none"
    assert (
        launch.configured_reader("${CONFIG}", data) == "none"
    )  # an unexpanded placeholder
    monkeypatch.delenv("OPM_MCP_CONFIG")
    (data / "config.json").write_text(json.dumps({"output_reader": "resdata"}))
    assert launch.configured_reader(None, data) == "resdata"

    capsys.readouterr()
    for bad in (
        config("bad.json", {"output_reader": "resdat"}),
        tmp_path / "missing.json",
        config("list.json", []),
    ):
        assert launch.configured_reader(str(bad), data) == "opm"
        assert "WARNING" in capsys.readouterr().err

    stamp = data / "venv.stamp"
    (data / "venv" / "bin").mkdir(parents=True)
    (data / "venv" / "Scripts").mkdir()
    launch.venv_python(data / "venv").write_text("")
    stamp.write_text(launch.wanted_stamp("resdata"))
    assert launch.is_installed(data, "resdata") and not launch.is_installed(data, "opm")


def test_package_for_dist_checks_mcp_json(tmp_path: Path) -> None:
    """package-for-dist.py refuses an mcp.json that refers to files the plugin does not have, or
    that never passes the bundled configuration file to the server."""
    import pytest

    dist = load_module("package_for_dist", ROOT / "scripts" / "package-for-dist.py")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "launch.py").write_text("")
    (tmp_path / "site.json").write_text("{}")

    def server(*args: str) -> dict:
        return {
            "opm-flow": {
                "type": "stdio",
                "command": "python3",
                "args": [
                    "${PLUGIN_ROOT}/scripts/launch.py",
                    *args,
                    "--data-dir",
                    "${PLUGIN_DATA}",
                ],
            }
        }

    dist.check_references(
        server("--config", "${PLUGIN_ROOT}/site.json"), tmp_path, "site.json"
    )
    dist.check_references(
        server("--config=${PLUGIN_ROOT}/site.json"), tmp_path, "site.json"
    )
    with pytest.raises(dist.BuildError, match="local-config.json, which is not part"):
        dist.check_references(
            server("--config", "${PLUGIN_ROOT}/local-config.json"),
            tmp_path,
            "site.json",
        )
    with pytest.raises(dist.BuildError, match="never passes the configuration file"):
        dist.check_references(server(), tmp_path, "site.json")


def test_package_for_dist_bundles_flow(tmp_path: Path) -> None:
    """--flow DIR: the folder is copied to flow/ (links as files), flow is found in it, and
    local.flow_binary is pointed at it, relative to the plugin root."""
    import os

    import pytest

    dist = load_module("package_for_dist", ROOT / "scripts" / "package-for-dist.py")
    folder = tmp_path / "install"
    (folder / "bin").mkdir(parents=True)
    (folder / "lib").mkdir()
    (folder / "lib" / "libopm.so.1").write_text("library")
    real = tmp_path / "elsewhere-flow"
    real.write_text("#!/bin/sh\n")
    real.chmod(0o755)
    try:
        (folder / "bin" / "flow").symlink_to(real)
        (folder / "lib" / "libopm.so").symlink_to("libopm.so.1")
        (folder / "lib" / "broken.so").symlink_to("nowhere")
    except OSError as exc:
        pytest.skip(f"cannot make a symbolic link here: {exc}")
    stage = tmp_path / "plugin"
    stage.mkdir()

    flow, executables = dist.stage_flow(folder, stage)
    assert flow == "flow/bin/flow"
    copied = stage / "flow" / "bin" / "flow"
    assert (
        copied.is_file()
        and not copied.is_symlink()
        and copied.read_text() == "#!/bin/sh\n"
    )
    assert (stage / "flow" / "lib" / "libopm.so").read_text() == "library"
    assert not (stage / "flow" / "lib" / "broken.so").exists()
    if os.name != "nt":
        assert executables == ["flow/bin/flow"]

    config = {
        "local": {"enabled": True, "flow_binary": "/usr/bin/flow"},
        "cluster": {"flow_binary": "flow"},
    }
    assert dist.bundle_config(config, flow) == "/usr/bin/flow"
    assert config == {
        "local": {"enabled": True, "flow_binary": "flow/bin/flow"},
        "cluster": {"flow_binary": "flow"},
    }
    config = {}
    assert dist.bundle_config(config, flow) is None and config == {
        "local": {"flow_binary": "flow/bin/flow"}
    }

    (folder / "bin" / "flow").unlink()
    (folder / "flow").write_text("")
    assert dist.find_flow(folder) == folder / "flow"
    (folder / "flow").unlink()
    with pytest.raises(dist.BuildError, match="no flow executable"):
        dist.find_flow(folder)
    for sub in ("a", "b"):
        (folder / sub).mkdir()
        (folder / sub / "flow").write_text("")
    with pytest.raises(dist.BuildError, match="several flow executables"):
        dist.find_flow(folder)


def test_package_for_dist_bundles_the_ssh_config(tmp_path: Path, monkeypatch) -> None:
    """cluster.ssh_config: the file is copied into the plugin as ssh_config and the bundled
    configuration points at it, relative to the plugin root. A relative path is looked up in the
    checkout (ROOT), as the server running from it would."""
    import pytest

    dist = load_module("package_for_dist", ROOT / "scripts" / "package-for-dist.py")
    source = tmp_path / "cluster_ssh_config"
    source.write_text("Host cluster\n    User me\n")
    stage = tmp_path / "plugin"
    stage.mkdir()

    assert dist.stage_ssh_config({}, stage) is None
    assert dist.stage_ssh_config({"cluster": {"hostname": "cluster"}}, stage) is None
    assert not (stage / "ssh_config").exists()
    config = {"cluster": {"hostname": "cluster", "ssh_config": str(source)}}
    assert dist.stage_ssh_config(config, stage) == (str(source), str(source))
    assert config == {"cluster": {"hostname": "cluster", "ssh_config": "ssh_config"}}
    assert (stage / "ssh_config").read_text() == "Host cluster\n    User me\n"

    monkeypatch.setattr(dist, "ROOT", tmp_path)
    config = {"cluster": {"ssh_config": "cluster_ssh_config"}}
    assert dist.stage_ssh_config(config, stage) == ("cluster_ssh_config", str(source))
    with pytest.raises(dist.BuildError, match="no file .*missing.* relative to"):
        dist.stage_ssh_config({"cluster": {"ssh_config": "missing"}}, stage)
    with pytest.raises(
        dist.BuildError, match="must be the path of an ssh configuration file"
    ):
        dist.stage_ssh_config({"cluster": {"ssh_config": ""}}, stage)


def test_packaged_ssh_config_is_read_from_the_plugin(tmp_path: Path) -> None:
    """End to end: the zip holds ssh_config, and the server unpacked from it reads the bundled
    configuration with ssh_config resolved inside the plugin, and passes it to ssh as -F."""
    import zipfile

    mcp = {
        "mcpServers": {
            "opm-flow": {
                "type": "stdio",
                "command": "python3",
                "args": [
                    "${PLUGIN_ROOT}/scripts/launch.py",
                    "--config",
                    "${PLUGIN_ROOT}/site.json",
                    "--data-dir",
                    "${PLUGIN_DATA}",
                ],
            }
        }
    }
    (tmp_path / "mcp.json").write_text(json.dumps(mcp))
    ssh_config = tmp_path / "my_ssh_config"
    ssh_config.write_text("Host cluster\n    HostName login.example.org\n")
    config = {
        "local": {"enabled": True},
        "cluster": {
            "hostname": "cluster",
            "scheduler": "slurm",
            "ssh_config": str(ssh_config),
            "queues": [{"name": "q", "cores_per_node": 4}],
        },
    }
    (tmp_path / "site.json").write_text(json.dumps(config))
    output = tmp_path / "plugin.zip"

    r = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "package-for-dist.py"),
            str(tmp_path / "mcp.json"),
            str(tmp_path / "site.json"),
            "-o",
            str(output),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    assert f"ssh config: ssh_config (from {ssh_config})" in r.stdout
    unpacked = tmp_path / "unpacked"
    with zipfile.ZipFile(output) as archive:
        assert archive.read("ssh_config") == ssh_config.read_bytes()
        bundled = json.loads(archive.read("site.json"))
        archive.extractall(unpacked)
    assert bundled["cluster"]["ssh_config"] == "ssh_config"
    assert {k: v for k, v in bundled["cluster"].items() if k != "ssh_config"} == {
        k: v for k, v in config["cluster"].items() if k != "ssh_config"
    }

    ssh_config.unlink()  # the plugin must not need the original
    code = (
        "import json, sys; from opm_flow_mcp.clusters import Cluster; "
        "from opm_flow_mcp.server_config import ServerConfig; "
        "c = ServerConfig.from_file('site.json').cluster; "
        "print(json.dumps([c.ssh_config, Cluster(c).runner.wrap(['squeue'])]))"
    )
    r = subprocess.run(
        [sys.executable, "-c", code],
        cwd=unpacked,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    resolved, command = json.loads(r.stdout)
    assert Path(resolved) == (unpacked / "ssh_config").resolve()
    assert command[:3] == ["ssh", "-F", resolved]


def test_launcher_restores_executables(tmp_path: Path, monkeypatch) -> None:
    import os

    import pytest

    if os.name == "nt":
        pytest.skip("no executable bits on Windows")
    launch = load_module("launch", ROOT / "scripts" / "launch.py")
    monkeypatch.setattr(launch, "ROOT", tmp_path)
    flow = tmp_path / "flow" / "bin" / "flow"
    flow.parent.mkdir(parents=True)
    flow.write_text("#!/bin/sh\n")
    flow.chmod(0o644)  # as an unpacker that ignores the recorded mode leaves it
    launch.restore_executables({"executables": ["flow/bin/flow", "flow/bin/gone"]})
    assert flow.stat().st_mode & 0o777 == 0o755


def test_launcher_reads_a_manifest_without_packages(
    tmp_path: Path, monkeypatch
) -> None:
    """package-for-dist.py --flow without --bundle-packages writes a bundle.json with the
    executables but no site-packages/: the launcher reads the executables from it, and installs
    the packages as without a bundle."""
    launch = load_module("launch", ROOT / "scripts" / "launch.py")
    monkeypatch.setattr(launch, "BUNDLE_MANIFEST", tmp_path / "bundle.json")
    monkeypatch.setattr(launch, "BUNDLED_PACKAGES", tmp_path / "site-packages")
    assert launch.read_manifest() is None and launch.read_bundle(None) is None

    manifest = {
        "name": "opm-flow-mcp",
        "flow": "flow/bin/flow",
        "executables": ["flow/bin/flow"],
    }
    (tmp_path / "bundle.json").write_text(json.dumps(manifest))
    assert launch.read_manifest() == manifest
    assert launch.read_bundle(manifest) is None  # no site-packages/
    (tmp_path / "site-packages").mkdir()
    assert launch.read_bundle(manifest) is None  # nothing says what it was built for
    bundle = {**manifest, **launch.fingerprint()}
    assert launch.read_bundle(bundle) == bundle

    (tmp_path / "bundle.json").write_text("[]")
    assert launch.read_manifest() is None


def test_package_for_dist_makes_a_plain_zip(tmp_path: Path) -> None:
    """By default package-for-dist.py installs nothing: the zip holds the plugin's own files, the
    given mcp.json and configuration file, and no site-packages/ or bundle.json."""
    import zipfile

    mcp = {
        "mcpServers": {
            "opm-flow": {
                "type": "stdio",
                "command": "python3",
                "args": [
                    "${PLUGIN_ROOT}/scripts/launch.py",
                    "--config",
                    "${PLUGIN_ROOT}/site.json",
                    "--data-dir",
                    "${PLUGIN_DATA}",
                ],
            }
        }
    }
    (tmp_path / "mcp.json").write_text(json.dumps(mcp))
    config = {"output_reader": "resdata", "local": {"flow_binary": "/usr/bin/flow"}}
    (tmp_path / "site.json").write_text(json.dumps(config))
    output = tmp_path / "out" / "plugin.zip"
    script = str(ROOT / "scripts" / "package-for-dist.py")

    r = subprocess.run(
        [
            sys.executable,
            script,
            str(tmp_path / "mcp.json"),
            str(tmp_path / "site.json"),
            "-o",
            str(output),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    assert "not bundled" in r.stdout and "venv" not in r.stderr
    with zipfile.ZipFile(output) as archive:
        names = set(archive.namelist())
        assert json.loads(archive.read("mcp.json")) == mcp
        assert json.loads(archive.read("site.json")) == config
    assert {
        "plugin.json",
        "scripts/launch.py",
        "opm_flow_mcp/__main__.py",
        "requirements.txt",
        "requirements-resdata.txt",
        "opm_flow_mcp/ext/output/plots.py",
    } <= names
    assert not any(
        n.startswith("site-packages/") or n == "bundle.json" or n.endswith(".pyc")
        for n in names
    )

    for option in ("--no-check", "--python=python3"):
        r = subprocess.run(
            [
                sys.executable,
                script,
                str(tmp_path / "mcp.json"),
                str(tmp_path / "site.json"),
                "-o",
                str(output),
                option,
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert r.returncode == 2 and "only applies with --bundle-packages" in r.stderr

    dist = load_module("package_for_dist", ROOT / "scripts" / "package-for-dist.py")
    launch = load_module("launch", ROOT / "scripts" / "launch.py")
    plugin = {"name": "opm-flow-mcp", "version": "1.0.0"}
    assert (
        dist.default_output(plugin, None, False, launch).name
        == "opm-flow-mcp-1.0.0.zip"
    )
    target = {"python": "3.13", "platform": "darwin", "machine": "arm64"}
    assert (
        dist.default_output(plugin, target, False, launch).name
        == "opm-flow-mcp-1.0.0-py3.13-macos-arm64.zip"
    )
    assert re.fullmatch(
        r"opm-flow-mcp-1\.0\.0-[a-z0-9]+-[a-z0-9_]+\.zip",
        dist.default_output(plugin, None, True, launch).name,
    )


def test_package_for_dist_leaves_out_the_output_tools(
    tmp_path: Path, monkeypatch
) -> None:
    """--no-output-tools: the zip has neither the code of the output tools (opm_flow_mcp/ext/
    output) nor the requirements files of their readers, the launcher installs nothing for them,
    and the server from it runs without them and says so."""
    import asyncio
    import zipfile

    from mcp import Client, StdioServerParameters

    mcp = {
        "mcpServers": {
            "opm-flow": {
                "type": "stdio",
                "command": "python3",
                "args": [
                    "${PLUGIN_ROOT}/scripts/launch.py",
                    "--config",
                    "${PLUGIN_ROOT}/site.json",
                    "--data-dir",
                    "${PLUGIN_DATA}",
                ],
            }
        }
    }
    (tmp_path / "mcp.json").write_text(json.dumps(mcp))
    (tmp_path / "site.json").write_text(json.dumps({"output_reader": "opm"}))
    output = tmp_path / "plugin.zip"
    r = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "package-for-dist.py"),
            str(tmp_path / "mcp.json"),
            str(tmp_path / "site.json"),
            "-o",
            str(output),
            "--no-output-tools",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    assert "output tools: left out" in r.stdout and "output reader" not in r.stdout
    unpacked = tmp_path / "unpacked"
    with zipfile.ZipFile(output) as archive:
        names = set(archive.namelist())
        archive.extractall(unpacked)
    assert {
        "opm_flow_mcp/server.py",
        "opm_flow_mcp/ext/__init__.py",
        "requirements.txt",
    } <= names
    assert not any(n.startswith("opm_flow_mcp/ext/output") for n in names), names
    assert not any(
        Path(n).name in ("plots.py", "results.py", "readers.py") for n in names
    )
    assert not {"requirements-opm.txt", "requirements-resdata.txt"} & names

    # The launcher of such a plugin installs for no reader, whatever the configuration says.
    launch = load_module("launch", unpacked / "scripts" / "launch.py")
    assert launch.configured_reader(str(unpacked / "site.json"), tmp_path) == "none"
    assert (
        load_module("launch", ROOT / "scripts" / "launch.py").configured_reader(
            str(unpacked / "site.json"), tmp_path
        )
        == "opm"
    )

    async def session() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "opm_flow_mcp"],
            cwd=str(unpacked),
            env={
                "OPM_MCP_LOG_FILE": str(tmp_path / "server.log"),
                "OPM_MCP_CONFIG": str(unpacked / "site.json"),
            },
        )
        async with Client(params) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            assert {
                "validate_deck",
                "run_deck",
                "simulation_status",
                "submit_job",
            } <= tools
            assert not any(
                t.startswith(("plot_", "extract_", "output_")) for t in tools
            ), tools
            assert "THE OUTPUT TOOLS ARE NOT AVAILABLE" in client.instructions
            assert "built without them" in client.instructions
            assert "plot_summary" not in client.instructions

    asyncio.run(session())
