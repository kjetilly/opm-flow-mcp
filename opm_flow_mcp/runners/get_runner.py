from __future__ import annotations

from typing import Any

from .local_runner import LocalRunner
from .ssh_runner import SshRunner


def get_runner(
    hostname: str | None = None,
    *,
    timeout: float = 60.0,
    **ssh_settings: Any,
) -> LocalRunner | SshRunner:
    """The runner for commands on `hostname`, or on this machine when hostname is None.

    ssh_settings (username, ssh_options, ssh_config, shell_init, login_shell) are passed to
    SshRunner, which connects with fabric.
    """
    if hostname is None:
        return LocalRunner(default_timeout=timeout)
    return SshRunner(
        hostname,
        default_timeout=timeout,
        **{k: v for k, v in ssh_settings.items() if v is not None},
    )
