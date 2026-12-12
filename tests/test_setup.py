"""How the server adapts to what is installed: deck validation without opmi (a dry run of flow
instead), and no output tools without the package that reads the output files (opm or resdata,
as "output_reader" in the configuration file says) or with "output_reader": "none". Needs
neither flow nor a cluster: flow is a stand-in script.
"""

import asyncio
import os
import stat
import sys
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

from opm_flow_mcp.simulation.deck_validator import FLOW_DRY_RUN_ARGS, DeckValidator

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_TOOLS = {
    "output_inventory",
    "extract_summary",
    "extract_cell_data",
    "plot_cell_property",
    "plot_summary",
    "plot_well_curves",
    "plot_well_placement",
    "plot_cell_slices",
    "plot_grid_3d",
}

# What flow prints for a deck with an unknown keyword (opm-simulators 2025.10).
FLOW_PARSE_ERROR = """
Error: Unrecoverable errors while loading input: Problem with keyword EQLDIMSWRONG
In /decks/SPE1CASE1_WRONG.DATA line 31
Unknown keyword: EQLDIMSWRONG

Warning: something unrelated
"""


def fake_flow(directory: Path) -> Path:
    """A stand-in for flow: records its arguments; fails like flow does when the deck's name
    contains WRONG. Written in Python so that it also runs where there is no /bin/sh."""
    script = directory / "fake_flow.py"
    script.write_text(
        "import sys\n"
        f"open({str(directory / 'flow_args.txt')!r}, 'w').write('\\n'.join(sys.argv[1:]))\n"
        "if 'WRONG' in sys.argv[-1]:\n"
        f"    sys.stderr.write({FLOW_PARSE_ERROR!r})\n"
        "    sys.exit(1)\n"
    )
    if os.name == "nt":
        launcher = directory / "flow.bat"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        launcher = directory / "flow"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)
    return launcher


def test_flow_verdict() -> None:
    cmd = ["flow", *FLOW_DRY_RUN_ARGS, "X.DATA"]
    bad = DeckValidator.flow_verdict(Path("X.DATA"), cmd, 1, "", FLOW_PARSE_ERROR)
    assert (
        bad["valid"] is False
        and bad["failed_stage"] == "flow_dry_run"
        and bad["validator"] == "flow dry run"
    )
    assert (
        len(bad["errors"]) == 1 and "Unknown keyword: EQLDIMSWRONG" in bad["errors"][0]
    ), bad["errors"]
    assert "line 31" in bad["errors"][0] and "Warning" not in bad["errors"][0]
    assert bad["log_messages"] == ["Warning: something unrelated"]
    # A failure that prints no line starting with "Error" still reports everything flow said.
    crash = DeckValidator.flow_verdict(
        Path("X.DATA"), cmd, 139, "some output", "Segmentation fault"
    )
    assert (
        crash["valid"] is False
        and "Segmentation fault" in crash["errors"][0]
        and "some output" in crash["errors"][0]
    )
    silent = DeckValidator.flow_verdict(Path("X.DATA"), cmd, 3, "", "")
    assert "return code 3" in silent["errors"][0]
    good = DeckValidator.flow_verdict(Path("X.DATA"), cmd, 0, "", "")
    assert (
        good["valid"] is True and good["errors"] == [] and good["failed_stage"] is None
    )


