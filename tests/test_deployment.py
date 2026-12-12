"""Deployment test: starts the server the way an MCP client would, with the configuration that
is in effect on this machine, and calls every MCP tool once, running SPE1CASE1 from opm-data.

Unlike the other tests it uses the real setup (your configuration file, your cluster, your flow)
and submits real jobs: one single job, one ensemble of two members and one job that it cancels,
all of them SPE1CASE1.

Run it as a script (needs only the `mcp` package, i.e. the server's own environment):

    python tests/test_deployment.py

or with pytest, where it is skipped unless it is asked for:

    OPM_MCP_DEPLOYMENT_TEST=1 pytest -s tests/test_deployment.py

Settings (environment variables, all optional):

    OPM_MCP_CONFIG            the server's configuration file (passed on to the server, as is the
                              rest of the environment)
    OPM_MCP_TEST_DECK         SPE1CASE1.DATA as seen from this machine; with a cluster it is
                              translated with path_map, or give a path on the cluster.
                              Default: ../opm-data/spe1/SPE1CASE1.DATA
    OPM_MCP_TEST_OUTPUT_DIR   base directory for the output of the jobs (a path the cluster can
                              write to). Default: the server's work_dir.
    OPM_MCP_TEST_QUEUE        queue to submit to. Default: the default queue.
    OPM_MCP_TEST_CORES        cores per job. Default: 1
    OPM_MCP_TEST_TIMEOUT      seconds to wait for the jobs (pending time included). Default: 900
    OPM_MCP_TEST_SERVER       "launcher" (default) starts scripts/launch.py, as a plugin client
                              does; "module" starts `python -m opm_flow_mcp` with this Python.

Each step is reported as PASS, FAIL or SKIP with the reason; a step is skipped when the setup
makes it impossible (for example run_deck when local runs are disabled, or the output tools when
the output files of the cluster are not visible from this machine, or when the output reader
(opm or resdata) is not installed or "output_reader" is "none", in which case the server does not
offer the output tools). The full error text of a
failing tool is printed. The exit code is 1 if any step failed.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DECK = ROOT.parent / "opm-data" / "spe1" / "SPE1CASE1.DATA"
ALL_TOOLS = {
    "validate_deck",
    "run_deck",
    "simulation_status",
    "simulation_result",
    "cancel_run",
    "output_inventory",
    "extract_summary",
    "extract_cell_data",
    "plot_cell_property",
    "plot_summary",
    "plot_well_curves",
    "plot_well_placement",
    "plot_cell_slices",
    "plot_grid_3d",
    "list_queues",
    "submit_job",
    "submit_ensemble",
    "job_status",
    "cancel_job",
    "list_job_output_files",
    "flow_options",
}


# Tools the server does not offer when their requirement is missing, and that requirement.
OPTIONAL_TOOLS = {
    "run_deck": "local runs are disabled in the configuration",
    "cancel_run": "local runs are disabled in the configuration",
    **{
        name: "the output reader is not installed in the server's environment, or output_reader is none"
        for name in (
            "output_inventory",
            "extract_summary",
            "extract_cell_data",
            "plot_cell_property",
            "plot_summary",
            "plot_well_curves",
            "plot_well_placement",
            "plot_cell_slices",
            "plot_grid_3d",
        )
    },
}


class Skip(Exception):
    """The step cannot be done with this setup; the message says why."""


class ToolFailed(Exception):
    """A tool answered with isError; the message is the tool's full error text."""


