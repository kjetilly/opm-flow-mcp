"""Tests for the job tools: configuration, path mapping, the LSF and local submitters, error
reporting, and (opt-in) SLURM on a real host.

    uv run pytest -s tests/test_cluster.py

LSF is tested against the dummy LSF in fake_lsf/ (bsub, bjobs, bqueues), run on this machine
through the same Runner layering as a real cluster, just without ssh.

ssh connections are made with fabric. They are tested against an sshd that the test starts on
127.0.0.1 with keys of its own (skipped where there is no sshd), and the login shell handling
with a stand-in for the fabric connection.

The SLURM test needs a real SLURM host reachable with key-based ssh and is skipped unless
OPM_MCP_TEST_SLURM_HOST is set:

    OPM_MCP_TEST_SLURM_HOST=pilatusslurm \\
    OPM_MCP_TEST_SLURM_DECK=/home/OPM/opm-data-master/spe1/SPE1CASE1.DATA \\
    OPM_MCP_TEST_SLURM_QUEUE=opm OPM_MCP_TEST_SLURM_CORES=8 uv run pytest -s tests/test_cluster.py -k slurm

Reading cluster output files through a mapped local path (path_map) is tested with this
machine standing in for both sides; a real shared file system between this machine and the
cluster is not.
"""

import asyncio
import getpass
import json
import os
import shlex
import shutil
import socket
import sys
import time
from pathlib import Path, PurePosixPath

from typing import Literal

import pytest
from mcp import Client, StdioServerParameters
from mcp.client.extension import ClaimContext, ClientExtension, ResultClaim
from mcp.shared.exceptions import MCPError
from mcp_types import CallToolResult, Request, RequestParams, Result

import subprocess

from opm_flow_mcp.clusters import (
    Cluster,
    ClusterConfig,
    ConfigError,
    JobError,
    JobSpec,
    LsfSubmitter,
    PathMap,
    PathMapping,
    SlurmSubmitter,
)
from opm_flow_mcp.clusters.lsf.lsf_submitter import RE_BSUB_JOB
from opm_flow_mcp.runners import (
    CommandError,
    LocalRunner,
    RemoteFileError,
    RemoteFiles,
    SshRunner,
    run_json,
)
from opm_flow_mcp.runners.remote_files import MARKER, parse_ls_listing
from opm_flow_mcp.server_config import ServerConfig
from opm_flow_mcp.simulation import FlowOptions

ROOT = Path(__file__).resolve().parent.parent
SPE1_DIR = ROOT.parent / "opm-data" / "spe1"
SPE1 = SPE1_DIR / "SPE1CASE1.DATA"
FLOW = ROOT.parent / "build" / "opm-simulators" / "bin" / "flow"


# ---------------------------------------------------------------------------
# Unit tests (no processes)
# ---------------------------------------------------------------------------


def test_path_mapping() -> None:
    paths = PathMap(
        [
            PathMapping("H:", "/reservoir"),
            PathMapping("H:\\scratch", "/scratch/me"),
            PathMapping("/Users/me/cases", "/home/me/cases"),
        ]
    )
    to_remote = paths.to_remote
    assert to_remote(r"H:\models\A\CASE.DATA") == "/reservoir/models/A/CASE.DATA"
    assert (
        to_remote("h:/models/CASE.DATA") == "/reservoir/models/CASE.DATA"
    )  # drive letters ignore case
    assert to_remote(r"H:\scratch\run1") == "/scratch/me/run1"  # longest prefix wins
    assert to_remote("H:") == "/reservoir"
    assert (
        to_remote(r"H:\scratchy\x") == "/reservoir/scratchy/x"
    )  # prefix must end at a separator
    assert to_remote("/Users/me/cases/a/B.DATA") == "/home/me/cases/a/B.DATA"
    assert to_remote("/users/me/cases/a") is None  # POSIX prefixes are case-sensitive
    assert to_remote(r"C:\other\x") is None
    to_local = paths.to_local
    assert to_local("/reservoir/models/A/CASE.UNRST") == r"H:\models\A\CASE.UNRST"
    assert to_local("/scratch/me/run1/X.EGRID") == r"H:\scratch\run1\X.EGRID"
    assert to_local("/home/me/cases/a") == "/Users/me/cases/a"
    assert to_local("/elsewhere/x") is None


def test_remote_path_translation_errors() -> None:
    config = ClusterConfig.from_dict(
        {
            "scheduler": "slurm",
            "hostname": "cluster",
            "queues": [{"name": "q", "cores_per_node": 4}],
            "path_map": [{"local": "H:", "remote": "/reservoir"}],
        },
        "test",
    )
    cluster = Cluster(config)
    assert isinstance(cluster.runner, SshRunner)
    assert cluster.runner.default_timeout == config.command_timeout_seconds
    assert cluster.runner.remote_command(["bqueues", "-json"]) == "bash -lc 'bqueues -json'"
    # Remote commands run in a bash login shell, where the scheduler commands are on PATH.
    assert cluster.runner.wrap(["bqueues", "-json"])[-2:] == [
        "cluster",
        "bash -lc 'bqueues -json'",
    ]
    assert cluster.runner.wrap(["squeue", "--me", "a b"])[
        -1
    ] == "bash -lc " + shlex.quote("squeue --me 'a b'")
    multi = cluster.runner.wrap(["python3", "-c", "import sys\nprint(sys.argv)", "x!"])[
        -1
    ]
    # Newlines and '!' (which csh cannot quote) are spelled out readably, never encoded.
    assert "\n" not in multi and "!" not in multi
    assert multi == "bash -lc " + shlex.quote(
        r"python3 -c $'import sys\nprint(sys.argv)' $'x\x21'"
    )
    assert "base64" not in multi and "eval" not in multi
    cluster.runner.login_shell = False
    assert cluster.runner.wrap(["squeue", "--me", "a b"])[-2:] == [
        "cluster",
        "squeue --me 'a b'",
    ]
    cluster.runner.login_shell = True
    assert cluster.to_remote(r"H:\a\B.DATA", "deck file") == "/reservoir/a/B.DATA"
    assert (
        cluster.to_remote("/already/on/server.DATA", "deck file")
        == "/already/on/server.DATA"
    )
    with pytest.raises(JobError, match="not below any 'local' prefix"):
        cluster.to_remote(r"C:\a\B.DATA", "deck file")


@pytest.mark.parametrize(
    "data, message",
    [
        ([], "top level must be a JSON object"),
        (
            {"scheduler": "pbs", "queues": [{"name": "q", "cores_per_node": 1}]},
            "'scheduler' must be one of",
        ),
        ({"scheduler": "lsf", "queues": []}, "'queues' must be a non-empty list"),
        (
            {"scheduler": "lsf", "queues": [{"name": "q"}]},
            "cores_per_node must be a positive integer",
        ),
        (
            {
                "scheduler": "lsf",
                "queues": [
                    {"name": "q", "cores_per_node": 2},
                    {"name": "q", "cores_per_node": 2},
                ],
            },
            "used twice",
        ),
        (
            {
                "scheduler": "lsf",
                "queues": [{"name": "q", "cores_per_node": 2}],
                "default_queue": "x",
            },
            "default_queue",
        ),
        (
            {
                "scheduler": "lsf",
                "queues": [{"name": "q", "cores_per_node": 2}],
                "hostnme": "x",
            },
            "unknown key",
        ),
        (
            {
                "scheduler": "lsf",
                "queues": [{"name": "q", "cores_per_node": 2}],
                "enforce_ssh_user": "yes",
            },
            "'enforce_ssh_user' must be true or false",
        ),
        (
            {
                "scheduler": "lsf",
                "queues": [{"name": "q", "cores_per_node": 2}],
                "path_map": [{"local": "H:"}],
            },
            "path_map",
        ),
    ],
)
def test_config_validation(data, message) -> None:
    with pytest.raises(ConfigError, match=message):
        ClusterConfig.from_dict(data, "test")


