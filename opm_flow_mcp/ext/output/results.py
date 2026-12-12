"""
Reading, extracting and plotting OPM Flow output files (EGRID, INIT, UNRST, SMSPEC/UNSMRY).

The binary files are read with the package that output_reader in the configuration file names
(readers.py): the opm-common Python bindings (`opm.io.ecl`, from the `opm` package or a build
tree), or resdata. Grid geometry is computed from COORD/ZCORN with numpy, and plots are drawn
with matplotlib's object API (no pyplot state, so tools are thread-safe).

All functions take an `arguments` dict, return JSON-serialisable dicts and raise
ToolError on bad input, like the tool implementations in ../../tools/.

numpy, matplotlib and the reader are optional packages (the `opm` and `resdata` extras): this
module can be imported without them, and the server offers the output tools only when all
three are there (see require_packages).
"""

from __future__ import annotations

import csv
import datetime as dt
import fnmatch
import importlib.util
import io
import json
import math
import sys
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ... import settings
from . import readers

try:
    import numpy as np
except ImportError:  # optional: installed with the reader and matplotlib
    np = None

# Above this many numbers, results must go to output_file instead of the tool response.
DEFAULT_MAX_INLINE_VALUES = 20000

# ---------------------------------------------------------------------------
# The reader of the output files
# ---------------------------------------------------------------------------


def reader() -> readers.OpmReader | readers.ResdataReader:
    """The configured reader (output_reader), with numpy, which every output tool needs."""
    name = settings.output_reader()
    if np is None:
        raise ToolError(
            f"numpy is not installed in this server's Python ({sys.executable}). The output tools "
            f"need {name if name != 'none' else 'a reader'}, numpy and matplotlib: "
            f"`pip install {name if name != 'none' else 'opm'} numpy matplotlib`."
        )
    return readers.load(name)


def require_packages() -> None:
    """Raise ToolError unless the optional packages of the output tools (the configured reader,
    numpy and matplotlib) can be imported. matplotlib is only looked up, not imported (it is
    slow)."""
    name = reader().name
    try:
        found = importlib.util.find_spec("matplotlib") is not None
    except ImportError:
        found = False
    if not found:
        raise ToolError(
            f"matplotlib is not installed in this server's Python ({sys.executable}). The output "
            f"tools need {name}, numpy and matplotlib: `pip install {name} numpy matplotlib`."
        )


# ---------------------------------------------------------------------------
# Locating output files
# ---------------------------------------------------------------------------

OUTPUT_SUFFIXES = (
    ".EGRID",
    ".INIT",
    ".UNRST",
    ".SMSPEC",
    ".UNSMRY",
    ".ESMRY",
    ".DBG",
    ".PRT",
    ".RSM",
    ".DATA",
    ".data",
)


def case_base(arguments: dict[str, Any], runs: dict[str, Any]) -> Path:
    """Return <output dir>/<CASE> (no suffix) from run_id, case_path, or deck_path (+output_dir)."""
    run_id = arguments.get("run_id")
    if run_id:
        run = runs.get(run_id)
        if run is None:
            raise ToolError(
                f"Unknown run_id {run_id!r}. Known runs: {sorted(runs) or 'none'}"
            )
        return run.output_dir / run.deck.stem
    case_path = arguments.get("case_path")
    if case_path:
        p = Path(case_path).expanduser().resolve()
        if p.is_dir():
            grids = sorted(p.glob("*.EGRID"))
            if len(grids) != 1:
                raise ToolError(
                    f"{p} is a directory with {len(grids)} EGRID files; give the file "
                    f"or the case name instead ({[g.name for g in grids]})"
                )
            return grids[0].with_suffix("")
        return p.with_suffix("") if p.suffix in OUTPUT_SUFFIXES else p
    deck_path = arguments.get("deck_path")
    if deck_path:
        deck = Path(deck_path).expanduser().resolve()
        out = (
            Path(arguments["output_dir"]).expanduser().resolve()
            if arguments.get("output_dir")
            else deck.parent
        )
        return out / deck.stem
    raise ToolError(
        "Provide one of run_id, case_path, or deck_path (optionally with output_dir)"
    )


def _file(base: Path, suffix: str, required: bool = True) -> Path | None:
    p = base.parent / (base.name + suffix)
    if p.is_file():
        return p
    if required:
        raise ToolError(
            f"Output file not found: {p}. Only unified, unformatted output "
            f"(EGRID/INIT/UNRST/SMSPEC+UNSMRY) is supported."
        )
    return None


# ---------------------------------------------------------------------------
# Grid geometry
# ---------------------------------------------------------------------------


