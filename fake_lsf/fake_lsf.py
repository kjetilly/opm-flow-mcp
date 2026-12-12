"""A dummy LSF for testing opm-flow-mcp's LSF submitter without a cluster.

Provides `bsub`, `bjobs`, `bqueues` and `bkill` (the small scripts next to this file) that behave
like IBM Spectrum LSF 10.1 as far as the submitter uses them:

    bsub -q Q -n N -R ... -J NAME -o LOG [-W MIN] < script
        prints "Job <id> is submitted to queue <Q>." and runs the script with bash in the
        background; unknown queues are rejected the way LSF does it.
    bjobs [-a] -json -o "field ..." [-J NAME] [id ...]
        {"COMMAND":"bjobs","JOBS":n,"RECORDS":[{"JOBID":"1","STAT":"RUN",...}]}, with
        {"JOBID":"9","ERROR":"Job <9> is not found"} and return code 255 for unknown ids.
    bqueues -json -o "field ..."
        {"COMMAND":"bqueues","QUEUES":n,"RECORDS":[...]}
    bkill id ...
        "Job <id> is being terminated" for each pending or running job, which ends as EXIT with
        TERM_OWNER, and its processes are stopped; "Job <id>: Job has already finished" or
        "Job <id>: No matching job found" (and return code 255) for the others.

Without -json, bjobs and bqueues print a human-readable table, as the real ones do.

Environment:
    FAKE_LSF_DIR           state directory (default: <tmp>/fake_lsf)
    FAKE_LSF_QUEUES        "name:max_slots,..." (default "normal:8,short:2")
    FAKE_LSF_PEND_SECONDS  how long a job stays PEND before it runs (default 0)
    FAKE_LSF_BSUB_MESSAGE  printed by bsub instead of "Job <id> is submitted ..." (to test the
                           fallback for unexpected bsub output)
"""

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STATE = Path(
    os.environ.get("FAKE_LSF_DIR", os.path.join(tempfile.gettempdir(), "fake_lsf"))
)


def queues() -> dict[str, int]:
    spec = os.environ.get("FAKE_LSF_QUEUES", "normal:8,short:2")
    return {
        name: int(slots)
        for name, slots in (item.split(":") for item in spec.split(","))
    }


def job_file(job_id: str) -> Path:
    return STATE / f"job_{job_id}.json"


def write_job(job: dict) -> None:
    tmp = job_file(job["JOBID"]).with_suffix(".tmp")
    tmp.write_text(json.dumps(job))
    tmp.replace(job_file(job["JOBID"]))


def read_job(job_id: str) -> dict:
    return json.loads(job_file(job_id).read_text())


@contextlib.contextmanager
def locked():
    """Serializes the state changes of a job between its runner and bkill."""
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def read_jobs() -> list[dict]:
    jobs = [json.loads(p.read_text()) for p in STATE.glob("job_*.json")]
    return sorted(jobs, key=lambda j: int(j["JOBID"]))


def next_id() -> str:
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "counter", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        value = int(fh.read().strip() or "1000") + 1
        fh.seek(0)
        fh.truncate()
        fh.write(str(value))
    return str(value)


def stamp() -> str:
    return time.strftime("%b %d %H:%M")


def take(args: list[str], flag: str) -> str | None:
    """Remove `flag VALUE` from args and return VALUE."""
    if flag in args:
        i = args.index(flag)
        if i + 1 >= len(args):
            sys.exit(f"{flag}: option requires an argument")
        value = args[i + 1]
        del args[i : i + 2]
        return value
    return None


def take_flag(args: list[str], flag: str) -> bool:
    if flag in args:
        args.remove(flag)
        return True
    return False


