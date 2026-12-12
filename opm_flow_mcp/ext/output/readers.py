"""
The Python packages that read flow's binary output files, behind one small interface.

Which one the output tools use is `output_reader` in the configuration file (see
../../server_config.py):

  "opm"      opm.io.ecl, the opm-common Python bindings (the `opm` package, or a build tree
             through OPM_PYTHON_PATH)
  "resdata"  Equinor's resdata package
  "none"     neither: the server does not offer the output tools

Both readers open three kinds of file and answer with the interface of opm.io.ecl, which is
what results.py uses:

  open_file(path)     EGRID, INIT: `name in f`, `f[name]` (a numpy array, or a list of str
                      for character arrays) and `f.arrays`, a list of (name, type, size)
  open_restart(path)  UNRST: `r.report_steps`, `(name, step) in r`, `r[name, step]` and
                      `r.arrays(step)`
  open_summary(path)  SMSPEC (ESMRY with opm only): `s.keys(pattern=None)`, `key in s`,
                      `s[key]` or `s[key, report_steps_only]`, `s.units(key)`, `s.start_date`
                      (a datetime) and `len(s)`, the number of time steps

Neither package is imported before a reader is asked for; both are optional.

Configuration (environment variables):
  OPM_PYTHON_PATH   directories holding the `opm` package, separated by os.pathsep
                    (default: ../build/opm-common/python relative to the project)
"""

from __future__ import annotations

import fnmatch
import os
import sys
import threading
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ...server_config import OUTPUT_READERS
from ...settings import DEFAULT_OPM_PYTHON

# What each reader needs, for messages and for the instructions when it is missing.
PACKAGES = {
    "opm": "the opm Python package (opm.io.ecl)",
    "resdata": "the resdata Python package",
}


class OpmReader:
    """opm.io.ecl: its EclFile, ERst and ESmry already have the interface."""

    name = "opm"
    summary_suffixes = (".SMSPEC", ".ESMRY")

    def __init__(self) -> None:
        self.ecl = _import_opm()

    def open_file(self, path: Path) -> Any:
        return self.ecl.EclFile(str(path))

    def open_restart(self, path: Path) -> Any:
        return self.ecl.ERst(str(path))

    def open_summary(self, path: Path) -> Any:
        return self.ecl.ESmry(str(path))


def _import_opm() -> Any:
    """Import opm.io.ecl, adding the build tree's python directory to sys.path if needed."""
    paths = os.environ.get("OPM_PYTHON_PATH") or str(DEFAULT_OPM_PYTHON)
    added = []
    for p in reversed([p for p in paths.split(os.pathsep) if p]):
        p = str(Path(p).expanduser().resolve())
        if p not in sys.path and Path(p).is_dir():
            sys.path.insert(0, p)
            added.append(p)
    try:
        import opm.io.ecl as ecl  # noqa: PLC0415
    except ImportError as first:
        # The build tree may be built for another Python version: fall back to an installed
        # `opm` package (pip install opm) before giving up.
        for p in added:
            sys.path.remove(p)
        for name in [m for m in sys.modules if m == "opm" or m.startswith("opm.")]:
            del sys.modules[name]
        try:
            import opm.io.ecl as ecl  # noqa: PLC0415
        except ImportError as exc:
            raise ToolError(
                f"Could not import the opm-common Python bindings (opm.io.ecl): {exc}. Install them "
                f"into this server's Python ({sys.executable}) with `pip install opm` (on macOS the "
                f"wheel also needs `brew install cjson fmt`), or build them (-DOPM_ENABLE_PYTHON=ON "
                f"-DPython3_EXECUTABLE=<this python>, `ninja opmcommon_python`) and set "
                f"OPM_PYTHON_PATH (searched: {paths}; error from there: {first}). Or set "
                f'"output_reader": "resdata" in the configuration file and install resdata.'
            ) from exc
    return ecl


class ResdataReader:
    """resdata, wrapped in the interface of opm.io.ecl."""

    name = "resdata"
    summary_suffixes = (".SMSPEC",)  # resdata cannot read opm's ESMRY files

    def __init__(self) -> None:
        try:
            from resdata.resfile import ResdataFile  # noqa: PLC0415
            from resdata.summary import Summary, SummaryVarType  # noqa: PLC0415
        except ImportError as exc:
            raise ToolError(
                f"Could not import resdata: {exc}. Install it into this server's Python "
                f'({sys.executable}) with `pip install resdata`, or set "output_reader": "opm" '
                f"in the configuration file and install opm."
            ) from exc
        self.ResdataFile = ResdataFile
        self.Summary = Summary
        # Block and completion vectors come under two names, BPR:1,2,3 and BPR:<global index>;
        # opm lists only the first.
        self.indexed_types = {
            SummaryVarType.RD_SMSPEC_BLOCK_VAR,
            SummaryVarType.RD_SMSPEC_COMPLETION_VAR,
        }

    def open_file(self, path: Path) -> _ResdataFile:
        return _ResdataFile(self.ResdataFile(str(path)))

    def open_restart(self, path: Path) -> _ResdataRestart:
        return _ResdataRestart(self.ResdataFile(str(path)))

    def open_summary(self, path: Path) -> _ResdataSummary:
        return _ResdataSummary(self.Summary(str(path)), self.indexed_types)


