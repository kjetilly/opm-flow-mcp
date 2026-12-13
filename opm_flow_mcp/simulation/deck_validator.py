"""Deck validation with opmi (opm-common), which parses a deck without simulating it; without
opmi, with a dry run of flow."""

from __future__ import annotations

import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .. import settings
from ..runners import CommandError, LocalRunner
from ..settings import flow_binary, opmi_binary
from .deck import resolve_deck

logger = logging.getLogger("opm_flow_mcp")

OPMI_STAGES = [
    ("Loading deck:", "parse_deck"),
    ("parse complete - creating EclipseState", "eclipse_state"),
    ("creating Schedule", "schedule"),
    ("creating SummaryConfig", "summary_config"),
    ("complete.", "complete"),
]
# Strip stage markers, which share lines with log output (e.g. "Loading deck: X .....     0 Reading RUNSPEC").
RE_OPMI_MARKERS = re.compile(
    r"Loading deck: .*? \.+ |parse complete - creating EclipseState \.+ |creating Schedule \.+ |"
    r"creating SummaryConfig \.+ |complete\.$"
)
RE_OPMI_TIME = re.compile(
    r"^\s+(deck|state|schedule|summary)\.+:\s+([\d.eE+-]+) seconds"
)
# Progress chatter from the parser / schedule builder that is not a diagnostic.
RE_OPMI_NOISE = re.compile(
    r"^\s*(\d+\s+Reading \S+|Initializing report step|Complete report step|Processing grid|"
    r"Total number of active cells|Time:|(deck|state|schedule|summary)\.+:)"
)


# Used when opmi is not installed: flow reads the deck and sets up the simulation without
# running it, and without writing a log or result files.
FLOW_DRY_RUN_ARGS = [
    "--enable-dry-run=true",
    "--output-mode=none",
    "--enable-ecl-output=false",
]
RE_FLOW_ERROR = re.compile(
    r"^\s*(Error|Fatal error|Program threw an exception|terminate called)\b",
    re.IGNORECASE,
)
RE_FLOW_WARNING = re.compile(r"^\s*Warning\b", re.IGNORECASE)


def is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def check_opmi() -> Path:
    opmi = opmi_binary()
    if not is_executable(opmi):
        raise ToolError(
            f"opmi executable not found or not executable: {opmi} (set OPM_OPMI_BINARY)"
        )
    return opmi


