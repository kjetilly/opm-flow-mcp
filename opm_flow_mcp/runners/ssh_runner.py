from __future__ import annotations

import shlex
import subprocess
from collections.abc import Callable
from typing import Any

from .command_error import CommandError


class SshRunner:
    """Wraps another runner: every command becomes `ssh <hostname> <command>`.

    BatchMode is on by default, so ssh fails at once instead of waiting for a password nobody
    can type; set up key-based login for the host. `shell_init` is a shell line run before
    each command (e.g. "source /etc/profile" when the non-interactive PATH lacks sbatch).
    """

    DEFAULT_OPTIONS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=15")

    def __init__(self, runner: Callable[..., subprocess.CompletedProcess[str]], hostname: str, *,
                 ssh_command: str = "ssh", ssh_options: list[str] | None = None, shell_init: str | None = None,
                 python: str = "python3") -> None:
        self._run = runner
        self.hostname = hostname
        self.ssh_command = ssh_command
        self.ssh_options = list(self.DEFAULT_OPTIONS if ssh_options is None else ssh_options)
        self.shell_init = shell_init
        self.python = python
        self.where = f"through ssh on host {hostname!r}"

    def wrap(self, cmd: list[str]) -> list[str]:
        """The local command line that runs `cmd` on the host."""
        remote = shlex.join(str(c) for c in cmd)
        if self.shell_init:
            remote = f"{self.shell_init}\n{remote}"
        return [self.ssh_command, *self.ssh_options, self.hostname, remote]

    def _hint(self, returncode: int) -> str:
        if returncode == 255:
            return (f" Return code 255 comes from ssh itself: the connection to {self.hostname!r} failed "
                    "(host unreachable, unknown host name, or key-based login not set up; password prompts "
                    "are disabled with BatchMode=yes). See stderr below.")
        if returncode == 127:
            return (f" Return code 127 means the remote shell on {self.hostname!r} did not find the command. "
                    "Non-interactive ssh sessions often have a shorter PATH; give full paths in the "
                    "configuration or set shell_init (e.g. \"source /etc/profile\").")
        return ""

    def __call__(self, cmd: list[str], *, check: bool = True, what: str | None = None,
                 **kwargs: Any) -> subprocess.CompletedProcess[str]:
        what = f"{what or f'run {cmd[0]}'} on {self.hostname}"
        result = self._run(self.wrap(cmd), check=False, what=what, **kwargs)
        if check and result.returncode != 0:
            raise CommandError.from_result(
                f"Could not {what}: the remote command {str(cmd[0])!r} exited with return code "
                f"{result.returncode} ({self.where})." + self._hint(result.returncode), result)
        return result
