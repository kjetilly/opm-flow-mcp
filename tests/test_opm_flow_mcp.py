"""End-to-end test: launches the MCP server as a stdio subprocess with the official MCP
client and exercises all tools on opm-data/spe1/SPE1CASE1.DATA, on a broken copy of it
(EQLDIMS -> EQLDIMSWRONG, written to a temporary directory),
and the 2D plotting on a dry run of opm-data/spe10model1/SPE10_MODEL1_CP.DATA (100x1x20).
It runs once for each output reader there is in this Python: opm (always) and resdata (when it
is installed, `uv sync --extra resdata`).

    uv run pytest -s
"""

import asyncio
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

ROOT = Path(__file__).resolve().parent.parent
SPE1 = ROOT.parent / "opm-data" / "spe1"
GOOD = SPE1 / "SPE1CASE1.DATA"


def write_wrong_deck(directory: Path) -> Path:
    """SPE1CASE1 with the unknown keyword EQLDIMSWRONG on line 31 (the deck has no includes)."""
    text = GOOD.read_text()
    assert "\nEQLDIMS\n" in text
    directory.mkdir(parents=True, exist_ok=True)
    wrong = directory / "SPE1CASE1_WRONG.DATA"
    wrong.write_text(text.replace("\nEQLDIMS\n", "\nEQLDIMSWRONG\n", 1))
    return wrong


SPE10_CP = ROOT.parent / "opm-data" / "spe10model1" / "SPE10_MODEL1_CP.DATA"
TOOLS = {
    "validate_deck",
    "run_deck",
    "simulation_status",
    "simulation_result",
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
# Covered by test_cluster.py (cancelling needs a run that does not end by itself).
LOCAL_TOOLS = {"cancel_run"}
# Covered by test_cluster.py.
JOB_TOOLS = {
    "list_queues",
    "submit_job",
    "submit_ensemble",
    "job_status",
    "cancel_job",
    "list_job_output_files",
    "flow_options",
}


# opm comes from the build tree next to the project or from an installed opm package.
READERS = ["opm"] + (["resdata"] if importlib.util.find_spec("resdata") else [])


def server_params(log_file: Path, reader: str) -> StdioServerParameters:
    config = log_file.parent / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"output_reader": reader}))
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "opm_flow_mcp"],
        cwd=str(ROOT),
        env={"OPM_MCP_LOG_FILE": str(log_file), "OPM_MCP_CONFIG": str(config)},
    )


async def call(client: Client, name: str, **arguments):
    result = await client.call_tool(name, arguments)
    assert not result.is_error, result.content[0].text
    data = result.structured_content
    # dict-returning tools may be wrapped as {"result": {...}} depending on the SDK.
    return data["result"] if set(data) == {"result"} else data


