# Simulations on this machine

These tools run on the machine hosting the MCP server. Use absolute paths for
decks and outputs because the harness chooses the server's working directory.
For queued or remote runs see [Jobs and clusters](clusters.md).

## Validating a deck

Call `validate_deck` with `deck_path`. It runs the local `opmi` executable from
opm-common and checks the same input stages that Flow uses, without simulating.
The default `timeout_seconds` is 600. An invalid deck is a normal tool result with
`valid=false`. A missing file or a timeout is a tool error.

The result includes `validator`, `return_code`, `stages_completed`, `failed_stage`,
`errors`, `log_messages` and `timings_s`. For `opmi`, success requires exit code zero
and a completion marker. The last stage marker identifies where a failure occurred,
when available.

```mermaid
flowchart TD
    A([deck_path]) --> B{file exists?}
    B -- no --> E1[/ToolError: Deck file not found/]
    B -- yes --> P["parse_deck<br/>Parser::parseFile"]
    P -- ok --> S["eclipse_state<br/>grid, properties, PVT"]
    S -- ok --> SC["schedule<br/>wells, controls, events"]
    SC -- ok --> SU["summary_config<br/>SUMMARY section"]
    SU -- ok --> OK([valid = true])
    P -- error --> F
    S -- error --> F
    SC -- error --> F
    SU -- error --> F
    F([valid = false<br/>failed_stage + errors])
```

If `opmi` is missing or not executable, validation can fall back to a local Flow
dry run. The server directs output to a temporary directory and removes it afterwards.

```sh
flow --enable-dry-run=true --output-mode=none --enable-ecl-output=false --output-dir=/path/to/scratch /path/to/CASE.DATA
```

