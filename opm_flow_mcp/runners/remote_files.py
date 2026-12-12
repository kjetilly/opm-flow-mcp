from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from typing import Any

from .command_error import CommandError
from .json_output import run_json

# Runs where the runner runs, as `python -c HELPER <op> <json-args>`, and prints one JSON
# object. Free of single quotes and of anything newer than Python 3.6.
HELPER = r"""
import json, os, sys
def main():
    op = sys.argv[1]
    a = json.loads(sys.argv[2])
    p = a["path"]
    if op == "mkdir":
        os.makedirs(p, exist_ok=True)
        return {"path": p}
    if op == "stat":
        return {"path": p, "exists": os.path.exists(p), "is_file": os.path.isfile(p), "is_dir": os.path.isdir(p)}
    if op == "list":
        files = []
        for name in sorted(os.listdir(p)):
            full = os.path.join(p, name)
            st = os.stat(full)
            files.append({"name": name, "size_bytes": st.st_size, "modified": st.st_mtime,
                          "is_dir": os.path.isdir(full)})
        return {"path": p, "files": files}
    if op == "tail":
        size = os.path.getsize(p)
        with open(p, "rb") as fh:
            fh.seek(max(0, size - int(a.get("max_bytes", 8192))))
            data = fh.read()
        return {"path": p, "size_bytes": size, "text": data.decode("utf-8", "replace")}
    raise ValueError("unknown operation " + op)
try:
    out = main()
    out["ok"] = True
except Exception as exc:
    out = {"ok": False, "error_type": type(exc).__name__, "error": str(exc)}
print(json.dumps(out))
"""


class RemoteFileError(Exception):
    """A file operation failed in an ordinary way (missing file, no permission)."""

    def __init__(
        self, op: str, path: str, error_type: str, error: str, where: str
    ) -> None:
        self.op, self.path, self.error_type, self.error = op, path, error_type, error
        super().__init__(
            f"File operation {op!r} on {path!r} failed ({where}): {error_type}: {error}"
        )


class RemoteFiles:
    """File access on the machine a runner runs on, answered in JSON.

    A small Python helper is executed through the runner, so no `ls` or `find` output is ever
    parsed and the same code serves local and ssh targets.
    """

    def __init__(self, runner: Callable[..., subprocess.CompletedProcess[str]]) -> None:
        self._run = runner
        self.python: str = getattr(runner, "python", "python3")
        self.where: str = getattr(runner, "where", "on the execution host")

    def _call(self, op: str, path: str, **args: Any) -> dict[str, Any]:
        cmd = [self.python, "-c", HELPER, op, json.dumps({"path": path, **args})]
        what = f"access {path!r} ({op})"
        try:
            data = run_json(self._run, cmd, what=what)
        except CommandError as exc:
            if exc.returncode in (126, 127):
                raise exc.with_explanation(
                    exc.explanation
                    + " File access on the execution host needs a Python 3 interpreter; "
                    f'{self.python!r} could not be run. Set "python" in the cluster configuration.'
                ) from exc
            raise
        if not isinstance(data, dict) or "ok" not in data:
            raise CommandError(
                f"Could not {what}: the file helper returned an unexpected answer.",
                command=cmd,
                stdout=json.dumps(data),
            )
        if not data["ok"]:
            raise RemoteFileError(
                op,
                path,
                str(data.get("error_type")),
                str(data.get("error")),
                self.where,
            )
        return data

    def mkdir(self, path: str) -> None:
        self._call("mkdir", path)

    def stat(self, path: str) -> dict[str, Any]:
        return self._call("stat", path)

    def list(self, path: str) -> list[dict[str, Any]]:
        return self._call("list", path)["files"]

    def tail(self, path: str, max_bytes: int = 8192) -> dict[str, Any]:
        """The last `max_bytes` of a file: {"size_bytes": total size, "text": ...}."""
        return self._call("tail", path, max_bytes=max_bytes)
