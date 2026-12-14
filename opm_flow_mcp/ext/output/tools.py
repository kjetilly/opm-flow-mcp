"""The output tools as the server offers them: inventory and extraction of the output files
of a simulation, and plots of them. Each hands its arguments to an implementation in results.py
or plots.py. register() adds them to the server."""

from __future__ import annotations

import base64
import json
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, ImageContent, TextContent
from pydantic import Field

from ...simulation import RUNS
from ...tools.common import DeckLocator, OutputDirLocator, RunLocator, drop_none, invoke
from . import plots, results

# ---------------------------------------------------------------------------
# Inventory and data extraction (results.py)
# ---------------------------------------------------------------------------

CasePath = Annotated[
    str | None,
    Field(
        description="A local case file (e.g. /out/CASE.EGRID or /out/CASE.UNRST), the case base "
        "path without suffix, or a directory holding exactly one EGRID "
        "(alternative to run_id)."
    ),
]
ReportStep = Annotated[
    int | None,
    Field(
        description="Restart report step (see output_inventory); default: the last one. "
        "Negative values count from the end (-1 = last)."
    ),
]
SliceAxis = Annotated[
    str | None,
    Field(
        description="'k' = x-y map of layer K, 'j' = x-z section of row J, 'i' = y-z section of column I."
    ),
]
SliceIndex = Annotated[
    int | None, Field(description="1-based index of the slice along slice_axis.")
]
OutputFile = Annotated[
    str | None, Field(description="Write the data to this file (.csv, .json or .npz).")
]
MaxInline = Annotated[
    int,
    Field(
        description="Largest number of values returned in the response; bigger results need output_file."
    ),
]


def _with_runs(impl: Any) -> Any:
    return lambda args: impl(args, RUNS)


def _image_result(
    result: dict[str, Any], png: bytes, include_image: bool
) -> CallToolResult:
    content: list[Any] = [TextContent(text=json.dumps(result, indent=2, default=str))]
    if include_image:
        content.append(
            ImageContent(
                data=base64.b64encode(png).decode("ascii"), mime_type="image/png"
            )
        )
    return CallToolResult(content=content, structured_content=result)


def _plot_impl(impl: Any) -> Any:
    """Plot implementations return (metadata, png); keep the bytes out of the logged result."""

    def run(args: dict[str, Any]) -> dict[str, Any]:
        meta, png = impl(args, RUNS)
        meta["image_bytes"] = len(png)
        meta["_png"] = png
        return meta

    return run


async def output_inventory(
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    summary_pattern: Annotated[
        str | None,
        Field(
            description="Only list summary keys matching this pattern, e.g. 'F*', 'W*:PROD'."
        ),
    ] = None,
    max_keys: Annotated[
        int, Field(description="Maximum number of summary keys to list.")
    ] = 300,
) -> dict[str, Any]:
    """List what a simulation's output files contain, before extracting or plotting.

    Returns the output files found, the unit system, grid dimensions (and whether the model
    is 2D, with the slice to plot), static INIT arrays (PORO, PERMX, DEPTH, ...), restart
    report steps with dates and days, the cell arrays in the last restart step (PRESSURE,
    SWAT, SGAS, RS, ...), wells and connections, as available. Summary keys are listed
    only when SMSPEC is present.
    """
    args = drop_none(
        run_id=run_id,
        case_path=case_path,
        deck_path=deck_path,
        output_dir=output_dir,
        summary_pattern=summary_pattern,
        max_keys=max_keys,
    )
    return await invoke(
        "output_inventory", _with_runs(results.tool_output_inventory), args
    )


async def extract_summary(
    keys: Annotated[
        list[str],
        Field(
            description='Summary keys; wildcards allowed, e.g. ["FOPR", "FOPT", "WBHP:*", "WOPR:PROD"].'
        ),
    ],
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    report_steps_only: Annotated[
        bool,
        Field(description="Only values at report steps instead of every time step."),
    ] = False,
    output_file: OutputFile = None,
    max_inline_values: MaxInline = results.DEFAULT_MAX_INLINE_VALUES,
) -> dict[str, Any]:
    """Extract summary time series from SMSPEC/UNSMRY or, with the opm reader, ESMRY.

    Returns time in days, ISO dates, units, values and per-key statistics (min/max/mean/
    first/last). With output_file, also writes a table with TIME, DATE and one column per
    key (.csv, .json or .npz) for use in other tools.
    """
    args = drop_none(
        keys=keys,
        run_id=run_id,
        case_path=case_path,
        deck_path=deck_path,
        output_dir=output_dir,
        report_steps_only=report_steps_only,
        output_file=output_file,
        max_inline_values=max_inline_values,
    )
    return await invoke(
        "extract_summary", _with_runs(results.tool_extract_summary), args
    )


