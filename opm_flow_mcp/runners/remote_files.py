from __future__ import annotations

import logging
import os
import re
import stat as stat_module
import subprocess
from collections.abc import Callable
from typing import Any

from .command_error import CommandError
from .json_output import return_code_hint

logger = logging.getLogger("opm_flow_mcp.runners")

# Printed before the real output, so that a banner from the remote login files is told apart from
# what the commands print.
MARKER = "__opm_flow_mcp_begin__"

# The start of every shell line run on the execution host: plain POSIX sh, one line, no '!' and no
# single quotes (the remote login shell may be csh). `lsl` is `ls -l` with numeric owners, symlinks
# followed and modification times in seconds since the epoch, for GNU and for BSD ls.
PRELUDE = (
    "export LC_ALL=C; unset CLICOLOR_FORCE; "
    "lsl() { if ls --version >/dev/null 2>&1; "
    'then ls -lnL --time-style=+%s --quoting-style=literal --color=never "$@"; '
    'else ls -lnL -D %s "$@"; fi; }; '
    f"echo {MARKER}; "
)

# A line of `lsl`: mode, links, owner, group, size, modification time, name. A file ls cannot stat
# (a symlink to nothing) shows '?' instead of numbers in GNU ls and does not match.
LS_LINE = re.compile(
    r"^(?P<mode>[-a-zA-Z?][-rwxsStTlL?]{9}\S*)\s+(?P<links>\d+)\s+(?P<owner>\S+)\s+"
    r"(?P<group>\S+)\s+(?P<size>\d+)\s+(?P<mtime>-?\d+)\s(?P<name>.*)$"
)

# What ls, tail and mkdir say (with LC_ALL=C), as the Python exception for the same failure.
_ERROR_TYPES = (
    ("No such file or directory", "FileNotFoundError"),
    ("Permission denied", "PermissionError"),
    ("Not a directory", "NotADirectoryError"),
    ("Is a directory", "IsADirectoryError"),
    ("File exists", "FileExistsError"),
)


def parse_ls_line(line: str) -> dict[str, Any] | None:
    """One line of `ls -lnL` with the time in epoch seconds, or None for any other line."""
    m = LS_LINE.match(line)
    if m is None:
        return None
    mode, name = m["mode"], m["name"]
    if mode[0] == "l" and " -> " in name:
        name = name.split(" -> ", 1)[0]
    return {
        "name": name,
        "size_bytes": int(m["size"]),
        "modified": float(m["mtime"]),
        "is_dir": mode[0] == "d",
        "is_file": mode[0] == "-",
    }


