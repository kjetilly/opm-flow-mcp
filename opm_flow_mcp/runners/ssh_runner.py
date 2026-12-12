from __future__ import annotations

import getpass
import os
import shlex
import subprocess
from collections.abc import Callable
from typing import Any

from .command_error import CommandError


# Characters that the remote login shell (possibly csh) cannot carry inside quotes, and how bash
# spells them inside $'...'.
_ANSI_C_ESCAPES = {
    "\\": "\\\\",
    "'": "\\'",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    "!": "\\x21",
}


def bash_quote(word: str) -> str:
    """Quote `word` for bash so that the result is one line without '!'.

    Ordinary words are quoted as shlex.quote does. A word with a newline or a '!' is written
    in bash's $'...' form, with the newline as \\n and the '!' as \\x21: the remote login shell
    (possibly csh) parses the line before bash sees it, and csh cannot quote either character.
    The text stays readable, so the command in an error message can be checked by eye.
    """
    if "\n" not in word and "\r" not in word and "!" not in word:
        return shlex.quote(word)
    return "$'" + "".join(_ANSI_C_ESCAPES.get(ch, ch) for ch in word) + "'"


def default_username() -> str | None:
    """This machine's user, the user ssh logs in as with cluster.enforce_ssh_user, or None
    when it cannot be determined.

    getpass.getuser() comes first. It reads the environment variables LOGNAME, USER, LNAME
    and USERNAME, and on Windows nothing else (there is no pwd module to fall back on); an MCP
    client may start the server without any of them. os.getlogin() then asks the operating
    system (GetUserNameW on Windows). Blanks and line ends around a name are removed, and a
    name that is blank is skipped, so the ssh destination is never "@host".
    """
    for lookup in (getpass.getuser, os.getlogin):
        try:
            name = lookup()
        except (OSError, KeyError, ImportError):
            continue
        if name and name.strip():
            return name.strip()
    return None


class SshRunner:
    """Wraps another runner: every command becomes `ssh <hostname> bash -lc '<command>'`.

    With a `username` the destination is `<username>@<hostname>` instead, and the user name on
    the command line takes precedence over a `User` line in the ssh configuration. A hostname that
    already has a user (`someone@host`) is used as it is.

    The command runs in a bash *login* shell (`login_shell`, on by default), because the shell
    that ssh starts for a command is not a login shell and on many clusters does not have the
    scheduler (bsub, bqueues, sbatch, ...) or the module system on its PATH; the user's login
    shell may also be csh. Set login_shell to False to pass the command to the remote shell as
    it is. `shell_init` is a shell line run before each command (e.g. "module load lsf").

    BatchMode is on by default, so ssh fails at once instead of waiting for a password nobody
    can type; set up key-based login for the host.

    `ssh_config` is an ssh configuration file, passed as `ssh -F <file>`. ssh then reads it
    instead of ~/.ssh/config and /etc/ssh/ssh_config.
    """

    DEFAULT_OPTIONS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=15")

    def __init__(
        self,
        runner: Callable[..., subprocess.CompletedProcess[str]],
        hostname: str,
        *,
        username: str | None = None,
        ssh_command: str = "ssh",
        ssh_options: list[str] | None = None,
        ssh_config: str | None = None,
        shell_init: str | None = None,
        login_shell: bool = True,
    ) -> None:
        self._run = runner
        self.hostname = hostname
        self.username = None if "@" in hostname else username
        self.ssh_command = ssh_command
        self.ssh_options = list(
            self.DEFAULT_OPTIONS if ssh_options is None else ssh_options
        )
        self.ssh_config = ssh_config
        self.shell_init = shell_init
        self.login_shell = login_shell
        self.where = f"through ssh on host {self.target!r}"

    @property
    def target(self) -> str:
        """The ssh destination: `<username>@<hostname>`, or the hostname alone without a user name."""
        return f"{self.username}@{self.hostname}" if self.username else self.hostname

    def ssh(self) -> list[str]:
        """ssh and its options, up to the host name."""
        config = ["-F", self.ssh_config] if self.ssh_config else []
        return [self.ssh_command, *config, *self.ssh_options]

    def wrap(self, cmd: list[str]) -> list[str]:
        """The local command line that runs `cmd` on the host."""
        if not self.login_shell:
            script = shlex.join(str(c) for c in cmd)
            if self.shell_init:
                script = f"{self.shell_init}\n{script}"
            return [*self.ssh(), self.target, script]
        script = " ".join(bash_quote(str(c)) for c in cmd)
        if self.shell_init:
            init = self.shell_init
            if "\n" in init or "\r" in init or "!" in init:
                init = f"eval {bash_quote(init)}"
            script = f"{init}; {script}"
        return [*self.ssh(), self.target, f"bash -lc {shlex.quote(script)}"]

    def hint(self, returncode: int) -> str:
        if returncode == 255:
            config = (
                f", or a problem with the ssh configuration file {self.ssh_config} (used instead of "
                "~/.ssh/config)"
                if self.ssh_config
                else ""
            )
            return (
                f" Return code 255 comes from ssh itself: the connection to {self.target!r} failed "
                f"(host unreachable, unknown host name, wrong user name, or key-based login not set "
                f"up{config}; password prompts are disabled with BatchMode=yes). See stderr below."
            )
        if returncode == 127:
            return (
                f" Return code 127 means the remote shell on {self.hostname!r} did not find the command. "
                + (
                    "The command ran in a bash login shell (bash -lc), so it is not on the PATH that "
                    "bash's login files set up (or bash itself is missing on the host); give full paths "
                    'in the configuration or load it with shell_init (e.g. "module load lsf").'
                    if self.login_shell
                    else "Non-interactive ssh sessions often have a shorter PATH; set login_shell to true, "
                    "give full paths in the configuration, or set shell_init."
                )
            )
        return ""

    def __call__(
        self,
        cmd: list[str],
        *,
        check: bool = True,
        what: str | None = None,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        what = f"{what or f'run {cmd[0]}'} on {self.hostname}"
        result = self._run(self.wrap(cmd), check=False, what=what, **kwargs)
        if check and result.returncode != 0:
            raise CommandError.from_result(
                f"Could not {what}: the remote command {str(cmd[0])!r} exited with return code "
                f"{result.returncode} ({self.where})." + self.hint(result.returncode),
                result,
            )
        return result
