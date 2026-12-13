"""How commands are executed.

A *runner* is a callable with (a subset of) the signature of `subprocess.run`:

    result = runner(["squeue", "--me"], input=None, timeout=60, check=True, what="query jobs")

`LocalRunner` executes the command on this machine with `subprocess.run`. `SshRunner` runs it
on a host as `bash -lc <command>` (a bash login shell), over an ssh connection that it makes
with the Python package fabric and keeps open. Everything else in the server (submitters, file
access on the cluster, `flow --help-all`) is handed a runner and never calls subprocess or
fabric itself, so it works unchanged locally and through ssh, and can be
tested with a stand-in runner.

Failures are raised as `CommandError`: an explanation plus the command, return code and the
complete stdout and stderr.
"""

from .command_error import CommandError
from .get_runner import get_runner
from .json_output import run_json
from .local_runner import LocalRunner
from .remote_files import RemoteFileError, RemoteFiles
from .ssh_runner import SshRunner

__all__ = [
    "CommandError",
    "LocalRunner",
    "RemoteFileError",
    "RemoteFiles",
    "SshRunner",
    "get_runner",
    "run_json",
]
