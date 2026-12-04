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

HERE = Path(__file__).resolve().parent
SCHEMAS = "https://agent-plugins.org/schemas/1.0.0/"
PLUGIN_FIELDS = {"$schema", "name", "version", "description", "author", "homepage", "repository",
                 "license", "keywords", "extensions"}
STDIO_FIELDS = {"type", "command", "args", "env", "cwd"}
RE_NAME = re.compile(r"^(?!.*(?:--|\.\.))[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")


def load(name: str) -> dict:
    return json.loads((HERE / name).read_text())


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
        assert server["command"] and " " not in server["command"] and "$" not in server["command"]
        assert not {"PLUGIN_ROOT", "PLUGIN_DATA"} & set(server.get("env", {}))
        placeholders = re.findall(r"\$\{[^}]*\}", json.dumps(server))
        assert set(placeholders) <= {"${PLUGIN_ROOT}", "${PLUGIN_DATA}"}, placeholders
        script = server["args"][0].replace("${PLUGIN_ROOT}", str(HERE))
        assert Path(script).is_file(), script


def test_versions_agree() -> None:
    with (HERE / "pyproject.toml").open("rb") as f:
        version = tomllib.load(f)["project"]["version"]
    assert load("plugin.json")["version"] == version
    server = (HERE / "opm_flow_mcp" / "server.py").read_text()
    assert f'SERVER_VERSION = "{version}"' in server


def test_launcher_keeps_stdout_clean(tmp_path: Path) -> None:
    """Whatever the launcher has to say goes to stderr: stdout is the MCP channel."""
    launcher = str(HERE / "scripts" / "launch.py")
    for args in (["--help"], ["--no-such-option"]):
        r = subprocess.run([sys.executable, launcher, *args], capture_output=True, text=True)
        assert r.stdout == "" and r.stderr, (args, r)
