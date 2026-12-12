from __future__ import annotations

import logging
import shlex
import subprocess
import sys

from .command_error import CommandError

logger = logging.getLogger("opm_flow_mcp.runners")


def _text(value: object) -> str:
    """Captured output as text, with Windows line endings turned into "\\n"."""
    if value is None:
        return ""
    text = value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
    return text.replace("\r\n", "\n")


class LocalRunner:
    """Runs a command on this machine with `subprocess.run` and captures its output.

    `what` describes the purpose of the command for error messages ("submit the job with
    sbatch"). With check=True (the default) a non-zero return code raises CommandError.
    """

    where = "on this machine"
    python = sys.executable  # a Python 3 interpreter on the machine the commands run on

    def __init__(self, default_timeout: float = 60.0) -> None:
        self.default_timeout = default_timeout

    def __call__(
        self,
        cmd: list[str],
        *,
        input: str | None = None,
        timeout: float | None = None,
        check: bool = True,
        what: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [str(c) for c in cmd]
        what = what or f"run {cmd[0]}"
        timeout = self.default_timeout if timeout is None else timeout
        logger.debug("run: %s", shlex.join(cmd))
        try:
            # Bytes, not text mode: in text mode Python on Windows writes every "\n" of `input` as
            # "\r\n", and a job script that arrives on the cluster as "#!/bin/bash\r" cannot run.
            raw = subprocess.run(
                cmd,
                input=None if input is None else input.encode("utf-8"),
                stdin=subprocess.DEVNULL if input is None else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
            )
            result = subprocess.CompletedProcess(
                raw.args, raw.returncode, _text(raw.stdout), _text(raw.stderr)
            )
        except FileNotFoundError as exc:
            raise CommandError(
                f"Could not {what}: the executable {cmd[0]!r} was not found on this machine. "
                f"Check that it is installed and on PATH. System error: {exc}",
                command=cmd,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise CommandError(
                f"Could not {what}: the command did not finish within {timeout:g} s and was killed. "
                "The host may be unreachable or overloaded; the limit is command_timeout_seconds in the "
                "cluster configuration.",
                command=cmd,
                stdout=_text(exc.stdout),
                stderr=_text(exc.stderr),
            ) from exc
        except OSError as exc:
            raise CommandError(
                f"Could not {what}: starting {cmd[0]!r} failed with a system error: {exc}",
                command=cmd,
            ) from exc
        if check and result.returncode != 0:
            raise CommandError.from_result(
                f"Could not {what}: {cmd[0]!r} exited with return code {result.returncode}.",
                result,
            )
        return result