def parse_ls_listing(text: str) -> list[dict[str, Any]]:
    """The entries of `ls -alnL <dir>` output, "." and ".." included; other lines are skipped."""
    return [e for e in map(parse_ls_line, text.splitlines()) if e is not None]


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
    """File access on the machine a runner runs on.

    No Python runs on the execution host. When the runner runs on this machine (`local`), every
    operation is done here with `os`. Otherwise mkdir, stat and tail are `mkdir -p`, `ls -ld` and
    `tail -c` run through the runner, and their output is parsed. A directory listing is done
    here when `to_local` maps the directory to a path on this machine (path_map) and that
    directory exists, and is the parsed output of `ls -al` on the execution host otherwise.
    """

    def __init__(
        self,
        runner: Callable[..., subprocess.CompletedProcess[str]],
        *,
        local: bool | None = None,
        to_local: Callable[[str], str | None] | None = None,
    ) -> None:
        self._run = runner
        if local is None:
            local = getattr(runner, "hostname", None) is None
        self.local = local
        self._to_local = to_local
        self.where: str = getattr(runner, "where", "on the execution host")

    # -- the operations --

    def mkdir(self, path: str) -> None:
        if self.local:
            try:
                os.makedirs(path, exist_ok=True)
            except OSError as exc:
                raise self._local_error("mkdir", path, exc) from exc
            return
        result, _ = self._shell("mkdir", path, 'mkdir -p -- "$1"')
        if result.returncode != 0:
            raise self._remote_error("mkdir", path, result)

    def stat(self, path: str) -> dict[str, Any]:
        """{"exists", "is_file", "is_dir"}; with "error" when the path could not be looked at for
        another reason than that it does not exist."""
        if self.local:
            return {
                "path": path,
                "exists": os.path.exists(path),
                "is_file": os.path.isfile(path),
                "is_dir": os.path.isdir(path),
            }
        result, out = self._shell("stat", path, 'lsl -d -- "$1"')
        entries = parse_ls_listing(out)
        if result.returncode == 0 and entries:
            e = entries[0]
            return {
                "path": path,
                "exists": True,
                "is_file": e["is_file"],
                "is_dir": e["is_dir"],
            }
        answer: dict[str, Any] = {
            "path": path,
            "exists": False,
            "is_file": False,
            "is_dir": False,
        }
        error = self._remote_error("stat", path, result)
        if error.error_type != "FileNotFoundError":
            answer["error"] = f"{error.error_type}: {error.error}"
        return answer

    def list(self, path: str) -> list[dict[str, Any]]:
        """The entries of a directory, sorted by name: name, size_bytes, modified (epoch seconds),
        is_dir. Entries that cannot be looked at (symlinks to nothing) are left out."""
        local = path if self.local else self._mapped(path)
        if local is not None:
            if self.local or os.path.isdir(local):
                return self._list_here(path, local)
            logger.info(
                "%s is mapped to %s, which is not a directory here: listing it %s instead",
                path,
                local,
                self.where,
            )
        result, out = self._shell("list", path, 'lsl -a -- "$1"')
        entries = parse_ls_listing(out)
        if not any(e["name"] == "." for e in entries):
            if result.returncode == 0 and entries:
                raise RemoteFileError(
                    "list", path, "NotADirectoryError", "Not a directory", self.where
                )
            raise self._remote_error("list", path, result)
        # ls exits with 1 for entries it could not stat; the directory itself was listed.
        return sorted(
            (
                {k: e[k] for k in ("name", "size_bytes", "modified", "is_dir")}
                for e in entries
                if e["name"] not in (".", "..")
            ),
            key=lambda e: e["name"],
        )

    def tail(self, path: str, max_bytes: int = 8192) -> dict[str, Any]:
        """The last `max_bytes` of a file: {"size_bytes": total size, "text": ...}."""
        if self.local:
            try:
                size = os.path.getsize(path)
                with open(path, "rb") as fh:
                    fh.seek(max(0, size - int(max_bytes)))
                    data = fh.read()
            except OSError as exc:
                raise self._local_error("tail", path, exc) from exc
            return {
                "path": path,
                "size_bytes": size,
                "text": data.decode("utf-8", "replace"),
            }
        result, out = self._shell(
            "tail",
            path,
            'lsl -d -- "$1" && tail -c "$2" -- "$1"',
            str(int(max_bytes)),
        )
        first, _, text = out.partition("\n")
        entry = parse_ls_line(first)
        if result.returncode != 0 or entry is None:
            raise self._remote_error("tail", path, result)
        if entry["is_dir"]:  # BSD tail reads a directory without complaint
            raise RemoteFileError(
                "tail", path, "IsADirectoryError", "Is a directory", self.where
            )
        return {"path": path, "size_bytes": entry["size_bytes"], "text": text}

    # -- helpers --

    def _mapped(self, path: str) -> str | None:
        return self._to_local(path) if self._to_local else None

    def _list_here(self, path: str, local: str) -> list[dict[str, Any]]:
        try:
            with os.scandir(local) as it:
                items = list(it)
        except OSError as exc:
            where = (
                self.where if self.local else f"on this machine, as {local} (path_map)"
            )
            raise RemoteFileError(
                "list", path, type(exc).__name__, str(exc), where
            ) from exc
        files = []
        for item in items:
            try:
                st = item.stat()  # follows symlinks, like ls -L
            except OSError:
                continue
            files.append(
                {
                    "name": item.name,
                    "size_bytes": st.st_size,
                    "modified": st.st_mtime,
                    "is_dir": stat_module.S_ISDIR(st.st_mode),
                }
            )
        return sorted(files, key=lambda e: e["name"])

    def _shell(
        self, op: str, path: str, script: str, *args: str
    ) -> tuple[subprocess.CompletedProcess[str], str]:
        """Run `script` (after PRELUDE) with sh on the execution host, with $1 = path.

        Returns the result and what the script printed after the marker. Raises CommandError when
        the script did not run at all (ssh failed, no sh)."""
        cmd = ["sh", "-c", PRELUDE + script, "sh", path, *args]
        what = f"access {path!r} ({op})"
        result = self._run(cmd, check=False, what=what)
        start = result.stdout.find(MARKER + "\n")
        if start < 0 or result.returncode == 255:
            raise CommandError.from_result(
                f"Could not {what}: the shell command did not run "
                f"(return code {result.returncode}, {self.where})."
                + return_code_hint(self._run, result),
                result,
            )
        return result, result.stdout[start + len(MARKER) + 1 :]

    def _remote_error(
        self, op: str, path: str, result: subprocess.CompletedProcess[str]
    ) -> RemoteFileError:
        """The failure that ls, tail or mkdir reported on stderr."""
        lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
        for line in reversed(lines):
            for text, error_type in _ERROR_TYPES:
                if text in line:
                    return RemoteFileError(op, path, error_type, line, self.where)
        message = (
            lines[-1]
            if lines
            else f"return code {result.returncode} and no error message"
        )
        return RemoteFileError(op, path, "OSError", message, self.where)

    def _local_error(self, op: str, path: str, exc: OSError) -> RemoteFileError:
        return RemoteFileError(op, path, type(exc).__name__, str(exc), self.where)