def test_validation_falls_back_to_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow = fake_flow(tmp_path)
    monkeypatch.setenv("OPM_OPMI_BINARY", str(tmp_path / "no_such_opmi"))
    monkeypatch.setenv("OPM_FLOW_BINARY", str(flow))
    monkeypatch.delenv("OPM_MCP_CONFIG", raising=False)
    good = tmp_path / "CASE.DATA"
    good.write_text("RUNSPEC\n")
    wrong = tmp_path / "CASE_WRONG.DATA"
    wrong.write_text("RUNSPEC\n")

    r = DeckValidator()(str(good))
    assert (
        r["valid"] is True
        and r["validator"] == "flow dry run"
        and "opmi was not found" in r["note"]
    )
    args = (tmp_path / "flow_args.txt").read_text().splitlines()
    assert args[:3] == [
        "--enable-dry-run=true",
        "--output-mode=none",
        "--enable-ecl-output=false",
    ]
    assert args[-1] == str(good) and args[3].startswith("--output-dir=")
    assert not Path(
        args[3].split("=", 1)[1]
    ).exists()  # the scratch output directory is removed

    r = DeckValidator()(str(wrong))
    assert r["valid"] is False and any("EQLDIMSWRONG" in e for e in r["errors"]), r

    # Neither opmi nor flow: the error names both.
    monkeypatch.setenv("OPM_FLOW_BINARY", str(tmp_path / "no_such_flow"))
    with pytest.raises(Exception, match="neither opmi .* nor flow") as info:
        DeckValidator()(str(good))
    assert "no_such_opmi" in str(info.value) and "no_such_flow" in str(info.value)


async def tools_without_reader(
    tmp_path: Path, reader: str, hidden: str | None, message: str
) -> None:
    # An import hook that refuses the reader's package makes its import fail wherever it is
    # looked for, as if the package were not installed (also when this Python does have it).
    hide = (
        (
            "import sys\n"
            "class Hide:\n"
            "    def find_spec(self, name, path=None, target=None):\n"
            f"        if name == {hidden!r} or name.startswith({hidden!r} + '.'):\n"
            "            raise ImportError(name + ' is hidden for this test')\n"
            "sys.meta_path.insert(0, Hide())\n"
        )
        if hidden
        else ""
    )
    start = hide + "from opm_flow_mcp.server import main\nmain()\n"
    log_file = tmp_path / "server.log"
    config = tmp_path / "config.json"
    config.write_text(f'{{"output_reader": "{reader}"}}')
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", start],
        cwd=str(ROOT),
        env={"OPM_MCP_LOG_FILE": str(log_file), "OPM_MCP_CONFIG": str(config)},
    )
    async with Client(params) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert not names & OUTPUT_TOOLS, names & OUTPUT_TOOLS
        assert {
            "validate_deck",
            "run_deck",
            "simulation_status",
            "submit_job",
            "job_status",
        } <= names
        assert "THE OUTPUT TOOLS ARE NOT AVAILABLE" in client.instructions
        assert "plot_summary" in client.instructions and message in client.instructions
        missing = await client.call_tool(
            "plot_summary", {"keys": ["FOPR"], "case_path": "X"}
        )
        assert missing.is_error
    assert "output tools" in log_file.read_text()


@pytest.mark.parametrize(
    "reader, hidden, message",
    [
        ("opm", "opm", "the opm Python package"),
        ("resdata", "resdata", "the resdata Python package"),
        (
            "none",
            None,
            'the configuration file switches them off ("output_reader": "none")',
        ),
    ],
)
def test_output_tools_are_withdrawn_without_their_reader(
    tmp_path: Path, reader: str, hidden: str | None, message: str
) -> None:
    asyncio.run(tools_without_reader(tmp_path, reader, hidden, message))


def test_relative_flow_binary_is_relative_to_the_plugin_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """local.flow_binary = flow/bin/flow (as package-for-dist.py --flow writes it) means flow in
    the plugin, wherever the server is started from; a bare name is looked up on PATH."""
    from opm_flow_mcp import settings
    from opm_flow_mcp.server_config import LocalConfig, ServerConfig

    root = settings.PROJECT_DIR
    assert settings.plugin_relative("flow/bin/flow") == str(
        root / "flow" / "bin" / "flow"
    )
    assert settings.plugin_relative("flow") == "flow"
    absolute = str(Path(os.sep, "opt", "opm", "bin", "flow"))
    assert settings.plugin_relative(absolute) == absolute

    monkeypatch.chdir(Path(os.sep))
    monkeypatch.setattr(
        settings,
        "_config",
        ServerConfig(local=LocalConfig(flow_binary="flow/bin/flow")),
    )
    assert settings.flow_binary() == (root / "flow" / "bin" / "flow").resolve()