class Deployment:
    def __init__(self, client: Any) -> None:
        self.client = client
        self.deck = os.environ.get("OPM_MCP_TEST_DECK") or str(DEFAULT_DECK)
        self.output_base = os.environ.get("OPM_MCP_TEST_OUTPUT_DIR") or None
        self.queue = os.environ.get("OPM_MCP_TEST_QUEUE") or None
        self.cores = int(os.environ.get("OPM_MCP_TEST_CORES") or 1)
        self.timeout = float(os.environ.get("OPM_MCP_TEST_TIMEOUT") or 900)
        self.run_tag = time.strftime("deploytest_%Y%m%d_%H%M%S")
        self.results: list[tuple[str, str, str]] = []  # (step, PASS/FAIL/SKIP, detail)
        self.called: set[str] = set()
        self.tools: set[str] = set()
        self.queues: dict[str, Any] = {}
        self.case: dict[str, Any] | None = (
            None  # how the output tools find a finished run
        )
        self.case_origin = ""

    # -- plumbing --

    async def call(self, name: str, **arguments: Any) -> Any:
        """Call a tool; returns its structured result, raises ToolFailed with the full error."""
        arguments = {k: v for k, v in arguments.items() if v is not None}
        self.called.add(name)
        result = await self.client.call_tool(name, arguments)
        text = "\n".join(
            c.text for c in result.content if getattr(c, "type", "") == "text"
        )
        if result.is_error:
            if "neither opmi" in text:
                raise Skip(
                    f"neither opmi nor flow is installed on this machine. The tool said: {text}"
                )
            raise ToolFailed(f"{name}({arguments}) failed:\n{text}")
        data = result.structured_content
        if isinstance(data, dict) and set(data) == {"result"}:
            data = data["result"]
        return result if name.startswith("plot_") else data

    async def step(self, name: str, function: Any) -> bool:
        print(f"\n== {name}", flush=True)
        try:
            detail = await function()
        except Skip as exc:
            status, detail = "SKIP", str(exc)
        except (ToolFailed, AssertionError) as exc:
            status, detail = "FAIL", str(exc) or traceback.format_exc()
        except Exception:  # noqa: BLE001 - a test harness reports everything
            status, detail = "FAIL", traceback.format_exc()
        else:
            status, detail = "PASS", detail or ""
        print(f"{status}: {detail}", flush=True)
        self.results.append((name, status, detail))
        return status == "PASS"

    def need(self, tool: str) -> None:
        if tool not in self.tools:
            raise Skip(
                f"the server does not offer {tool} ({OPTIONAL_TOOLS.get(tool, 'unknown reason')})"
            )

    def output_dir(self, leaf: str) -> str | None:
        if not self.output_base:
            return None
        return self.output_base.rstrip("/\\") + "/" + self.run_tag + "/" + leaf

    def local_deck(self) -> str:
        if not Path(self.deck).is_file():
            raise Skip(
                f"the deck {self.deck} is not a file on this machine (set OPM_MCP_TEST_DECK)"
            )
        return self.deck

    # -- steps --

    async def tools_listed(self) -> str:
        self.tools = {t.name for t in (await self.client.list_tools()).tools}
        unknown = self.tools - ALL_TOOLS
        assert not unknown, (
            f"tools this test does not know (add them here): {sorted(unknown)}"
        )
        missing = ALL_TOOLS - self.tools
        assert missing <= set(OPTIONAL_TOOLS), (
            f"tools missing from the server: {sorted(missing - set(OPTIONAL_TOOLS))}"
        )
        return f"protocol {self.client.protocol_version}, {len(self.tools)} tools" + (
            f"; not offered: {sorted(missing)}" if missing else ""
        )

    async def list_queues(self) -> str:
        self.queues = q = await self.call("list_queues")
        assert q["queues"], "no queues configured"
        names = [x["name"] for x in q["queues"]]
        if self.queue:
            assert self.queue in names, (
                f"OPM_MCP_TEST_QUEUE={self.queue!r} is not one of {names}"
            )
        mode = (
            "cluster"
            if q["cluster_configured"]
            else "no cluster, jobs run on this machine"
        )
        return (
            f"{mode}; scheduler {q['scheduler']} on {q['hostname'] or 'this machine'} "
            f"(commands run {q.get('runs')}); queues {names}; "
            f"local runs {'enabled' if q['local_runs_enabled'] else 'disabled'}; "
            f"configuration {q['configuration_file']}"
        )

    async def flow_options(self, where: str) -> str:
        if where == "local" and not self.queues.get("local_runs_enabled", True):
            raise Skip("local runs are disabled in the configuration")
        if where == "cluster" and not self.queues.get("cluster_configured"):
            raise Skip("no cluster is configured")
        r = await self.call("flow_options", where=where, pattern="tolerance")
        assert r["options"], (
            f"flow --help-all on {where} listed no option containing 'tolerance': {r}"
        )
        return f"{r.get('flow_binary', 'flow')}: {len(r['options'])} options match 'tolerance'"

    async def validate_deck(self) -> str:
        r = await self.call("validate_deck", deck_path=self.local_deck())
        assert r["valid"] is True, r
        return f"valid, checked with {r.get('validator')}, stages {r.get('stages_completed')}"

    async def run_deck(self) -> str:
        self.need("run_deck")
        out = str(Path(self.tmp) / "run_deck")
        r = await self.call("run_deck", deck_path=self.local_deck(), output_dir=out)
        run_id = r["run_id"]
        deadline = time.monotonic() + self.timeout
        while True:
            s = await self.call("simulation_status", run_id=run_id)
            if s["state"] not in ("starting", "initializing", "running"):
                break
            assert time.monotonic() < deadline, (
                f"still {s['state']} after {self.timeout:g} s: {s}"
            )
            await asyncio.sleep(1)
        assert s["state"] == "completed", s
        res = await self.call("simulation_result", run_id=run_id)
        assert res["complete"] is True, res
        self.case, self.case_origin = {"run_id": run_id}, "the run_deck run"
        return f"completed in {out}; timesteps {res['performance'].get('Number of timesteps')}"

    async def submit_job(self) -> str:
        job = await self.call(
            "submit_job",
            deck_path=self.deck,
            cores=self.cores,
            queue=self.queue,
            output_dir=self.output_dir("single"),
        )
        job_id = job["job_id"]
        print(
            f"submitted job {job_id} to queue {job.get('queue')}, output {job.get('output_dir')}",
            flush=True,
        )
        s = await self.call(
            "job_status",
            job_id=job_id,
            timeout_seconds=self.timeout,
            poll_interval_seconds=5,
        )
        assert s["found"] and s["state"] == "completed", (
            f"job {job_id} is {s.get('state')}, not completed: {s}"
        )
        files = await self.call("list_job_output_files", job_id=job_id)
        names = {f["name"] for f in files["files"]}
        expected = {
            "SPE1CASE1.UNRST",
            "SPE1CASE1.SMSPEC",
            "SPE1CASE1.UNSMRY",
            "SPE1CASE1.EGRID",
        }
        assert expected <= names, (
            f"output files missing {sorted(expected - names)} in {files['output_dir']}"
        )
        # The output tools read the files from this machine: possible if the directory is visible here.
        local = files.get("output_dir_local") or (
            None if files.get("hostname") else files["output_dir"]
        )
        if self.case is None and local and Path(local, "SPE1CASE1.SMSPEC").is_file():
            self.case, self.case_origin = (
                {"case_path": str(Path(local) / "SPE1CASE1")},
                f"job {job_id}",
            )
        return (
            f"job {job_id} completed after {s.get('waited_seconds')} s; {files['num_files']} files in "
            f"{files['output_dir']}"
            + (f" (here: {local})" if local else " (not visible from this machine)")
        )

    async def submit_ensemble(self) -> str:
        ens = await self.call(
            "submit_ensemble",
            deck_paths=[self.deck, self.deck],
            cores=self.cores,
            queue=self.queue,
            output_dir=self.output_dir("ensemble"),
        )
        assert ens["num_submitted"] == 2 and not ens["failures"], ens
        print(
            f"submitted ensemble {ens['ensemble_id']}: jobs {ens['job_ids']}",
            flush=True,
        )
        s = await self.call(
            "job_status",
            job_id=ens["ensemble_id"],
            timeout_seconds=self.timeout,
            poll_interval_seconds=5,
        )
        assert s["state"] == "completed", (
            f"ensemble is {s.get('state')} ({s.get('state_counts')}): {s}"
        )
        dirs = set()
        for job_id in ens["job_ids"]:
            files = await self.call("list_job_output_files", job_id=job_id)
            assert any(f["name"] == "SPE1CASE1.UNRST" for f in files["files"]), files
            dirs.add(files["output_dir"])
        assert len(dirs) == 2, (
            f"the two members must not share an output directory: {dirs}"
        )
        return f"ensemble {ens['ensemble_id']}: 2 of 2 members completed, in {sorted(dirs)}"

    async def cancel_run(self) -> str:
        self.need("cancel_run")
        r = await self.call(
            "run_deck",
            deck_path=self.local_deck(),
            output_dir=str(Path(self.tmp) / "cancel_run"),
        )
        c = await self.call("cancel_run", run_id=r["run_id"])
        if not c["cancelled"]:  # SPE1 can end before the cancel arrives
            assert c["status"]["state"] == "completed", c
            return "the run had already completed; nothing to cancel"
        assert c["status"]["state"] == "cancelled" and c["process_state"] == "exited", c
        return f"cancelled after {c['wall_time_s']} s"

    async def cancel_job(self) -> str:
        job = await self.call(
            "submit_job",
            deck_path=self.deck,
            cores=self.cores,
            queue=self.queue,
            output_dir=self.output_dir("cancelled"),
        )
        c = await self.call("cancel_job", job_id=job["job_id"])
        s = await self.call(
            "job_status",
            job_id=job["job_id"],
            timeout_seconds=self.timeout,
            poll_interval_seconds=5,
        )
        if not c["cancel_requested"]:  # SPE1 can end before the cancel arrives
            assert s["state"] == "completed", (
                f"not cancelled ({c['message']}), and not completed either: {s}"
            )
            return f"job {job['job_id']} had already completed; nothing to cancel"
        assert s["state"] == "cancelled", (
            f"job {job['job_id']} is {s['state']} after cancel_job ({c}): {s}"
        )
        return (
            f"job {job['job_id']} cancelled while {c['state_before']}: {c['message']}"
        )

    async def unknown_job(self) -> str:
        r = await self.call("job_status", job_id="no-such-job-id")
        assert r["found"] is False and "active_jobs" in r, r
        return f"reported as unknown; {len(r['active_jobs'])} active job(s) listed"

    def finished_case(self) -> dict[str, Any]:
        if self.case is None:
            raise Skip(
                "no finished run has its output files visible from this machine (local runs are "
                "off or failed, and the cluster's output directory is not covered by path_map)"
            )
        return self.case

    async def output_inventory(self) -> str:
        self.need("output_inventory")
        inv = await self.call("output_inventory", **self.finished_case())
        assert inv["grid"]["dims"] == [10, 10, 3], inv["grid"]
        return (
            f"from {self.case_origin}: grid {inv['grid']['dims']}, "
            f"{len(inv['restart']['report_steps'])} restart steps, {inv['summary']['num_keys']} summary keys"
        )

    async def extract_summary(self) -> str:
        self.need("extract_summary")
        r = await self.call(
            "extract_summary",
            keys=["FOPR", "WBHP:*"],
            report_steps_only=True,
            **self.finished_case(),
        )
        assert "FOPR" in r["keys"] and r["num_points"] > 0, r
        return f"{r['keys']}, {r['num_points']} points, last FOPR {r['stats']['FOPR']['last']}"

    async def extract_cell_data(self) -> str:
        self.need("extract_cell_data")
        r = await self.call(
            "extract_cell_data",
            arrays=["PRESSURE", "PORO"],
            cells=[[1, 1, 1], [10, 10, 3]],
            **self.finished_case(),
        )
        rows = [dict(zip(r["columns"], row)) for row in r["rows"]]
        assert len(rows) == 2 and rows[0]["PRESSURE"] > 0, r
        return f"PRESSURE(1,1,1) = {rows[0]['PRESSURE']} {r['arrays']['PRESSURE'].get('unit', '')}"

    async def plot(self, tool: str, **arguments: Any) -> str:
        self.need(tool)
        png = str(Path(self.tmp) / f"{tool}.png")
        result = await self.call(
            tool,
            output_file=png,
            include_image=True,
            **arguments,
            **self.finished_case(),
        )
        images = [c for c in result.content if c.type == "image"]
        assert len(images) == 1 and images[0].mime_type == "image/png", (
            "no PNG in the response"
        )
        assert Path(png).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n", (
            f"{png} is not a PNG file"
        )
        return f"PNG returned and written ({Path(png).stat().st_size} bytes)"

    # -- the scenario --

    async def run(self, tmp: str) -> None:
        self.tmp = tmp
        print(
            f"deck: {self.deck}\noutput base: {self.output_base or '<server default>'}\n"
            f"queue: {self.queue or '<default>'}, cores: {self.cores}, timeout: {self.timeout:g} s"
        )
        print(
            f"server instructions end with: ...{(self.client.instructions or '')[-240:]}"
        )
        if not await self.step("list tools", self.tools_listed):
            return
        if not await self.step("list_queues", self.list_queues):
            return
        await self.step("flow_options (local)", lambda: self.flow_options("local"))
        await self.step("flow_options (cluster)", lambda: self.flow_options("cluster"))
        await self.step("validate_deck", self.validate_deck)
        await self.step("run_deck, simulation_status, simulation_result", self.run_deck)
        await self.step("run_deck, cancel_run", self.cancel_run)
        await self.step(
            "submit_job, job_status, list_job_output_files", self.submit_job
        )
        await self.step("submit_ensemble, job_status", self.submit_ensemble)
        await self.step("submit_job, cancel_job", self.cancel_job)
        await self.step("job_status with an unknown id", self.unknown_job)
        await self.step("output_inventory", self.output_inventory)
        await self.step("extract_summary", self.extract_summary)
        await self.step("extract_cell_data", self.extract_cell_data)
        await self.step(
            "plot_summary", lambda: self.plot("plot_summary", keys=["FOPR"])
        )
        await self.step(
            "plot_cell_property",
            lambda: self.plot(
                "plot_cell_property", array="PRESSURE", slice_axis="k", slice_index=1
            ),
        )
        await self.step("plot_well_curves", lambda: self.plot("plot_well_curves"))
        await self.step("plot_well_placement", lambda: self.plot("plot_well_placement"))
        await self.step(
            "plot_cell_slices", lambda: self.plot("plot_cell_slices", array="PRESSURE")
        )
        await self.step(
            "plot_grid_3d", lambda: self.plot("plot_grid_3d", array="PRESSURE")
        )

    def report(self) -> bool:
        print("\n" + "=" * 78)
        for name, status, detail in self.results:
            first = (detail.strip().splitlines() or [""])[0]
            print(
                f"{status:4s}  {name}"
                + (f"  -  {first[:120]}" if status != "PASS" else "")
            )
        never = sorted(self.tools - self.called)
        absent = sorted(ALL_TOOLS - self.tools)
        if absent:
            print(
                "tools the server does not offer: "
                + "; ".join(f"{t} ({OPTIONAL_TOOLS[t]})" for t in absent)
            )
        if never:
            print(
                f"tools never called (their step was skipped or an earlier step failed): {never}"
            )
        counts = {
            s: sum(1 for r in self.results if r[1] == s)
            for s in ("PASS", "FAIL", "SKIP")
        }
        print(
            f"{counts['PASS']} passed, {counts['FAIL']} failed, {counts['SKIP']} skipped"
        )
        return counts["FAIL"] == 0