def test_config_file_errors(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Cannot read"):
        ClusterConfig.from_file(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(ConfigError, match="not valid JSON"):
        ClusterConfig.from_file(bad)
    example = ServerConfig.from_file(ROOT / "config.example.json")
    assert example.local.enabled and example.local.flow_binary == "/usr/bin/flow"
    assert example.cluster.scheduler == "slurm" and len(example.cluster.queues) == 2


def test_server_config() -> None:
    queues = [{"name": "q", "cores_per_node": 4}]
    default = ServerConfig()
    assert (
        default.local.enabled
        and default.cluster is None
        and "NO CLUSTER IS CONFIGURED" in default.describe_mode()
    )
    both = ServerConfig.from_dict(
        {
            "local": {"flow_binary": "/opt/flow"},
            "cluster": {"scheduler": "slurm", "hostname": "hpc", "queues": queues},
        },
        "t",
    )
    assert (
        both.local.enabled
        and both.local.flow_binary == "/opt/flow"
        and both.cluster.hostname == "hpc"
    )
    assert (
        "SLURM on host hpc" in both.describe_mode()
        and "also available" in both.describe_mode()
    )
    only_cluster = ServerConfig.from_dict(
        {
            "local": {"enabled": False},
            "cluster": {"scheduler": "lsf", "queues": queues},
        },
        "t",
    )
    assert "DISABLED" in only_cluster.describe_mode()
    assert default.output_reader == both.output_reader == "opm"
    for reader in ("none", "opm", "resdata"):
        assert (
            ServerConfig.from_dict({"output_reader": reader}, "t").output_reader
            == reader
        )
    for data, message in [
        (
            {"output_reader": "resdat"},
            "'output_reader' must be one of 'none', 'opm', 'resdata'",
        ),
        ({"output_reader": None}, "'output_reader' must be one of"),
        ({"local": {"enabled": False}}, "could not run anything"),
        ({"local": {"enabled": "no"}}, "must be true or false"),
        ({"local": {"flow": "x"}}, "unknown key"),
        ({"scheduler": "slurm", "queues": queues}, 'belong inside a "cluster" object'),
        (
            {"cluster": {"scheduler": "slurm", "queues": []}},
            "section 'cluster'.*non-empty list",
        ),
    ]:
        with pytest.raises(ConfigError, match=message):
            ServerConfig.from_dict(data, "t")


def test_parse_flow_help() -> None:
    text = """Usage: flow [OPTIONS] [DECK_FILENAME]
Recognized options:
    -h,--help                                     Print this help message and exit
    --accelerator-mode=STRING                     Choose a linear solver. Default: "none"
    --ds-max=SCALAR                               Maximum absolute change. Default: 0.2
"""
    options = FlowOptions.parse(text)
    assert options == [
        {
            "option": "--help",
            "type": None,
            "short": "-h",
            "description": "Print this help message and exit",
        },
        {
            "option": "--accelerator-mode",
            "type": "STRING",
            "default": "none",
            "description": "Choose a linear solver.",
        },
        {
            "option": "--ds-max",
            "type": "SCALAR",
            "default": "0.2",
            "description": "Maximum absolute change.",
        },
    ]


class CannedRunner:
    """A stand-in runner: answers commands from a table keyed by the executable and whether
    --json was asked for. Submitters only need something callable like a runner."""

    def __init__(self, answers: dict[tuple[str, bool], tuple[int, str, str]]) -> None:
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, cmd, *, input=None, timeout=None, check=True, what=None):
        self.calls.append(cmd)
        rc, out, err = self.answers[(cmd[0], "--json" in cmd)]
        result = subprocess.CompletedProcess(cmd, rc, out, err)
        if check and rc != 0:
            raise CommandError.from_result(
                f"Could not {what}: {cmd[0]!r} exited with return code {rc}.", result
            )
        return result


def test_slurm_json_and_fallback() -> None:
    """SLURM's JSON in both its old (scalars) and new (flag lists, wrapped numbers) shapes, sacct for
    jobs that left squeue, and the delimited fallback for installations without the JSON plugin."""
    squeue = {
        "jobs": [
            {
                "job_id": 11,
                "job_state": ["RUNNING"],
                "state_reason": "None",
                "nodes": "n1",
                "exit_code": {
                    "status": ["SUCCESS"],
                    "return_code": {"set": True, "infinite": False, "number": 0},
                },
            },
            {
                "job_id": 12,
                "job_state": "PENDING",
                "state_reason": "Resources",
                "exit_code": 0,
            },
            {
                "job_id": 13,
                "job_state": ["FAILED"],
                "state_reason": "NonZeroExitCode",
                "exit_code": {
                    "status": ["ERROR"],
                    "return_code": {"set": True, "infinite": False, "number": 2},
                },
            },
            {
                "job_id": 99,
                "job_state": ["RUNNING"],
            },  # somebody else's job id: not asked for
        ]
    }
    sacct = {
        "jobs": [
            {
                "job_id": 14,
                "state": {"current": ["TIMEOUT"], "reason": "TimeLimit"},
                "exit_code": {
                    "status": ["SIGNALED"],
                    "return_code": {"set": True, "number": 0},
                },
            }
        ]
    }
    runner = CannedRunner(
        {
            ("squeue", True): (0, json.dumps(squeue), ""),
            ("sacct", True): (0, json.dumps(sacct), ""),
        }
    )
    st = SlurmSubmitter(runner).status(["11", "12", "13", "14", "15"])
    assert {k: v["state"] for k, v in st.items()} == {
        "11": "running",
        "12": "pending",
        "13": "failed",
        "14": "failed",
    }
    assert (
        st["13"]["exit_code"] == 2
        and st["12"]["reason"] == "Resources"
        and st["11"]["source"] == "squeue --json"
    )
    assert (
        st["14"]["scheduler_state"] == "TIMEOUT"
        and st["14"]["source"] == "sacct --json"
    )

    no_json = (
        "squeue: fatal: serializer_required: could not find plugin for application/json"
    )
    runner = CannedRunner(
        {
            ("squeue", True): (1, "", no_json),
            ("squeue", False): (0, "21|RUNNING|None|q|name|0:05|2|n1\n", ""),
            ("sacct", False): (0, "22|CANCELLED by 1000|0:15\n", ""),
        }
    )
    slurm = SlurmSubmitter(runner)
    st = slurm.status(["21", "22"])
    assert st["21"]["state"] == "running" and "no JSON" in st["21"]["source"]
    assert (
        st["22"]["state"] == "cancelled"
        and st["22"]["scheduler_state"] == "CANCELLED by 1000"
    )
    runner.calls.clear()
    slurm.status(["21"])
    assert all(
        "--json" not in c for c in runner.calls
    )  # remembered: JSON is not asked for again

    # A failure that has nothing to do with JSON support is reported, with both error messages.
    runner = CannedRunner(
        {
            ("squeue", True): (
                1,
                "",
                "squeue: error: Unable to contact slurm controller",
            ),
            ("squeue", False): (
                1,
                "",
                "squeue: error: Unable to contact slurm controller",
            ),
        }
    )
    with pytest.raises(
        CommandError, match="The JSON form of the command failed as well"
    ) as err:
        SlurmSubmitter(runner).status(["1"])
    assert "Unable to contact slurm controller" in err.value.stderr


def test_lsf_job_id_from_bsub_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The id comes from bsub's "Job <id>"; if bsub words it differently, from a lookup by job name."""
    monkeypatch.setenv("PATH", f"{ROOT / 'fake_lsf'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LSF_DIR", str(tmp_path / "state"))
    config = ClusterConfig.from_dict(
        {"scheduler": "lsf", "queues": [{"name": "normal", "cores_per_node": 2}]}, "t"
    )
    local = LocalRunner()
    calls: list[str] = []

    def runner(cmd, **kwargs):  # a runner is just a callable: record, then run for real
        calls.append(cmd[0])
        return local(cmd, **kwargs)

    lsf = LsfSubmitter(runner)

    def spec(name: str) -> JobSpec:
        return JobSpec(
            name=name,
            queue=config.queues[0],
            cores=1,
            script="true\n",
            script_file=str(tmp_path / f"{name}.sh"),
            log_file=str(tmp_path / f"{name}.log"),
        )

    first = lsf(spec("job-a"))
    assert first.isdigit() and calls == ["bsub"]  # no lookup needed
    assert (
        RE_BSUB_JOB.search("Job <3616> is submitted to default queue <normal>.").group(
            1
        )
        == "3616"
    )

    calls.clear()
    monkeypatch.setenv("FAKE_LSF_BSUB_MESSAGE", "Your request was queued.")
    second = lsf(spec("job-b"))
    assert (
        int(second) == int(first) + 1
        and calls[0] == "bsub"
        and set(calls[1:]) == {"bjobs"}
    )


def test_scheduler_cancel_answers() -> None:
    """What scancel and bkill say, per job: accepted, refused with the scheduler's reason, or a
    failure that concerns no particular job (reported in full)."""
    jobs = {"11": {}, "12": {}}
    ok = SlurmSubmitter(CannedRunner({("scancel", False): (0, "", "")})).cancel(jobs)
    assert all(a["requested"] for a in ok.values())
    done = "scancel: error: Kill job error on job id 12: Job/step already completing or completed\n"
    answers = SlurmSubmitter(CannedRunner({("scancel", False): (1, "", done)})).cancel(
        jobs
    )
    assert answers["11"]["requested"] is True and answers["12"]["requested"] is False
    assert "already completing or completed" in answers["12"]["message"]
    down = "scancel: error: Unable to contact slurm controller (connect failure)\n"
    with pytest.raises(
        CommandError, match="Could not cancel the job with scancel"
    ) as err:
        SlurmSubmitter(CannedRunner({("scancel", False): (1, "", down)})).cancel(jobs)
    assert "Unable to contact slurm controller" in err.value.stderr

    out = "Job <11> is being terminated\n"
    answers = LsfSubmitter(
        CannedRunner(
            {("bkill", False): (255, out, "Job <12>: Job has already finished\n")}
        )
    ).cancel(jobs)
    assert answers["11"] == {
        "requested": True,
        "message": "Job <11> is being terminated",
    }
    assert answers["12"] == {
        "requested": False,
        "message": "Job <12>: Job has already finished",
    }
    with pytest.raises(CommandError, match="Could not cancel the job with bkill"):
        LsfSubmitter(
            CannedRunner(
                {("bkill", False): (255, "", "LSF is down. Please wait ...\n")}
            )
        ).cancel(jobs)


def test_runner_errors_keep_full_output() -> None:
    runner = LocalRunner()
    with pytest.raises(CommandError) as err:
        runner(
            [
                sys.executable,
                "-c",
                "import sys; print('out text'); print('err text', file=sys.stderr); sys.exit(3)",
            ],
            what="run the failing test command",
        )
    exc = err.value
    assert exc.returncode == 3 and "out text" in exc.stdout and "err text" in exc.stderr
    assert (
        "Could not run the failing test command" in str(exc)
        and "err text" in str(exc)
        and "out text" in str(exc)
    )
    with pytest.raises(CommandError, match="was not found on this machine"):
        runner(["no-such-executable-xyz"])
    with pytest.raises(CommandError, match="did not finish within"):
        runner([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.3)
    with pytest.raises(CommandError, match="not valid JSON"):
        run_json(
            runner,
            [sys.executable, "-c", "print('plain text')"],
            what="read the test output",
        )
    # ssh failures are explained as such, also with check=False: there is no result to return
    ssh = SshRunner(
        "no-such-host.invalid",
        ssh_options=["-o", "BatchMode=yes", "-o", "ConnectTimeout=3"],
    )
    with pytest.raises(
        CommandError, match="the ssh connection to 'no-such-host.invalid' failed"
    ) as err:
        ssh(["true"], check=False)
    assert err.value.stderr.strip() != "" and err.value.returncode is None
    assert err.value.command[0] == "ssh" and err.value.command[-1] == "bash -lc true"


# ---------------------------------------------------------------------------
# End-to-end through the MCP server
# ---------------------------------------------------------------------------


def server_params(
    tmp: Path,
    config: dict | None,
    env: dict[str, str] | None = None,
    local: dict | None = None,
) -> StdioServerParameters:
    """`config` is the "cluster" section of the configuration file, `local` its "local" section."""
    server_env = {
        "OPM_MCP_LOG_FILE": str(tmp / "logs" / "server.log"),
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", ""),
        **(env or {}),
    }
    if "SSH_AUTH_SOCK" in os.environ:
        server_env["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]
    if config is not None or local is not None:
        sections = {"cluster": config, "local": local}
        path = tmp / "config.json"
        path.write_text(
            json.dumps({k: v for k, v in sections.items() if v is not None}, indent=2)
        )
        server_env["OPM_MCP_CONFIG"] = str(path)
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "opm_flow_mcp"],
        cwd=str(ROOT),
        env=server_env,
    )


async def call(client: Client, name: str, **arguments):
    result = await client.call_tool(name, arguments)
    assert not result.is_error, result.content[0].text
    data = result.structured_content
    return data["result"] if set(data) == {"result"} else data


async def call_error(client: Client, name: str, **arguments) -> str:
    result = await client.call_tool(name, arguments)
    assert result.is_error, result.structured_content
    return result.content[0].text


def lsf_setup(tmp: Path) -> tuple[dict, dict[str, str]]:
    config = {
        "scheduler": "lsf",
        "flow_binary": str(FLOW),
        "default_queue": "normal",
        "work_dir": str(tmp / "work"),
        "queues": [
            {"name": "normal", "cores_per_node": 4, "description": "default"},
            {"name": "short", "cores_per_node": 2, "max_wall_time_minutes": 30},
            {
                "name": "ghost",
                "cores_per_node": 2,
                "description": "configured but unknown to (fake) LSF",
            },
        ],
    }
    env = {
        "PATH": f"{ROOT / 'fake_lsf'}{os.pathsep}{os.environ['PATH']}",
        "FAKE_LSF_DIR": str(tmp / "lsf_state"),
        "FAKE_LSF_QUEUES": "normal:4,short:2,other:16",
        "FAKE_LSF_PEND_SECONDS": "1",
    }
    return config, env


async def lsf_scenario(tmp: Path) -> None:
    config, env = lsf_setup(tmp)
    async with Client(server_params(tmp, config, env)) as client:
        q = await call(client, "list_queues")
        print(
            "queues        :", [(x["name"], x["cores_per_node"]) for x in q["queues"]]
        )
        assert (
            q["scheduler"] == "lsf"
            and q["hostname"] is None
            and q["default_queue"] == "normal"
        )
        by_name = {x["name"]: x for x in q["queues"]}
        assert (
            by_name["normal"]["cores_per_node"] == 4
            and by_name["normal"]["scheduler_info"]["MAX"] == "4"
        )
        assert "warning" in by_name["ghost"] and q["unconfigured_scheduler_queues"] == [
            "other"
        ]

        # --- single job ---
        out = tmp / "single"
        job = await call(
            client,
            "submit_job",
            deck_path=str(SPE1),
            cores=1,
            output_dir=str(out),
            extra_args=["--enable-tuning=true"],
        )
        job_id = job["job_id"]
        print("submitted     :", job_id, job["command"])
        assert (
            job_id.isdigit()
            and job["queue"] == "normal"
            and job["cores"] == 1
            and job["nodes"] == 1
        )
        assert job["flow_args"] == ["--enable-tuning=true"] and job[
            "output_dir"
        ] == str(out)
        st = await call(client, "job_status", job_id=job_id)
        print("status        :", st["state"], st["status"]["scheduler_state"])
        assert (
            st["found"] and st["state"] in ("pending", "running") and st["cores"] == 1
        )
        st = await call(
            client,
            "job_status",
            job_id=job_id,
            timeout_seconds=0.5,
            poll_interval_seconds=0.2,
        )
        assert st["timed_out"] is True and not st["finished"]
        st = await call(
            client,
            "job_status",
            job_id=job_id,
            timeout_seconds=120,
            poll_interval_seconds=0.5,
        )
        print(
            "final status  :",
            st["state"],
            "exit code",
            st["status"]["exit_code"],
            "after",
            st["waited_seconds"],
            "s",
        )
        assert (
            st["state"] == "completed"
            and st["finished"]
            and st["status"]["exit_code"] == 0
        )
        assert (
            st["status"]["scheduler_state"] == "DONE"
            and st["status"]["source"] == "bjobs -json"
        )

        files = await call(client, "list_job_output_files", job_id=job_id)
        names = {f["name"] for f in files["files"]}
        print("output files  :", sorted(names))
        assert {
            "SPE1CASE1.UNRST",
            "SPE1CASE1.EGRID",
            "SPE1CASE1.job.log",
            "SPE1CASE1.job_status.json",
        } <= names
        assert all(
            f["size_bytes"] >= 0 and f["path"].startswith(str(out))
            for f in files["files"]
        )
        # The local output tools work directly on a job's output directory.
        inv = await call(client, "output_inventory", case_path=str(out))
        assert inv["grid"]["dims"] == [10, 10, 3]

        # --- unknown job id: the jobs that are still active are returned instead ---
        slow = await call(
            client,
            "submit_job",
            deck_path=str(SPE1),
            cores=1,
            queue="short",
            wall_time_minutes=10,
        )
        unknown = await call(client, "job_status", job_id="424242")
        print(
            "unknown id    :",
            unknown["explanation"][:60],
            [j["job_id"] for j in unknown["active_jobs"]],
        )
        assert unknown["found"] is False and [
            j["job_id"] for j in unknown["active_jobs"]
        ] == [slow["job_id"]]
        assert job_id in unknown["known_job_ids"]
        assert slow["output_dir"].startswith(
            str(tmp / "work")
        )  # default output dir under work_dir

        # --- request errors, each with an explanation ---
        text = await call_error(
            client, "submit_job", deck_path=str(SPE1), cores=3, queue="short"
        )
        assert "3 cores requested" in text and "short (2 cores/node)" in text
        text = await call_error(
            client, "submit_job", deck_path=str(SPE1), cores=1, queue="nope"
        )
        assert "Unknown queue 'nope'" in text and "normal" in text
        text = await call_error(
            client, "submit_job", deck_path=str(SPE1_DIR / "NO_SUCH.DATA"), cores=1
        )
        assert "Deck file not found" in text
        text = await call_error(
            client,
            "submit_job",
            deck_path=str(SPE1),
            cores=1,
            queue="short",
            wall_time_minutes=31,
        )
        assert "exceeds the limit of queue 'short'" in text
        text = await call_error(client, "list_job_output_files", job_id="424242")
        assert "Unknown job_id" in text
        # The scheduler rejects the job: its complete message comes back, with the command.
        text = await call_error(
            client, "submit_job", deck_path=str(SPE1), cores=1, queue="ghost"
        )
        print("bsub rejection:", text.splitlines()[0])
        assert (
            "Could not submit the job with bsub" in text and "return code: 255" in text
        )
        assert (
            "ghost: No such queue. Job not submitted." in text
            and "command: bsub -q ghost" in text
        )

        # --- a job that fails: state, exit code and the log are reported ---
        wrong = tmp / "SPE1CASE1_WRONG.DATA"
        wrong.write_text(SPE1.read_text().replace("\nEQLDIMS\n", "\nEQLDIMSWRONG\n", 1))
        bad = await call(
            client,
            "submit_job",
            deck_path=str(wrong),
            cores=1,
            output_dir=str(tmp / "bad"),
        )
        st = await call(
            client,
            "job_status",
            job_id=bad["job_id"],
            timeout_seconds=120,
            poll_interval_seconds=0.5,
        )
        print(
            "failed job    :",
            st["state"],
            st["status"]["exit_code"],
            st["status"]["reason"],
        )
        assert st["state"] == "failed" and st["status"]["exit_code"] not in (0, None)
        assert st["status"]["scheduler_state"] == "EXIT"
        assert "EQLDIMSWRONG" in st["status"].get(
            "log", st["status"].get("log_tail", "")
        )

        # --- ensemble: two good members, one missing deck ---
        ens = await call(
            client,
            "submit_ensemble",
            cores=1,
            output_dir=str(tmp / "ens"),
            deck_paths=[
                str(SPE1),
                str(SPE1_DIR / "SPE1CASE2.DATA"),
                str(SPE1_DIR / "NO_SUCH.DATA"),
            ],
        )
        print(
            "ensemble      :",
            ens["ensemble_id"],
            ens["job_ids"],
            "failed:",
            ens["num_failed"],
        )
        assert (
            ens["num_members"] == 3
            and ens["num_submitted"] == 2
            and ens["num_failed"] == 1
        )
        assert (
            ens["failures"][0]["index"] == 2
            and "Deck file not found" in ens["failures"][0]["error"]
        )
        assert [j["output_dir"] for j in ens["jobs"]] == [
            str(tmp / "ens" / "SPE1CASE1"),
            str(tmp / "ens" / "SPE1CASE2"),
        ]
        st = await call(
            client,
            "job_status",
            job_id=ens["ensemble_id"],
            timeout_seconds=180,
            poll_interval_seconds=0.5,
        )
        print("ensemble done :", st["state"], st["state_counts"])
        assert (
            st["finished"]
            and st["state"] == "completed"
            and st["state_counts"] == {"completed": 2}
        )
        files = await call(client, "list_job_output_files", job_id=ens["job_ids"][1])
        assert "SPE1CASE2.UNRST" in {f["name"] for f in files["files"]}
        text = await call_error(
            client,
            "submit_ensemble",
            cores=1,
            deck_paths=[str(SPE1_DIR / "NO_SUCH.DATA")],
        )
        assert (
            "None of the 1 ensemble members could be submitted" in text
            and "Deck file not found" in text
        )

        # --- flow options, locally and for the "cluster" (the same binary here) ---
        opts = await call(client, "flow_options")
        assert opts["num_options"] > 100 and opts["where"] == "local"
        names = {o["option"] for o in opts["options"]}
        assert {"--output-dir", "--threads-per-process", "--enable-tuning"} <= names
        opts = await call(client, "flow_options", where="cluster", pattern="tolerance")
        print(
            "flow options  :",
            opts["num_options"],
            "of",
            opts["num_options_total"],
            "match 'tolerance'",
        )
        assert 0 < opts["num_options"] < opts["num_options_total"]
        assert all("default" in o for o in opts["options"])

        await call(
            client,
            "job_status",
            job_id=slow["job_id"],
            timeout_seconds=120,
            poll_interval_seconds=0.5,
        )

        # --- the scheduler has forgotten a job: the job's own status file still tells how it ended ---
        gone = await call(
            client,
            "submit_job",
            deck_path=str(SPE1),
            cores=1,
            output_dir=str(tmp / "gone"),
        )
        status_file = Path(gone["status_file"])
        for _ in range(600):
            if (
                status_file.is_file()
                and json.loads(status_file.read_text())["state"] == "finished"
            ):
                break
            await asyncio.sleep(0.2)
        (tmp / "lsf_state" / f"job_{gone['job_id']}.json").unlink()
        st = await call(client, "job_status", job_id=gone["job_id"])
        print("forgotten job :", st["state"], "-", st["status"]["explanation"])
        assert (
            st["state"] == "completed" and st["status"]["source"] == "job status file"
        )
        assert st["status"]["exit_code"] == 0

    # The registry survives a server restart; finished jobs are answered from it.
    async with Client(server_params(tmp, config, env)) as client:
        st = await call(client, "job_status", job_id=job_id)
        assert st["state"] == "completed" and st["status"].get("cached") is True


def test_lsf_end_to_end(tmp_path: Path) -> None:
    asyncio.run(lsf_scenario(tmp_path))


# ---------------------------------------------------------------------------
# MCP tasks extension: a waiting job_status as a task
# ---------------------------------------------------------------------------


class TaskCreated(Result):
    """CreateTaskResult of the tasks extension (flat, resultType "task")."""

    result_type: Literal["task"] = "task"
    task_id: str
    status: str
    poll_interval_ms: int | None = None


class TaskState(Result):
    task_id: str
    status: str
    status_message: str | None = None
    result: dict | None = None
    error: dict | None = None


class TaskIdParams(RequestParams):
    task_id: str


class GetTask(Request[TaskIdParams, Literal["tasks/get"]]):
    method: Literal["tasks/get"] = "tasks/get"
    params: TaskIdParams


class TasksClient(ClientExtension):
    """Minimal client side of io.modelcontextprotocol/tasks: poll tasks/get until the task ends."""

    identifier = "io.modelcontextprotocol/tasks"

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def resolve(self, created: TaskCreated, ctx: ClaimContext) -> CallToolResult:
        self.seen.append(created.status)
        while True:
            state = await ctx.session.send_request(
                GetTask(params=TaskIdParams(task_id=created.task_id)), TaskState
            )
            self.seen.append(state.status)
            if state.status in ("completed", "failed", "cancelled"):
                assert state.status == "completed", state
                return CallToolResult.model_validate(state.result)
            await asyncio.sleep(0.3)

    def claims(self):
        return [
            ResultClaim(result_type="task", model=TaskCreated, resolve=self.resolve)
        ]


async def tasks_scenario(tmp: Path) -> None:
    config, env = lsf_setup(tmp)
    tasks = TasksClient()
    async with Client(server_params(tmp, config, env), extensions=[tasks]) as client:
        assert client.protocol_version == "2026-07-28"
        job = await call(
            client,
            "submit_job",
            deck_path=str(SPE1),
            cores=1,
            output_dir=str(tmp / "t"),
        )
        # Not a waiting call: answered directly, no task.
        st = await call(client, "job_status", job_id=job["job_id"])
        assert st["found"] and tasks.seen == []
        # A waiting call comes back as a task, which the client polls to completion.
        st = await call(
            client,
            "job_status",
            job_id=job["job_id"],
            timeout_seconds=120,
            poll_interval_seconds=0.3,
        )
        print("task statuses :", tasks.seen)
        assert st["state"] == "completed" and st["finished"]
        assert (
            tasks.seen[0] == "working"
            and tasks.seen[-1] == "completed"
            and "working" in tasks.seen[1:]
        )
        with pytest.raises(MCPError, match="Task not found"):
            await client.session.send_request(
                GetTask(params=TaskIdParams(task_id="nope")), TaskState
            )
    # A client that does not declare the extension gets the ordinary blocking call.
    async with Client(server_params(tmp, config, env)) as client:
        job = await call(
            client,
            "submit_job",
            deck_path=str(SPE1),
            cores=1,
            output_dir=str(tmp / "t2"),
        )
        st = await call(
            client,
            "job_status",
            job_id=job["job_id"],
            timeout_seconds=120,
            poll_interval_seconds=0.3,
        )
        assert st["state"] == "completed"


def test_job_status_as_task(tmp_path: Path) -> None:
    asyncio.run(tasks_scenario(tmp_path))


async def scheduler_down_scenario(tmp: Path) -> None:
    """LSF configured but its commands are missing: every tool says so, with the system error."""
    config, _ = lsf_setup(tmp)
    async with Client(server_params(tmp, config, {"PATH": "/usr/bin:/bin"})) as client:
        q = await call(client, "list_queues")
        assert (
            "scheduler_query_error" in q
            and "bqueues" in q["scheduler_query_error"]["explanation"]
        )
        assert [x["name"] for x in q["queues"]] == ["normal", "short", "ghost"]
        text = await call_error(client, "submit_job", deck_path=str(SPE1), cores=1)
        print("no bsub       :", text.splitlines()[0])
        assert "the executable 'bsub' was not found" in text
    bad = tmp / "bad"
    bad.mkdir()
    async with Client(server_params(bad, {"scheduler": "lsf", "queues": []})) as client:
        text = await call_error(client, "list_queues")
        assert "ConfigError" in text and "'queues' must be a non-empty list" in text
        # A broken configuration file is announced up front and reported by every tool that runs
        # something, since the file decides where runs are allowed. Other tools keep working.
        assert "configuration file is broken" in client.instructions
        text = await call_error(client, "run_deck", deck_path=str(SPE1))
        assert "ConfigError" in text and "'queues' must be a non-empty list" in text
        assert (await call(client, "validate_deck", deck_path=str(SPE1)))[
            "valid"
        ] is True


def test_scheduler_unavailable(tmp_path: Path) -> None:
    asyncio.run(scheduler_down_scenario(tmp_path))


async def local_scenario(tmp: Path) -> None:
    """No configuration file: jobs are plain background processes on this machine."""
    async with Client(
        server_params(tmp, None, {"OPM_MCP_WORKDIR": str(tmp / "work")})
    ) as client:
        # The server says so up front, in its instructions and in list_queues.
        assert "NO CLUSTER IS CONFIGURED" in client.instructions
        q = await call(client, "list_queues")
        assert (
            q["scheduler"] == "local"
            and q["queues"][0]["cores_per_node"] == os.cpu_count()
        )
        assert q["cluster_configured"] is False and q["local_runs_enabled"] is True
        assert "NO CLUSTER IS CONFIGURED" in q["mode"]
        job = await call(client, "submit_job", deck_path=str(SPE1), cores=1)
        assert job["note"].startswith("No cluster is configured")
        assert job["job_id"].startswith("local-") and job["output_dir"].startswith(
            str(tmp / "work")
        )
        st = await call(
            client,
            "job_status",
            job_id=job["job_id"],
            timeout_seconds=120,
            poll_interval_seconds=0.5,
        )
        print("local job     :", job["job_id"], st["state"])
        assert st["state"] == "completed" and st["status"]["exit_code"] == 0
        files = await call(client, "list_job_output_files", job_id=job["job_id"])
        assert "SPE1CASE1.UNRST" in {f["name"] for f in files["files"]}
        text = await call_error(
            client, "submit_job", deck_path=str(SPE1), cores=(os.cpu_count() or 1) + 1
        )
        assert "cores requested" in text


def test_local_submitter(tmp_path: Path) -> None:
    asyncio.run(local_scenario(tmp_path))


async def local_disabled_scenario(tmp: Path) -> None:
    """local.enabled = false: only cluster runs. run_deck is not offered at all."""
    config, env = lsf_setup(tmp)
    async with Client(
        server_params(tmp, config, env, local={"enabled": False})
    ) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert "run_deck" not in names and "cancel_run" not in names
        assert {"submit_job", "job_status", "cancel_job", "validate_deck"} <= names
        assert (
            "DISABLED" in client.instructions
            and "LSF on this machine" in client.instructions
        )
        q = await call(client, "list_queues")
        assert q["local_runs_enabled"] is False and q["cluster_configured"] is True
        opts = await call(
            client, "flow_options", pattern="threads"
        )  # defaults to the cluster's flow
        assert opts["where"] == "cluster"
        text = await call_error(client, "flow_options", where="local")
        assert "disabled in the configuration" in text
        job = await call(
            client,
            "submit_job",
            deck_path=str(SPE1),
            cores=1,
            output_dir=str(tmp / "o"),
        )
        st = await call(
            client,
            "job_status",
            job_id=job["job_id"],
            timeout_seconds=120,
            poll_interval_seconds=0.5,
        )
        assert st["state"] == "completed"

    # local.flow_binary is the flow used for local runs.
    other = tmp / "other"
    other.mkdir()
    async with Client(
        server_params(other, None, local={"flow_binary": str(tmp / "no" / "flow")})
    ) as client:
        assert "run_deck" in {t.name for t in (await client.list_tools()).tools}
        text = await call_error(client, "run_deck", deck_path=str(SPE1))
        assert str(tmp / "no" / "flow") in text
    working = tmp / "working"
    working.mkdir()
    async with Client(
        server_params(working, None, local={"flow_binary": str(FLOW)})
    ) as client:
        r = await call(
            client,
            "run_deck",
            deck_path=str(SPE1),
            output_dir=str(working / "run"),
            wait=True,
            extra_args=["--enable-dry-run=true"],
        )
        assert r["return_code"] == 0 and r["command"][0] == str(FLOW)


def test_local_runs_can_be_disabled(tmp_path: Path) -> None:
    asyncio.run(local_disabled_scenario(tmp_path))


# ---------------------------------------------------------------------------
# Cancelling runs and jobs
# ---------------------------------------------------------------------------


def fake_flow(directory: Path) -> Path:
    """A stand-in for flow that does not end by itself: it writes its process id to the output
    directory and sleeps. A cancel has to stop it, not only the job script around it."""
    flow = directory / "fake_flow"
    flow.write_text(
        "#!/bin/sh\nfor a; do case $a in --output-dir=*) out=${a#--output-dir=};; esac; done\n"
        'echo $$ > "$out/fake_flow.pid"\nexec sleep 300\n'
    )
    flow.chmod(0o755)
    return flow


async def flow_pid(output_dir: str | Path) -> int:
    """The process id of the fake flow, once it has started."""
    path = Path(output_dir) / "fake_flow.pid"
    for _ in range(300):
        if path.is_file() and path.read_text().strip():
            return int(path.read_text())
        await asyncio.sleep(0.1)
    raise AssertionError(f"the fake flow never started (no {path})")


async def assert_stopped(pid: int) -> None:
    """The process ends, and is reaped by its parent (or by init, for orphans), within a few seconds."""
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"process {pid} is still running after the cancel")