class Grid:
    """Corner-point grid from an EGRID file: dimensions, ACTNUM and all cell corners."""

    def __init__(self, path: Path):
        f = reader().open_file(path)
        if "GRIDHEAD" not in f or "COORD" not in f or "ZCORN" not in f:
            raise ToolError(f"{path} has no corner-point grid (GRIDHEAD/COORD/ZCORN)")
        head = f["GRIDHEAD"]
        self.path = path
        self.nx, self.ny, self.nz = int(head[1]), int(head[2]), int(head[3])
        self.nglobal = self.nx * self.ny * self.nz
        if "ACTNUM" in f:
            self.actnum = np.asarray(f["ACTNUM"]).reshape(-1) > 0
        else:
            self.actnum = np.ones(self.nglobal, dtype=bool)
        self.nactive = int(self.actnum.sum())
        # global index -> active index (-1 for inactive cells)
        self.active_index = np.full(self.nglobal, -1, dtype=np.int64)
        self.active_index[self.actnum] = np.arange(self.nactive)
        units = f["GRIDUNIT"] if "GRIDUNIT" in f else []
        self.length_unit = (units[0].strip().lower() if units else "") or "m"
        if self.length_unit == "metres":
            self.length_unit = "m"
        elif self.length_unit == "feet":
            self.length_unit = "ft"

        nx, ny, nz = self.nx, self.ny, self.nz
        coord = np.asarray(f["COORD"], dtype=float).reshape(ny + 1, nx + 1, 6)
        # ZCORN ordering: k, top/bottom, j, front/back, i, left/right
        self.z = np.asarray(f["ZCORN"], dtype=float).reshape(nz, 2, ny, 2, nx, 2)
        jj = np.arange(ny)[:, None] + np.arange(2)[None, :]
        ii = np.arange(nx)[:, None] + np.arange(2)[None, :]
        pil = coord[jj[:, :, None, None], ii[None, None, :, :]][
            None, None
        ]  # 1,1,ny,2,nx,2,6
        ztop, zbot = pil[..., 2], pil[..., 5]
        vertical = zbot == ztop
        t = np.where(
            vertical, 0.0, (self.z - ztop) / np.where(vertical, 1.0, zbot - ztop)
        )
        self.x = pil[..., 0] + (pil[..., 3] - pil[..., 0]) * t
        self.y = pil[..., 1] + (pil[..., 4] - pil[..., 1]) * t

    @property
    def dims(self) -> list[int]:
        return [self.nx, self.ny, self.nz]

    def to_global(self, values: np.ndarray, name: str) -> np.ndarray:
        """Expand an active-cell (or already global) array to a float array of global size
        with NaN in inactive cells."""
        values = np.asarray(values)
        if values.size == self.nactive:
            out = np.full(self.nglobal, np.nan)
            out[self.actnum] = values
            return out
        if values.size == self.nglobal:
            out = values.astype(float)
            out[~self.actnum] = np.nan
            return out
        raise ToolError(
            f"Array {name} has {values.size} values; expected {self.nactive} (active) "
            f"or {self.nglobal} (global) cells"
        )

    def centers(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Cell centre coordinates (mean of the 8 corners), each of shape (nz, ny, nx)."""
        return tuple(a.mean(axis=(1, 3, 5)) for a in (self.x, self.y, self.z))  # type: ignore[return-value]

    def default_slice(self) -> tuple[str, int, str]:
        """Pick a slice for a plot when none is given: the flat direction of a 2D model,
        otherwise the top layer."""
        if self.nz == 1:
            return "k", 1, "2D areal model (NZ=1): plotting the x-y plane"
        if self.ny == 1:
            return "j", 1, "2D cross-section model (NY=1): plotting the x-z plane"
        if self.nx == 1:
            return "i", 1, "2D cross-section model (NX=1): plotting the y-z plane"
        return (
            "k",
            1,
            "3D model and no slice given: plotting layer K=1 (set slice_axis/slice_index)",
        )

    def slice_polygons(
        self, axis: str, index: int
    ) -> tuple[np.ndarray, np.ndarray, tuple[str, str]]:
        """Polygons (n, 4, 2) for the cells in a slice, and the global indices of those cells.

        axis 'k': x-y map of layer K (corners averaged over the cell top and bottom),
        axis 'j': x-z section of row J, axis 'i': y-z section of column I. index is 1-based.
        """
        nx, ny, nz = self.nx, self.ny, self.nz
        limit = {"i": nx, "j": ny, "k": nz}[axis]
        if not 1 <= index <= limit:
            raise ToolError(
                f"slice_index {index} out of range 1..{limit} for axis {axis}"
            )
        n = index - 1
        if axis == "k":
            # average over top/bottom -> (ny, 2, nx, 2)
            h, v = self.x[n].mean(axis=0), self.y[n].mean(axis=0)
            order = [(0, 0), (0, 1), (1, 1), (1, 0)]  # (jj, ii)
            px = np.stack([h[:, a, :, b] for a, b in order], axis=-1)  # (ny, nx, 4)
            py = np.stack([v[:, a, :, b] for a, b in order], axis=-1)
            kk, jg, ig = (
                np.full((ny, nx), n),
                *np.meshgrid(np.arange(ny), np.arange(nx), indexing="ij"),
            )
            labels = ("x", "y")
        elif axis == "j":
            h, v = (
                self.x[:, :, n].mean(axis=2),
                self.z[:, :, n].mean(axis=2),
            )  # (nz, 2, nx, 2)
            order = [(0, 0), (0, 1), (1, 1), (1, 0)]  # (kk, ii)
            px = np.stack([h[:, a, :, b] for a, b in order], axis=-1)  # (nz, nx, 4)
            py = np.stack([v[:, a, :, b] for a, b in order], axis=-1)
            kk, ig = np.meshgrid(np.arange(nz), np.arange(nx), indexing="ij")
            jg = np.full_like(kk, n)
            labels = ("x", "depth")
        else:
            h, v = (
                self.y[..., n, :].mean(axis=-1),
                self.z[..., n, :].mean(axis=-1),
            )  # (nz, 2, ny, 2)
            order = [(0, 0), (0, 1), (1, 1), (1, 0)]  # (kk, jj)
            px = np.stack([h[:, a, :, b] for a, b in order], axis=-1)  # (nz, ny, 4)
            py = np.stack([v[:, a, :, b] for a, b in order], axis=-1)
            kk, jg = np.meshgrid(np.arange(nz), np.arange(ny), indexing="ij")
            ig = np.full_like(kk, n)
            labels = ("y", "depth")
        polys = np.stack([px.reshape(-1, 4), py.reshape(-1, 4)], axis=-1)
        gidx = (ig + nx * (jg + ny * kk)).reshape(-1)
        return polys, gidx, labels


# ---------------------------------------------------------------------------
# Restart / INIT data
# ---------------------------------------------------------------------------

UNIT_SYSTEMS = {1: "METRIC", 2: "FIELD", 3: "LAB", 4: "PVT-M"}
WELL_TYPES = {1: "producer", 2: "oil injector", 3: "water injector", 4: "gas injector"}
_FRACTION = "fraction"
CELL_UNITS: dict[str, dict[str, str]] = {
    "METRIC": {
        "PRESSURE": "bar",
        "RS": "sm3/sm3",
        "RV": "sm3/sm3",
        "PERMX": "mD",
        "PERMY": "mD",
        "PERMZ": "mD",
        "DEPTH": "m",
        "DX": "m",
        "DY": "m",
        "DZ": "m",
        "PORV": "rm3",
        "TEMP": "C",
        "TRANX": "cP.rm3/day/bar",
        "TRANY": "cP.rm3/day/bar",
        "TRANZ": "cP.rm3/day/bar",
        "PBUB": "bar",
        "PDEW": "bar",
        "PCOW": "bar",
        "PCOG": "bar",
    },
    "FIELD": {
        "PRESSURE": "psia",
        "RS": "Mscf/stb",
        "RV": "stb/Mscf",
        "PERMX": "mD",
        "PERMY": "mD",
        "PERMZ": "mD",
        "DEPTH": "ft",
        "DX": "ft",
        "DY": "ft",
        "DZ": "ft",
        "PORV": "rb",
        "TEMP": "F",
        "TRANX": "cP.rb/day/psi",
        "TRANY": "cP.rb/day/psi",
        "TRANZ": "cP.rb/day/psi",
        "PBUB": "psia",
        "PDEW": "psia",
        "PCOW": "psi",
        "PCOG": "psi",
    },
    "LAB": {
        "PRESSURE": "atm",
        "RS": "scc/scc",
        "RV": "scc/scc",
        "PERMX": "mD",
        "PERMY": "mD",
        "PERMZ": "mD",
        "DEPTH": "cm",
        "DX": "cm",
        "DY": "cm",
        "DZ": "cm",
        "PORV": "rcc",
        "TEMP": "C",
    },
}
for _k in (
    "SWAT",
    "SGAS",
    "SOIL",
    "PORO",
    "NTG",
    "SWL",
    "SWCR",
    "SGU",
    "SOWCR",
    "SSOLVENT",
):
    for _table in CELL_UNITS.values():
        _table[_k] = _FRACTION


def cell_unit(name: str, unit_system: str | None) -> str | None:
    return CELL_UNITS.get(unit_system or "", {}).get(name)


class Results:
    """The output files of one case: grid, optional INIT, optional UNRST, optional summary."""

    def __init__(self, base: Path, need_grid: bool = True):
        self.base = base
        self.files = {
            s.lstrip("."): str(p)
            for s in (".EGRID", ".INIT", ".UNRST", ".SMSPEC", ".UNSMRY")
            if (p := _file(base, s, required=False))
        }
        if not self.files:
            raise ToolError(
                f"No output files found for case {base} "
                f"(looked for {base.name}.EGRID/.INIT/.UNRST/.SMSPEC in {base.parent})"
            )
        self.grid = Grid(_file(base, ".EGRID")) if need_grid else None  # type: ignore[arg-type]
        read = reader()
        self._init = (
            read.open_file(Path(self.files["INIT"])) if "INIT" in self.files else None
        )
        self._rst = (
            read.open_restart(Path(self.files["UNRST"]))
            if "UNRST" in self.files
            else None
        )
        self.unit_system: str | None = None
        if self._init is not None and "INTEHEAD" in self._init:
            self.unit_system = UNIT_SYSTEMS.get(int(self._init["INTEHEAD"][2]))
        elif self._rst is not None and self.report_steps:
            self.unit_system = UNIT_SYSTEMS.get(
                int(self._rst["INTEHEAD", self.report_steps[0]][2])
            )

    # -- restart ------------------------------------------------------------

    @property
    def report_steps(self) -> list[int]:
        return list(self._rst.report_steps) if self._rst is not None else []

    def step_info(self, step: int) -> dict[str, Any]:
        ih = self._rst["INTEHEAD", step]  # type: ignore[index]
        dh = self._rst["DOUBHEAD", step]  # type: ignore[index]
        return {
            "report_step": step,
            "date": dt.date(int(ih[66]), int(ih[65]), int(ih[64])).isoformat(),
            "day": float(dh[0]),
        }

    def resolve_step(self, step: int | None) -> int:
        steps = self.report_steps
        if not steps:
            raise ToolError(
                f"No restart data (UNRST) for {self.base}; add RPTRST / BASIC=2 to the deck "
                f"or use INIT arrays"
            )
        if step is None:
            return steps[-1]
        if step < 0:  # python-style from the end
            if -step > len(steps):
                raise ToolError(f"report_step {step} out of range; available: {steps}")
            return steps[step]
        if step not in steps:
            raise ToolError(
                f"report_step {step} not in restart file; available: {steps}"
            )
        return step

    def restart_arrays(self, step: int) -> list[str]:
        nact = self.grid.nactive if self.grid else None
        return [
            name
            for name, _type, size in self._rst.arrays(step)  # type: ignore[union-attr]
            if nact is None or size == nact
        ]

    def init_arrays(self) -> list[str]:
        if self._init is None:
            return []
        sizes = {self.grid.nactive, self.grid.nglobal} if self.grid else None
        return [
            name
            for name, _type, size in self._init.arrays
            if sizes is None or size in sizes
        ]

    def phases(self, step: int) -> set[str]:
        bits = int(self._rst["INTEHEAD", step][14])  # type: ignore[index]
        return {p for p, b in (("oil", 1), ("water", 2), ("gas", 4)) if bits & b}

    def cell_array(
        self, name: str, step: int | None
    ) -> tuple[np.ndarray, dict[str, Any]]:
        """Global-size array (NaN in inactive cells) and a description of where it came from.

        Restart arrays (at report step `step`, default last) are preferred over INIT arrays;
        SOIL is derived as 1 - SWAT - SGAS when the restart file does not store it.
        """
        name = name.upper()
        grid = self.grid
        assert grid is not None
        if self._rst is not None and self.report_steps:
            rstep = self.resolve_step(step)
            if (name, rstep) in self._rst:
                meta = {"source": "UNRST", **self.step_info(rstep)}
                return grid.to_global(self._rst[name, rstep], name), meta
            if name == "SOIL" and "oil" in self.phases(rstep):
                soil = np.ones(grid.nactive)
                used = []
                for sat in ("SWAT", "SGAS"):
                    if (sat, rstep) in self._rst:
                        soil -= np.asarray(self._rst[sat, rstep], dtype=float)
                        used.append(sat)
                meta = {
                    "source": "UNRST (derived: 1 - " + " - ".join(used) + ")",
                    **self.step_info(rstep),
                }
                return grid.to_global(soil, name), meta
        if self._init is not None and name in self._init:
            return grid.to_global(self._init[name], name), {"source": "INIT"}
        available = sorted(
            set(self.init_arrays())
            | (
                set(self.restart_arrays(self.resolve_step(step)))
                if self.report_steps
                else set()
            )
        )
        raise ToolError(
            f"Cell array {name!r} not found in UNRST{'' if step is None else f' step {step}'} "
            f"or INIT. Available: {available}"
        )

    def wells(self, step: int) -> list[dict[str, Any]]:
        """Well names and connection cells (1-based i, j, k) at a report step, with the well
        type (WELL_TYPES), whether it is open and its head cell [i, j] when IWEL is there."""
        if self._rst is None or ("ZWEL", step) not in self._rst:
            return []
        ih = self._rst["INTEHEAD", step]
        nwell, ncwmax, niwelz, nzwelz, niconz = (
            int(ih[n]) for n in (16, 17, 24, 27, 32)
        )
        zwel = self._rst["ZWEL", step]
        icon = (
            np.asarray(self._rst["ICON", step])
            if ("ICON", step) in self._rst
            else np.zeros(0, int)
        )
        iwel = (
            np.asarray(self._rst["IWEL", step])
            if ("IWEL", step) in self._rst
            else np.zeros(0, int)
        )
        out = []
        for w in range(nwell):
            conns = []
            for c in range(ncwmax):
                base = (w * ncwmax + c) * niconz
                if base + 3 < icon.size and icon[base] > 0:
                    conns.append(
                        [int(icon[base + 1]), int(icon[base + 2]), int(icon[base + 3])]
                    )
            well = {"name": zwel[w * nzwelz].strip(), "connections": conns}
            base = w * niwelz
            if (
                niwelz > 10 and base + 10 < iwel.size
            ):  # IWEL: 0, 1 head I, J; 6 type; 10 status
                well.update(
                    type=WELL_TYPES.get(int(iwel[base + 6]), "unknown"),
                    open=bool(iwel[base + 10] > 0),
                    head=[int(iwel[base]), int(iwel[base + 1])],
                )
            out.append(well)
        return out


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


def _summary(base: Path):
    read = reader()
    for suffix in read.summary_suffixes:
        src = _file(base, suffix, required=False)
        if src is not None:
            return read.open_summary(src)
    if read.name != "opm" and _file(base, ".ESMRY", required=False):
        raise ToolError(
            f"{base} has summary output only as ESMRY, which {read.name} cannot read; "
            f'run flow so that it writes SMSPEC/UNSMRY, or use "output_reader": "opm"'
        )
    raise ToolError(
        f"No summary output ({'/'.join(s.lstrip('.') for s in read.summary_suffixes)}) "
        f"found for {base}"
    )


def expand_keys(smry: Any, keys: list[str]) -> list[str]:
    """Expand wildcard patterns (FOP*, WBHP:*, W*:PROD) against the available summary keys."""
    available = list(smry.keys())
    out: list[str] = []
    missing: list[str] = []
    for key in keys:
        key = key.strip()
        if any(ch in key for ch in "*?["):
            hits = [k for k in available if fnmatch.fnmatchcase(k, key)]
            if not hits:
                missing.append(key)
            out.extend(h for h in hits if h not in out)
        elif key in smry:
            if key not in out:
                out.append(key)
        else:
            missing.append(key)
    if missing:
        close = sorted(
            {
                k
                for m in missing
                for k in available
                if k.split(":")[0] == m.split(":")[0]
            }
        )[:30]
        raise ToolError(
            f"Summary key(s) not found: {missing}."
            + (f" Similar keys: {close}." if close else "")
            + " Use output_inventory with summary_pattern to list keys."
        )
    if not out:
        raise ToolError("No summary keys given")
    return out


def summary_series(
    base: Path, keys: list[str], report_steps_only: bool
) -> dict[str, Any]:
    smry = _summary(base)
    keys = expand_keys(smry, keys)
    start = smry.start_date
    time = np.asarray(smry["TIME", report_steps_only], dtype=float)
    dates = [
        (start + dt.timedelta(days=float(d))).isoformat(timespec="seconds")
        for d in time
    ]
    vectors = {
        k: {
            "unit": smry.units(k),
            "values": np.asarray(smry[k, report_steps_only], dtype=float),
        }
        for k in keys
    }
    return {
        "start_date": start.isoformat(timespec="seconds"),
        "time_days": time,
        "dates": dates,
        "vectors": vectors,
    }


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


def _clean(x: Any) -> Any:
    """numpy -> python, NaN -> None, for JSON."""
    if isinstance(x, np.ndarray):
        return [_clean(v) for v in x.tolist()]
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    if isinstance(x, (np.floating, float)):
        return None if math.isnan(x) else float(x)
    if isinstance(x, np.integer):
        return int(x)
    return x


def _stats(values: np.ndarray) -> dict[str, Any]:
    v = np.asarray(values, dtype=float)
    v = v[~np.isnan(v)]
    if v.size == 0:
        return {"count": 0}
    return {
        "count": int(v.size),
        "min": float(v.min()),
        "max": float(v.max()),
        "mean": float(v.mean()),
    }


def _output_path(path: str, allowed: tuple[str, ...]) -> Path:
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    p = p.resolve()
    if p.suffix.lower() not in allowed:
        raise ToolError(f"output_file must end in one of {allowed}: {p}")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _write_table(path: Path, columns: dict[str, Any], meta: dict[str, Any]) -> None:
    """Write equal-length columns as CSV, JSON (records + metadata) or NPZ."""
    suffix = path.suffix.lower()
    names = list(columns)
    if suffix == ".csv":
        with open(path, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(names)
            for row in zip(*(columns[n] for n in names)):
                w.writerow(
                    ["" if isinstance(v, float) and math.isnan(v) else v for v in row]
                )
    elif suffix == ".json":
        with open(path, "w") as fh:
            json.dump(_clean({**meta, "columns": columns}), fh)
    elif suffix == ".npz":
        np.savez_compressed(
            path, **{n.replace(":", "__"): np.asarray(columns[n]) for n in names}
        )
    else:  # pragma: no cover - guarded by _output_path
        raise ToolError(f"Unsupported output format {suffix}")


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------


def tool_output_inventory(
    arguments: dict[str, Any], runs: dict[str, Any]
) -> dict[str, Any]:
    base = case_base(arguments, runs)
    res = Results(base, need_grid=_file(base, ".EGRID", required=False) is not None)
    out: dict[str, Any] = {
        "case": str(base),
        "files": res.files,
        "unit_system": res.unit_system,
    }
    if res.grid is not None:
        g = res.grid
        flat = [d for d, n in zip("ijk", g.dims) if n == 1]
        out["grid"] = {
            "dims": g.dims,
            "active_cells": g.nactive,
            "total_cells": g.nglobal,
            "length_unit": g.length_unit,
            "model_type": "2D" if flat else "3D",
            "suggested_plot_slice": dict(
                zip(("axis", "index", "note"), g.default_slice())
            ),
        }
        out["init_arrays"] = res.init_arrays()
    steps = res.report_steps
    if steps:
        infos = [res.step_info(s) for s in steps]
        out["restart"] = {
            "report_steps": infos,
            "arrays_last_step": res.restart_arrays(steps[-1]) if res.grid else None,
            "wells_last_step": res.wells(steps[-1]),
        }
    if "SMSPEC" in res.files:
        smry = _summary(base)
        pattern = arguments.get("summary_pattern")
        keys = sorted(smry.keys(pattern) if pattern else smry.keys())
        time = np.asarray(smry["TIME"], dtype=float)
        limit = int(arguments.get("max_keys", 300))
        out["summary"] = {
            "start_date": smry.start_date.isoformat(timespec="seconds"),
            "end_day": float(time[-1]) if time.size else None,
            "num_timesteps": len(smry),
            "num_report_steps": len(smry["TIME", True]),
            "num_keys": len(keys),
            "keys": keys[:limit],
        }
        if len(keys) > limit:
            out["summary"]["note"] = (
                f"{len(keys) - limit} more keys not shown; narrow with "
                f"summary_pattern, e.g. 'F*', 'W*:PROD', 'WBHP:*'"
            )
    return out


def tool_extract_summary(
    arguments: dict[str, Any], runs: dict[str, Any]
) -> dict[str, Any]:
    base = case_base(arguments, runs)
    keys = arguments.get("keys") or []
    data = summary_series(base, keys, bool(arguments.get("report_steps_only", False)))
    n = len(data["time_days"])
    result: dict[str, Any] = {
        "case": str(base),
        "start_date": data["start_date"],
        "num_points": n,
        "keys": list(data["vectors"]),
        "units": {k: v["unit"] for k, v in data["vectors"].items()},
        "stats": {
            k: {
                **_stats(v["values"]),
                "first": _clean(v["values"][0]) if n else None,
                "last": _clean(v["values"][-1]) if n else None,
            }
            for k, v in data["vectors"].items()
        },
    }
    columns = {
        "TIME": data["time_days"],
        "DATE": data["dates"],
        **{k: v["values"] for k, v in data["vectors"].items()},
    }
    if arguments.get("output_file"):
        path = _output_path(arguments["output_file"], (".csv", ".json", ".npz"))
        _write_table(
            path,
            columns,
            {
                "case": str(base),
                "units": result["units"],
                "start_date": data["start_date"],
            },
        )
        result["output_file"] = str(path)
    total = n * (len(columns) - 1)
    max_inline = int(arguments.get("max_inline_values", DEFAULT_MAX_INLINE_VALUES))
    if total <= max_inline:
        result["time_days"] = _clean(data["time_days"])
        result["dates"] = data["dates"]
        result["values"] = {k: _clean(v["values"]) for k, v in data["vectors"].items()}
    elif "output_file" not in result:
        raise ToolError(
            f"{total} values exceed max_inline_values={max_inline}; pass output_file "
            f"(.csv/.json/.npz), fewer keys, or report_steps_only=true"
        )
    else:
        result["note"] = (
            "Values written to output_file only (too many to return inline)."
        )
    return result


def _select_cells(grid: Grid, arguments: dict[str, Any]) -> np.ndarray:
    """Global indices (0-based) selected by cells / box / slice; default all active cells."""
    nx, ny, nz = grid.dims
    cells = arguments.get("cells")
    box = arguments.get("box")
    axis = arguments.get("slice_axis")
    if sum(x is not None for x in (cells, box, axis)) > 1:
        raise ToolError("Use only one of cells, box, or slice_axis/slice_index")
    if cells is not None:
        idx = []
        for c in cells:
            if len(c) != 3:
                raise ToolError(f"cells entries must be [i, j, k] (1-based): {c}")
            i, j, k = (int(v) for v in c)
            if not (1 <= i <= nx and 1 <= j <= ny and 1 <= k <= nz):
                raise ToolError(f"cell {c} outside grid {grid.dims}")
            idx.append((i - 1) + nx * ((j - 1) + ny * (k - 1)))
        return np.asarray(idx, dtype=np.int64)
    if axis is not None:
        axis = axis.lower()
        if axis not in ("i", "j", "k"):
            raise ToolError("slice_axis must be 'i', 'j' or 'k'")
        index = int(arguments.get("slice_index") or 1)
        lim = {"i": nx, "j": ny, "k": nz}[axis]
        if not 1 <= index <= lim:
            raise ToolError(f"slice_index {index} out of range 1..{lim}")
        box = [1, nx, 1, ny, 1, nz]
        pos = {"i": 0, "j": 2, "k": 4}[axis]
        box[pos] = box[pos + 1] = index
    if box is not None:
        if len(box) != 6:
            raise ToolError("box must be [i1, i2, j1, j2, k1, k2] (1-based, inclusive)")
        i1, i2, j1, j2, k1, k2 = (int(v) for v in box)
        if not (1 <= i1 <= i2 <= nx and 1 <= j1 <= j2 <= ny and 1 <= k1 <= k2 <= nz):
            raise ToolError(f"box {box} invalid for grid {grid.dims}")
        k, j, i = np.meshgrid(
            np.arange(k1 - 1, k2),
            np.arange(j1 - 1, j2),
            np.arange(i1 - 1, i2),
            indexing="ij",
        )
        idx = (i + nx * (j + ny * k)).reshape(-1)
        if not arguments.get("include_inactive", False):
            idx = idx[grid.actnum[idx]]
        return idx
    return np.flatnonzero(grid.actnum)


def tool_extract_cell_data(
    arguments: dict[str, Any], runs: dict[str, Any]
) -> dict[str, Any]:
    base = case_base(arguments, runs)
    res = Results(base)
    grid = res.grid
    assert grid is not None
    names = [n.upper() for n in (arguments.get("arrays") or [])]
    if not names:
        raise ToolError(
            'arrays is required, e.g. ["PRESSURE", "SWAT"] (see output_inventory)'
        )
    steps_arg = arguments.get("report_steps")
    if steps_arg == "all" or steps_arg == ["all"]:
        steps: list[int | None] = list(res.report_steps) or [None]
    elif steps_arg:
        steps = [res.resolve_step(int(s)) for s in steps_arg]
    else:
        steps = [arguments.get("report_step")]

    idx = _select_cells(grid, arguments)
    nx, ny = grid.nx, grid.ny
    columns: dict[str, Any] = {
        "I": idx % nx + 1,
        "J": (idx // nx) % ny + 1,
        "K": idx // (nx * ny) + 1,
        "ACTIVE_INDEX": grid.active_index[idx],
    }
    if arguments.get("include_coordinates", True):
        cx, cy, cz = (a.reshape(-1)[idx] for a in grid.centers())
        columns.update({"X": cx, "Y": cy, "DEPTH": cz})

    arrays_meta: dict[str, Any] = {}
    stats: dict[str, Any] = {}
    multi = len(steps) > 1
    for step in steps:
        for name in names:
            values, meta = res.cell_array(name, step)
            col = (
                f"{name}@{meta['report_step']}"
                if multi and "report_step" in meta
                else name
            )
            columns[col] = values[idx]
            arrays_meta[col] = {**meta, "unit": cell_unit(name, res.unit_system)}
            stats[col] = _stats(values[idx])

    result: dict[str, Any] = {
        "case": str(base),
        "grid_dims": grid.dims,
        "unit_system": res.unit_system,
        "num_cells": int(idx.size),
        "arrays": arrays_meta,
        "stats": stats,
    }
    if arguments.get("output_file"):
        path = _output_path(arguments["output_file"], (".csv", ".json", ".npz"))
        _write_table(
            path,
            columns,
            {"case": str(base), "grid_dims": grid.dims, "arrays": arrays_meta},
        )
        result["output_file"] = str(path)
    total = int(idx.size) * len(columns)
    max_inline = int(arguments.get("max_inline_values", DEFAULT_MAX_INLINE_VALUES))
    if total <= max_inline:
        result["columns"] = list(columns)
        result["rows"] = [
            list(r) for r in zip(*(_clean(np.asarray(c)) for c in columns.values()))
        ]
    elif "output_file" not in result:
        raise ToolError(
            f"{idx.size} cells x {len(columns)} columns exceed max_inline_values={max_inline}; "
            f"pass output_file (.csv/.json/.npz) or select fewer cells (cells, box, slice_axis)"
        )
    else:
        result["note"] = "Rows written to output_file only (too many to return inline)."
    return result


# ---------------------------------------------------------------------------
# Plotting
# ---------------------------------------------------------------------------


def _figure(width: float, height: float):
    try:
        import matplotlib  # noqa: PLC0415
    except ImportError as exc:
        raise ToolError(
            f"matplotlib is not installed in this server's Python ({sys.executable}), "
            f"so plots cannot be drawn: `pip install matplotlib`."
        ) from exc
    matplotlib.use("Agg", force=False)
    from matplotlib.figure import Figure  # noqa: PLC0415

    return Figure(figsize=(width, height), dpi=110, layout="constrained")


def _save(fig: Any, path: Path) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    data = buf.getvalue()
    path.write_bytes(data)
    return data


def tool_plot_cell_property(
    arguments: dict[str, Any], runs: dict[str, Any]
) -> tuple[dict[str, Any], bytes]:
    from matplotlib.collections import PolyCollection  # noqa: PLC0415

    base = case_base(arguments, runs)
    res = Results(base)
    grid = res.grid
    assert grid is not None
    name = str(arguments.get("array") or "").upper()
    if not name:
        raise ToolError(
            'array is required, e.g. "PRESSURE" or "PORO" (see output_inventory)'
        )
    axis = arguments.get("slice_axis")
    note = None
    if axis is None:
        axis, index, note = grid.default_slice()
        if arguments.get("slice_index") is not None:
            index = int(arguments["slice_index"])
    else:
        axis = axis.lower()
        if axis not in ("i", "j", "k"):
            raise ToolError("slice_axis must be 'i', 'j' or 'k'")
        index = int(arguments.get("slice_index") or 1)

    values, meta = res.cell_array(name, arguments.get("report_step"))
    polys, gidx, (hlabel, vlabel) = grid.slice_polygons(axis, index)
    vals = values[gidx]
    keep = ~np.isnan(vals)
    if not keep.any():
        raise ToolError(f"No active cells in slice {axis.upper()}={index}")
    polys, vals, gidx = polys[keep], vals[keep], gidx[keep]

    vmin = arguments.get("vmin")
    vmax = arguments.get("vmax")
    vmin = float(np.min(vals)) if vmin is None else float(vmin)
    vmax = float(np.max(vals)) if vmax is None else float(vmax)
    if vmin == vmax:
        vmin, vmax = vmin - 0.5 * (abs(vmin) or 1.0), vmax + 0.5 * (abs(vmax) or 1.0)
    norm = None
    if arguments.get("log_scale"):
        from matplotlib.colors import LogNorm  # noqa: PLC0415

        pos = vals[vals > 0]
        if pos.size == 0:
            raise ToolError("log_scale needs positive values")
        norm = LogNorm(vmin=max(vmin, float(pos.min())), vmax=vmax)

    hspan = float(np.ptp(polys[..., 0])) or 1.0
    vspan = float(np.ptp(polys[..., 1])) or 1.0
    equal = bool(arguments.get("equal_aspect", False))
    ratio = vspan / hspan if equal else (1.0 if axis == "k" else 0.45)
    width = float(arguments.get("width_inches") or 9.0)
    fig = _figure(width, max(2.5, min(width * 1.2, width * ratio + 1.2)))
    ax = fig.add_subplot()
    pc = PolyCollection(
        polys,
        array=vals,
        cmap=arguments.get("colormap") or "viridis",
        edgecolors="k"
        if arguments.get("show_grid", True) and len(vals) <= 20000
        else "face",
        linewidths=0.15,
    )
    if norm is not None:
        pc.set_norm(norm)
    else:
        pc.set_clim(vmin, vmax)
    ax.add_collection(pc)
    ax.autoscale_view()
    if axis != "k":
        ax.invert_yaxis()  # depth increases downwards
    if equal:
        ax.set_aspect("equal")
    unit = cell_unit(name, res.unit_system)
    lu = grid.length_unit
    ax.set_xlabel(f"{hlabel} [{lu}]")
    ax.set_ylabel(f"{vlabel} [{lu}]")
    cbar = fig.colorbar(pc, ax=ax, shrink=0.9)
    cbar.set_label(f"{name}" + (f" [{unit}]" if unit else ""))
    when = (
        f"step {meta['report_step']}, {meta['date']} (day {meta['day']:g})"
        if "report_step" in meta
        else "INIT"
    )
    ax.set_title(
        arguments.get("title")
        or f"{base.name}: {name}, {axis.upper()}={index}, {when}",
        fontsize=10,
    )

    # Well connections that fall in this slice.
    wells_drawn = []
    if arguments.get("show_wells", True) and "report_step" in meta:
        pos = {"i": 0, "j": 1, "k": 2}[axis]
        cx, cy, cz = (a.reshape(-1) for a in grid.centers())
        hcoord = {"k": cx, "j": cx, "i": cy}[axis]
        vcoord = {"k": cy, "j": cz, "i": cz}[axis]
        for well in res.wells(meta["report_step"]):
            pts = [c for c in well["connections"] if c[pos] == index]
            if not pts:
                continue
            g = np.array(
                [
                    (c[0] - 1) + grid.nx * ((c[1] - 1) + grid.ny * (c[2] - 1))
                    for c in pts
                ]
            )
            many = len(g) > 4
            ax.plot(
                hcoord[g],
                vcoord[g],
                "-o" if many else "o",
                color="red",
                lw=1.0,
                ms=3 if many else 6,
                mfc="white",
                mec="red",
                mew=1.2,
            )
            ax.annotate(
                well["name"],
                (hcoord[g[0]], vcoord[g[0]]),
                xytext=(4, 4),
                textcoords="offset points",
                fontsize=8,
                color="red",
            )
            wells_drawn.append(well["name"])

    if arguments.get("output_file"):
        path = _output_path(arguments["output_file"], (".png",))
    else:
        tag = f"_{meta['report_step']}" if "report_step" in meta else "_INIT"
        path = base.parent / f"{base.name}_{name}{tag}_{axis.upper()}{index}.png"
    png = _save(fig, path)
    result = {
        "case": str(base),
        "image_file": str(path),
        "array": name,
        **meta,
        "unit": unit,
        "slice": {"axis": axis, "index": index, "plane": f"{hlabel}-{vlabel}"},
        "grid_dims": grid.dims,
        "cells_plotted": int(vals.size),
        "value_range": [float(np.min(vals)), float(np.max(vals))],
        "color_range": [vmin, vmax],
        "wells_shown": wells_drawn,
    }
    if note:
        result["note"] = note
    return result, png


def tool_plot_summary(
    arguments: dict[str, Any], runs: dict[str, Any]
) -> tuple[dict[str, Any], bytes]:
    base = case_base(arguments, runs)
    keys = arguments.get("keys") or []
    data = summary_series(base, keys, bool(arguments.get("report_steps_only", False)))
    use_dates = bool(arguments.get("x_axis_dates", False))
    if use_dates:
        x = [dt.datetime.fromisoformat(d) for d in data["dates"]]
    else:
        x = data["time_days"]

    # One panel per unit so curves with different scales don't flatten each other.
    groups: dict[str, list[str]] = {}
    for k, v in data["vectors"].items():
        groups.setdefault(v["unit"], []).append(k)
    width = float(arguments.get("width_inches") or 9.0)
    fig = _figure(width, 2.6 * len(groups) + 0.6)
    axes = fig.subplots(len(groups), 1, sharex=True, squeeze=False)[:, 0]
    for ax, (unit, ks) in zip(axes, groups.items()):
        for k in ks:
            ax.plot(x, data["vectors"][k]["values"], label=k, lw=1.5)
        ax.set_ylabel(unit or "-")
        ax.grid(True, alpha=0.3)
        ax.legend(fontsize=8, loc="best")
    axes[-1].set_xlabel("date" if use_dates else "time [days]")
    axes[0].set_title(arguments.get("title") or f"{base.name}: summary", fontsize=10)

    if arguments.get("output_file"):
        path = _output_path(arguments["output_file"], (".png",))
    else:
        safe = "_".join(k.replace(":", "-") for k in list(data["vectors"])[:4])
        path = base.parent / f"{base.name}_summary_{safe}.png"
    png = _save(fig, path)
    return {
        "case": str(base),
        "image_file": str(path),
        "keys": list(data["vectors"]),
        "units": {k: v["unit"] for k, v in data["vectors"].items()},
        "num_points": len(data["time_days"]),
        "last_values": {k: _clean(v["values"][-1]) for k, v in data["vectors"].items()},
    }, png
