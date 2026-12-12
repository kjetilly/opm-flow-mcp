from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timezone
from typing import Any

TERMINAL = ("completed", "failed", "cancelled")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Task:
    """One tools/call running in the background, in the wire vocabulary of the tasks extension."""

    def __init__(self, tool: str, ttl_ms: int, poll_ms: int) -> None:
        self.id = (
            uuid.uuid4().hex + uuid.uuid4().hex
        )  # unguessable, as the spec requires
        self.tool = tool
        self.status = "working"
        self.status_message: str | None = f"{tool} is running"
        self.created_at = self.updated_at = _now()
        self.created = time.monotonic()
        self.ttl_ms = ttl_ms
        self.poll_ms = poll_ms
        self.result: dict[str, Any] | None = None
        self.error: dict[str, Any] | None = None
        self.runner: asyncio.Task[None] | None = None

    def set(self, status: str, message: str | None) -> None:
        self.status, self.status_message, self.updated_at = status, message, _now()

    def wire(self, detailed: bool) -> dict[str, Any]:
        out: dict[str, Any] = {
            "taskId": self.id,
            "status": self.status,
            "createdAt": self.created_at,
            "lastUpdatedAt": self.updated_at,
            "ttlMs": self.ttl_ms,
            "pollIntervalMs": self.poll_ms,
        }
        if self.status_message:
            out["statusMessage"] = self.status_message
        if detailed and self.status == "completed" and self.result is not None:
            out["result"] = self.result
        if detailed and self.status == "failed" and self.error is not None:
            out["error"] = self.error
        return out