async def cancel_local_scenario(tmp: Path) -> None:
    """No cluster: cancel_run for run_deck, cancel_job for local jobs and an ensemble."""
    flow = fake_flow(tmp)
    async with Client(
        server_params(
            tmp,
            None,
            {"OPM_MCP_WORKDIR": str(tmp / "work")},
            local={"flow_binary": str(flow)},
        )
    ) as client:
        # --- run_deck ---
        r = await call(
            client, "run_deck", deck_path=str(SPE1), output_dir=str(tmp / "run")
        )
        pid = await flow_pid(tmp / "run")
        c = await call(client, "cancel_run", run_id=r["run_id"])
        print("cancel_run    :", c["status"]["state"], c["return_code"], c["note"])
        assert (
            c["cancelled"] is True
            and c["process_state"] == "exited"
            and c["status"]["state"] == "cancelled"
        )
        await assert_stopped(pid)
        s = await call(client, "simulation_status", run_id=r["run_id"])
        assert s["state"] == "cancelled" and s["process"]["cancelled"] is True
        again = await call(client, "cancel_run", run_id=r["run_id"])
        assert again["cancelled"] is True and again["note"].startswith(
            "Nothing to cancel"
        )
        text = await call_error(client, "cancel_run", run_id="nope")
        assert "Unknown run_id 'nope'" in text and r["run_id"] in text

        # --- a local job ---
        job = await call(
            client,
            "submit_job",
            deck_path=str(SPE1),
            cores=1,
            output_dir=str(tmp / "job"),
        )
        pid = await flow_pid(tmp / "job")
        assert (await call(client, "job_status", job_id=job["job_id"]))[
            "state"
        ] == "running"
        c = await call(client, "cancel_job", job_id=job["job_id"])
        print("cancel_job    :", c)
        assert c["cancel_requested"] is True and c["state_before"] == "running"
        assert (
            c["state"] == "cancelled"
            and c["finished"] is True
            and c["note"] == "Cancelled."
        )
        await assert_stopped(pid)
        st = await call(client, "job_status", job_id=job["job_id"])
        assert (
            st["state"] == "cancelled"
            and "Cancelled with cancel_job" in st["status"]["explanation"]
        )
        assert st["cancel_requested_at"]
        again = await call(client, "cancel_job", job_id=job["job_id"])
        assert (
            again["cancel_requested"] is False
            and "already ended (cancelled)" in again["message"]
        )

        # --- an ensemble ---
        ens = await call(
            client,
            "submit_ensemble",
            deck_paths=[str(SPE1), str(SPE1_DIR / "SPE1CASE2.DATA")],
            cores=1,
            output_dir=str(tmp / "ens"),
        )
        pids = [await flow_pid(j["output_dir"]) for j in ens["jobs"]]
        c = await call(client, "cancel_job", job_id=ens["ensemble_id"])
        print(
            "cancel ens.   :",
            c["num_cancel_requested"],
            "of",
            c["num_jobs"],
            [j["state"] for j in c["jobs"]],
        )
        assert c["num_jobs"] == c["num_cancel_requested"] == 2 and all(
            j["state"] == "cancelled" for j in c["jobs"]
        )
        for pid in pids:
            await assert_stopped(pid)
        st = await call(client, "job_status", job_id=ens["ensemble_id"])
        assert (
            st["state"] == "cancelled"
            and st["finished"]
            and st["state_counts"] == {"cancelled": 2}
        )

        text = await call_error(client, "cancel_job", job_id="424242")
        assert "Unknown job or ensemble id '424242'" in text


