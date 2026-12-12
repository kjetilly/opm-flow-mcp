"""Wire-level checks of how a connection opens: MCP protocol revision 2026-07-28 (no initialize
handshake; server/discover and a protocol-version/client envelope in every request's _meta) and
the 2025-11-25 initialize handshake the server still serves to older clients.

Raw JSON lines over stdio, so the checks do not depend on what the SDK's own client does.

    uv run pytest -s tests/test_protocol.py
"""

import json
import os
import queue
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
MODERN = "2026-07-28"
LEGACY = "2025-11-25"
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"
ENVELOPE = {
    VERSION_KEY: MODERN,
    "io.modelcontextprotocol/clientInfo": {"name": "test_protocol", "version": "0"},
    "io.modelcontextprotocol/clientCapabilities": {},
}
INVALID_PARAMS = -32602
METHOD_NOT_FOUND = -32601
UNSUPPORTED_PROTOCOL_VERSION = -32022


class Wire:
    """The server as a subprocess, spoken to one JSON-RPC line at a time."""

    def __init__(self, log_file: Path) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "opm_flow_mcp"],
            cwd=ROOT,
            text=True,
            encoding="utf-8",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "OPM_MCP_LOG_FILE": str(log_file)},
        )
        self.lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.last_id = 0

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.lines.put(line)

    def send(self, message: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def request(
        self, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self.last_id += 1
        self.send(
            {
                "jsonrpc": "2.0",
                "id": self.last_id,
                "method": method,
                "params": params or {},
            }
        )
        reply = json.loads(self.lines.get(timeout=60))
        assert reply["id"] == self.last_id, reply
        return reply

    def close(self) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.close()  # stdin EOF is the stdio shutdown signal
        self.proc.wait(timeout=30)


@pytest.fixture
def wire(tmp_path: Path) -> Iterator[Wire]:
    w = Wire(tmp_path / "server.log")
    try:
        yield w
    finally:
        w.close()


def enveloped(**params: Any) -> dict[str, Any]:
    return {**params, "_meta": dict(ENVELOPE)}


def test_modern_connection_opens_with_discover(wire: Wire) -> None:
    reply = wire.request("server/discover", enveloped())
    result = reply["result"]
    assert result["resultType"] == "complete"
    assert MODERN in result["supportedVersions"]
    assert result["_meta"][SERVER_INFO_KEY] == {"name": "opm-flow", "version": "1.0.0"}
    assert result["instructions"].startswith(
        "Tools for validating and running OPM Flow"
    )
    assert result["ttlMs"] >= 0 and result["cacheScope"] in ("public", "private")
    # Only what the server offers: tools, which never change while it runs, and the tasks extension.
    assert result["capabilities"] == {
        "tools": {"listChanged": False},
        "extensions": {"io.modelcontextprotocol/tasks": {}},
    }

    # No handshake: the next request is served straight away, from its own envelope.
    tools = wire.request("tools/list", enveloped())["result"]
    assert tools["resultType"] == "complete" and "validate_deck" in {
        t["name"] for t in tools["tools"]
    }

    # Features that are not offered, and methods the revision removed, are unknown methods.
    for method, params in (
        ("prompts/list", {}),
        ("resources/list", {}),
        ("ping", {}),
        ("subscriptions/listen", {"notifications": {"toolsListChanged": True}}),
    ):
        assert (
            wire.request(method, enveloped(**params))["error"]["code"]
            == METHOD_NOT_FOUND
        ), method

    # The connection is now a 2026-07-28 one: the old handshake is refused, naming what is served.
    error = wire.request(
        "initialize",
        {
            "protocolVersion": LEGACY,
            "capabilities": {},
            "clientInfo": {"name": "test_protocol", "version": "0"},
        },
    )["error"]
    assert error["code"] == UNSUPPORTED_PROTOCOL_VERSION
    assert error["data"] == {"supported": [MODERN], "requested": LEGACY}


def test_unsupported_version_is_refused(wire: Wire) -> None:
    params = enveloped()
    params["_meta"][VERSION_KEY] = "1900-01-01"
    error = wire.request("server/discover", params)["error"]
    assert error["code"] == UNSUPPORTED_PROTOCOL_VERSION
    assert error["data"] == {"supported": [MODERN], "requested": "1900-01-01"}


def test_incomplete_envelope_is_refused(wire: Wire) -> None:
    error = wire.request("tools/list", {"_meta": {VERSION_KEY: MODERN}})["error"]
    assert error["code"] == INVALID_PARAMS
    assert "io.modelcontextprotocol/clientCapabilities" in error["message"]


def test_legacy_handshake(wire: Wire) -> None:
    # initialize selects the handshake era even when the client proposes 2026-07-28, which has no
    # initialize; the server answers with the newest handshake revision.
    result = wire.request(
        "initialize",
        {
            "protocolVersion": MODERN,
            "capabilities": {},
            "clientInfo": {"name": "test_protocol", "version": "0"},
        },
    )["result"]
    assert result["protocolVersion"] == LEGACY
    assert result["serverInfo"] == {"name": "opm-flow", "version": "1.0.0"}
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    wire.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert "validate_deck" in {
        t["name"] for t in wire.request("tools/list")["result"]["tools"]
    }
