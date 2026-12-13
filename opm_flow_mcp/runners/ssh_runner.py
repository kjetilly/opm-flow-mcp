from __future__ import annotations

import getpass
import io
import logging
import os
import shlex
import socket
import subprocess
import threading
from pathlib import Path
from typing import Any

from .command_error import CommandError

logger = logging.getLogger("opm_flow_mcp.runners")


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
    name that is blank or holds invisible characters is skipped, so the ssh destination is
    never "@host".
    """
    for lookup in (getpass.getuser, os.getlogin):
        try:
            name = (lookup() or "").strip()
        except (OSError, KeyError, ImportError):
            continue
        if name and name.isprintable():
            return name
    return None


# ssh command line options that have a line in an ssh configuration file, and that line's key.
_OPTION_KEYS = {"-p": "Port", "-i": "IdentityFile", "-l": "User", "-J": "ProxyJump"}
# ssh command line flags, as configuration lines; the ones without a line change nothing here.
_OPTION_FLAGS = {
    "-A": "ForwardAgent yes",
    "-a": "ForwardAgent no",
    "-q": None,
    "-T": None,
    "-x": None,
    "-n": None,
}


def ssh_option_lines(options: list[str]) -> list[str]:
    """`ssh_options`, written as on the ssh command line, as ssh configuration lines.

    `-o Key=Value` (also `-oKey=Value` and `-o "Key Value"`) becomes `Key Value`; `-p`, `-i`,
    `-l` and `-J` become Port, IdentityFile, User and ProxyJump; `-A` and `-a` become
    ForwardAgent. Raises ValueError for anything else: there is no ssh command line any more,
    so an option that cannot be written as a configuration line would be silently lost.
    """
    lines: list[str] = []
    words = iter(options)
    for word in words:
        flag, attached = word[:2], word[2:]
        if word in _OPTION_FLAGS:
            if _OPTION_FLAGS[word]:
                lines.append(_OPTION_FLAGS[word])
            continue
        if flag != "-o" and flag not in _OPTION_KEYS:
            raise ValueError(
                f"the ssh option {word!r} is not supported: connections are made with the Python "
                "package fabric, not with the ssh program. Supported are -o Key=Value, "
                f"{', '.join(_OPTION_KEYS)}, {', '.join(_OPTION_FLAGS)}; put anything else in the "
                "ssh configuration file ('ssh_config')"
            )
        value = attached or next(words, "")
        if flag != "-o":
            if not value.strip():
                raise ValueError(f"the ssh option {flag!r} needs a value")
            lines.append(f"{_OPTION_KEYS[flag]} {value.strip()}")
            continue
        key, _, setting = value.strip().replace("=", " ", 1).partition(" ")
        if not key or not setting.strip() or "\n" in value or "\r" in value:
            raise ValueError(
                f"the ssh option '-o' needs one 'Key=Value' after it, got {value!r}"
            )
        lines.append(f"{key} {setting.strip()}")
    return lines


# invoke decodes the output of a command in pieces of 1000 bytes, which breaks a character
# whose bytes fall in two pieces. It is therefore told that the text is Latin-1, in which every
# byte is a character, and the UTF-8 is encoded and decoded here.
_BYTES = "latin-1"


def _text(output: str) -> str:
    """Output that invoke decoded as Latin-1, as the UTF-8 text it is, with "\n" line ends."""
    return output.encode(_BYTES).decode("utf-8", "replace").replace("\r\n", "\n")


class _WholeText(io.StringIO):
    """The standard input of a remote command. invoke reads its input one character at a time
    and sleeps between the reads, which takes half a minute for a job script; this stream hands
    over the whole text in the first read."""

    def read(self, size: int | None = -1) -> str:
        return super().read()


def _append_host_key_policy(known_hosts: Path) -> Any:
    """A paramiko policy for a host that is not in known_hosts: accept its key and append it to
    `known_hosts` (StrictHostKeyChecking accept-new or no). paramiko's own AutoAddPolicy
    rewrites the whole file and drops what it does not understand; this adds one line."""
    import paramiko

    class AppendHostKey(paramiko.MissingHostKeyPolicy):
        def missing_host_key(self, client: Any, hostname: str, key: Any) -> None:
            logger.warning(
                "ssh: adding the %s host key of %s to %s",
                key.get_name(),
                hostname,
                known_hosts,
            )
            try:
                known_hosts.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with known_hosts.open("a", encoding="utf-8") as fh:
                    fh.write(f"{hostname} {key.get_name()} {key.get_base64()}\n")
            except OSError as exc:
                logger.warning("ssh: could not write %s: %s", known_hosts, exc)

    return AppendHostKey()


class SshRunner:
    """Runs every command on `hostname`, over an ssh connection made with the Python package
    fabric (paramiko underneath); the ssh program is not used. A command is sent as
    `bash -lc '<command>'`.

    The connection is opened for the first command and kept for the next ones; it is opened
    again when it was lost. Several threads can run commands at the same time.

    With a `username` the login is `<username>@<hostname>`, and that user name takes precedence
    over a `User` line in the ssh configuration. A hostname that already has a user
    (`someone@host`) is used as it is.

    The command runs in a bash *login* shell (`login_shell`, on by default), because the shell
    that sshd starts for a command is not a login shell and on many clusters does not have the
    scheduler (bsub, bqueues, sbatch, ...) or the module system on its PATH; the user's login
    shell may also be csh. Set login_shell to False to pass the command to the remote shell as
    it is. `shell_init` is a shell line run before each command (e.g. "module load lsf").

    `ssh_config` is an ssh configuration file. It is read instead of ~/.ssh/config and
    /etc/ssh/ssh_config, as with `ssh -F <file>`. `ssh_options` are options as on the ssh
    command line (see ssh_option_lines); they take precedence over the configuration files.
    Of an ssh configuration, fabric uses HostName, User, Port, IdentityFile, ProxyJump,
    ProxyCommand, ConnectTimeout and ForwardAgent, and this class StrictHostKeyChecking and
    UserKnownHostsFile; other keys, `Include` among them, are read and have no effect.

    Nobody can type a password, and none is asked for: the login needs a key (an ssh agent, a
    key named with IdentityFile, or a default key file without a passphrase).

    The host key is checked as ssh does in batch mode: it must be in ~/.ssh/known_hosts (or
    /etc/ssh/ssh_known_hosts), else the connection is refused. fabric by itself accepts any
    host; that is switched off here. With `StrictHostKeyChecking accept-new` (or `no`) the key
    of an unknown host is accepted and appended to known_hosts; a key that differs from the
    known one is always refused.
    """

    DEFAULT_OPTIONS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=15")
    KEEPALIVE_SECONDS = 30

    def __init__(
        self,
        hostname: str,
        *,
        username: str | None = None,
        ssh_options: list[str] | None = None,
        ssh_config: str | None = None,
        shell_init: str | None = None,
        login_shell: bool = True,
        default_timeout: float = 60.0,
    ) -> None:
        self.hostname = hostname
        self.username = None if "@" in hostname else username
        self.ssh_options = list(
            self.DEFAULT_OPTIONS if ssh_options is None else ssh_options
        )
        self.option_lines = ssh_option_lines(self.ssh_options)
        self.ssh_config = ssh_config
        self.shell_init = shell_init
        self.login_shell = login_shell
        self.default_timeout = default_timeout
        self.where = f"through ssh on host {self.target!r}"
        self._lock = threading.Lock()
        self._connection: Any = None
        self._in_use: dict[int, int] = {}  # id(connection) -> commands running on it

    @property
    def target(self) -> str:
        """The ssh destination: `<username>@<hostname>`, or the hostname alone without a user name."""
        return f"{self.username}@{self.hostname}" if self.username else self.hostname

    # -- the command --

    def remote_command(self, cmd: list[str]) -> str:
        """The command line that the shell on the host is given for `cmd`."""
        if not self.login_shell:
            script = shlex.join(str(c) for c in cmd)
            if self.shell_init:
                script = f"{self.shell_init}\n{script}"
            return script
        script = " ".join(bash_quote(str(c)) for c in cmd)
        if self.shell_init:
            init = self.shell_init
            if "\n" in init or "\r" in init or "!" in init:
                init = f"eval {bash_quote(init)}"
            script = f"{init}; {script}"
        return f"bash -lc {shlex.quote(script)}"

    def wrap(self, cmd: list[str]) -> list[str]:
        """The ssh command line that does the same as running `cmd` here. Nothing runs it: it
        is the command shown in error messages, to be tried by hand in a terminal."""
        config = ["-F", self.ssh_config] if self.ssh_config else []
        return ["ssh", *config, *self.ssh_options, self.target, self.remote_command(cmd)]

    # -- the connection --

    def load_ssh_config(self) -> Any:
        """The ssh configuration as a paramiko SSHConfig: `ssh_options` first (the first value
        of a key wins), then `ssh_config`, or without it ~/.ssh/config and /etc/ssh/ssh_config."""
        import paramiko

        config = paramiko.SSHConfig()
        if self.option_lines:
            config.parse(io.StringIO("Host *\n" + "\n".join(self.option_lines) + "\n"))
        paths = (
            [Path(self.ssh_config)]
            if self.ssh_config
            else [Path.home() / ".ssh" / "config", Path("/etc/ssh/ssh_config")]
        )
        for path in paths:
            if self.ssh_config or path.is_file():
                with path.open(encoding="utf-8") as fh:
                    config.parse(fh)
        return config

    def connection(self) -> Any:
        """A new, not yet opened fabric Connection to the host, with host key checking set up."""
        import fabric

        config = fabric.Config(ssh_config=self.load_ssh_config())
        connection = fabric.Connection(self.hostname, user=self.username, config=config)
        hop = connection
        while isinstance(hop, fabric.Connection):  # the ProxyJump hosts are checked as well
            self._check_host_key(hop)
            hop = hop.gateway
        return connection

    @staticmethod
    def _check_host_key(connection: Any) -> None:
        """Replace fabric's policy (accept every host) with ssh's: known_hosts decides."""
        import paramiko

        settings = connection.ssh_config
        home = Path.home() / ".ssh"
        named = settings.get("userknownhostsfile")
        user_files = (
            [Path(name).expanduser() for name in shlex.split(named)]
            if named
            else [home / "known_hosts", home / "known_hosts2"]
        )
        client = connection.client
        for path in (*user_files, Path("/etc/ssh/ssh_known_hosts")):
            try:
                client.load_system_host_keys(str(path))
            except OSError:
                pass  # no such file
        strict = settings.get("stricthostkeychecking", "ask").lower()
        if strict in ("no", "off", "accept-new"):
            client.set_missing_host_key_policy(_append_host_key_policy(user_files[0]))
        else:
            client.set_missing_host_key_policy(paramiko.RejectPolicy())

    def _acquire(self, what: str, shown: list[str]) -> Any:
        """The open connection, counted as in use by one more command. Connects if needed."""
        with self._lock:
            connection = self._connection
            try:
                if connection is None or not connection.is_connected:
                    self._connection = None
                    connection = self.connection()
                    connection.open()
                    connection.transport.set_keepalive(self.KEEPALIVE_SECONDS)
                    self._connection = connection
            except Exception as exc:  # noqa: BLE001 - every failure to connect is reported
                raise CommandError(
                    f"Could not {what}: {self._explain(exc)}",
                    command=shown,
                    stderr=f"{type(exc).__name__}: {exc}",
                ) from exc
            self._in_use[id(connection)] = self._in_use.get(id(connection), 0) + 1
            return connection

    def _release(self, connection: Any, *, retire: bool = False) -> None:
        """One command on `connection` is over. With `retire` the next command gets a new
        connection; a retired connection is closed when its last command is over."""
        with self._lock:
            if retire and self._connection is connection:
                self._connection = None
            left = self._in_use.get(id(connection), 1) - 1
            if left > 0:
                self._in_use[id(connection)] = left
                return
            self._in_use.pop(id(connection), None)
            if self._connection is not connection:
                try:
                    connection.close()
                except Exception:  # noqa: BLE001 - it is given up anyway
                    logger.debug("closing the ssh connection failed", exc_info=True)

    def close(self) -> None:
        """Close the connection; the next command opens a new one."""
        with self._lock:
            connection, self._connection = self._connection, None
            if connection is not None and not self._in_use.get(id(connection)):
                connection.close()

    def _explain(self, exc: BaseException) -> str:
        """Why no connection to the host could be made."""
        import paramiko

        config = (
            f" The ssh configuration file is {self.ssh_config} (used instead of ~/.ssh/config)."
            if self.ssh_config
            else ""
        )
        start = f"the ssh connection to {self.target!r} failed"
        if isinstance(exc, paramiko.BadHostKeyException):
            reason = (
                "the host key does not match the one in known_hosts. Either the host was "
                "reinstalled or something answers in its place; if the new key is right, remove "
                f"the old one with 'ssh-keygen -R {exc.hostname}' and log in once with ssh"
            )
        elif isinstance(exc, paramiko.AuthenticationException):
            reason = (
                "the login was refused (wrong user name, or key-based login is not set up). "
                "Nobody can type a password or the passphrase of a key here: use an ssh agent, "
                "or a key without a passphrase that the host accepts"
            )
        elif isinstance(exc, paramiko.SSHException) and "known_hosts" in str(exc):
            reason = (
                "the host is not in known_hosts, so its key cannot be checked. Log in once "
                f"with 'ssh {self.target}' in a terminal and accept the key, or add "
                '"-o", "StrictHostKeyChecking=accept-new" to ssh_options'
            )
        elif isinstance(exc, paramiko.ConfigParseError):
            reason = "the ssh configuration could not be used"
        elif isinstance(exc, socket.gaierror):
            reason = "the host name is unknown"
        elif isinstance(exc, (TimeoutError, OSError, EOFError)):
            reason = "the host cannot be reached"
        else:
            reason = "see the error below"
        return f"{start}: {reason}.{config} Error: {type(exc).__name__}: {exc}"

    def hint(self, returncode: int) -> str:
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
        input: str | None = None,
        timeout: float | None = None,
        check: bool = True,
        what: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        from invoke.exceptions import CommandTimedOut

        cmd = [str(c) for c in cmd]
        what = f"{what or f'run {cmd[0]}'} on {self.hostname}"
        timeout = self.default_timeout if timeout is None else timeout
        shown = self.wrap(cmd)
        logger.debug("run: %s", shlex.join(shown))
        connection = self._acquire(what, shown)
        retire = True
        try:
            # hide: fabric would copy the output to sys.stdout, and in_stream=False: it would
            # read sys.stdin. Both belong to the MCP client when the server runs over stdio.
            done = connection.run(
                shown[-1],
                hide=True,
                warn=True,
                pty=False,
                echo=False,
                in_stream=(
                    False
                    if input is None
                    else _WholeText(input.encode("utf-8").decode(_BYTES))
                ),
                timeout=timeout,
                encoding=_BYTES,
            )
            retire = False
        except CommandTimedOut as exc:
            # The connection may be the reason (a link that died silently): not used again.
            raise CommandError(
                f"Could not {what}: the command did not finish within {timeout:g} s and was stopped "
                f"({self.where}). The host may be unreachable or overloaded; the limit is "
                "command_timeout_seconds in the cluster configuration.",
                command=shown,
                stdout=_text(exc.result.stdout),
                stderr=_text(exc.result.stderr),
            ) from exc
        except Exception as exc:  # noqa: BLE001 - paramiko, socket and invoke thread errors
            raise CommandError(
                f"Could not {what}: the ssh connection to {self.target!r} was lost while the command "
                f"ran, so it is not known whether it finished. Error: {type(exc).__name__}: {exc}",
                command=shown,
                stderr=f"{type(exc).__name__}: {exc}",
            ) from exc
        finally:
            self._release(connection, retire=retire)
        result = subprocess.CompletedProcess(
            shown,
            done.exited,
            _text(done.stdout),
            _text(done.stderr),
        )
        if check and result.returncode != 0:
            raise CommandError.from_result(
                f"Could not {what}: the remote command {cmd[0]!r} exited with return code "
                f"{result.returncode} ({self.where})." + self.hint(result.returncode),
                result,
            )
        return result