def server_parameters() -> Any:
    from mcp import StdioServerParameters  # noqa: PLC0415

    how = os.environ.get("OPM_MCP_TEST_SERVER", "launcher")
    if how == "launcher":
        args = [str(ROOT / "scripts" / "launch.py")]
    elif how == "module":
        args = ["-m", "opm_flow_mcp"]
    else:
        raise SystemExit(
            f"OPM_MCP_TEST_SERVER must be 'launcher' or 'module', not {how!r}"
        )
    # The whole environment is passed on (the SDK's default is a short list): the server needs
    # OPM_MCP_CONFIG, and ssh needs SSH_AUTH_SOCK and the like.
    return StdioServerParameters(
        command=sys.executable, args=args, cwd=str(ROOT), env=dict(os.environ)
    )


async def scenario() -> bool:
    try:
        from mcp import Client  # noqa: PLC0415
    except ImportError as exc:
        raise SystemExit(
            f"This test needs the 'mcp' package in {sys.executable}: {exc}. Run it with the "
            "server's environment (pip install -r requirements.txt)."
        ) from exc
    with tempfile.TemporaryDirectory(prefix="opm_flow_mcp_deploy_") as tmp:
        async with Client(server_parameters()) as client:
            deployment = Deployment(client)
            await deployment.run(tmp)
        return deployment.report()


def test_deployment() -> None:
    import pytest  # noqa: PLC0415

    if os.environ.get("OPM_MCP_DEPLOYMENT_TEST") != "1":
        pytest.skip(
            "set OPM_MCP_DEPLOYMENT_TEST=1 to test the real deployment (it submits jobs)"
        )
    assert asyncio.run(scenario()), (
        "at least one step failed, see the output above (run pytest with -s)"
    )


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(scenario()) else 1)
