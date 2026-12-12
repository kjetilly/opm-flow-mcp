from __future__ import annotations

import shlex
import subprocess
from typing import Any


class CommandError(Exception):
    """A command could not be run, failed, timed out or returned unusable output.

    `explanation` says what went wrong in plain language; the other fields are the raw
    evidence (command line, return code, full stdout and stderr).
    """

    def __init__(
        self,
        explanation: str,
        *,
        command: list[str] | None = None,
        returncode: int | None = None,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        self.explanation = explanation
        self.command = [str(c) for c in (command or [])]
        self.returncode = returncode
        self.stdout = stdout or ""
        self.stderr = stderr or ""
        super().__init__(self.render())

    @classmethod
    def from_result(
        cls, explanation: str, result: subprocess.CompletedProcess[str]
    ) -> CommandError:
        return cls(
            explanation,
            command=list(result.args),
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
        )

    def with_explanation(self, explanation: str) -> CommandError:
        """The same failure with a different (usually extended) explanation."""
        return CommandError(
            explanation,
            command=self.command,
            returncode=self.returncode,
            stdout=self.stdout,
            stderr=self.stderr,
        )

    def render(self) -> str:
        parts = [self.explanation]
        if self.command:
            parts.append("command: " + shlex.join(self.command))
        if self.returncode is not None:
            parts.append(f"return code: {self.returncode}")
        parts.append("--- stderr ---\n" + (self.stderr.rstrip() or "<empty>"))
        parts.append("--- stdout ---\n" + (self.stdout.rstrip() or "<empty>"))
        return "\n".join(parts)

    def details(self) -> dict[str, Any]:
        return {
            "explanation": self.explanation,
            "command": self.command,
            "return_code": self.returncode,
            "stderr": self.stderr,
            "stdout": self.stdout,
        }