async def scenario(log_file: Path, reader: str) -> None:
    WRONG = write_wrong_deck(log_file.parent)
    async with Client(server_params(log_file, reader)) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert names == TOOLS | LOCAL_TOOLS | JOB_TOOLS, names
        print("tools:", sorted(names))

        v = await call(client, "validate_deck", deck_path=str(GOOD))
        print("validate good :", v["valid"], "stages:", v["stages_completed"])
        assert v["valid"] is True

        v = await call(client, "validate_deck", deck_path=str(WRONG))
        print(
            "validate wrong:",
            v["valid"],
            "failed at:",
            v["failed_stage"],
            "errors:",
            v["errors"],
        )
        assert v["valid"] is False
        assert v["failed_stage"] == "parse_deck"
        assert any("EQLDIMSWRONG" in e for e in v["errors"])

        bad = await client.call_tool(
            "validate_deck", {"deck_path": str(SPE1 / "NO_SUCH.DATA")}
        )
        assert bad.is_error and "not found" in bad.content[0].text

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            r = await call(
                client, "run_deck", deck_path=str(GOOD), output_dir=str(tmp / "run")
            )
            run_id = r["run_id"]
            print("run started   :", run_id)
            seen_running = False
            while True:
                s = await call(client, "simulation_status", run_id=run_id)
                if s["state"] not in ("running", "initializing", "starting"):
                    break
                seen_running = True
                print(
                    f"  status: {s['state']:12s} day {s.get('current_day')}/{s.get('total_days')}"
                    f" ({s.get('progress_percent')}%)"
                )
                await asyncio.sleep(1)
            print("final status  :", s["state"], s["progress_percent"], "%")
            assert s["state"] == "completed", s
            assert seen_running

            res = await call(client, "simulation_result", run_id=run_id)
            assert res["complete"] is True
            perf = res["performance"]
            print("timesteps     :", perf["Number of timesteps"])
            cum = res["final_well_report"]["tables"][
                "CUMULATIVE PRODUCTION/INJECTION TOTALS"
            ]
            field = next(row for row in cum["rows"] if row["WELL NAME"] == "FIELD")
            print(
                "FIELD cum oil :",
                field["OIL PROD"],
                "MSTB; gas inj:",
                field["GAS INJ"],
                "MMSCF",
            )
            assert field["OIL PROD"] > 0

            # Lookup by deck_path + output_dir without run_id must also work.
            s2 = await call(
                client,
                "simulation_status",
                deck_path=str(GOOD),
                output_dir=str(tmp / "run"),
            )
            assert s2["state"] == "completed", s2

            await output_tools(client, run_id, tmp)

            r = await call(
                client,
                "run_deck",
                deck_path=str(WRONG),
                output_dir=str(tmp / "run_wrong"),
                wait=True,
            )
            print(
                "wrong run     :",
                r["status"]["state"],
                r["status"].get("errors", [])[:1],
            )
            assert r["status"]["state"] == "failed"


async def plot(client: Client, name: str, **arguments):
    result = await client.call_tool(name, arguments)
    assert not result.is_error, result.content[0].text
    images = [c for c in result.content if c.type == "image"]
    assert len(images) == 1 and images[0].mime_type == "image/png"
    meta = result.structured_content
    assert Path(meta["image_file"]).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    return meta