def test_cancel_local(tmp_path: Path) -> None:
    asyncio.run(cancel_local_scenario(tmp_path))


async def cancel_lsf_scenario(tmp: Path) -> None:
    """LSF (the fake one): cancel_job uses bkill on running and pending jobs."""
    config, env = lsf_setup(tmp)
    config["flow_binary"] = str(fake_flow(tmp))
    async with Client(
        server_params(tmp, config, {**env, "FAKE_LSF_PEND_SECONDS": "0"})
    ) as client:
        job = await call(
            client,
            "submit_job",
            deck_path=str(SPE1),
            cores=1,
            output_dir=str(tmp / "running"),
        )
        pid = await flow_pid(tmp / "running")
        c = await call(client, "cancel_job", job_id=job["job_id"])
        print("bkill running :", c["message"], "->", c["state"])
        assert (
            c["cancel_requested"] is True
            and c["message"] == f"Job <{job['job_id']}> is being terminated"
        )
        st = await call(
            client,
            "job_status",
            job_id=job["job_id"],
            timeout_seconds=30,
            poll_interval_seconds=0.2,
        )
        assert st["state"] == "cancelled" and st["status"]["scheduler_state"] == "EXIT"
        assert (
            st["status"]["scheduler_reported_state"] == "failed"
        )  # LSF itself calls it EXIT
        await assert_stopped(pid)
        again = await call(client, "cancel_job", job_id=job["job_id"])
        assert (
            again["cancel_requested"] is False and "already ended" in again["message"]
        )

    pending = tmp / "pending"
    pending.mkdir()
    async with Client(
        server_params(pending, config, {**env, "FAKE_LSF_PEND_SECONDS": "60"})
    ) as client:
        job = await call(
            client,
            "submit_job",
            deck_path=str(SPE1),
            cores=1,
            output_dir=str(pending / "out"),
        )
        c = await call(client, "cancel_job", job_id=job["job_id"])
        print("bkill pending :", c["state_before"], "->", c["state"])
        assert c["state_before"] == "pending" and c["cancel_requested"] is True
        assert c["state"] == "cancelled" and c["finished"] is True
        assert not (pending / "out" / "fake_flow.pid").exists()  # it never ran