def bsub(args: list[str]) -> int:
    default_queue = "-q" not in args
    queue = take(args, "-q") or "normal"
    slots = int(take(args, "-n") or 1)
    take(args, "-R")
    take(args, "-W")
    name = take(args, "-J") or "job"
    log = take(args, "-o")
    if args:
        print(f"bsub: unsupported arguments {args}", file=sys.stderr)
        return 255
    script = sys.stdin.read()
    known = queues()
    if queue not in known:
        print(f"{queue}: No such queue. Job not submitted.", file=sys.stderr)
        return 255
    if slots > known[queue]:
        print("Too many processors requested. Job not submitted.", file=sys.stderr)
        return 255
    if not script.strip():
        print("Empty job. Job not submitted.", file=sys.stderr)
        return 255
    job_id = next_id()
    (STATE / f"job_{job_id}.sh").write_text(script)
    write_job(
        {
            "JOBID": job_id,
            "STAT": "PEND",
            "QUEUE": queue,
            "JOB_NAME": name,
            "SLOTS": str(slots),
            "EXIT_CODE": "",
            "EXIT_REASON": "",
            "PEND_REASON": "New job is waiting for scheduling;",
            "EXEC_HOST": "",
            "SUBMIT_TIME": stamp(),
            "START_TIME": "",
            "FINISH_TIME": "",
            "_log": log,
        }
    )
    subprocess.Popen(
        [sys.executable, __file__, "_run", job_id],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    if os.environ.get(
        "FAKE_LSF_BSUB_MESSAGE"
    ):  # e.g. a site wrapper that words it differently
        print(os.environ["FAKE_LSF_BSUB_MESSAGE"])
    else:
        print(
            f"Job <{job_id}> is submitted to {'default ' if default_queue else ''}queue <{queue}>."
        )
    return 0


def run_job(job_id: str) -> int:
    """Runs in a session of its own, so bkill can stop it and the job with one killpg."""
    with locked():
        job = read_job(job_id)
        job["_pid"] = os.getpid()
        write_job(job)
    time.sleep(float(os.environ.get("FAKE_LSF_PEND_SECONDS", "0")))
    host = os.uname().nodename
    with locked():
        job = read_job(job_id)
        if job["STAT"] != "PEND":  # killed while pending
            return 0
        job.update(
            STAT="RUN",
            PEND_REASON="",
            EXEC_HOST=f"{job['SLOTS']}*{host}",
            START_TIME=stamp(),
        )
        write_job(job)
    with open(job["_log"] or os.devnull, "wb") as log:
        rc = subprocess.call(
            ["bash", str(STATE / f"job_{job_id}.sh")],
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
    with locked():
        job = read_job(job_id)
        if job["STAT"] != "RUN":  # killed
            return 0
        job.update(FINISH_TIME=stamp())
        if rc == 0:
            job.update(STAT="DONE")
        else:
            job.update(
                STAT="EXIT",
                EXIT_CODE=str(rc),
                EXIT_REASON=f"TERM_UNKNOWN: job exited with exit code {rc}",
            )
        write_job(job)
    return 0


def bkill(args: list[str]) -> int:
    if not args or any(a.startswith("-") for a in args):
        print(f"bkill: unsupported arguments {args}", file=sys.stderr)
        return 255
    rc = 0
    for job_id in args:
        with locked():
            if not job_file(job_id).is_file():
                print(f"Job <{job_id}>: No matching job found", file=sys.stderr)
                rc = 255
                continue
            job = read_job(job_id)
            if job["STAT"] not in ("PEND", "RUN"):
                print(f"Job <{job_id}>: Job has already finished", file=sys.stderr)
                rc = 255
                continue
            job.update(
                STAT="EXIT",
                EXIT_CODE="130",
                EXIT_REASON="TERM_OWNER: job killed by owner",
                PEND_REASON="",
                FINISH_TIME=stamp(),
            )
            write_job(job)
            if job.get("_pid"):
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(job["_pid"], signal.SIGTERM)
        print(f"Job <{job_id}> is being terminated")
    return rc


def table(records: list[dict], fields: list[str]) -> None:
    print(" ".join(f"{f:<12}" for f in fields))
    for rec in records:
        print(" ".join(f"{str(rec.get(f, '-')) or '-':<12}" for f in fields))


def bjobs(args: list[str]) -> int:
    as_json = take_flag(args, "-json")
    take_flag(args, "-a")
    fields = [
        f.upper() for f in (take(args, "-o") or "jobid stat queue job_name").split()
    ]
    name = take(args, "-J")
    unsupported = [a for a in args if a.startswith("-")]
    if unsupported:
        print(f"bjobs: illegal option -- {unsupported[0].lstrip('-')}", file=sys.stderr)
        return 255
    jobs = read_jobs()
    records: list[dict] = []
    rc = 0
    if args:  # explicit job ids
        by_id = {j["JOBID"]: j for j in jobs}
        for job_id in args:
            if job_id in by_id:
                records.append({f: by_id[job_id].get(f, "") for f in fields})
            else:
                records.append(
                    {"JOBID": job_id, "ERROR": f"Job <{job_id}> is not found"}
                )
                rc = 255
    else:
        selected = [j for j in jobs if name is None or j["JOB_NAME"] == name]
        if name is not None and not selected:
            print(f"Job <{name}> is not found", file=sys.stderr)
            rc = 255
        records = [{f: j.get(f, "") for f in fields} for j in selected]
    if as_json:
        print(
            json.dumps(
                {"COMMAND": "bjobs", "JOBS": len(records), "RECORDS": records}, indent=2
            )
        )
    else:
        table(records, fields)
    return rc


def bqueues(args: list[str]) -> int:
    as_json = take_flag(args, "-json")
    fields = [
        f.upper()
        for f in (
            take(args, "-o") or "queue_name priority status max njobs pend run"
        ).split()
    ]
    if args:
        print(f"bqueues: unsupported arguments {args}", file=sys.stderr)
        return 255
    jobs = read_jobs() if STATE.is_dir() else []
    records = []
    for priority, (name, slots) in enumerate(queues().items()):
        mine = [j for j in jobs if j["QUEUE"] == name]
        pend = sum(1 for j in mine if j["STAT"] == "PEND")
        run = sum(1 for j in mine if j["STAT"] == "RUN")
        rec = {
            "QUEUE_NAME": name,
            "PRIORITY": str(30 + priority),
            "STATUS": "Open:Active",
            "MAX": str(slots),
            "NJOBS": str(pend + run),
            "PEND": str(pend),
            "RUN": str(run),
        }
        records.append({f: rec.get(f, "") for f in fields})
    if as_json:
        print(
            json.dumps(
                {"COMMAND": "bqueues", "QUEUES": len(records), "RECORDS": records},
                indent=2,
            )
        )
    else:
        table(records, fields)
    return 0


def main() -> int:
    command, args = sys.argv[1], sys.argv[2:]
    if command == "_run":
        return run_job(args[0])
    return {"bsub": bsub, "bjobs": bjobs, "bqueues": bqueues, "bkill": bkill}[command](
        args
    )


if __name__ == "__main__":
    sys.exit(main())