def _values(kw: Any) -> Any:
    """A ResdataKW as opm.io.ecl returns it: a numpy array, or a list of str with the padding
    stripped for character arrays."""
    if kw.data_type.is_char() or kw.data_type.is_string():
        return [str(v).strip() for v in kw]
    if kw.data_type.is_mess():
        return []
    return kw.numpy_copy()


class _ResdataFile:
    """An EGRID or INIT file (the first array of a name, as opm.io.ecl.EclFile)."""

    def __init__(self, file: Any) -> None:
        self._file = file
        self.arrays = [(name, kind, size) for name, size, kind in file.headers]

    def __contains__(self, name: str) -> bool:
        return self._file.has_kw(name)

    def __getitem__(self, name: str) -> Any:
        return _values(self._file.iget_named_kw(name, 0))


class _ResdataRestart:
    """A unified restart file. Each report step starts with SEQNUM (the step number); the
    arrays up to the next SEQNUM belong to it."""

    def __init__(self, file: Any) -> None:
        self._file = file
        seen: dict[str, int] = {}
        blocks: list[
            dict[str, tuple[int, Any, int]]
        ] = []  # name -> (occurrence, type, size)
        for name, size, kind in file.headers:
            if name == "SEQNUM":
                blocks.append({})
            if blocks and name not in blocks[-1]:
                blocks[-1][name] = (seen.get(name, 0), kind, size)
            seen[name] = seen.get(name, 0) + 1
        steps = [int(file.iget_named_kw("SEQNUM", i)[0]) for i in range(len(blocks))]
        self._steps = dict(zip(steps, blocks))
        self.report_steps = steps

    def arrays(self, step: int) -> list[tuple[str, Any, int]]:
        return [
            (name, kind, size)
            for name, (_, kind, size) in self._steps.get(step, {}).items()
        ]

    def __contains__(self, key: tuple[str, int]) -> bool:
        name, step = key
        return name in self._steps.get(step, {})

    def __getitem__(self, key: tuple[str, int]) -> Any:
        name, step = key
        block = self._steps.get(step)
        if block is None or name not in block:
            raise KeyError(f"no array {name} at report step {step}")
        return _values(self._file.iget_named_kw(name, block[name][0]))


class _ResdataSummary:
    def __init__(self, summary: Any, indexed_types: set[Any]) -> None:
        self._summary = summary
        keys = [
            k
            for k in summary.keys()
            if not (
                summary.var_type(k) in indexed_types and "," not in k.rsplit(":", 1)[-1]
            )
        ]
        if "TIME" not in keys and "TIME" in summary:
            keys.append("TIME")
        self._keys = keys
        self.start_date = summary.start_time

    def keys(self, pattern: str | None = None) -> list[str]:
        return [
            k for k in self._keys if pattern is None or fnmatch.fnmatchcase(k, pattern)
        ]

    def __contains__(self, key: str) -> bool:
        return key in self._summary

    def __len__(self) -> int:
        return len(self._summary)

    def __getitem__(self, key: str | tuple[str, bool]) -> Any:
        name, report_only = key if isinstance(key, tuple) else (key, False)
        return self._summary.numpy_vector(name, report_only=bool(report_only))

    def units(self, key: str) -> str:
        return self._summary.unit(key)


READERS = {"opm": OpmReader, "resdata": ResdataReader}
assert set(READERS) | {"none"} == set(OUTPUT_READERS)

_loaded: dict[str, Any] = {}
_lock = threading.Lock()


def load(name: str) -> OpmReader | ResdataReader:
    """The reader called name, importing its package on first use. Raises ToolError when the
    package cannot be imported (again on every call, so each tool reports it in full)."""
    if name not in READERS:
        raise ToolError(
            f"No output reader {name!r}: the output tools are switched off "
            f'("output_reader" is {name!r} in the configuration file; '
            f'use "opm" or "resdata" to switch them on).'
        )
    with _lock:
        if name not in _loaded:
            _loaded[name] = READERS[name]()
        return _loaded[name]
