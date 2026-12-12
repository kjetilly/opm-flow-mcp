"""Checks on the arguments of a run: deck file, output directory, flow executable and options."""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ..settings import flow_binary, work_root


def resolve_deck(deck_path: str) -> Path:
    if not deck_path:
        raise ToolError("deck_path is required")
    deck = Path(deck_path).expanduser()
    if not deck.is_absolute():
        deck = Path.cwd() / deck
    deck = deck.resolve()
    if not deck.is_file():
        raise ToolError(f"Deck file not found: {deck}")
    return deck


def make_output_dir(deck: Path, output_dir: str | None, tag: str) -> Path:
    if output_dir:
        out = Path(output_dir).expanduser().resolve()
    else:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out = work_root() / f"{deck.stem}_{tag}_{stamp}_{uuid.uuid4().hex[:6]}"
    out.mkdir(parents=True, exist_ok=True)
    return out


def check_flow() -> Path:
    flow = flow_binary()
    if not flow.is_file() or not os.access(flow, os.X_OK):
        raise ToolError(
            f"flow executable not found or not executable: {flow} (set OPM_FLOW_BINARY)"
        )
    return flow


def extra_flow_args(args: Any) -> list[str]:
    if args is None:
        return []
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ToolError(
            'extra_args must be a list of strings, e.g. ["--threads-per-process=2"]'
        )
    for a in args:
        if not a.startswith("--"):
            raise ToolError(
                f"extra_args entries must be flow options starting with '--': {a!r}"
            )
        if a.startswith("--output-dir"):
            raise ToolError(
                "Use the output_dir argument instead of --output-dir in extra_args"
            )
    return list(args)