async def extract_cell_data(
    arrays: Annotated[
        list[str],
        Field(
            description='Cell arrays, e.g. ["PRESSURE", "SWAT", "SOIL", "PORO", "PERMX"]. '
            "Restart (UNRST) arrays are used when present, otherwise INIT arrays; SOIL is "
            "derived from SWAT/SGAS if not stored."
        ),
    ],
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    report_step: ReportStep = None,
    report_steps: Annotated[
        list[int] | str | None,
        Field(
            description='Several report steps (list) or "all"; columns become NAME@STEP.'
        ),
    ] = None,
    cells: Annotated[
        list[list[int]] | None, Field(description="Cells as [[i, j, k], ...], 1-based.")
    ] = None,
    box: Annotated[
        list[int] | None,
        Field(description="Box [i1, i2, j1, j2, k1, k2], 1-based and inclusive."),
    ] = None,
    slice_axis: SliceAxis = None,
    slice_index: SliceIndex = None,
    include_inactive: Annotated[
        bool,
        Field(
            description="Include inactive cells (as empty values) in box/slice selections."
        ),
    ] = False,
    include_coordinates: Annotated[
        bool, Field(description="Add cell centre X, Y and DEPTH columns.")
    ] = True,
    output_file: OutputFile = None,
    max_inline_values: MaxInline = results.DEFAULT_MAX_INLINE_VALUES,
) -> dict[str, Any]:
    """Extract per-cell simulation results (restart or INIT arrays) as a table.

    Select cells with cells, box, or slice_axis/slice_index; by default all active cells are
    returned. Each row has one-based I, J, K, zero-based ACTIVE_INDEX (-1 if inactive),
    optional cell centre coordinates and array values. Includes statistics, units where
    known and the report step, date and day for restart arrays.
    With output_file, the table is written as .csv, .json or .npz.
    """
    args = drop_none(
        arrays=arrays,
        run_id=run_id,
        case_path=case_path,
        deck_path=deck_path,
        output_dir=output_dir,
        report_step=report_step,
        report_steps=report_steps,
        cells=cells,
        box=box,
        slice_axis=slice_axis,
        slice_index=slice_index,
        include_inactive=include_inactive,
        include_coordinates=include_coordinates,
        output_file=output_file,
        max_inline_values=max_inline_values,
    )
    return await invoke(
        "extract_cell_data", _with_runs(results.tool_extract_cell_data), args
    )


async def plot_cell_property(
    array: Annotated[
        str,
        Field(
            description="Cell array to plot, e.g. PRESSURE, SWAT, SGAS, SOIL, PORO, PERMX."
        ),
    ],
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    report_step: ReportStep = None,
    slice_axis: SliceAxis = None,
    slice_index: SliceIndex = None,
    output_file: Annotated[
        str | None,
        Field(
            description="PNG path; default <output dir>/<CASE>_<ARRAY>_<STEP>_<AXIS><INDEX>.png."
        ),
    ] = None,
    colormap: Annotated[
        str | None, Field(description="Matplotlib colormap name (default viridis).")
    ] = None,
    vmin: Annotated[
        float | None, Field(description="Lower colour limit (default: data minimum).")
    ] = None,
    vmax: Annotated[
        float | None, Field(description="Upper colour limit (default: data maximum).")
    ] = None,
    log_scale: Annotated[
        bool, Field(description="Logarithmic colour scale (e.g. for permeability).")
    ] = False,
    equal_aspect: Annotated[
        bool, Field(description="Use true 1:1 geometry instead of a stretched axis.")
    ] = False,
    show_grid: Annotated[bool, Field(description="Draw cell outlines.")] = True,
    show_wells: Annotated[
        bool, Field(description="Mark well connections that lie in the slice.")
    ] = True,
    title: Annotated[
        str | None,
        Field(description="Plot title (default: case, array, slice and date)."),
    ] = None,
    include_image: Annotated[
        bool,
        Field(
            description="Return the PNG in the response as well as writing it to disk."
        ),
    ] = True,
) -> CallToolResult:
    """Plot a cell property on a 2D simulation, or on a 2D slice of a 3D simulation, as a PNG.

    For 2D models (NX, NY or NZ equal to 1) the flat direction is detected automatically.
    For 3D models choose slice_axis 'k' (map of a layer), 'j' (x-z cross-section) or 'i'
    (y-z cross-section) and a 1-based slice_index; without them layer K=1 is plotted.
    Cells are drawn with their real corner-point geometry, inactive cells are left blank
    and depth increases downwards in cross-sections. Returns the image and its file path.
    """
    args = drop_none(
        array=array,
        run_id=run_id,
        case_path=case_path,
        deck_path=deck_path,
        output_dir=output_dir,
        report_step=report_step,
        slice_axis=slice_axis,
        slice_index=slice_index,
        output_file=output_file,
        colormap=colormap,
        vmin=vmin,
        vmax=vmax,
        log_scale=log_scale,
        equal_aspect=equal_aspect,
        show_grid=show_grid,
        show_wells=show_wells,
        title=title,
    )
    result = await invoke(
        "plot_cell_property", _plot_impl(results.tool_plot_cell_property), args
    )
    png = result.pop("_png")
    return _image_result(result, png, include_image)