def test_cancel_lsf(tmp_path: Path) -> None:
    asyncio.run(cancel_lsf_scenario(tmp_path))


# ---------------------------------------------------------------------------
# SLURM on a real host (opt-in)
# ---------------------------------------------------------------------------


async def slurm_scenario(
    tmp: Path, host: str, deck: str, queue: str, cores: int
) -> None:
    config = {
        "hostname": host,
        "scheduler": "slurm",
        "flow_binary": os.environ.get("OPM_MCP_TEST_SLURM_FLOW", "flow"),
        "work_dir": os.environ.get(
            "OPM_MCP_TEST_SLURM_WORKDIR", "/tmp/opm_flow_mcp_test"
        ),
        "queues": [{"name": queue, "cores_per_node": cores}],
    }
    async with Client(server_params(tmp, config)) as client:
        q = await call(client, "list_queues")
        print("queues        :", json.dumps(q["queues"], indent=1))
        assert (
            q["scheduler"] == "slurm"
            and q["hostname"] == host
            and "scheduler_query_error" not in q
        )
        assert q["queues"][0]["scheduler_info"], q

        opts = await call(client, "flow_options", where="cluster", pattern="output-dir")
        assert any(o["option"] == "--output-dir" for o in opts["options"])

        job = await call(client, "submit_job", deck_path=deck, cores=min(2, cores))
        job_id = job["job_id"]
        print("submitted     :", job_id, "->", job["output_dir"])
        assert job_id.isdigit() and job["command"][:3] == [
            "mpirun",
            "-np",
            str(min(2, cores)),
        ]
        st = await call(client, "job_status", job_id=job_id)
        print("status        :", st["state"], st["status"])
        assert st["state"] in ("pending", "running", "completed")
        st = await call(
            client,
            "job_status",
            job_id=job_id,
            timeout_seconds=300,
            poll_interval_seconds=2,
        )
        print("final status  :", st["state"], st["status"])
        assert st["state"] == "completed" and st["status"]["exit_code"] == 0
        files = await call(client, "list_job_output_files", job_id=job_id)
        names = {f["name"] for f in files["files"]}
        print("output files  :", sorted(names))
        stem = Path(deck).stem
        assert {f"{stem}.UNRST", f"{stem}.job.log"} <= names and files[
            "hostname"
        ] == host

        unknown = await call(client, "job_status", job_id="999999999")
        assert unknown["found"] is False and unknown["active_jobs"] == []

        text = await call_error(
            client, "submit_job", deck_path=deck + ".missing", cores=1
        )
        assert "Deck file not found" in text and host in text
        text = await call_error(client, "submit_job", deck_path=deck, cores=cores + 1)
        assert "cores requested" in text

        ens = await call(client, "submit_ensemble", deck_paths=[deck, deck], cores=1)
        print("ensemble      :", ens["ensemble_id"], ens["job_ids"])
        assert (
            ens["num_submitted"] == 2
            and ens["jobs"][0]["output_dir"] != ens["jobs"][1]["output_dir"]
        )
        st = await call(
            client,
            "job_status",
            job_id=ens["ensemble_id"],
            timeout_seconds=300,
            poll_interval_seconds=2,
        )
        print("ensemble done :", st["state"], st["state_counts"])
        assert st["state"] == "completed", st

        job = await call(client, "submit_job", deck_path=deck, cores=1)
        c = await call(client, "cancel_job", job_id=job["job_id"])
        print("scancel       :", c)
        assert c["cancel_requested"] is True, c
        st = await call(
            client,
            "job_status",
            job_id=job["job_id"],
            timeout_seconds=120,
            poll_interval_seconds=2,
        )
        assert st["state"] == "cancelled", st

    # A partition the scheduler does not have: sbatch's own message must come back.
    bad = tmp / "badqueue"
    bad.mkdir()
    config["queues"] = [{"name": "no_such_partition", "cores_per_node": 2}]
    async with Client(server_params(bad, config)) as client:
        text = await call_error(client, "submit_job", deck_path=deck, cores=1)
        print("sbatch reject :", text)
        assert (
            "Could not submit the job with sbatch" in text
            and "no_such_partition" in text
        )


