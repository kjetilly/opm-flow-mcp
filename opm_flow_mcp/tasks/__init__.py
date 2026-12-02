"""Optional MCP tasks support (extension `io.modelcontextprotocol/tasks`, SEP-2663).

A long `tools/call` can be answered with a task handle instead of the result; the client then
polls `tasks/get` until the task is finished and reads the tool result from there. This is
used for waiting job_status calls (timeout_seconds > 0), which can take as long as the
simulation.

A task is only created when all of this holds, otherwise the call behaves exactly as before:

  * the tool is one of `task_tools`,
  * the call would actually wait (`wants_task(arguments)`),
  * the connection uses a protocol revision that has the extension (2026-07-28 or later),
  * the client declared the extension in its capabilities.

The 2025-11-25 revision had an earlier, experimental form of tasks in the core protocol
(a `task` field on the request). The MCP SDK used here does not serve that form, so clients
that only speak it simply get the ordinary blocking call.
"""

from .task import Task
from .tasks_extension import TasksExtension

__all__ = ["Task", "TasksExtension"]