async def plot_summary(
    keys: Annotated[
        list[str],
        Field(
            description='Summary keys to plot; wildcards allowed, e.g. ["FOPR", "WBHP:*"].'
        ),
    ],
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    report_steps_only: Annotated[
        bool, Field(description="Only plot values at report steps.")
    ] = False,
    x_axis_dates: Annotated[
        bool, Field(description="Use calendar dates on the x axis instead of days.")
    ] = False,
    output_file: Annotated[
        str | None,
        Field(description="PNG path; default <output dir>/<CASE>_summary_<KEYS>.png."),
    ] = None,
    title: Annotated[str | None, Field(description="Plot title.")] = None,
    include_image: Annotated[
        bool,
        Field(
            description="Return the PNG in the response as well as writing it to disk."
        ),
    ] = True,
) -> CallToolResult:
    """Plot summary time series as a PNG, one panel per unit (rates, pressures, ratios, ...)."""
    args = drop_none(
        keys=keys,
        run_id=run_id,
        case_path=case_path,
        deck_path=deck_path,
        output_dir=output_dir,
        report_steps_only=report_steps_only,
        x_axis_dates=x_axis_dates,
        output_file=output_file,
        title=title,
    )
    result = await invoke("plot_summary", _plot_impl(results.tool_plot_summary), args)
    png = result.pop("_png")
    return _image_result(result, png, include_image)


Colormap = Annotated[
    str | None, Field(description="Matplotlib colormap name (default viridis).")
]
VMin = Annotated[
    float | None, Field(description="Lower colour limit (default: data minimum).")
]
VMax = Annotated[
    float | None, Field(description="Upper colour limit (default: data maximum).")
]
LogScale = Annotated[
    bool, Field(description="Logarithmic colour scale (e.g. for permeability).")
]
IncludeImage = Annotated[
    bool,
    Field(description="Return the PNG in the response as well as writing it to disk."),
]
WellPatterns = Annotated[
    list[str] | None,
    Field(
        description='Well names; wildcards allowed, e.g. ["PROD*", "INJ1"]. Default: all.'
    ),
]
PlotTitle = Annotated[str | None, Field(description="Plot title.")]


async def _plot(
    tool: str, impl: Any, args: dict[str, Any], include_image: bool
) -> CallToolResult:
    result = await invoke(tool, _plot_impl(impl), args)
    png = result.pop("_png")
    return _image_result(result, png, include_image)


async def plot_well_curves(
    vectors: Annotated[
        list[str] | None,
        Field(
            description='Well summary vectors without the well name, e.g. ["WOPR", "WWCT", "WBHP"]. '
            "Default: the rates WOPR, WWPR, WGPR, WWIR, WGIR and WBHP, leaving out those "
            "that are zero for every well."
        ),
    ] = None,
    wells: WellPatterns = None,
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    report_steps_only: Annotated[
        bool, Field(description="Only plot values at report steps.")
    ] = False,
    x_axis_dates: Annotated[
        bool, Field(description="Use calendar dates on the x axis instead of days.")
    ] = False,
    log_scale: Annotated[bool, Field(description="Logarithmic y axes.")] = False,
    output_file: Annotated[
        str | None,
        Field(description="PNG path; default <output dir>/<CASE>_wells_<VECTORS>.png."),
    ] = None,
    title: PlotTitle = None,
    include_image: IncludeImage = True,
) -> CallToolResult:
    """Plot well curves as a PNG: one panel per summary vector, one line per well.

    Compares wells with each other (rates, bottom hole pressure, water cut, ...): every well
    keeps its colour in all panels. Use plot_summary instead for arbitrary summary keys.
    Returns the image, its file path, the units and the last value of every curve.
    """
    args = drop_none(
        vectors=vectors,
        wells=wells,
        run_id=run_id,
        case_path=case_path,
        deck_path=deck_path,
        output_dir=output_dir,
        report_steps_only=report_steps_only,
        x_axis_dates=x_axis_dates,
        log_scale=log_scale,
        output_file=output_file,
        title=title,
    )
    return await _plot(
        "plot_well_curves", plots.tool_plot_well_curves, args, include_image
    )