class DeckValidator:
    """Runs opmi on a deck through a runner and turns its output into a structured verdict.
    When opmi is not installed, the deck is validated with a dry run of flow instead."""

    def __init__(self, runner: LocalRunner | None = None) -> None:
        self._run = runner or LocalRunner()

    def __call__(self, deck_path: str, timeout: float = 600) -> dict[str, Any]:
        opmi = opmi_binary()
        if is_executable(opmi):
            return self.with_opmi(opmi, deck_path, timeout)
        flow = flow_binary()
        if not is_executable(flow):
            raise ToolError(
                f"Cannot validate the deck: neither opmi ({opmi}; set OPM_OPMI_BINARY) nor flow ({flow}; set "
                "OPM_FLOW_BINARY or local.flow_binary in the configuration file) was found on this machine."
            )
        try:
            local_enabled = settings.config().local.enabled
        except Exception:  # noqa: BLE001 - a broken configuration is reported by the tools that need it
            local_enabled = True
        if not local_enabled:
            raise ToolError(
                f"Cannot validate the deck: opmi was not found ({opmi}; set OPM_OPMI_BINARY), and the "
                "fallback, a dry run of flow on this machine, is not allowed because local runs are disabled "
                "in the configuration (local.enabled is false)."
            )
        return self.with_flow(flow, opmi, deck_path, timeout)

    def run(self, cmd: list[str], timeout: float, tool: str) -> Any:
        logger.info("%s: running %s", tool, " ".join(cmd))
        started = time.monotonic()
        try:
            # A non-zero return code is the normal outcome for an invalid deck, not a failure.
            proc = self._run(
                cmd, timeout=timeout, check=False, what=f"validate the deck with {tool}"
            )
        except CommandError as exc:
            logger.warning("%s: %s", tool, exc.explanation)
            raise ToolError(str(exc)) from exc
        logger.info(
            "%s: exited rc=%d after %.2f s",
            tool,
            proc.returncode,
            time.monotonic() - started,
        )
        if proc.stderr.strip():
            logger.debug("%s stderr: %s", tool, proc.stderr.strip())
        return proc

    def with_opmi(self, opmi: Path, deck_path: str, timeout: float) -> dict[str, Any]:
        deck = resolve_deck(deck_path)
        cmd = [str(opmi), str(deck)]
        proc = self.run(cmd, timeout, "opmi")
        return self.verdict(deck, cmd, proc.returncode, proc.stdout, proc.stderr)

    def with_flow(
        self, flow: Path, opmi: Path, deck_path: str, timeout: float
    ) -> dict[str, Any]:
        deck = resolve_deck(deck_path)
        # flow creates its output directory even when it writes nothing: keep that away from the deck.
        with tempfile.TemporaryDirectory(prefix="opm_flow_mcp_validate_") as scratch:
            cmd = [str(flow), *FLOW_DRY_RUN_ARGS, f"--output-dir={scratch}", str(deck)]
            proc = self.run(cmd, timeout, "flow dry run")
        result = self.flow_verdict(deck, cmd, proc.returncode, proc.stdout, proc.stderr)
        result["note"] = (
            f"opmi was not found ({opmi}), so the deck was validated with a dry run of flow "
            "(the deck is read and the simulation is set up, but no time step is taken)."
        )
        return result

    @staticmethod
    def flow_verdict(
        deck: Path, cmd: list[str], returncode: int, stdout: str, stderr: str
    ) -> dict[str, Any]:
        """flow has no stage markers: the deck is valid if the dry run exits with 0. Error
        messages are the paragraphs that start with "Error"; if flow failed without one, all it
        printed is reported."""
        errors: list[str] = []
        warnings: list[str] = []
        current: list[str] | None = None
        for line in (stderr + "\n" + stdout).splitlines():
            if RE_FLOW_ERROR.match(line):
                current = [line.strip()]
                errors.append(current[0])
            elif (
                current is not None and line.strip() and not RE_FLOW_WARNING.match(line)
            ):
                current.append(
                    line.strip()
                )  # continuation lines (file, line number, reason)
                errors[-1] = "\n".join(current)
            else:
                current = None
                if RE_FLOW_WARNING.match(line):
                    warnings.append(line.strip())
        errors = list(
            dict.fromkeys(errors)
        )  # flow may print the same error on both streams
        if returncode != 0 and not errors:
            printed = "\n".join(
                part.strip() for part in (stderr, stdout) if part.strip()
            )
            errors.append(
                printed[-4000:]
                or f"flow exited with return code {returncode} and printed nothing"
            )
        valid = returncode == 0
        return {
            "valid": valid,
            "validator": "flow dry run",
            "deck": str(deck),
            "return_code": returncode,
            "errors": errors if not valid else [],
            "log_messages": warnings + (errors if valid else []),
            "stages_completed": ["flow_dry_run"] if valid else [],
            "failed_stage": None if valid else "flow_dry_run",
            "timings_s": {},
            "command": cmd,
        }

    @staticmethod
    def verdict(
        deck: Path, cmd: list[str], returncode: int, stdout: str, stderr: str
    ) -> dict[str, Any]:
        # opmi prints its stage markers on one line, interleaved with OpmLog output.
        stages = [name for marker, name in OPMI_STAGES if marker in stdout]
        last_stage = stages[-1] if stages else None

        errors: list[str] = []
        m = re.search(r"Opm input error thrown:\s*(.*)", stderr, re.DOTALL)
        if m:
            errors.append(m.group(1).strip())
        elif returncode != 0:
            # Non-input exceptions (e.g. std::exception) abort opmi; report whatever it printed.
            errors.append(
                stderr.strip() or f"opmi exited with return code {returncode}"
            )

        timings: dict[str, float] = {}
        messages: list[str] = []
        for line in stdout.splitlines():
            t = RE_OPMI_TIME.match(line)
            if t:
                timings[t.group(1)] = float(t.group(2))
                continue
            line = RE_OPMI_MARKERS.sub("", line)
            if line.strip() and not RE_OPMI_NOISE.match(line):
                messages.append(line.strip())

        valid = returncode == 0 and last_stage == "complete"
        result: dict[str, Any] = {
            "valid": valid,
            "validator": "opmi",
            "deck": str(deck),
            "return_code": returncode,
            "errors": errors,
            "log_messages": messages,
            "stages_completed": stages if valid else stages[:-1],
            "failed_stage": None if valid else last_stage,
            "timings_s": timings,
            "command": cmd,
        }
        return result