The result identifies `"validator": "flow dry run"`. A zero exit code completes
the single stage `flow_dry_run`. On failure, `errors` contains diagnostic paragraphs
or up to the last 4,000 characters of output. If
[local runs are disabled](configuration.md#the-local-section), validation requires
local `opmi` and a locally readable deck. It never submits a validation job.

## Running flow

Use `flow_options` to search the output of `flow --help-all`. For example,
`pattern="threads"` matches option names and descriptions case-insensitively.
Results include the option name, type, description and default where available.
`where="local"` selects local Flow and `where="cluster"` selects the executable
used by `submit_job`. The default is local unless local runs are disabled.

Call `run_deck` with a `deck_path`. These example arguments start a background run.

```json
{
  "deck_path": "/models/CASE.DATA",
  "output_dir": "/results/CASE",
  "extra_args": ["--threads-per-process=2"]
}
```

The server starts Flow from the deck's directory. It creates `output_dir` if
needed, or chooses a fresh directory under [`OPM_MCP_WORKDIR`](configuration.md#environment-variables)
if omitted. Each `extra_args` entry must start with `--`. Use `--name=value` for
options with values and the dedicated `output_dir` argument for the output path.

The response includes `run_id`, `pid`, `output_dir`, `dbg_file`, `stdout_log` and the
command. Flow's stdout and stderr go to `<CASE>.flow_stdout.log`. A background thread
records its exit. With `wait=true`, the call waits for the process and returns a
nested `status`. If the wait times out (default 3,600 seconds), the response includes
a note and the run continues. Poll with `simulation_status`.

`cancel_run` takes a `run_id`. On systems with process groups it sends SIGTERM to
Flow's group, then SIGKILL if Flow is still running after ten seconds. On Windows it
targets the Flow process directly. Already exited runs and files written so far are
left in place.

The `RUNS` registry is in memory. A simulation can outlive the server. Save
`dbg_file` and `output_dir` for use after a restart, when the old `run_id` can no
longer be used to monitor or cancel the process.

## Run states

Both `simulation_status` and `simulation_result` accept one of the following.

- `run_id` looks up a direct run in this server process.
- `dbg_path` points to a readable `.DBG` file, including the `dbg_file` from a previous run.
- `deck_path` and optional `output_dir` identify `<CASE>.DBG` in that directory.
  Omitting `output_dir` looks next to the deck. Supply the actual directory for a run
  that used an automatically generated one.

Only `run_id` gives access to process state. `simulation_status` evaluates these
conditions in order on each call.

| Condition | `state` |
|---|---|
| No DBG yet and Flow is running | `starting` |
| Cancelled before writing a DBG | `cancelled` |
| DBG contains the end-of-simulation marker | `completed` |
| DBG records a dry run and has message counts | `dry_run_completed` |
| Flow is running, before or after entering the main loop | `initializing` or `running` |
| Flow stopped after a cancellation request | `cancelled` |
| Process exited without a completion marker | `failed` for a nonzero exit code, `exited` for zero |
| Only a DBG is available and it has message counts | `failed` |
| Only a DBG is available and the outcome is unclear | `running_or_interrupted` |

A missing DBG in any other case is a tool error. Check `stdout_log` if Flow exited
before creating one. When available, `current_day`, `total_days`, `progress_percent`,
`report_step` and `time_step` describe progress. Dates are inside the step records.
For `failed`, `exited` and `running_or_interrupted`, the server includes the last 15
DBG lines and up to ten errors from the `.PRT` file or, if absent, the DBG.

## Reading results from the log files

`simulation_result` requires a DBG file. It returns `final_well_report` with the
latest production, injection and cumulative tables by field, group and well,
`performance` with end-of-run statistics, and `message_counts` from the error summary.
The [parser](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/simulation/dbg_parser.py)
sets `complete` from the end-of-simulation marker. Without it, the response contains
a note and reflects the last report written so far. The output reader is optional
for both log tools.

## Reading the output files

Inventory, extraction and plotting are an [optional extension](configuration.md#output_reader).
Give each tool a `run_id`, a `deck_path` with optional `output_dir`, or a local
`case_path`. For example, `/out/CASE.UNRST`, `/out/CASE` and `/out` identify the same
case when `CASE.EGRID` is the only grid file in the directory. For jobs, use a
[locally readable path](clusters.md#finding-job-output).

Start with `output_inventory`. Depending on the files available it reports the unit
system, grid dimensions, active cell count, suggested plot slice, INIT arrays, restart
steps with dates and days, and the arrays and well connections at the last step.
It lists summary keys when a `.SMSPEC` is present. Filter with `summary_pattern`
such as `"W*:PROD"` or change `max_keys` (default 300).

The [readers](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/ext/output/readers.py)
use `opm.io.ecl` or `resdata`. Both support `SMSPEC`/`UNSMRY`. If only `ESMRY` is
available for summaries, the `opm` reader supports direct extraction and plotting,
but inventory does not list those keys. Use a case base or file path for a
summary-only case.

### Extracting tables

`extract_summary` takes a list of `keys`, such as `["FOPR", "WBHP:*"]`. It returns
days, ISO dates, units, values and statistics for each vector (count, minimum,
maximum, mean, first and last). Set `report_steps_only=true` to skip intermediate
time steps. Exported tables contain `TIME`, `DATE` and one column per key.

`extract_cell_data` takes an `arrays` list and requires the grid. It prefers UNRST
values such as `PRESSURE` or `SWAT`, then falls back to INIT values such as `PORO`
or `PERMX`. In oil cases, missing `SOIL` is derived by subtracting the available
water and gas saturations from one.

- Select explicit `cells` such as `[[1, 1, 1], [2, 1, 1]]`, an inclusive `box` of
  `[i1, i2, j1, j2, k1, k2]`, or a `slice_axis` and `slice_index`. Indices are
  one-based. The default is all active cells. `include_inactive=true` keeps inactive
  cells in boxes and slices.
- `report_step` defaults to the last saved restart step. Negative indices count from
  the end. Use `report_steps` with a list or `"all"` for multiple steps. Restart
  columns then use `NAME@STEP`. Static INIT columns appear once.
- Each row includes `I`, `J`, `K`, zero-based `ACTIVE_INDEX` (−1 for inactive cells),
  cell centre `X`, `Y`, `DEPTH` and the requested arrays. Set
  `include_coordinates=false` to omit the centre coordinates.

Both tools accept `output_file` ending in `.csv`, `.json` or `.npz`. Relative paths
resolve from the server's working directory. Above `max_inline_values` (default
20,000), supply a file or narrow the selection. With a file, larger results return
the path, metadata and statistics and leave the full table on disk.

### Plots

All six plot tools write a PNG beside the output files by default. Set `output_file`
to choose a different PNG path. The response includes `image_file`, metadata and
the image itself unless you set `include_image=false`.

- `plot_summary` plots `keys` with one panel per unit. Use `x_axis_dates=true`
  for calendar dates in place of days.
- `plot_well_curves` compares wells with one panel per vector and one line per well.
  `wells` accepts wildcards. The default vectors are `WOPR`, `WWPR`, `WGPR`, `WWIR`,
  `WGIR` and `WBHP`, omitting vectors that are zero for every selected well.
- `plot_well_placement` shows well heads, connections, types and open or shut status
  at a restart step. Set `array` to colour a map by `layer` or the top active cell in
  each column. A 2D cross-section model is drawn as a section.
- `plot_cell_property` draws a 2D model or one slice of a 3D grid. Choose `slice_axis`
  and `slice_index` for a layer map (`k`), x–z section (`j`) or y–z section (`i`).
  The 3D default is K=1. Inactive cells are blank. Restart plots can mark well
  connections in the slice.
- `plot_cell_slices` compares `slice_indices`, `report_steps` or both on one colour
  scale, up to 24 panels. Without indices it uses a single slice for several steps
  or a flat model, otherwise up to six slices spread along the axis.
- `plot_grid_3d` shows outer faces of selected cells. Use `box` or cutoffs
  `min_value` and `max_value`. Use `filter_array` to colour by one property and
  select by another, such as pressure where `SGAS` is at least 0.1. Adjust the view
  with `elevation`, `azimuth` and `z_exaggeration`.

Grid plots use corner-point geometry from `COORD` and `ZCORN`. Choose the colour
scale with `colormap`, `vmin`, `vmax` and `log_scale`. The 2D views also accept
`equal_aspect` for a 1:1 scale.

## Limitations

- The binary readers support unified, unformatted output. Formatted files, separate
  restart files (`.X0001`) and local grid refinements are unsupported. The geometry
  ignores `MAPAXES`, so coordinates are local to the grid.
- The `j` and `i` sections use x or y as the horizontal axis. This can distort
  distances on heavily rotated grids.
- Matplotlib sorts faces by distance, so faces can overlap incorrectly in 3D.
  Wells appear on top of the cells. Narrow the selection when it exceeds the
  100,000 visible face limit.
