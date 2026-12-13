from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger("opm_flow_mcp.clusters")


class JobRegistry:
    """The jobs submitted through this server: a dictionary job id -> job configuration.

    Optionally mirrored to a JSON file so job ids stay valid when the server restarts. Jobs
    are tagged with their target ("slurm@host"); only jobs of the current target are loaded,
    because ids of another host or scheduler could collide.
    """

    def __init__(self, target: str, store: Path | None = None) -> None:
        self.target = target
        self.store = store
        self._jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._load()

    def __contains__(self, job_id: object) -> bool:
        return job_id in self._jobs

    def __getitem__(self, job_id: str) -> dict[str, Any]:
        return dict(self._jobs[job_id])

    def ids(self) -> list[str]:
        return list(self._jobs)

    def add(self, job: dict[str, Any]) -> None:
        with self._lock:
            self._jobs[job["job_id"]] = {**job, "target": self.target}
            self._save()

    def update(self, job_id: str, **fields: Any) -> None:
        with self._lock:
            self._jobs[job_id].update(fields)
            self._save()

    def members(self, ensemble_id: str) -> list[str]:
        return [
            j for j, job in self._jobs.items() if job.get("ensemble_id") == ensemble_id
        ]

    # -- persistence --

    def _read_store(self) -> dict[str, Any]:
        if self.store is None or not self.store.is_file():
            return {}
        data = json.loads(self.store.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError("top level is not an object")
        return {k: v for k, v in data.items() if isinstance(v, dict)}

    def _load(self) -> None:
        try:
            stored = self._read_store()
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("ignoring unreadable job store %s: %s", self.store, exc)
            return
        self._jobs = {k: v for k, v in stored.items() if v.get("target") == self.target}
        if self._jobs:
            logger.info("loaded %d job(s) from %s", len(self._jobs), self.store)

    def _save(self) -> None:
        if self.store is None:
            return
        try:
            try:
                others = {
                    k: v
                    for k, v in self._read_store().items()
                    if v.get("target") != self.target
                }
            except (OSError, ValueError, TypeError):
                others = {}
            self.store.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.store.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({**others, **self._jobs}, indent=1), encoding="utf-8"
            )
            tmp.replace(self.store)
        except OSError as exc:
            logger.warning("could not write job store %s: %s", self.store, exc)