async def output_tools(client: Client, run_id: str, tmp: Path) -> None:
    """Inventory, summary/cell extraction and plots on the finished SPE1 run (10x10x3)."""
    inv = await call(client, "output_inventory", run_id=run_id, summary_pattern="W*")
    print(
        "inventory     :",
        inv["grid"]["dims"],
        inv["unit_system"],
        len(inv["restart"]["report_steps"]),
        "restart steps;",
        inv["summary"]["num_keys"],
        "W* keys",
    )
    assert inv["grid"]["dims"] == [10, 10, 3] and inv["grid"]["model_type"] == "3D"
    assert (
        "PRESSURE" in inv["restart"]["arrays_last_step"]
        and "PORO" in inv["init_arrays"]
    )
    assert {w["name"] for w in inv["restart"]["wells_last_step"]} == {"PROD", "INJ"}
    assert all(k.startswith("W") for k in inv["summary"]["keys"])

    csv_file = tmp / "spe1_summary.csv"
    smry = await call(
        client,
        "extract_summary",
        run_id=run_id,
        keys=["FOPR", "WBHP:*"],
        report_steps_only=True,
        output_file=str(csv_file),
    )
    print(
        "summary       :",
        smry["keys"],
        smry["num_points"],
        "points; FOPR last",
        smry["stats"]["FOPR"]["last"],
    )
    assert smry["keys"] == ["FOPR", "WBHP:INJ", "WBHP:PROD"]
    assert len(smry["values"]["FOPR"]) == smry["num_points"] == len(smry["time_days"])
    assert csv_file.read_text().splitlines()[0] == "TIME,DATE,FOPR,WBHP:INJ,WBHP:PROD"

    bad = await client.call_tool(
        "extract_summary", {"run_id": run_id, "keys": ["NOSUCHKEY"]}
    )
    assert bad.is_error and "not found" in bad.content[0].text

    cells = await call(
        client,
        "extract_cell_data",
        case_path=str(tmp / "run" / "SPE1CASE1.UNRST"),
        arrays=["PRESSURE", "SOIL", "PORO"],
        cells=[[1, 1, 1], [10, 10, 3]],
    )
    rows = [dict(zip(cells["columns"], r)) for r in cells["rows"]]
    print(
        "cells         :",
        rows[0]["PRESSURE"],
        cells["arrays"]["PRESSURE"]["unit"],
        rows[1]["SOIL"],
    )
    assert (
        cells["arrays"]["PORO"]["source"] == "INIT"
        and cells["arrays"]["PRESSURE"]["source"] == "UNRST"
    )
    assert cells["arrays"]["SOIL"]["source"].startswith("UNRST (derived")
    assert (rows[0]["I"], rows[0]["J"], rows[0]["K"]) == (1, 1, 1)
    assert 0.0 <= rows[1]["SOIL"] <= 1.0

    layer = await call(
        client,
        "extract_cell_data",
        run_id=run_id,
        arrays=["SGAS"],
        report_steps="all",
        slice_axis="k",
        slice_index=1,
        output_file=str(tmp / "sgas_k1.npz"),
        max_inline_values=10,
    )
    assert (
        layer["num_cells"] == 100
        and "rows" not in layer
        and Path(layer["output_file"]).is_file()
    )

    m = await plot(
        client,
        "plot_cell_property",
        run_id=run_id,
        array="PRESSURE",
        slice_axis="k",
        slice_index=3,
    )
    assert m["cells_plotted"] == 100 and m["wells_shown"] == ["PROD"], m
    m = await plot(
        client,
        "plot_cell_property",
        run_id=run_id,
        array="SGAS",
        slice_axis="j",
        slice_index=1,
        output_file=str(tmp / "sgas_j1.png"),
    )
    assert m["cells_plotted"] == 30 and m["slice"]["plane"] == "x-depth"
    m = await plot(client, "plot_summary", run_id=run_id, keys=["FOPR", "WBHP:*"])
    print("plots         :", m["image_file"])

    m = await plot(
        client,
        "plot_well_curves",
        run_id=run_id,
        vectors=["WBHP", "WGIR"],
        x_axis_dates=True,
    )
    assert m["wells"] == ["INJ", "PROD"] and m["units"]["WBHP"] == "PSIA", m
    assert set(m["last_values"]["WBHP"]) == {"INJ", "PROD"}
    m = await plot(client, "plot_well_curves", run_id=run_id, wells=["PRO*"])
    assert (
        m["wells"] == ["PROD"] and "WOPR" in m["vectors"] and "WGIR" not in m["vectors"]
    ), m
    bad = await client.call_tool(
        "plot_well_curves", {"run_id": run_id, "wells": ["NOSUCH"]}
    )
    assert bad.is_error and "No well matches" in bad.content[0].text

    m = await plot(client, "plot_well_placement", run_id=run_id, array="PRESSURE")
    wells = {w["name"]: w for w in m["wells"]}
    print("well placement:", {n: (w["type"], w["head"]) for n, w in wells.items()})
    assert wells["PROD"]["type"] == "producer" and wells["PROD"]["head"] == [10, 10], m
    assert (
        wells["INJ"]["type"] == "gas injector"
        and wells["INJ"]["head"] == [1, 1]
        and wells["INJ"]["open"]
    )
    assert m["view"] == "x-y" and (wells["INJ"]["x"], wells["INJ"]["y"]) == (
        500.0,
        500.0,
    )

    m = await plot(client, "plot_cell_slices", run_id=run_id, array="SGAS")
    assert (
        m["slice_axis"] == "k" and m["slice_indices"] == [1, 2, 3] and m["panels"] == 3
    ), m
    m = await plot(
        client,
        "plot_cell_slices",
        run_id=run_id,
        array="PRESSURE",
        slice_axis="j",
        slice_indices=[1, 10],
        report_steps=[1, -1],
    )
    assert (
        m["panels"] == 4 and len(m["report_steps"]) == 2 and m["plane"] == "x-depth"
    ), m
    assert m["color_range"] == m["value_range"]
    bad = await client.call_tool(
        "plot_cell_slices", {"run_id": run_id, "array": "SGAS", "report_steps": "all"}
    )
    assert bad.is_error and "panels" in bad.content[0].text

    m = await plot(client, "plot_grid_3d", run_id=run_id, array="PRESSURE")
    # The whole 10x10x3 box: only its outside is drawn.
    assert m["cells_shown"] == 300 and m["faces_drawn"] == 2 * (100 + 30 + 30), m
    assert m["wells_shown"] == ["PROD", "INJ"]
    m = await plot(
        client,
        "plot_grid_3d",
        run_id=run_id,
        array="PORO",
        box=[1, 5, 1, 10, 2, 3],
        filter_array="SGAS",
        min_value=0.0,
        azimuth=30,
        z_exaggeration=20,
    )
    print(
        "3D plot       :",
        m["cells_shown"],
        "cells,",
        m["faces_drawn"],
        "faces;",
        m["filters"],
    )
    assert (
        m["cells_shown"] == 100
        and m["source"] == "INIT"
        and m["view"]["z_exaggeration"] == 20
    ), m
    assert m["filters"] == ["I 1-5, J 1-10, K 2-3", "0 <= SGAS"]
    bad = await client.call_tool(
        "plot_grid_3d", {"run_id": run_id, "array": "SGAS", "min_value": 2}
    )
    assert bad.is_error and "No cells left" in bad.content[0].text

    # A genuinely 2D (100x1x20 corner-point cross-section) model: a dry run writes EGRID + INIT.
    r = await call(
        client,
        "run_deck",
        deck_path=str(SPE10_CP),
        output_dir=str(tmp / "spe10"),
        wait=True,
        extra_args=["--enable-dry-run=true"],
    )
    assert r["return_code"] == 0, r
    m = await plot(
        client,
        "plot_cell_property",
        deck_path=str(SPE10_CP),
        output_dir=str(tmp / "spe10"),
        array="PERMX",
        log_scale=True,
    )
    print("2D plot       :", m["note"], m["cells_plotted"], "cells")
    assert (
        m["slice"] == {"axis": "j", "index": 1, "plane": "x-depth"}
        and m["cells_plotted"] == 2000
    )
    assert m["source"] == "INIT"
    m = await plot(
        client,
        "plot_cell_slices",
        deck_path=str(SPE10_CP),
        output_dir=str(tmp / "spe10"),
        array="PORO",
    )
    assert m["slice_axis"] == "j" and m["slice_indices"] == [1] and m["panels"] == 1, m
    m = await plot(
        client,
        "plot_grid_3d",
        deck_path=str(SPE10_CP),
        output_dir=str(tmp / "spe10"),
        array="PERMX",
        log_scale=True,
        min_value=100,
    )
    assert 0 < m["cells_shown"] < 2000 and m["wells_shown"] == [], m


def check_log(log_file: Path) -> None:
    text = log_file.read_text()
    print("---- log ----\n" + text + "-------------")
    for tool in sorted(TOOLS):
        assert f" {tool} args=" in text, f"no call logged for {tool}"
        assert f" {tool} ok after " in text, f"no successful outcome logged for {tool}"
    assert "validate_deck failed after" in text and "NO_SUCH.DATA" in text
    assert "valid=False failed_stage=parse_deck" in text
    assert "flow exited rc=0" in text
    assert "shutting down" in text


@pytest.mark.parametrize("reader", READERS)
def test_end_to_end(tmp_path: Path, reader: str) -> None:
    log_file = tmp_path / "logs" / "server.log"
    asyncio.run(scenario(log_file, reader))
    check_log(log_file)
    assert f"output tools read the result files with {reader}" in log_file.read_text()


if __name__ == "__main__":
    for name in READERS:
        with tempfile.TemporaryDirectory() as d:
            test_end_to_end(Path(d), name)
    print("ALL TESTS PASSED")
