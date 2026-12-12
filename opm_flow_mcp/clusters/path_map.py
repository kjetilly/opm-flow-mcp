from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class PathMapping:
    """A directory that is visible under different names here and on the cluster."""

    local: str
    remote: str


def normalize(path: str) -> str:
    return path.replace("\\", "/")


def _strip(prefix: str) -> str:
    return normalize(prefix).rstrip("/") or "/"


def _below(path: str, prefix: str, ignore_case: bool) -> str | None:
    """The part of `path` below `prefix` ('' for an exact match), or None if it is not below it."""
    a, b = (path.lower(), prefix.lower()) if ignore_case else (path, prefix)
    if a == b:
        return ""
    if b == "/":
        return path[1:] if a.startswith("/") else None
    if a.startswith(b + "/"):
        return path[len(prefix) + 1 :]
    return None


def _is_windows(path: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:", path)) or path.startswith("//")


class PathMap:
    """Translates paths between this machine and the cluster, e.g. H:\\models <-> /reservoir/models.

    The longest matching prefix wins. Windows prefixes (drive letters, UNC) compare
    case-insensitively and backslashes become forward slashes on the way to the cluster.
    """

    def __init__(self, mappings: list[PathMapping] | None = None) -> None:
        self.mappings = list(mappings or [])

    def __bool__(self) -> bool:
        return bool(self.mappings)

    def describe(self) -> list[dict[str, str]]:
        return [{"local": m.local, "remote": m.remote} for m in self.mappings]

    def to_remote(self, path: str) -> str | None:
        """The cluster path for a local path, or None if no mapping covers it."""
        p = normalize(path)
        for m in sorted(
            self.mappings, key=lambda m: len(_strip(m.local)), reverse=True
        ):
            local = _strip(m.local)
            rest = _below(p, local, ignore_case=_is_windows(local))
            if rest is not None:
                remote = _strip(m.remote)
                return remote if rest == "" else remote.rstrip("/") + "/" + rest
        return None

    def to_local(self, path: str) -> str | None:
        """The local path for a cluster path, or None if no mapping covers it."""
        for m in sorted(
            self.mappings, key=lambda m: len(_strip(m.remote)), reverse=True
        ):
            rest = _below(path, _strip(m.remote), ignore_case=False)
            if rest is not None:
                local = m.local.rstrip("/\\")
                sep = (
                    "\\" if "\\" in m.local or re.match(r"^[A-Za-z]:$", local) else "/"
                )
                return local if rest == "" else local + sep + rest.replace("/", sep)
        return None