async def plot_well_placement(
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    report_step: ReportStep = None,
    wells: WellPatterns = None,
    array: Annotated[
        str | None,
        Field(
            description="Cell array to colour the map with, e.g. PERMX, PORO, SOIL, PRESSURE "
            "(default: none, a plain outline of the grid)."
        ),
    ] = None,
    layer: Annotated[
        int | None,
        Field(
            description="1-based layer K whose cells make up the map (default: the topmost active cell "
            "of each column)."
        ),
    ] = None,
    colormap: Colormap = None,
    vmin: VMin = None,
    vmax: VMax = None,
    log_scale: LogScale = False,
    equal_aspect: Annotated[
        bool | None,
        Field(
            description="True 1:1 geometry (default: yes for a map, no for a section)."
        ),
    ] = None,
    show_grid: Annotated[bool, Field(description="Draw cell outlines.")] = True,
    show_labels: Annotated[bool, Field(description="Write the well names.")] = True,
    output_file: Annotated[
        str | None,
        Field(
            description="PNG path; default <output dir>/<CASE>_wells_<STEP>[_<ARRAY>].png."
        ),
    ] = None,
    title: PlotTitle = None,
    include_image: IncludeImage = True,
) -> CallToolResult:
    """Plot where the wells are, as a PNG map of the grid seen from above.

    Every well with connections at the report step (default: the last) is drawn at its well
    head, with its path through the connected cells (so deviated and horizontal wells show),
    its name, its type (producer, water / gas / oil injector) and whether it is open or shut.
    The map can be coloured with a cell array. For a 2D cross-section model (NY or NX equal
    to 1) the section is drawn instead, with the wells coming down from the top. Returns the
    image, its file path and the type, status, head cell and position of every well.
    """
    args = drop_none(
        run_id=run_id,
        case_path=case_path,
        deck_path=deck_path,
        output_dir=output_dir,
        report_step=report_step,
        wells=wells,
        array=array,
        layer=layer,
        colormap=colormap,
        vmin=vmin,
        vmax=vmax,
        log_scale=log_scale,
        equal_aspect=equal_aspect,
        show_grid=show_grid,
        show_labels=show_labels,
        output_file=output_file,
        title=title,
    )
    return await _plot(
        "plot_well_placement", plots.tool_plot_well_placement, args, include_image
    )


async def plot_cell_slices(
    array: Annotated[
        str,
        Field(
            description="Cell array to plot, e.g. PRESSURE, SWAT, SGAS, SOIL, PORO, PERMX."
        ),
    ],
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    slice_axis: SliceAxis = None,
    slice_indices: Annotated[
        list[int] | None,
        Field(
            description="1-based indices of the slices along slice_axis. Default: up to six spread over "
            "the axis, or one slice when several report steps are given."
        ),
    ] = None,
    report_step: ReportStep = None,
    report_steps: Annotated[
        list[int] | str | None,
        Field(
            description='Several report steps (list) or "all", to follow a slice through time.'
        ),
    ] = None,
    colormap: Colormap = None,
    vmin: VMin = None,
    vmax: VMax = None,
    log_scale: LogScale = False,
    equal_aspect: Annotated[
        bool, Field(description="Use true 1:1 geometry instead of stretched axes.")
    ] = False,
    show_grid: Annotated[bool, Field(description="Draw cell outlines.")] = True,
    show_wells: Annotated[
        bool, Field(description="Mark well connections that lie in each slice.")
    ] = True,
    columns: Annotated[
        int | None, Field(description="Number of panels per row.", ge=1)
    ] = None,
    output_file: Annotated[
        str | None,
        Field(
            description="PNG path; default <output dir>/<CASE>_<ARRAY>_slices_<...>.png."
        ),
    ] = None,
    title: PlotTitle = None,
    include_image: IncludeImage = True,
) -> CallToolResult:
    """Plot several slices of a cell property in one PNG, all on the same colour scale.

    Give slice_indices to compare layers or cross-sections at one report step, report_steps
    to follow one slice through time (a flood front, a gas cap), or both for a grid of panels
    with one row per report step and one column per slice (at most 24 panels). slice_axis is
    'k' (maps of layers), 'j' (x-z sections) or 'i' (y-z sections), as in plot_cell_property.
    Returns the image, its file path, and the value and colour ranges.
    """
    args = drop_none(
        array=array,
        run_id=run_id,
        case_path=case_path,
        deck_path=deck_path,
        output_dir=output_dir,
        slice_axis=slice_axis,
        slice_indices=slice_indices,
        report_step=report_step,
        report_steps=report_steps,
        colormap=colormap,
        vmin=vmin,
        vmax=vmax,
        log_scale=log_scale,
        equal_aspect=equal_aspect,
        show_grid=show_grid,
        show_wells=show_wells,
        columns=columns,
        output_file=output_file,
        title=title,
    )
    return await _plot(
        "plot_cell_slices", plots.tool_plot_cell_slices, args, include_image
    )