@pytest.mark.skipif(
    not os.environ.get("OPM_MCP_TEST_SLURM_HOST"),
    reason="set OPM_MCP_TEST_SLURM_HOST to run",
)
def test_slurm_end_to_end(tmp_path: Path) -> None:
    asyncio.run(
        slurm_scenario(
            tmp_path,
            os.environ["OPM_MCP_TEST_SLURM_HOST"],
            os.environ.get(
                "OPM_MCP_TEST_SLURM_DECK",
                "/home/OPM/opm-data-master/spe1/SPE1CASE1.DATA",
            ),
            os.environ.get("OPM_MCP_TEST_SLURM_QUEUE", "opm"),
            int(os.environ.get("OPM_MCP_TEST_SLURM_CORES", "8")),
        )
    )


class FakeConnection:
    """Stands in for the fabric Connection of an SshRunner: `run` runs the remote command line
    on this machine the way sshd does (with sh, a bare PATH and the remote user's HOME)."""

    is_connected = False

    def __init__(self, home: Path, path: str) -> None:
        self.env = {"HOME": str(home), "PATH": path}
        self.transport = self
        self.runs: list[dict] = []

    def open(self) -> None:
        self.is_connected = True

    def close(self) -> None:
        self.is_connected = False

    def set_keepalive(self, seconds: int) -> None:
        pass

    def run(self, command: str, **options):
        self.runs.append(options)
        stdin = options["in_stream"]
        done = subprocess.run(
            ["sh", "-c", command],
            env=self.env,
            input=stdin.read() if stdin else "",
            capture_output=True,
            text=True,
            encoding=options["encoding"],
            timeout=options["timeout"],
            check=False,
        )
        done.exited = done.returncode
        return done


def test_ssh_commands_run_in_a_login_shell(tmp_path: Path, monkeypatch) -> None:
    """A cluster where `ssh host bqueues` fails with "command not found" but
    `ssh host 'bash -lc "bqueues"'` works: the scheduler is only on the PATH that bash's login
    files set up. A stand-in for the fabric connection is the host: it runs the remote command
    line the way sshd does (with sh, a bare PATH and the remote user's HOME), and the fake LSF
    is added to PATH in that HOME's .bash_profile."""
    home = tmp_path / "home"
    home.mkdir()
    python_dir = Path(
        sys.executable
    ).parent  # the fake LSF needs this Python, not the system's
    (home / ".bash_profile").write_text(
        f'export PATH="{ROOT / "fake_lsf"}:{python_dir}:$PATH"\n'
        f'export FAKE_LSF_DIR="{tmp_path / "lsf_state"}"\n'
        'export FAKE_LSF_QUEUES="normal:4,short:2"\n'
        'echo "Welcome to the cluster"\n'
    )  # a banner on stdout must not break the JSON parsing
    host = FakeConnection(home, f"{python_dir}:/usr/bin:/bin")
    monkeypatch.setattr(SshRunner, "connection", lambda self: host)
    data = {
        "scheduler": "lsf",
        "hostname": "computecluster",
        "ssh_command": "/usr/bin/ssh",  # from before fabric: still accepted, not used
        "queues": [
            {"name": "normal", "cores_per_node": 4},
            {"name": "short", "cores_per_node": 2},
        ],
    }

    cluster = Cluster(ClusterConfig.from_dict(data, "test"))
    assert cluster.runner.wrap(["bqueues"])[-1] == "bash -lc bqueues"
    queues = cluster.list_queues()
    assert "scheduler_query_error" not in queues, queues
    assert {q["name"] for q in queues["queues"]} == {"normal", "short"}
    assert all(q["scheduler_info"] for q in queues["queues"]), (
        queues
    )  # the live bqueues answer
    # One connection for all commands. fabric is kept away from the server's own stdin and
    # stdout, which belong to the MCP client.
    assert host.is_connected and cluster.runner._connection is host
    assert all(
        run["in_stream"] is False and run["hide"] is True and run["pty"] is False
        for run in host.runs
    )
    assert host.runs[0]["timeout"] == cluster.config.command_timeout_seconds
    # Files on the host are reached through the same login shell, with ls, tail and mkdir; the
    # banner from .bash_profile is not mistaken for their output.
    files = cluster.files
    assert files.local is False
    assert files.stat(str(home / ".bash_profile"))["exists"] is True
    out = tmp_path / "out" / "run1"
    files.mkdir(str(out))
    assert files.stat(str(out)) == {
        "path": str(out),
        "exists": True,
        "is_file": False,
        "is_dir": True,
    }
    (out / "CASE.job.log").write_text("first\nsecond\nthird æøå\n")
    (out / "sub").mkdir()
    listing = files.list(str(out))
    assert [(f["name"], f["is_dir"]) for f in listing] == [
        ("CASE.job.log", False),
        ("sub", True),
    ]
    assert listing[0]["size_bytes"] == (out / "CASE.job.log").stat().st_size
    assert abs(listing[0]["modified"] - (out / "CASE.job.log").stat().st_mtime) < 1
    last_line = "third æøå\n"
    tail = files.tail(str(out / "CASE.job.log"), max_bytes=len(last_line.encode()))
    assert tail["text"] == last_line and tail["size_bytes"] == len(
        "first\nsecond\nthird æøå\n".encode()
    )
    with pytest.raises(RemoteFileError) as missing:
        files.tail(str(out / "missing.json"))
    assert missing.value.error_type == "FileNotFoundError"
    assert files.stat(str(out / "missing.json"))["exists"] is False

    # Without the login shell the scheduler is not found, and the error says what to do.
    plain = Cluster(ClusterConfig.from_dict({**data, "login_shell": False}, "test"))
    assert plain.runner.wrap(["bqueues"])[-1] == "bqueues"
    error = plain.list_queues()["scheduler_query_error"]
    assert error["return_code"] == 127 and "login_shell" in error["explanation"], error


def test_ls_output_is_parsed() -> None:
    """The output of `ls -alnL` with epoch times, from GNU ls (a symlink to nothing shows as
    '?') and from BSD ls (an '@' after the mode), with a login banner in front."""
    gnu = (
        "Welcome to the cluster\n"
        "total 12\n"
        "drwxr-xr-x. 3 1000 1000 4096 1702380000 .\n"
        "drwxr-xr-x  9 1000 1000 4096 1702370000 ..\n"
        "l????????? ? ?    ?       ?          ? broken\n"
        "-rw-r--r--+ 1 1000 1000 123456789 1702380123 SPE1CASE1.UNRST\n"
        "drwxr-xr-x  2 1000 1000 4096 999999999 old dir\n"
    )
    entries = parse_ls_listing(gnu)
    assert [e["name"] for e in entries] == [".", "..", "SPE1CASE1.UNRST", "old dir"]
    assert entries[2] == {
        "name": "SPE1CASE1.UNRST",
        "size_bytes": 123456789,
        "modified": 1702380123.0,
        "is_dir": False,
        "is_file": True,
    }
    assert entries[3]["is_dir"] and entries[3]["modified"] == 999999999.0
    bsd = (
        "total 8\n"
        "drwxr-xr-x@ 4 501  20   128 1702380000 .\n"
        "-rw-r--r--@ 1 501  20  1234 1702380000 CASE.DBG\n"
        "lrwxr-xr-x  1 501  20     7 1702380000 link -> nowhere\n"
    )
    assert [(e["name"], e["is_file"]) for e in parse_ls_listing(bsd)] == [
        (".", False),
        ("CASE.DBG", True),
        ("link", False),
    ]


class RecordingRunner:
    """Runs commands on this machine, as if it were the cluster, and records them."""

    where = "through ssh on host 'cluster'"

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        return LocalRunner()(cmd, **kwargs)


def test_mapped_directories_are_listed_locally(tmp_path: Path) -> None:
    """A directory on the cluster that path_map maps to this machine is listed here, without a
    command on the cluster; any other directory is listed with ls on the cluster. No Python and
    no base64 are run there."""
    local = tmp_path / "local"
    (local / "run1" / "sub").mkdir(parents=True)
    (local / "run1" / "CASE.EGRID").write_bytes(b"x" * 10)
    (local / "run1" / "dangling").symlink_to(local / "nowhere")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "CASE.UNRST").write_bytes(b"y" * 5)
    config = ClusterConfig.from_dict(
        {
            "scheduler": "slurm",
            "hostname": "cluster",
            "queues": [{"name": "q", "cores_per_node": 4}],
            "path_map": [{"local": str(local), "remote": "/remote/runs"}],
        },
        "test",
    )
    runner = RecordingRunner()
    cluster = Cluster(config, runner=runner, submitter=LsfSubmitter(runner))

    listing = cluster.files.list("/remote/runs/run1")
    assert runner.calls == []
    # The symlink to nothing is left out, as ls -L on the cluster leaves it out.
    assert [(f["name"], f["is_dir"]) for f in listing] == [
        ("CASE.EGRID", False),
        ("sub", True),
    ]
    assert listing[0]["size_bytes"] == 10

    # The same through list_job_output_files: local paths come with the listing.
    cluster.registry.add({"job_id": "7", "output_dir": "/remote/runs/run1"})
    files = cluster.list_output_files("7")
    assert runner.calls == []
    assert files["output_dir_local"] == str(local / "run1")
    assert [f["local_path"] for f in files["files"]] == [
        str(local / "run1" / "CASE.EGRID"),
        str(local / "run1" / "sub"),
    ]
    assert files["total_size_bytes"] == sum(f["size_bytes"] for f in files["files"])

    # Not mapped: ls on the cluster (here: this machine, through sh).
    listing = cluster.files.list(str(elsewhere))
    assert [(f["name"], f["size_bytes"]) for f in listing] == [("CASE.UNRST", 5)]
    assert len(runner.calls) == 1
    cmd = runner.calls[0]
    assert cmd[:2] == ["sh", "-c"] and cmd[-1] == str(elsewhere)
    assert "ls -lnL" in cmd[2] and MARKER in cmd[2]
    # Mapped, but the directory is not there on this machine (share not mounted): ls on the cluster.
    with pytest.raises(RemoteFileError) as error:
        cluster.files.list("/remote/runs/not_here")
    assert error.value.error_type == "FileNotFoundError" and len(runner.calls) == 2

    # stat, mkdir and tail go to the cluster as ls, mkdir and tail.
    assert cluster.files.stat(str(elsewhere / "CASE.UNRST"))["is_file"]
    cluster.files.mkdir(str(elsewhere / "new"))
    assert cluster.files.tail(str(elsewhere / "CASE.UNRST"), 3) == {
        "path": str(elsewhere / "CASE.UNRST"),
        "size_bytes": 5,
        "text": "yyy",
    }
    assert (elsewhere / "new").is_dir()
    for cmd in runner.calls:
        line = " ".join(cmd)
        assert "python" not in line and "base64" not in line
        assert "\n" not in line and "!" not in line and "'" not in cmd[2]


