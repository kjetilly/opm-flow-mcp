"""
More plots of OPM Flow output, next to plot_cell_property and plot_summary of results.py:

  tool_plot_well_curves     summary vectors of wells, one panel per vector and one line per well
  tool_plot_well_placement  where the wells are: a map (or the section of a 2D model) with the
                            well heads, their paths through the connections, types and status
  tool_plot_cell_slices     several slices and/or report steps of a cell array on one colour scale
  tool_plot_grid_3d         3D view of the cells in a box and/or a value range

Like results.py, the functions take an `arguments` dict, return (metadata, png bytes) and raise
ToolError on bad input. matplotlib is imported inside the functions (it is optional and slow to
import), and only its object API is used (no pyplot state, so the tools are thread-safe).
"""

from __future__ import annotations

import datetime as dt
import fnmatch
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from . import results
from .results import Grid, Results, case_base, cell_unit, np

# More than this is slow to draw and unreadable.
MAX_PANELS = 24
MAX_3D_FACES = 100_000
# Cell outlines are left out above this many polygons.
MAX_OUTLINED = 20_000

DEFAULT_WELL_VECTORS = ("WOPR", "WWPR", "WGPR", "WWIR", "WGIR", "WBHP")
WELL_COLORS = {
    "producer": "#1a7f37",
    "oil injector": "#8c564b",
    "water injector": "#1f77b4",
    "gas injector": "#d62728",
    "unknown": "#444444",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _png_path(arguments: dict[str, Any], default: Path) -> Path:
    if arguments.get("output_file"):
        return results._output_path(arguments["output_file"], (".png",))
    return default


def _color_norm(vals: np.ndarray, arguments: dict[str, Any]) -> Any:
    """Colour normalisation from vmin / vmax / log_scale, defaulting to the range of vals."""
    from matplotlib.colors import LogNorm, Normalize  # noqa: PLC0415

    vals = vals[~np.isnan(vals)]
    vmin, vmax = arguments.get("vmin"), arguments.get("vmax")
    vmin = float(vals.min()) if vmin is None else float(vmin)
    vmax = float(vals.max()) if vmax is None else float(vmax)
    if arguments.get("log_scale"):
        pos = vals[vals > 0]
        if pos.size == 0:
            raise ToolError("log_scale needs positive values")
        vmin = max(vmin, float(pos.min()))
        return LogNorm(vmin=vmin, vmax=max(vmax, vmin * (1 + 1e-9)))
    if vmin == vmax:
        vmin, vmax = vmin - 0.5 * (abs(vmin) or 1.0), vmax + 0.5 * (abs(vmax) or 1.0)
    return Normalize(vmin=vmin, vmax=vmax)


def _axis(arguments: dict[str, Any], grid: Grid) -> tuple[str, int | None, str | None]:
    """(slice axis, slice index or None, note): slice_axis, or the flat direction of a 2D model."""
    axis = arguments.get("slice_axis")
    if axis is None:
        axis, index, note = grid.default_slice()
        return axis, (None if min(grid.dims) > 1 else index), note
    axis = axis.lower()
    if axis not in ("i", "j", "k"):
        raise ToolError("slice_axis must be 'i', 'j' or 'k'")
    return axis, None, None


def _global_index(grid: Grid, cells: list[list[int]]) -> np.ndarray:
    return np.array(
        [(c[0] - 1) + grid.nx * ((c[1] - 1) + grid.ny * (c[2] - 1)) for c in cells],
        dtype=np.int64,
    )


def _select_wells(
    wells: list[dict[str, Any]], patterns: list[str] | None
) -> list[dict[str, Any]]:
    if not patterns:
        return wells
    chosen = [
        w for w in wells if any(fnmatch.fnmatchcase(w["name"], p) for p in patterns)
    ]
    if not chosen:
        raise ToolError(
            f"No well matches {patterns}. Wells: {[w['name'] for w in wells]}"
        )
    return chosen


def _when(meta: dict[str, Any]) -> str:
    if "report_step" not in meta:
        return "INIT"
    return f"step {meta['report_step']}, {meta['date']} (day {meta['day']:g})"


def _well_step(res: Results, meta: dict[str, Any]) -> int | None:
    """The report step whose wells go with an array: its own, or the last one for an INIT array."""
    if "report_step" in meta:
        return meta["report_step"]
    return res.report_steps[-1] if res.report_steps else None


def _outline():
    """White halo that keeps well names readable on any background."""
    from matplotlib import patheffects  # noqa: PLC0415

    return [patheffects.withStroke(linewidth=2.5, foreground="white")]


def _slice_wells(
    ax: Any,
    grid: Grid,
    wells: list[dict[str, Any]],
    axis: str,
    index: int,
    label: bool = True,
) -> list[str]:
    """Mark the well connections that lie in a slice; returns the names of the wells drawn."""
    pos = {"i": 0, "j": 1, "k": 2}[axis]
    cx, cy, cz = (a.reshape(-1) for a in grid.centers())
    hcoord = {"k": cx, "j": cx, "i": cy}[axis]
    vcoord = {"k": cy, "j": cz, "i": cz}[axis]
    drawn = []
    for well in wells:
        pts = [c for c in well["connections"] if c[pos] == index]
        if not pts:
            continue
        g = _global_index(grid, pts)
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
        if label:
            ax.annotate(
                well["name"],
                (hcoord[g[0]], vcoord[g[0]]),
                xytext=(4, 4),
                textcoords="offset points",
                fontsize=8,
                color="red",
                path_effects=_outline(),
            )
        drawn.append(well["name"])
    return drawn


# ---------------------------------------------------------------------------
# Well curves
# ---------------------------------------------------------------------------


def tool_plot_well_curves(
    arguments: dict[str, Any], runs: dict[str, Any]
) -> tuple[dict[str, Any], bytes]:
    base = case_base(arguments, runs)
    smry = results._summary(base)
    keys = set(smry.keys())
    well_keys = {k for k in keys if k.startswith("W") and k.count(":") == 1}
    all_wells = sorted({k.split(":")[1] for k in well_keys})
    if not all_wells:
        raise ToolError(f"The summary of {base} has no well vectors (W*:<well>)")
    patterns = arguments.get("wells") or ["*"]
    wells = [w for w in all_wells if any(fnmatch.fnmatchcase(w, p) for p in patterns)]
    if not wells:
        raise ToolError(
            f"No well matches {patterns}. Wells in the summary: {all_wells}"
        )

    report_only = bool(arguments.get("report_steps_only", False))
    given = [v.upper() for v in (arguments.get("vectors") or [])]
    series: dict[str, dict[str, np.ndarray]] = {}
    missing: list[str] = []
    for vector in given or DEFAULT_WELL_VECTORS:
        curves = {}
        for well in wells:
            key = f"{vector}:{well}"
            if key in keys:
                curves[well] = np.asarray(smry[key, report_only], dtype=float)
            elif given:
                missing.append(key)
        # By default, only the vectors that say something: not those that are zero for every well.
        if curves and (given or any(np.any(v != 0) for v in curves.values())):
            series[vector] = curves
    if not series:
        available = sorted(
            {k.split(":")[0] for k in well_keys if k.split(":")[1] in wells}
        )
        raise ToolError(
            f"None of the vectors {given or list(DEFAULT_WELL_VECTORS)} is in the summary for "
            f"wells {wells}. Well vectors available: {available}"
        )

    time = np.asarray(smry["TIME", report_only], dtype=float)
    use_dates = bool(arguments.get("x_axis_dates", False))
    x: Any = (
        [smry.start_date + dt.timedelta(days=float(d)) for d in time]
        if use_dates
        else time
    )

    n = len(series)
    ncols = 2 if n >= 4 else 1
    nrows = -(-n // ncols)
    width = float(arguments.get("width_inches") or (12.0 if ncols == 2 else 9.0))
    fig = results._figure(width, 2.7 * nrows + 0.8)
    axes = fig.subplots(nrows, ncols, sharex=True, squeeze=False)
    # One colour (and, past ten wells, line style) per well, the same in every panel.
    styles = {
        w: {"color": f"C{i % 10}", "ls": ("-", "--", ":", "-.")[(i // 10) % 4]}
        for i, w in enumerate(wells)
    }
    units = {}
    for ax, (vector, curves) in zip(axes.flat, series.items()):
        for well, values in curves.items():
            ax.plot(x, values, lw=1.5, **styles[well])
        units[vector] = smry.units(f"{vector}:{next(iter(curves))}")
        ax.set_title(vector, fontsize=9, loc="left")
        ax.set_ylabel(units[vector] or "-")
        if arguments.get("log_scale"):
            ax.set_yscale("log")
        ax.grid(True, alpha=0.3)
    for ax in axes.flat[n:]:
        ax.set_visible(False)
    for ax in axes[-1]:
        ax.set_xlabel("date" if use_dates else "time [days]")
    if use_dates:
        fig.autofmt_xdate()
    from matplotlib.lines import Line2D  # noqa: PLC0415

    shown = [w for w in wells if any(w in curves for curves in series.values())]
    fig.legend(
        [Line2D([], [], lw=1.5, **styles[w]) for w in shown],
        shown,
        loc="outside right upper",
        fontsize=8,
        ncols=1 + len(shown) // 25,
        title="well",
        title_fontsize=8,
    )
    fig.suptitle(arguments.get("title") or f"{base.name}: well curves", fontsize=10)

    path = _png_path(
        arguments, base.parent / f"{base.name}_wells_{'_'.join(list(series)[:4])}.png"
    )
    png = results._save(fig, path)
    result = {
        "case": str(base),
        "image_file": str(path),
        "wells": shown,
        "vectors": list(series),
        "units": units,
        "num_points": int(time.size),
        "last_values": {
            v: {w: results._clean(c[-1]) for w, c in curves.items()}
            if time.size
            else {}
            for v, curves in series.items()
        },
    }
    if missing:
        result["missing_keys"] = missing
    return result, png


# ---------------------------------------------------------------------------
# Well placement
# ---------------------------------------------------------------------------


def _map_cells(grid: Grid, layer: int | None) -> tuple[np.ndarray, np.ndarray]:
    """Polygons (n, 4, 2) in the x-y plane and global indices of one cell per column: the cell
    in `layer` (1-based), or the topmost active cell of the column. Inactive ones are left out."""
    nx, ny, nz = grid.dims
    act = grid.actnum.reshape(nz, ny, nx)
    if layer is None:
        kidx, valid = act.argmax(axis=0), act.any(axis=0)
    else:
        if not 1 <= layer <= nz:
            raise ToolError(f"layer {layer} out of range 1..{nz}")
        kidx, valid = np.full((ny, nx), layer - 1), act[layer - 1]
    jj, ii = np.meshgrid(np.arange(ny), np.arange(nx), indexing="ij")
    corners = []
    for coord in (grid.x, grid.y):
        c = coord.mean(axis=1).transpose(0, 1, 3, 2, 4)[
            kidx, jj, ii
        ]  # (ny, nx, 2, 2): front/back, left/right
        corners.append(
            np.stack([c[..., 0, 0], c[..., 0, 1], c[..., 1, 1], c[..., 1, 0]], axis=-1)
        )
    polys = np.stack(corners, axis=-1)[valid]
    return polys, (ii + nx * (jj + ny * kidx))[valid]


def tool_plot_well_placement(
    arguments: dict[str, Any], runs: dict[str, Any]
) -> tuple[dict[str, Any], bytes]:
    from matplotlib.collections import PolyCollection  # noqa: PLC0415
    from matplotlib.lines import Line2D  # noqa: PLC0415

    base = case_base(arguments, runs)
    res = Results(base)
    grid = res.grid
    assert grid is not None
    step = res.resolve_step(arguments.get("report_step"))
    info = res.step_info(step)
    all_wells = res.wells(step)
    if not all_wells:
        raise ToolError(f"No wells in the restart file of {base} at report step {step}")
    wells = _select_wells(all_wells, arguments.get("wells"))

    # A map, except for a 2D cross-section model, where the section is the only view there is.
    axis = (
        "j"
        if grid.ny == 1 and grid.nz > 1
        else "i"
        if grid.nx == 1 and grid.nz > 1
        else "k"
    )
    layer = arguments.get("layer")
    if axis == "k":
        polys, gidx = _map_cells(grid, None if layer is None else int(layer))
        hlabel, vlabel = "x", "y"
        shown = (
            f"layer K={layer}"
            if layer is not None
            else "top active cell of each column"
        )
    else:
        polys, gidx, (hlabel, vlabel) = grid.slice_polygons(axis, 1)
        keep = grid.actnum[gidx]
        polys, gidx = polys[keep], gidx[keep]
        shown = f"section {axis.upper()}=1"
    if not len(gidx):
        raise ToolError(f"No active cells to draw ({shown})")

    equal = bool(arguments.get("equal_aspect", axis == "k"))
    hspan = float(np.ptp(polys[..., 0])) or 1.0
    vspan = float(np.ptp(polys[..., 1])) or 1.0
    ratio = vspan / hspan if equal else (1.0 if axis == "k" else 0.45)
    width = float(arguments.get("width_inches") or 9.0)
    name = str(arguments.get("array") or "").upper()
    plot_width = width - (
        2.4 if name else 1.0
    )  # without the axis labels and the colour bar
    fig = results._figure(width, max(3.0, min(width * 1.3, plot_width * ratio + 1.2)))
    ax = fig.add_subplot()
    outline = arguments.get("show_grid", True) and len(gidx) <= MAX_OUTLINED
    result: dict[str, Any] = {
        "case": str(base),
        **info,
        "grid_dims": grid.dims,
        "view": f"{hlabel}-{vlabel}",
        "cells_shown": shown,
    }
    if name:
        values, meta = res.cell_array(name, step)
        vals = values[gidx]
        pc = PolyCollection(
            polys,
            array=vals,
            cmap=arguments.get("colormap") or "viridis",
            norm=_color_norm(vals, arguments),
            edgecolors="k" if outline else "face",
            linewidths=0.1,
        )
        unit = cell_unit(name, res.unit_system)
        fig.colorbar(pc, ax=ax, shrink=0.8).set_label(
            name + (f" [{unit}]" if unit else "")
        )
        result.update(
            array=name,
            array_source=meta["source"],
            unit=unit,
            value_range=[float(np.nanmin(vals)), float(np.nanmax(vals))],
        )
    else:
        pc = PolyCollection(
            polys,
            facecolors="0.93",
            edgecolors="0.75" if outline else "face",
            linewidths=0.2,
        )
    ax.add_collection(pc)
    ax.autoscale_view()

    cx, cy, cz = (a.reshape(-1) for a in grid.centers())
    hcoord = cx if axis in ("k", "j") else cy
    vcoord = cy if axis == "k" else cz
    top = (
        float(polys[..., 1].min()) - 0.06 * vspan
    )  # where well heads are drawn above a section
    drawn, skipped, kinds = [], [], {}
    for well in wells:
        conns = well["connections"]
        if not conns:
            skipped.append(well["name"])
            continue
        g = _global_index(grid, conns)
        h, v = hcoord[g], vcoord[g]
        if axis == "k":
            # The path starts at the well head: the head column, in the layer of the first connection.
            hi, hj = well.get("head") or conns[0][:2]
            if 1 <= hi <= grid.nx and 1 <= hj <= grid.ny:
                head = _global_index(grid, [[hi, hj, conns[0][2]]])
                h, v = (
                    np.concatenate([hcoord[head], h]),
                    np.concatenate([vcoord[head], v]),
                )
        else:
            h, v = np.concatenate([h[:1], h]), np.concatenate([[top], v])
        kind = well.get("type", "unknown")
        is_open = well.get("open", True)
        color = WELL_COLORS[kind]
        if len(h) > 1 and (np.ptp(h) > 0 or np.ptp(v) > 0):
            ax.plot(h, v, "-", color="white", lw=3.0, zorder=3)
            ax.plot(h, v, "-o", color=color, lw=1.5, ms=2.5, zorder=4)
        ax.plot(
            h[0],
            v[0],
            "o" if kind == "producer" else "v",
            ms=9,
            mfc=color if is_open else "white",
            mec="white" if is_open else color,
            mew=1.2 if is_open else 1.8,
            zorder=5,
        )
        if arguments.get("show_labels", True):
            ax.annotate(
                well["name"],
                (h[0], v[0]),
                xytext=(6, 6),
                textcoords="offset points",
                fontsize=8,
                color=color,
                weight="bold",
                path_effects=_outline(),
                zorder=6,
            )
        kinds[kind] = "o" if kind == "producer" else "v"
        drawn.append(
            {
                "name": well["name"],
                "type": kind,
                "open": is_open,
                "head": well.get("head"),
                "connections": len(conns),
                hlabel: float(h[0]),
                **({"y": float(v[0])} if axis == "k" else {}),
            }
        )
    if not drawn:
        raise ToolError(
            f"None of the wells {[w['name'] for w in wells]} has connections at report step {step}"
        )

    if axis != "k":
        ax.invert_yaxis()
    if equal:
        ax.set_aspect("equal")
    lu = grid.length_unit
    ax.set_xlabel(f"{hlabel} [{lu}]")
    ax.set_ylabel(f"{vlabel} [{lu}]")
    handles = [
        Line2D([], [], ls="", marker=m, ms=8, mfc=WELL_COLORS[k], mec="white", label=k)
        for k, m in kinds.items()
    ]
    if any(not w["open"] for w in drawn):
        handles.append(
            Line2D(
                [],
                [],
                ls="",
                marker="o",
                ms=8,
                mfc="white",
                mec="0.3",
                mew=1.5,
                label="shut",
            )
        )
    ax.legend(handles=handles, fontsize=8, loc="best", framealpha=0.9)
    ax.set_title(
        arguments.get("title")
        or f"{base.name}: wells, {_when(info)}"
        + (f"; {name}, {shown}" if name else ""),
        fontsize=10,
    )

    path = _png_path(
        arguments,
        base.parent / f"{base.name}_wells_{step}{'_' + name if name else ''}.png",
    )
    png = results._save(fig, path)
    result.update(image_file=str(path), wells=drawn)
    if skipped:
        result["wells_without_connections"] = skipped
    return result, png


# ---------------------------------------------------------------------------
# Several slices
# ---------------------------------------------------------------------------


def tool_plot_cell_slices(
    arguments: dict[str, Any], runs: dict[str, Any]
) -> tuple[dict[str, Any], bytes]:
    from matplotlib.cm import ScalarMappable  # noqa: PLC0415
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
    axis, flat_index, note = _axis(arguments, grid)
    limit = {"i": grid.nx, "j": grid.ny, "k": grid.nz}[axis]

    steps_arg = arguments.get("report_steps")
    if steps_arg == "all" or steps_arg == ["all"]:
        steps: list[int | None] = list(res.report_steps) or [None]
    elif steps_arg:
        steps = [res.resolve_step(int(s)) for s in steps_arg]
    else:
        steps = [arguments.get("report_step")]
    data = []
    for step in steps:
        values, meta = res.cell_array(name, step)
        data.append((values, meta))
        if "report_step" not in meta:  # an INIT array is the same at every step
            break

    indices = [int(i) for i in (arguments.get("slice_indices") or [])]
    if not indices:
        if flat_index is not None or len(data) > 1:
            indices = [flat_index or 1]  # one slice through time
        else:  # up to six slices spread over the axis
            indices = sorted(
                {int(round(v)) for v in np.linspace(1, limit, min(limit, 6))}
            )
    panels = [(values, meta, index) for values, meta in data for index in indices]
    if len(panels) > MAX_PANELS:
        raise ToolError(
            f"{len(data)} report steps x {len(indices)} slices = {len(panels)} panels; at most "
            f"{MAX_PANELS} fit in one figure. Give fewer report_steps or slice_indices."
        )

    drawn = []
    for values, meta, index in panels:
        polys, gidx, labels = grid.slice_polygons(axis, index)
        vals = values[gidx]
        keep = ~np.isnan(vals)
        drawn.append((polys[keep], vals[keep], meta, index))
    hlabel, vlabel = labels
    everything = np.concatenate([d[1] for d in drawn])
    if everything.size == 0:
        raise ToolError(f"No active cells in slices {axis.upper()}={indices}")
    norm = _color_norm(everything, arguments)
    cmap = arguments.get("colormap") or "viridis"

    grid_layout = (
        len(data) > 1 and len(indices) > 1
    )  # rows: report steps, columns: slices
    n = len(drawn)
    ncols = (
        len(indices)
        if grid_layout
        else min(n, int(arguments.get("columns") or (3 if axis == "k" else 2)))
    )
    nrows = -(-n // ncols)
    pts = np.concatenate([d[0].reshape(-1, 2) for d in drawn if len(d[0])])
    hspan, vspan = float(np.ptp(pts[:, 0])) or 1.0, float(np.ptp(pts[:, 1])) or 1.0
    equal = bool(arguments.get("equal_aspect", False))
    ratio = vspan / hspan if equal else (1.0 if axis == "k" else 0.45)
    width = float(arguments.get("width_inches") or 12.0)
    cell_w = (width - 1.2) / ncols
    fig = results._figure(
        width, min(20.0, nrows * (cell_w * min(ratio, 1.5) + 0.5) + 0.8)
    )
    axes = fig.subplots(nrows, ncols, sharex=True, sharey=True, squeeze=False)
    many_steps, many_slices = len(data) > 1, len(indices) > 1
    wells_shown: set[str] = set()
    for ax, (polys, vals, meta, index) in zip(axes.flat, drawn):
        outline = arguments.get("show_grid", True) and len(vals) * n <= MAX_OUTLINED
        ax.add_collection(
            PolyCollection(
                polys,
                array=vals,
                cmap=cmap,
                norm=norm,
                edgecolors="k" if outline else "face",
                linewidths=0.1,
            )
        )
        ax.autoscale_view()
        well_step = _well_step(res, meta)
        if arguments.get("show_wells", True) and well_step is not None:
            wells_shown.update(
                _slice_wells(ax, grid, res.wells(well_step), axis, index, label=n <= 6)
            )
        if equal:
            ax.set_aspect("equal")
        parts = (
            [f"{axis.upper()}={index}"] if many_slices or not many_steps else []
        ) + (
            [f"step {meta['report_step']}, {meta['date']}"]
            if many_steps and "report_step" in meta
            else []
        )
        ax.set_title(", ".join(parts), fontsize=9)
    if axis != "k":
        axes[0, 0].invert_yaxis()  # shared: depth increases downwards in every panel
    for ax in axes.flat[n:]:
        ax.set_visible(False)
    lu = grid.length_unit
    fig.supxlabel(f"{hlabel} [{lu}]", fontsize=9)
    fig.supylabel(f"{vlabel} [{lu}]", fontsize=9)
    unit = cell_unit(name, res.unit_system)
    fig.colorbar(ScalarMappable(norm=norm, cmap=cmap), ax=axes, shrink=0.8).set_label(
        name + (f" [{unit}]" if unit else "")
    )
    first = drawn[0][2]
    what = (
        f"{axis.upper()}={indices[0]}" if not many_slices else f"{axis.upper()} slices"
    ) + (", " + _when(first) if not many_steps else "")
    fig.suptitle(arguments.get("title") or f"{base.name}: {name}, {what}", fontsize=10)

    tag = f"{axis.upper()}{'-'.join(map(str, indices[:6]))}"
    if "report_step" in first:
        tag += "_" + "-".join(str(d[1]["report_step"]) for d in data[:6])
    path = _png_path(arguments, base.parent / f"{base.name}_{name}_slices_{tag}.png")
    png = results._save(fig, path)
    result = {
        "case": str(base),
        "image_file": str(path),
        "array": name,
        "source": first["source"],
        "unit": unit,
        "slice_axis": axis,
        "slice_indices": indices,
        "plane": f"{hlabel}-{vlabel}",
        "report_steps": [
            res.step_info(d[1]["report_step"]) for d in data if "report_step" in d[1]
        ],
        "panels": n,
        "grid_dims": grid.dims,
        "value_range": [float(everything.min()), float(everything.max())],
        "color_range": [float(norm.vmin), float(norm.vmax)],
        "wells_shown": sorted(wells_shown),
    }
    if note and flat_index is not None:
        result["note"] = note
    return result, png


# ---------------------------------------------------------------------------
# 3D
# ---------------------------------------------------------------------------

# Brightness of the faces across k, j and i: a fixed, cheap shading that shows the block shapes.
FACE_SHADE = (1.0, 0.72, 0.86)


def _exterior_faces(
    grid: Grid, selected: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The faces of the selected cells (bool, shape nz, ny, nx) that no selected cell covers:
    vertices (n, 4, 3), the global index of the cell of each face and its shade."""
    nx, ny, nz = grid.dims
    padded = np.pad(selected, 1)
    index = np.arange(grid.nglobal).reshape(nz, ny, nx)
    ring = ((0, 0), (0, 1), (1, 1), (1, 0))
    verts, cells, shades = [], [], []
    for dim in range(3):
        for side in (0, 1):
            neighbour = [slice(1, -1)] * 3
            neighbour[dim] = slice(0, -2) if side == 0 else slice(2, None)
            exposed = selected & ~padded[tuple(neighbour)]
            if not exposed.any():
                continue
            quad = []
            for a, b in ring:
                corner = [a, b]
                corner.insert(dim, side)  # (top/bottom, front/back, left/right)
                t, f, l = corner
                quad.append(
                    np.stack(
                        [
                            c[:, t, :, f, :, l][exposed]
                            for c in (grid.x, grid.y, grid.z)
                        ],
                        axis=-1,
                    )
                )
            verts.append(np.stack(quad, axis=1))
            cells.append(index[exposed])
            shades.append(np.full(len(cells[-1]), FACE_SHADE[dim]))
    return np.concatenate(verts), np.concatenate(cells), np.concatenate(shades)


def tool_plot_grid_3d(
    arguments: dict[str, Any], runs: dict[str, Any]
) -> tuple[dict[str, Any], bytes]:
    from matplotlib.cm import ScalarMappable  # noqa: PLC0415
    from matplotlib import colormaps  # noqa: PLC0415
    from mpl_toolkits.mplot3d.art3d import Poly3DCollection  # noqa: PLC0415

    base = case_base(arguments, runs)
    res = Results(base)
    grid = res.grid
    assert grid is not None
    nx, ny, nz = grid.dims
    name = str(arguments.get("array") or "").upper()
    if not name:
        raise ToolError(
            'array is required, e.g. "PRESSURE" or "PORO" (see output_inventory)'
        )
    values, meta = res.cell_array(name, arguments.get("report_step"))

    # Which cells: active, inside the box, and with the (filter) array inside the cutoffs.
    selected = ~np.isnan(values)
    filters = []
    box = arguments.get("box")
    if box is not None:
        if len(box) != 6:
            raise ToolError("box must be [i1, i2, j1, j2, k1, k2] (1-based, inclusive)")
        i1, i2, j1, j2, k1, k2 = (int(v) for v in box)
        if not (1 <= i1 <= i2 <= nx and 1 <= j1 <= j2 <= ny and 1 <= k1 <= k2 <= nz):
            raise ToolError(f"box {box} invalid for grid {grid.dims}")
        inside = np.zeros((nz, ny, nx), dtype=bool)
        inside[k1 - 1 : k2, j1 - 1 : j2, i1 - 1 : i2] = True
        selected &= inside.reshape(-1)
        filters.append(f"I {i1}-{i2}, J {j1}-{j2}, K {k1}-{k2}")
    lo, hi = arguments.get("min_value"), arguments.get("max_value")
    filter_name = str(arguments.get("filter_array") or name).upper()
    if lo is not None or hi is not None:
        by = (
            values
            if filter_name == name
            else res.cell_array(filter_name, arguments.get("report_step"))[0]
        )
        with np.errstate(invalid="ignore"):
            if lo is not None:
                selected &= by >= float(lo)
            if hi is not None:
                selected &= by <= float(hi)
        filters.append(
            " <= ".join(
                ([f"{float(lo):g}"] if lo is not None else [])
                + [filter_name]
                + ([f"{float(hi):g}"] if hi is not None else [])
            )
        )
    elif arguments.get("filter_array"):
        raise ToolError("filter_array needs min_value and/or max_value")
    if not selected.any():
        stats = results._stats(values)
        raise ToolError(
            f"No cells left after {filters}. {name} is between {stats.get('min')} and "
            f"{stats.get('max')} in the active cells of grid {grid.dims}."
        )

    verts, cells, shades = _exterior_faces(grid, selected.reshape(nz, ny, nx))
    if len(verts) > MAX_3D_FACES:
        raise ToolError(
            f"{int(selected.sum())} cells with {len(verts)} visible faces are too many to draw "
            f"(limit {MAX_3D_FACES}); narrow the selection with box, min_value or max_value."
        )
    vals = values[cells]
    norm = _color_norm(values[selected], arguments)
    cmap = colormaps[arguments.get("colormap") or "viridis"]
    colors = cmap(norm(vals))
    colors[:, :3] *= shades[:, None]

    width = float(arguments.get("width_inches") or 10.0)
    fig = results._figure(width, width * 0.72)
    ax = fig.add_subplot(projection="3d")
    outline = arguments.get("show_grid", True) and len(verts) <= MAX_OUTLINED
    ax.add_collection3d(
        Poly3DCollection(
            verts,
            facecolors=colors,
            edgecolors=(0, 0, 0, 0.35) if outline else colors,
            linewidths=0.2 if outline else 0.0,
        )
    )
    lows, highs = verts.reshape(-1, 3).min(axis=0), verts.reshape(-1, 3).max(axis=0)
    spans = np.where(highs > lows, highs - lows, 1.0)
    # Reservoirs are thin: stretch depth until the model is about a third as high as it is wide.
    exaggeration = arguments.get("z_exaggeration")
    exaggeration = (
        max(1.0, 0.3 * float(max(spans[:2])) / float(spans[2]))
        if exaggeration is None
        else float(exaggeration)
    )
    if exaggeration <= 0:
        raise ToolError("z_exaggeration must be positive")
    aspect = np.array([spans[0], spans[1], spans[2] * exaggeration])
    ax.set_box_aspect(np.maximum(aspect / aspect.max(), 0.08), zoom=1.1)

    wells_drawn = []
    top = lows[2] - 0.08 * spans[2]
    well_step = _well_step(res, meta)
    if arguments.get("show_wells", True) and well_step is not None:
        cx, cy, cz = (a.reshape(-1) for a in grid.centers())
        for well in _select_wells(res.wells(well_step), arguments.get("wells")):
            if not well["connections"]:
                continue
            g = _global_index(grid, well["connections"])
            color = WELL_COLORS[well.get("type", "unknown")]
            # Wells are drawn on top of the cells: matplotlib cannot hide a line behind part of a surface.
            ax.plot(
                np.concatenate([cx[g[:1]], cx[g]]),
                np.concatenate([cy[g[:1]], cy[g]]),
                np.concatenate([[top], cz[g]]),
                "-",
                color=color,
                lw=1.8,
                zorder=10,
            )
            ax.plot(cx[g], cy[g], cz[g], "o", color=color, ms=2.5, zorder=10)
            ax.text(
                cx[g[0]],
                cy[g[0]],
                top,
                " " + well["name"],
                fontsize=8,
                color=color,
                weight="bold",
                zorder=11,
                path_effects=_outline(),
            )
            wells_drawn.append(well["name"])
            lows = np.minimum(lows, [cx[g].min(), cy[g].min(), top])
            highs = np.maximum(highs, [cx[g].max(), cy[g].max(), cz[g].max()])

    ax.set_xlim(lows[0], highs[0])
    ax.set_ylim(lows[1], highs[1])
    ax.set_zlim(highs[2], lows[2])  # depth increases downwards
    elevation = float(arguments.get("elevation", 25.0))
    azimuth = float(arguments.get("azimuth", -60.0))
    ax.view_init(elev=elevation, azim=azimuth)
    lu = grid.length_unit
    ax.set_xlabel(f"x [{lu}]", fontsize=8)
    ax.set_ylabel(f"y [{lu}]", fontsize=8)
    ax.set_zlabel(f"depth [{lu}]", fontsize=8)
    ax.tick_params(labelsize=7)
    unit = cell_unit(name, res.unit_system)
    fig.colorbar(
        ScalarMappable(norm=norm, cmap=cmap), ax=ax, shrink=0.6, pad=0.08
    ).set_label(name + (f" [{unit}]" if unit else ""))
    title = f"{base.name}: {name}, {_when(meta)}" + (
        f"\n{'; '.join(filters)}" if filters else ""
    )
    ax.set_title(arguments.get("title") or title, fontsize=10)

    tag = f"_{meta['report_step']}" if "report_step" in meta else "_INIT"
    path = _png_path(arguments, base.parent / f"{base.name}_{name}{tag}_3D.png")
    png = results._save(fig, path)
    shown = values[selected]
    return {
        "case": str(base),
        "image_file": str(path),
        "array": name,
        **meta,
        "unit": unit,
        "grid_dims": grid.dims,
        "cells_shown": int(selected.sum()),
        "active_cells": grid.nactive,
        "faces_drawn": int(len(verts)),
        "filters": filters,
        "value_range": [float(shown.min()), float(shown.max())],
        "color_range": [float(norm.vmin), float(norm.vmax)],
        "view": {
            "elevation": elevation,
            "azimuth": azimuth,
            "z_exaggeration": round(exaggeration, 3),
        },
        "wells_shown": wells_drawn,
    }, png