async def plot_grid_3d(
    array: Annotated[
        str,
        Field(
            description="Cell array to colour the cells with, e.g. PRESSURE, SOIL, PERMX."
        ),
    ],
    run_id: RunLocator = None,
    case_path: CasePath = None,
    deck_path: DeckLocator = None,
    output_dir: OutputDirLocator = None,
    report_step: ReportStep = None,
    box: Annotated[
        list[int] | None,
        Field(
            description="Only the cells in the box [i1, i2, j1, j2, k1, k2], 1-based and inclusive: cuts "
            "the model open."
        ),
    ] = None,
    min_value: Annotated[
        float | None,
        Field(description="Cutoff: only cells whose value is at least this."),
    ] = None,
    max_value: Annotated[
        float | None,
        Field(description="Cutoff: only cells whose value is at most this."),
    ] = None,
    filter_array: Annotated[
        str | None,
        Field(
            description="Apply min_value / max_value to this cell array instead of to the plotted one, "
            "e.g. plot PRESSURE where SGAS >= 0.1."
        ),
    ] = None,
    colormap: Colormap = None,
    vmin: VMin = None,
    vmax: VMax = None,
    log_scale: LogScale = False,
    elevation: Annotated[
        float, Field(description="Camera angle above the horizontal, in degrees.")
    ] = 25.0,
    azimuth: Annotated[
        float, Field(description="Camera rotation about the vertical axis, in degrees.")
    ] = -60.0,
    z_exaggeration: Annotated[
        float | None,
        Field(
            description="Vertical stretch (default: chosen so that the model is about a third as high "
            "as it is wide; 1 = true scale).",
            gt=0,
        ),
    ] = None,
    show_grid: Annotated[bool, Field(description="Draw cell outlines.")] = True,
    show_wells: Annotated[
        bool, Field(description="Draw the wells and their names.")
    ] = True,
    wells: WellPatterns = None,
    output_file: Annotated[
        str | None,
        Field(
            description="PNG path; default <output dir>/<CASE>_<ARRAY>_<STEP>_3D.png."
        ),
    ] = None,
    title: PlotTitle = None,
    include_image: IncludeImage = True,
) -> CallToolResult:
    """Plot a 3D view of the grid, coloured by a cell property, as a PNG.

    Shows the outer faces of the selected cells with their real corner-point geometry. Without
    a selection that is the whole model; box cuts it open by index ranges, and min_value /
    max_value keep only the cells in a value range (of filter_array when given), e.g. the gas
    cap (SGAS >= 0.1) or the high-permeability bodies. Turn the view with elevation and
    azimuth. Depth increases downwards and is stretched by z_exaggeration. Wells are drawn on
    top of the cells. Returns the image, its file path, the number of cells shown and the view.
    """
    args = drop_none(
        array=array,
        run_id=run_id,
        case_path=case_path,
        deck_path=deck_path,
        output_dir=output_dir,
        report_step=report_step,
        box=box,
        min_value=min_value,
        max_value=max_value,
        filter_array=filter_array,
        colormap=colormap,
        vmin=vmin,
        vmax=vmax,
        log_scale=log_scale,
        elevation=elevation,
        azimuth=azimuth,
        z_exaggeration=z_exaggeration,
        show_grid=show_grid,
        show_wells=show_wells,
        wells=wells,
        output_file=output_file,
        title=title,
    )
    return await _plot("plot_grid_3d", plots.tool_plot_grid_3d, args, include_image)


TOOLS = (
    output_inventory,
    extract_summary,
    extract_cell_data,
    plot_cell_property,
    plot_summary,
    plot_well_curves,
    plot_well_placement,
    plot_cell_slices,
    plot_grid_3d,
)
TOOL_NAMES = tuple(tool.__name__ for tool in TOOLS)


def register(server: MCPServer) -> None:
    """Add the output tools to the server."""
    for tool in TOOLS:
        server.tool()(tool)
