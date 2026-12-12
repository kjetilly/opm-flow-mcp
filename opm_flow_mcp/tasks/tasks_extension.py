from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from typing import Any

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.extension import Extension, MethodBinding
from mcp.shared.exceptions import MCPError
from mcp_types import CallToolRequestParams, RequestParams
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel

from .task import TERMINAL, Task

logger = logging.getLogger("opm_flow_mcp.tasks")

IDENTIFIER = "io.modelcontextprotocol/tasks"
CLIENT_CAPABILITIES_META_KEY = "io.modelcontextprotocol/clientCapabilities"
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class TaskIdParams(RequestParams):
    task_id: str


def wants_wait(arguments: dict[str, Any]) -> bool:
    """A call is worth a task when it asks to wait (timeout_seconds > 0)."""
    try:
        return float(arguments.get("timeout_seconds") or 0) > 0
    except (TypeError, ValueError):
        return False


class TasksExtension(Extension):
    identifier = IDENTIFIER

    def __init__(
        self,
        task_tools: set[str],
        wants_task: Callable[[dict[str, Any]], bool] = wants_wait,
        ttl_ms: int = 6 * 3600 * 1000,
        poll_interval_ms: int = 5000,
    ) -> None:
        self.task_tools = set(task_tools)
        self.wants_task = wants_task
        self.ttl_ms = ttl_ms
        self.poll_interval_ms = poll_interval_ms
        self.tasks: dict[str, Task] = {}

    # -- negotiation --

    @staticmethod
    def client_supports(ctx: ServerRequestContext[Any, Any]) -> bool:
        if ctx.protocol_version not in MODERN_PROTOCOL_VERSIONS:
            return False
        declared: Any = None
        capabilities = getattr(ctx.session, "client_capabilities", None)
        if capabilities is not None:
            declared = getattr(capabilities, "extensions", None)
        if not declared and ctx.meta:
            # Per-request declaration (the 2026 wire has no initialize handshake).
            per_request = ctx.meta.get(CLIENT_CAPABILITIES_META_KEY)  # type: ignore[union-attr]
            if isinstance(per_request, dict):
                declared = per_request.get("extensions")
        return bool(declared) and IDENTIFIER in declared

    # -- tools/call --

    async def intercept_tool_call(
        self,
        params: CallToolRequestParams,
        ctx: ServerRequestContext[Any, Any],
        call_next: CallNext,
    ) -> HandlerResult:
        if (
            params.name not in self.task_tools
            or not self.wants_task(params.arguments or {})
            or not self.client_supports(ctx)
        ):
            return await call_next(ctx)
        self._purge()
        task = Task(params.name, self.ttl_ms, self.poll_interval_ms)
        self.tasks[task.id] = task
        # Registered before the response goes out, so tasks/get can never miss it.
        task.runner = asyncio.ensure_future(self._run(task, ctx, call_next))
        logger.info("task %s created for %s", task.id[:12], params.name)
        return {"resultType": "task", **task.wire(detailed=False)}

    async def _run(
        self, task: Task, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> None:
        try:
            result = await call_next(ctx)
        except asyncio.CancelledError:
            task.set(
                "cancelled",
                "Cancelled by the client. Only the waiting stopped: the job itself "
                "keeps going; cancel_job cancels it.",
            )
            raise
        except MCPError as exc:
            task.error = exc.error.model_dump(
                by_alias=True, mode="json", exclude_none=True
            )
            task.set("failed", exc.error.message)
        except (
            Exception
        ) as exc:  # must end up in the task: there is no caller to raise to
            logger.exception("task %s crashed", task.id[:12])
            task.error = {
                "code": INTERNAL_ERROR,
                "message": f"{type(exc).__name__}: {exc}",
            }
            task.set("failed", f"{type(exc).__name__}: {exc}")
        else:
            if isinstance(result, BaseModel):
                task.result = result.model_dump(
                    by_alias=True, mode="json", exclude_none=True
                )
            else:
                task.result = dict(result or {})
            # A tool error (isError: true) is still a completed task, per the extension.
            task.set("completed", None)
        logger.info("task %s %s", task.id[:12], task.status)

    # -- tasks/get, tasks/cancel --

    def _purge(self) -> None:
        now = time.monotonic()
        for task_id in [
            t.id
            for t in self.tasks.values()
            if t.status in TERMINAL and (now - t.created) * 1000 > t.ttl_ms
        ]:
            del self.tasks[task_id]

    def _find(self, task_id: str) -> Task:
        task = self.tasks.get(task_id)
        if task is None:
            raise MCPError(
                code=INVALID_PARAMS, message="Failed to retrieve task: Task not found"
            )
        return task

    async def _get(
        self, ctx: ServerRequestContext[Any, Any], params: TaskIdParams
    ) -> HandlerResult:
        return {
            "resultType": "complete",
            **self._find(params.task_id).wire(detailed=True),
        }

    async def _cancel(
        self, ctx: ServerRequestContext[Any, Any], params: TaskIdParams
    ) -> HandlerResult:
        task = self._find(params.task_id)
        if task.runner is not None and not task.runner.done():
            task.runner.cancel()
        return {"resultType": "complete"}

    def methods(self) -> Sequence[MethodBinding]:
        versions = frozenset(MODERN_PROTOCOL_VERSIONS)
        return (
            MethodBinding("tasks/get", TaskIdParams, self._get, versions),
            MethodBinding("tasks/cancel", TaskIdParams, self._cancel, versions),
        )
