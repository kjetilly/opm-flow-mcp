"""End-to-end test: launches the MCP server as a stdio subprocess with the official MCP
client and exercises all four tools on opm-data/spe1/SPE1CASE1.DATA and SPE1CASE1_WRONG.DATA.

    uv run pytest -s
"""

import asyncio
import sys
import tempfile
from pathlib import Path

from mcp import Client, StdioServerParameters

HERE = Path(__file__).resolve().parent
SPE1 = HERE.parent / "opm-data" / "spe1"
GOOD = SPE1 / "SPE1CASE1.DATA"
WRONG = SPE1 / "SPE1CASE1_WRONG.DATA"


def server_params(log_file: Path) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=[str(HERE / "opm_flow_mcp.py")],
        env={"OPM_MCP_LOG_FILE": str(log_file)},
    )


async def call(client: Client, name: str, **arguments):
    result = await client.call_tool(name, arguments)
    assert not result.is_error, result.content[0].text
    data = result.structured_content
    # dict-returning tools may be wrapped as {"result": {...}} depending on the SDK.
    return data["result"] if set(data) == {"result"} else data


async def scenario(log_file: Path) -> None:
    async with Client(server_params(log_file)) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert names == {"validate_deck", "run_deck", "simulation_status", "simulation_result"}, names
        print("tools:", sorted(names))

        v = await call(client, "validate_deck", deck_path=str(GOOD))
        print("validate good :", v["valid"], "stages:", v["stages_completed"])
        assert v["valid"] is True

        v = await call(client, "validate_deck", deck_path=str(WRONG))
        print("validate wrong:", v["valid"], "failed at:", v["failed_stage"], "errors:", v["errors"])
        assert v["valid"] is False
        assert v["failed_stage"] == "parse_deck"
        assert any("EQLDIMSWRONG" in e for e in v["errors"])

        bad = await client.call_tool("validate_deck", {"deck_path": str(SPE1 / "NO_SUCH.DATA")})
        assert bad.is_error and "not found" in bad.content[0].text

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            r = await call(client, "run_deck", deck_path=str(GOOD), output_dir=str(tmp / "run"))
            run_id = r["run_id"]
            print("run started   :", run_id)
            seen_running = False
            while True:
                s = await call(client, "simulation_status", run_id=run_id)
                if s["state"] not in ("running", "initializing", "starting"):
                    break
                seen_running = True
                print(f"  status: {s['state']:12s} day {s.get('current_day')}/{s.get('total_days')}"
                      f" ({s.get('progress_percent')}%)")
                await asyncio.sleep(1)
            print("final status  :", s["state"], s["progress_percent"], "%")
            assert s["state"] == "completed", s
            assert seen_running

            res = await call(client, "simulation_result", run_id=run_id)
            assert res["complete"] is True
            perf = res["performance"]
            print("timesteps     :", perf["Number of timesteps"])
            cum = res["final_well_report"]["tables"]["CUMULATIVE PRODUCTION/INJECTION TOTALS"]
            field = next(row for row in cum["rows"] if row["WELL NAME"] == "FIELD")
            print("FIELD cum oil :", field["OIL PROD"], "MSTB; gas inj:", field["GAS INJ"], "MMSCF")
            assert field["OIL PROD"] > 0

            # Lookup by deck_path + output_dir without run_id must also work.
            s2 = await call(client, "simulation_status", deck_path=str(GOOD), output_dir=str(tmp / "run"))
            assert s2["state"] == "completed", s2

            r = await call(client, "run_deck", deck_path=str(WRONG), output_dir=str(tmp / "run_wrong"), wait=True)
            print("wrong run     :", r["status"]["state"], r["status"].get("errors", [])[:1])
            assert r["status"]["state"] == "failed"


def check_log(log_file: Path) -> None:
    text = log_file.read_text()
    print("---- log ----\n" + text + "-------------")
    for tool in ("validate_deck", "run_deck", "simulation_status", "simulation_result"):
        assert f" {tool} args=" in text, f"no call logged for {tool}"
        assert f" {tool} ok after " in text, f"no successful outcome logged for {tool}"
    assert "validate_deck failed after" in text and "NO_SUCH.DATA" in text
    assert "valid=False failed_stage=parse_deck" in text
    assert "flow exited rc=0" in text
    assert "shutting down" in text


def test_end_to_end(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "server.log"
    asyncio.run(scenario(log_file))
    check_log(log_file)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        test_end_to_end(Path(d))
    print("ALL TESTS PASSED")
