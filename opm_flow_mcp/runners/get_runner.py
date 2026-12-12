from __future__ import annotations

from typing import Any

from .local_runner import LocalRunner
from .ssh_runner import SshRunner


def get_runner(
    hostname: str | None = None,
    *,
    timeout: float = 60.0,
    python: str | None = None,
    **ssh_settings: Any,
) -> LocalRunner | SshRunner:
    """The runner for commands on `hostname`, or on this machine when hostname is None.

    ssh_settings (username, ssh_command, ssh_options, ssh_config, shell_init, login_shell) are
    passed to SshRunner.
    """
    local = LocalRunner(default_timeout=timeout)
    if hostname is None:
        if python:
            local.python = python
        return local
    return SshRunner(
        local,
        hostname,
        python=python or "python3",
        **{k: v for k, v in ssh_settings.items() if v is not None},
    )