def test_local_cluster_files_need_no_commands(tmp_path: Path) -> None:
    """Without a hostname every file operation is done here, with os, and nothing is run."""
    runner = CannedRunner({})  # any command would fail with KeyError
    files = RemoteFiles(runner, local=True)
    out = tmp_path / "a" / "b"
    files.mkdir(str(out))
    (out / "x.log").write_text("hello world")
    assert files.stat(str(out / "x.log"))["is_file"]
    assert [f["name"] for f in files.list(str(out))] == ["x.log"]
    assert files.tail(str(out / "x.log"), 5)["text"] == "world"
    with pytest.raises(RemoteFileError) as error:
        files.tail(str(out / "missing"))
    assert error.value.error_type == "FileNotFoundError"
    assert runner.calls == []


def test_ssh_config_is_passed_to_ssh(tmp_path: Path) -> None:
    """cluster.ssh_config is the ssh configuration that fabric connects with, read instead of
    ~/.ssh/config (as `ssh -F <file>` does; that is the command shown in error messages). A
    relative path is relative to the plugin root (where package-for-dist.py puts the bundled
    copy), and the file must exist."""
    from opm_flow_mcp.clusters.cluster_config import PLUGIN_ROOT

    assert (PLUGIN_ROOT / "opm_flow_mcp").is_dir()
    ssh_config = tmp_path / "ssh_config"
    ssh_config.write_text(
        "Host computecluster\n    HostName login.example.org\n    User clusterme\n"
        "    Port 2222\n    ConnectTimeout 99\n"
    )
    data = {
        "scheduler": "slurm",
        "hostname": "computecluster",
        "queues": [{"name": "q", "cores_per_node": 4}],
    }

    cluster = Cluster(
        ClusterConfig.from_dict({**data, "ssh_config": f" {ssh_config} "}, "test")
    )
    assert cluster.config.ssh_config == str(ssh_config)
    assert cluster.runner.wrap(["squeue"]) == [
        "ssh",
        "-F",
        str(ssh_config),
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=15",
        "computecluster",
        "bash -lc squeue",
    ]
    cluster.runner.login_shell = False
    assert cluster.runner.wrap(["squeue"])[:3] == ["ssh", "-F", str(ssh_config)]
    assert str(ssh_config) in cluster.runner._explain(OSError("no route"))
    # The fabric connection has the host, user and port of the file; ssh_options (here the
    # default ones, with ConnectTimeout=15) take precedence over it.
    connection = cluster.runner.connection()
    assert (connection.host, connection.user, connection.port) == (
        "login.example.org",
        "clusterme",
        2222,
    )
    assert connection.connect_timeout == 15 and not connection.is_connected
    # fabric alone would accept any host key: an unknown host is refused instead.
    import paramiko

    assert isinstance(connection.client._policy, paramiko.RejectPolicy)
    options = ["-o", "StrictHostKeyChecking=accept-new", "-p", "2200", "-l", "optme"]
    cluster = Cluster(
        ClusterConfig.from_dict(
            {**data, "ssh_config": str(ssh_config), "ssh_options": options}, "test"
        )
    )
    connection = cluster.runner.connection()
    assert (connection.user, connection.port) == ("optme", 2200)
    assert connection.connect_timeout == 99
    assert not isinstance(connection.client._policy, paramiko.RejectPolicy)
    # Without ssh_config there is no -F, and ~/.ssh/config is read as usual.
    assert "-F" not in Cluster(ClusterConfig.from_dict(data, "test")).runner.wrap(
        ["squeue"]
    )

    # A relative path (here the README of the checkout) is taken relative to the plugin root.
    relative = ClusterConfig.from_dict({**data, "ssh_config": "README.md"}, "test")
    assert relative.ssh_config == str(PLUGIN_ROOT / "README.md")
    with pytest.raises(ConfigError, match="relative to the plugin root"):
        ClusterConfig.from_dict({**data, "ssh_config": "no_such_ssh_config"}, "test")
    with pytest.raises(ConfigError, match="there is no file"):
        ClusterConfig.from_dict(
            {**data, "ssh_config": str(tmp_path / "missing")}, "test"
        )
    for bad in ("", "  ", 7, ["-F", "x"]):
        with pytest.raises(ConfigError, match="'ssh_config' must be the path"):
            ClusterConfig.from_dict({**data, "ssh_config": bad}, "test")
    # It belongs to the cluster section of the server's configuration file.
    server = ServerConfig.from_dict(
        {"cluster": {**data, "ssh_config": str(ssh_config)}}, "test"
    )
    assert server.cluster.ssh_config == str(ssh_config)


def test_enforce_ssh_user_logs_in_as_this_user(monkeypatch) -> None:
    """cluster.enforce_ssh_user (default false) runs ssh as `ssh <user>@<hostname>`, the user
    being getpass.getuser(); a hostname that already has a user is used as it is."""
    data = {
        "scheduler": "slurm",
        "hostname": "computecluster",
        "queues": [{"name": "q", "cores_per_node": 4}],
    }
    monkeypatch.setattr(getpass, "getuser", lambda: "localme")

    # Off by default: the hostname alone, and ssh (or its configuration's User line) picks the user.
    default = ClusterConfig.from_dict(data, "test")
    assert default.enforce_ssh_user is False
    runner = Cluster(default).runner
    assert runner.username is None and runner.wrap(["squeue"])[-2] == "computecluster"
    off = Cluster(
        ClusterConfig.from_dict({**data, "enforce_ssh_user": False}, "test")
    ).runner
    assert off.wrap(["squeue"])[-2] == "computecluster"

    config = ClusterConfig.from_dict({**data, "enforce_ssh_user": True}, "test")
    assert config.enforce_ssh_user is True
    runner = Cluster(config).runner
    assert runner.username == "localme" and runner.target == "localme@computecluster"
    assert runner.wrap(["squeue"])[-2:] == ["localme@computecluster", "bash -lc squeue"]
    assert (
        "'localme@computecluster'" in runner._explain(OSError("no route"))
        and "localme@computecluster" in runner.where
    )
    # The user name given to fabric takes precedence over a User line in the ssh configuration.
    assert runner.connection().user == "localme"
    runner.login_shell = False
    assert runner.wrap(["squeue"])[-2:] == ["localme@computecluster", "squeue"]
    # A user in the hostname is kept.
    runner = Cluster(
        ClusterConfig.from_dict(
            {**data, "enforce_ssh_user": True, "hostname": "other@computecluster"},
            "test",
        )
    ).runner
    assert (
        runner.username is None
        and runner.wrap(["squeue"])[-2] == "other@computecluster"
    )
    # It belongs to the cluster section of the server's configuration file.
    assert ServerConfig.from_dict(
        {"cluster": {**data, "enforce_ssh_user": True}}, "test"
    ).cluster.enforce_ssh_user



@pytest.mark.parametrize(
    "hostname, message",
    [
        ("@computecluster", "empty user name before '@'"),
        (" @computecluster", "empty user name before '@'"),
        ("me@", "empty host name after '@'"),
        ("-computecluster", "starts with '-'"),
        ("compute cluster", "blanks or invisible characters"),
        ("me@compute\u200bcluster", "blanks or invisible characters"),
    ],
)
def test_hostname_that_ssh_rejects(hostname: str, message: str) -> None:
    """A destination that ssh only answers with its usage text is a configuration error."""
    data = {"scheduler": "slurm", "queues": [{"name": "q", "cores_per_node": 4}]}
    with pytest.raises(ConfigError, match=message):
        ClusterConfig.from_dict({**data, "hostname": hostname}, "test")


def test_hostname_is_stripped() -> None:
    data = {"scheduler": "slurm", "queues": [{"name": "q", "cores_per_node": 4}]}
    for hostname in (" computecluster ", "computecluster\r\n", "me@computecluster"):
        config = ClusterConfig.from_dict({**data, "hostname": hostname}, "test")
        assert config.hostname == hostname.strip()
        assert Cluster(config).runner.wrap(["squeue"])[-2] == hostname.strip()


def test_ssh_options_become_configuration_lines() -> None:
    """ssh_options are written as on the ssh command line. There is no command line any more
    (fabric connects), so each one is turned into a line of ssh configuration, and one that
    has no such line is a configuration error."""
    from opm_flow_mcp.runners.ssh_runner import ssh_option_lines

    assert ssh_option_lines(list(SshRunner.DEFAULT_OPTIONS)) == [
        "BatchMode yes",
        "ConnectTimeout 15",
    ]
    assert ssh_option_lines(
        ["-oPort=2200", "-o", "User me", "-p", "23", "-i", "~/.ssh/k", "-J", "a,b", "-A"]
    ) == [
        "Port 2200",
        "User me",
        "Port 23",
        "IdentityFile ~/.ssh/k",
        "ProxyJump a,b",
        "ForwardAgent yes",
    ]
    assert ssh_option_lines(["-q", "-T", "-l", "me"]) == ["User me"]
    data = {
        "scheduler": "slurm",
        "hostname": "computecluster",
        "queues": [{"name": "q", "cores_per_node": 4}],
    }
    for bad, message in (
        (["-v"], "the ssh option '-v' is not supported"),
        (["-F", "file"], "the ssh option '-F' is not supported"),
        (["BatchMode=yes"], "the ssh option 'BatchMode=yes' is not supported"),
        (["-o"], "the ssh option '-o' needs one 'Key=Value'"),
        (["-o", "BatchMode"], "the ssh option '-o' needs one 'Key=Value'"),
        (["-p"], "the ssh option '-p' needs a value"),
    ):
        with pytest.raises(ConfigError, match=f"'ssh_options': {message}"):
            ClusterConfig.from_dict({**data, "ssh_options": bad}, "test")
    config = ClusterConfig.from_dict({**data, "ssh_options": []}, "test")
    assert Cluster(config).runner.option_lines == []


