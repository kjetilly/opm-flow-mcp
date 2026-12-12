from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from typing import Any

from .command_error import CommandError


def return_code_hint(runner: Any, result: subprocess.CompletedProcess[str]) -> str:
    """What an ssh runner knows about a return code such as 127 (command not found) or 255."""
    explain = getattr(runner, "hint", None)
    return explain(result.returncode) if explain and result.returncode else ""


def parse_json(
    result: subprocess.CompletedProcess[str], what: str, hint: str = ""
) -> Any:
    """Decode the stdout of a finished command as JSON; the full output is kept in the error."""
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        # A login shell may print a banner before the command's output: retry from the first
        # line that starts a JSON document.
        lines = result.stdout.splitlines(keepends=True)
        for i, line in enumerate(lines):
            if i and line.lstrip()[:1] in ("{", "["):
                try:
                    return json.loads("".join(lines[i:]))
                except json.JSONDecodeError:
                    break
        name = result.args[0] if result.args else "the command"
        if result.returncode != 0:
            reason = f"{name!r} exited with return code {result.returncode} and printed no valid JSON."
        else:
            reason = f"{name!r} succeeded but its output is not valid JSON ({exc})."
        raise CommandError.from_result(
            f"Could not {what}: {reason}{hint}", result
        ) from exc


def run_json(
    runner: Callable[..., subprocess.CompletedProcess[str]],
    cmd: list[str],
    *,
    what: str,
    check: bool = True,
    **kwargs: Any,
) -> Any:
    """Run a command that prints a JSON document and return the decoded document."""
    result = runner(cmd, what=what, check=check, **kwargs)
    return parse_json(result, what, return_code_hint(runner, result))
