"""What the tools of the server and of its extensions (ext/) share: the parameter types that
say which run is meant, and invoke(), which runs a blocking tool implementation in a worker
thread and logs the call."""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Annotated, Any

import anyio.to_thread
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from ..clusters import ConfigError, JobError
from ..runners import CommandError, RemoteFileError

logger = logging.getLogger("opm_flow_mcp")


def _summarize(value: Any, limit: int = 2000) -> str:
    """Compact JSON for log lines, truncated so huge payloads don't flood the log."""
    if isinstance(value, dict):
        value = {
            k: v for k, v in value.items() if not k.startswith("_")
        }  # e.g. raw PNG bytes
    try:
        text = json.dumps(value, default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        text = repr(value)
    return (
        text
        if len(text) <= limit
        else text[:limit] + f"... <{len(text) - limit} more chars>"
    )


RunLocator = Annotated[str | None, Field(description="Run id returned by run_deck.")]
DbgPath = Annotated[
    str | None, Field(description="Path to a .DBG file (alternative to run_id).")
]
DeckLocator = Annotated[
    str | None,
    Field(
        description="Path to the .DATA deck (alternative to run_id). Look for files with "
        "the deck's base name in output_dir or, if omitted, next to the deck."
    ),
]
OutputDirLocator = Annotated[
    str | None,
    Field(description="Output directory used for the run (used with deck_path)."),
]
ExtraArgs = Annotated[
    list[str] | None,
    Field(
        description='Flow options starting with "--", e.g. ["--threads-per-process=2"]. '
        "Set output_dir separately."
    ),
]


def drop_none(**kwargs: Any) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if v is not None}


def _outcome(result: dict[str, Any]) -> str:
    """Short, tool-specific summary of a result for the log line."""
    keys = (
        "valid",
        "failed_stage",
        "run_id",
        "job_id",
        "ensemble_id",
        "found",
        "state",
        "progress_percent",
        "complete",
        "return_code",
        "cancel_requested",
        "num_cancel_requested",
        "num_points",
        "num_cells",
        "image_file",
        "output_file",
    )
    parts = [f"{k}={result[k]}" for k in keys if k in result and result[k] is not None]
    if isinstance(result.get("status"), dict):
        parts.append(f"status.state={result['status'].get('state')}")
    return " ".join(parts) or "ok"


_call_counter = 0
_call_lock = threading.Lock()


async def invoke(tool: str, impl: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Run a blocking tool implementation in a worker thread, logging call, outcome and timing."""
    global _call_counter
    with _call_lock:
        _call_counter += 1
        call_id = _call_counter
    logger.info("call #%d %s args=%s", call_id, tool, _summarize(args))
    started = time.monotonic()
    try:
        result = await anyio.to_thread.run_sync(impl, args)
    except ToolError as exc:
        logger.warning(
            "call #%d %s failed after %.3f s: %s",
            call_id,
            tool,
            time.monotonic() - started,
            exc,
        )
        raise
    except (CommandError, RemoteFileError, ConfigError, JobError) as exc:
        # Expected failures of the cluster layer: pass the explanation and the complete
        # command output on to the client instead of a generic "internal error".
        logger.warning(
            "call #%d %s failed after %.3f s: %s",
            call_id,
            tool,
            time.monotonic() - started,
            exc,
        )
        raise ToolError(f"{type(exc).__name__}: {exc}") from exc
    except Exception:
        logger.exception(
            "call #%d %s crashed after %.3f s",
            call_id,
            tool,
            time.monotonic() - started,
        )
        raise
    logger.info(
        "call #%d %s ok after %.3f s: %s",
        call_id,
        tool,
        time.monotonic() - started,
        _outcome(result),
    )
    logger.debug("call #%d %s result=%s", call_id, tool, _summarize(result))
    return result
