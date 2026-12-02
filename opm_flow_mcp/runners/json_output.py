from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from typing import Any

from .command_error import CommandError


def parse_json(result: subprocess.CompletedProcess[str], what: str) -> Any:
    """Decode the stdout of a finished command as JSON; the full output is kept in the error."""
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        name = result.args[0] if result.args else "the command"
        if result.returncode != 0:
            reason = f"{name!r} exited with return code {result.returncode} and printed no valid JSON."
        else:
            reason = f"{name!r} succeeded but its output is not valid JSON ({exc})."
        raise CommandError.from_result(f"Could not {what}: {reason}", result) from exc


def run_json(runner: Callable[..., subprocess.CompletedProcess[str]], cmd: list[str], *, what: str,
             check: bool = True, **kwargs: Any) -> Any:
    """Run a command that prints a JSON document and return the decoded document."""
    return parse_json(runner(cmd, what=what, check=check, **kwargs), what)