@pytest.fixture
def sshd(tmp_path: Path):
    """An sshd on 127.0.0.1 that logs this user in with a key made for the test. Gives the path
    of an ssh configuration file whose host `testhost` is that sshd; the host key is not in
    its known_hosts file yet."""
    program = shutil.which("sshd") or "/usr/sbin/sshd"
    if not Path(program).is_file() or shutil.which("ssh-keygen") is None:
        pytest.skip("needs sshd and ssh-keygen")
    for key in ("host_key", "user_key"):
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / key)],
            check=True,
        )
    authorized = tmp_path / "authorized_keys"
    authorized.write_text((tmp_path / "user_key.pub").read_text())
    authorized.chmod(0o600)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    (tmp_path / "sshd_config").write_text(
        f"Port {port}\nListenAddress 127.0.0.1\nHostKey {tmp_path / 'host_key'}\n"
        f"AuthorizedKeysFile {authorized}\nPidFile {tmp_path / 'sshd.pid'}\n"
        "StrictModes no\nUsePAM no\nPasswordAuthentication no\n"
        "KbdInteractiveAuthentication no\n"
    )
    server = subprocess.Popen(
        [program, "-D", "-e", "-f", str(tmp_path / "sshd_config")],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.time() + 10
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                if server.poll() is not None or time.time() > deadline:
                    pytest.skip("sshd does not start for this user")
                time.sleep(0.1)
        ssh_config = tmp_path / "ssh_config"
        ssh_config.write_text(
            f"Host testhost\n    HostName 127.0.0.1\n    Port {port}\n"
            f"    IdentityFile {tmp_path / 'user_key'}\n"
            f"    UserKnownHostsFile {tmp_path / 'known_hosts'}\n"
        )
        yield ssh_config
    finally:
        server.terminate()
        server.wait(timeout=10)


def test_ssh_through_fabric(sshd: Path, tmp_path: Path) -> None:
    """Commands on a host, over a real ssh connection made with fabric: the host key check,
    key-based login, standard input, return codes, timeouts, and one connection for it all."""
    known_hosts = tmp_path / "known_hosts"
    strict = SshRunner("testhost", ssh_config=str(sshd))
    with pytest.raises(CommandError, match="the host is not in known_hosts") as err:
        strict(["true"])
    assert "SSHException" in err.value.stderr and not known_hosts.exists()

    # accept-new: the key of the unknown host is appended to known_hosts ...
    known_hosts.write_text("# kept\n")
    accepting = SshRunner(
        "testhost",
        ssh_config=str(sshd),
        ssh_options=["-o", "StrictHostKeyChecking=accept-new"],
    )
    assert accepting(["echo", "hello wörld", "a b!"]).stdout == "hello wörld a b!\n"
    lines = known_hosts.read_text().splitlines()
    assert lines[0] == "# kept" and len(lines) == 2 and "ssh-ed25519" in lines[1]
    accepting.close()
    # ... and a key that differs from the known one is refused, also with accept-new.
    other = (tmp_path / "user_key.pub").read_text().split()[1]
    known_hosts.write_text(f"{lines[1].split()[0]} ssh-ed25519 {other}\n")
    with pytest.raises(CommandError, match="does not match the one in known_hosts"):
        accepting(["true"])
    known_hosts.write_text(lines[1] + "\n")

    result = strict(["sh", "-c", "echo out; echo err >&2; exit 3"], check=False)
    assert (result.returncode, result.stdout, result.stderr) == (3, "out\n", "err\n")
    connection = strict._connection
    assert connection.is_connected
    with pytest.raises(CommandError, match="exited with return code 3") as err:
        strict(["sh", "-c", "echo out; echo err >&2; exit 3"], what="try it")
    assert "Could not try it on testhost" in str(err.value)
    assert (err.value.stdout, err.value.stderr) == ("out\n", "err\n")
    # A job script on standard input arrives whole, with its line ends, and quickly.
    script = "#!/bin/bash\n" + "echo 'line æøå'\n" * 500
    started = time.time()
    assert strict(["cat"], input=script).stdout == script
    assert time.time() - started < 10
    assert strict._connection is connection  # the same connection for every command
    with pytest.raises(CommandError, match="Return code 127 means"):
        strict(["no-such-command-xyz"])
    with pytest.raises(CommandError, match="did not finish within 0.5 s"):
        strict(["sleep", "20"], timeout=0.5)
    # After a timeout, and after a lost connection, the next command connects again.
    assert strict._connection is None
    assert strict(["echo", "again"]).stdout == "again\n"
    strict._connection.transport.close()
    assert strict(["echo", "once more"]).stdout == "once more\n"

    # The file operations of a cluster go through the same connection.
    data = {
        "scheduler": "local",
        "hostname": "testhost",
        "ssh_config": str(sshd),
        "queues": [{"name": "q", "cores_per_node": 1}],
    }
    files = Cluster(ClusterConfig.from_dict(data, "test")).files
    out = tmp_path / "out"
    files.mkdir(str(out))
    (out / "CASE.job.log").write_text("first\nlast\n")
    assert [f["name"] for f in files.list(str(out))] == ["CASE.job.log"]
    assert files.tail(str(out / "CASE.job.log"), max_bytes=5)["text"] == "last\n"

    # Without a key that the host accepts, the login is refused; no password is asked for.
    (tmp_path / "authorized_keys").write_text("")
    with pytest.raises(CommandError, match="the login was refused"):
        SshRunner("testhost", ssh_config=str(sshd))(["true"])


def test_enforce_ssh_user_without_user_variables(monkeypatch) -> None:
    """On Windows getpass.getuser() reads only the environment variables LOGNAME, USER, LNAME
    and USERNAME, which an MCP client may not pass to the server: the user name then comes from
    the operating system (os.getlogin). A blank name, or one with a line end, is never used, so
    the ssh destination is never "@host"; with no name at all the configuration is rejected."""
    data = {
        "scheduler": "slurm",
        "hostname": "computecluster",
        "enforce_ssh_user": True,
        "queues": [{"name": "q", "cores_per_node": 4}],
    }
    config = ClusterConfig.from_dict(data, "test")
    for name in ("LOGNAME", "USER", "LNAME", "USERNAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setitem(sys.modules, "pwd", None)  # as on Windows: no pwd module
    with pytest.raises(OSError):
        getpass.getuser()
    monkeypatch.setattr(os, "getlogin", lambda: "winuser")
    assert Cluster(config).runner.wrap(["squeue"])[-2] == "winuser@computecluster"

    # Blanks and line ends around a name are removed; a blank name is skipped.
    monkeypatch.setenv("USERNAME", "envuser\r\n")
    assert Cluster(config).runner.target == "envuser@computecluster"
    monkeypatch.setenv("USERNAME", "  ")
    assert Cluster(config).runner.target == "winuser@computecluster"
    monkeypatch.setenv("USERNAME", "\ufeff")  # invisible: skipped like a blank
    assert Cluster(config).runner.target == "winuser@computecluster"

    def no_login() -> str:
        raise OSError("no login name")

    monkeypatch.setattr(os, "getlogin", no_login)
    with pytest.raises(ConfigError, match="'enforce_ssh_user' is true") as err:
        Cluster(config)
    assert "<user>@computecluster" in str(err.value)
    # Not needed (and so no error) with a user in the hostname or without enforce_ssh_user.
    own = Cluster(ClusterConfig.from_dict({**data, "hostname": "me@computecluster"}, "test"))
    assert own.runner.target == "me@computecluster"
    off = Cluster(ClusterConfig.from_dict({**data, "enforce_ssh_user": False}, "test"))
    assert off.runner.target == "computecluster"


def test_command_input_keeps_unix_line_endings() -> None:
    """A job script goes to bsub/sbatch on stdin and must arrive with "\\n" line endings, also
    from Windows, where text-mode pipes turn them into "\\r\\n" ("/bin/bash^M: bad interpreter")."""
    script = "#!/bin/bash\necho æøå\nexit 0\n"
    echo = [
        sys.executable,
        "-c",
        "import sys; sys.stdout.write(repr(sys.stdin.buffer.read()))",
    ]
    assert LocalRunner()(echo, input=script).stdout == repr(script.encode("utf-8"))
    # Output with Windows line endings is normalized, so parsing does not depend on the platform.
    crlf = [
        sys.executable,
        "-c",
        "import sys; sys.stdout.buffer.write(b'a\\r\\nb\\r\\n')",
    ]
    assert LocalRunner()(crlf).stdout == "a\nb\n"


def test_config_paths_are_stripped() -> None:
    """A blank typed around a path in the configuration must not end up in every job path."""
    config = ClusterConfig.from_dict(
        {
            "scheduler": "lsf",
            "hostname": "cluster",
            "queues": [{"name": "q", "cores_per_node": 4}],
            "work_dir": " /reservoir/runs ",
            "flow_binary": " /apps/flow ",
            "path_map": [{"local": " H:", "remote": " /reservoir "}],
        },
        "test",
    )
    assert config.work_dir == "/reservoir/runs" and config.flow_binary == "/apps/flow"
    cluster = Cluster(config)
    assert cluster._default_output_dir(
        PurePosixPath("/reservoir/a/CASE.DATA")
    ).startswith("/reservoir/runs/CASE_job_")
    assert (
        cluster.to_remote("H:\\a\\CASE.DATA", "deck file") == "/reservoir/a/CASE.DATA"
    )
    assert cluster.to_local("/reservoir/runs/x") == "H:\\runs\\x"
