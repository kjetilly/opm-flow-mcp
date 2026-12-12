from __future__ import annotations

import re
import shlex
import subprocess
from collections.abc import Callable
from typing import Any

from ..runners import CommandError

# "    --name=TYPE   description. Default: value"  or  "    -h,--help   description"
RE_OPTION = re.compile(r"^\s+(?:(-\w),)?(--[A-Za-z0-9][\w-]*)(?:=(\S+))?\s+(.*)$")
RE_DEFAULT = re.compile(r"\s*Default: (.*)$")


class FlowOptions:
    """The command line options a flow executable supports, from `flow --help-all`.

    The command goes through a runner, so the same class asks the flow on this machine or the
    one on the cluster. flow has no machine-readable option list; this is the one place where
    help text is parsed.
    """

    def __init__(
        self,
        runner: Callable[..., subprocess.CompletedProcess[str]],
        flow_binary: str,
        setup_commands: list[str] | None = None,
    ) -> None:
        self._run = runner
        self.flow_binary = flow_binary
        self.setup_commands = list(setup_commands or [])

    def __call__(self, pattern: str | None = None) -> dict[str, Any]:
        """All options, or those whose name or description contains `pattern` (case-insensitive)."""
        cmd = [self.flow_binary, "--help-all"]
        if self.setup_commands:  # e.g. "module load ..." before flow is on PATH
            cmd = ["bash", "-c", "\n".join([*self.setup_commands, shlex.join(cmd)])]
        what = f"list the options of {self.flow_binary} (--help-all)"
        result = self._run(cmd, what=what)
        options = self.parse(result.stdout)
        if not options:
            raise CommandError.from_result(
                f"Could not {what}: the command ran, but its output has no option lines of the form "
                "'--name=TYPE description'.",
                result,
            )
        out: dict[str, Any] = {
            "flow_binary": self.flow_binary,
            "command": list(result.args),
            "num_options_total": len(options),
        }
        if pattern:
            needle = pattern.lower()
            options = [
                o
                for o in options
                if needle in o["option"].lower() or needle in o["description"].lower()
            ]
            out["pattern"] = pattern
        out["num_options"] = len(options)
        out["options"] = options
        return out

    @staticmethod
    def parse(text: str) -> list[dict[str, Any]]:
        options: list[dict[str, Any]] = []
        for line in text.splitlines():
            m = RE_OPTION.match(line)
            if m:
                description = m.group(4).strip()
                option: dict[str, Any] = {"option": m.group(2), "type": m.group(3)}
                d = RE_DEFAULT.search(description)
                if d:
                    option["default"] = d.group(1).strip().strip('"')
                    description = description[: d.start()].strip()
                if m.group(1):
                    option["short"] = m.group(1)
                option["description"] = description
                options.append(option)
            elif options and line.startswith(" " * 8) and line.strip():
                options[-1]["description"] += " " + line.strip()  # wrapped description
        return options
