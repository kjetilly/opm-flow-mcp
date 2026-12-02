"""Deck validation with opmi (opm-common), which parses a deck without simulating it."""

from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ..runners import CommandError, LocalRunner
from ..settings import opmi_binary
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
RE_OPMI_TIME = re.compile(r"^\s+(deck|state|schedule|summary)\.+:\s+([\d.eE+-]+) seconds")
# Progress chatter from the parser / schedule builder that is not a diagnostic.
RE_OPMI_NOISE = re.compile(
    r"^\s*(\d+\s+Reading \S+|Initializing report step|Complete report step|Processing grid|"
    r"Total number of active cells|Time:|(deck|state|schedule|summary)\.+:)"
)


def check_opmi() -> Path:
    opmi = opmi_binary()
    if not opmi.is_file() or not os.access(opmi, os.X_OK):
        raise ToolError(f"opmi executable not found or not executable: {opmi} (set OPM_OPMI_BINARY)")
    return opmi


class DeckValidator:
    """Runs opmi on a deck through a runner and turns its output into a structured verdict."""

    def __init__(self, runner: LocalRunner | None = None) -> None:
        self._run = runner or LocalRunner()

    def __call__(self, deck_path: str, timeout: float = 600) -> dict[str, Any]:
        opmi = check_opmi()
        deck = resolve_deck(deck_path)
        cmd = [str(opmi), str(deck)]
        logger.info("opmi: running %s", " ".join(cmd))
        started = time.monotonic()
        try:
            # A non-zero return code is the normal outcome for an invalid deck, not a failure.
            proc = self._run(cmd, timeout=timeout, check=False, what="validate the deck with opmi")
        except CommandError as exc:
            logger.warning("opmi: %s", exc.explanation)
            raise ToolError(str(exc)) from exc
        logger.info("opmi: exited rc=%d after %.2f s", proc.returncode, time.monotonic() - started)
        if proc.stderr.strip():
            logger.debug("opmi stderr: %s", proc.stderr.strip())
        return self.verdict(deck, cmd, proc.returncode, proc.stdout, proc.stderr)

    @staticmethod
    def verdict(deck: Path, cmd: list[str], returncode: int, stdout: str, stderr: str) -> dict[str, Any]:
        # opmi prints its stage markers on one line, interleaved with OpmLog output.
        stages = [name for marker, name in OPMI_STAGES if marker in stdout]
        last_stage = stages[-1] if stages else None

        errors: list[str] = []
        m = re.search(r"Opm input error thrown:\s*(.*)", stderr, re.S)
        if m:
            errors.append(m.group(1).strip())
        elif returncode != 0:
            # Non-input exceptions (e.g. std::exception) abort opmi; report whatever it printed.
            errors.append(stderr.strip() or f"opmi exited with return code {returncode}")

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
