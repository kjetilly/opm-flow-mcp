# Simulations on this machine

`validate_deck`, `run_deck`, `simulation_status`, `simulation_result`, `cancel_run` and the output tools
(`output_inventory`, `extract_summary`, `extract_cell_data`, `plot_cell_property`,
`plot_summary`, `plot_well_curves`, `plot_well_placement`, `plot_cell_slices`, `plot_grid_3d`) work on the machine the server runs on. The code is in
[simulation/](https://github.com/kjetilly/opm-flow-mcp/tree/main/opm_flow_mcp/simulation),
[tools/simulation_tools.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/tools/simulation_tools.py)
and [results.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/ext/output/results.py).
Jobs through a queueing system are described in [Jobs and clusters](clusters.md).

## Validating a deck

`validate_deck` runs `opmi`, which reads the deck through the same opm-common input pipeline
that flow uses but runs no simulation. It reports which stage failed, so the agent can tell a
syntax error (`parse_deck`) from, for example, a well defined against a cell that doesn't exist
(`schedule`).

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

**Without opmi.** opmi is not part of every flow installation (the Windows package, for example,
lacks it). When the opmi executable is not found, `validate_deck` falls back to a dry run of
flow:

```sh
flow --enable-dry-run=true --output-mode=none --enable-ecl-output=false <deck>
```

with a temporary `--output-dir`, so nothing is created next to the deck. flow reads the deck and
sets up the simulation without taking a time step. The result has `"validator": "flow dry run"`
and a `note` saying so. It is valid when flow exits with 0; otherwise `errors` holds the error
paragraphs flow printed (or everything it printed, if none starts with "Error"). There are no
per-stage results in this mode.

## Running flow

`run_deck` checks its arguments (deck, output directory, flow options in `extra_args`), then
starts flow with `subprocess.Popen` in the background and returns a `run_id` at once. Each run
gets its own output directory: `output_dir` if given, else a new directory below
`OPM_MCP_WORKDIR`. flow's stdout and stderr go to `<CASE>.flow_stdout.log` there. A reaper
thread waits for the process and logs its exit code and wall time. `wait=true` makes `run_deck`
block until flow exits instead.

`RUNS`, the registry from `run_id` to the process, is kept in memory and is lost when the server
restarts. flow is started in its own session (`start_new_session=True`), so a run keeps going
after the server exits; `simulation_status` can then still follow it through `dbg_path` or
`deck_path`.

`cancel_run` stops a run: SIGTERM to flow's process group (which is flow's own session, so it
also reaches anything flow started), and SIGKILL if flow is still running 10 s later. It waits
for the process to end, then returns the run's status, which stays `cancelled`. The output
written so far stays in the output directory. A run that has already ended is left as it is.

## Run states

`simulation_status` works the state out each time it is called. It looks at the DBG file (does
it exist, has the main loop started, is there an `End of simulation` marker or an
`Error summary`) and, for runs this server started, at the flow process (still running, or its
exit code).

```mermaid
stateDiagram-v2
    direction LR
    [*] --> starting: run_deck (DBG not written yet)
    starting --> initializing: DBG exists, deck being set up
    initializing --> running: "Starting main simulation loop"
    running --> running: new report / time step
    running --> completed: "End of simulation"
    initializing --> failed: process exits rc≠0
    running --> failed: process exits rc≠0
    running --> exited: process exits rc=0 without end marker
    starting --> cancelled: cancel_run
    initializing --> cancelled: cancel_run
    running --> cancelled: cancel_run
    completed --> [*]
    failed --> [*]
    exited --> [*]
    cancelled --> [*]

    note right of failed
        Runs looked up by dbg_path / deck_path
        (no process handle): an Error summary
        without "End of simulation" ⇒ failed,
        neither ⇒ running_or_interrupted
    end note
```

The current day and date, the report step and the progress in % come from the last report and
time step lines in the DBG file.

## Reading results from the log files

`simulation_result` parses the DBG file
([dbg_parser.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/simulation/dbg_parser.py))
and returns the *last* well report (production, injection and cumulative tables per field, group
and well), the end-of-run statistics (time steps, iterations, timings) and the error summary.
Because these come from flow's text log, they work for any run whose DBG file can be read,
including runs started by hand, from a script or on CI.

## Reading the output files

The output tools read flow's binary output with the package that `output_reader` in the
[configuration file](configuration.md#output_reader) names: `opm.io.ecl` from the opm-common
Python bindings (`"opm"`, the default) or [resdata](https://github.com/equinor/resdata)
(`"resdata"`). [readers.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/ext/output/readers.py)
gives both the interface of `opm.io.ecl`, so the tools return the same results with either.
(The output tools are an optional extension, the package `opm_flow_mcp/ext/output`, and the reader,
numpy and matplotlib are optional packages, the `opm` and `resdata` extras. Without the extension
or the packages the server does not offer the output tools, and neither does it with `"none"`.)
Grid geometry is computed from `COORD`/`ZCORN` with numpy, and plots are drawn with matplotlib's
object API (no pyplot state, so the tools are thread-safe).

With `"opm"`, the `opm` package is looked for in this order: the directories in
`OPM_PYTHON_PATH` (default `../build/opm-common/python`, the build tree next to this project),
then an installed `opm` package. With `"resdata"`, it is the installed `resdata` package. When
the reader cannot be imported at start-up, the server does not offer the output tools at
all, and its instructions tell the model that they are unavailable and why. Validation, runs and
jobs are unaffected. resdata reads summaries from `SMSPEC`/`UNSMRY` only, not from `ESMRY`.

A tool finds the output files from a `run_id`, from `deck_path` (+ `output_dir`), or from
`case_path`: any output file (`/out/CASE.UNRST`), the case base path, or a directory with one
`.EGRID`.

Extracted tables stay in the response up to `max_inline_values` numbers (20 000 by default).
Larger results need `output_file`, so a full-field extraction doesn't flood the model's context.
`SOIL` is derived from `SWAT` and `SGAS` when it isn't stored.

`plot_cell_property` draws the whole model when it is 2D (detected from the dimension that is 1)
and a slice otherwise: `k` is a map of a layer, `j` an x–z section and `i` a y–z section. It uses
the real corner-point geometry, blanks inactive cells and marks well connections.

Four more plots are in
[plots.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/opm_flow_mcp/ext/output/plots.py):

- `plot_well_curves` compares wells: one panel per well vector (`WOPR`, `WWCT`, `WBHP`, …) and
  one line per well, in the same colour in every panel. `wells` takes wildcards. Without
  `vectors` it draws `WOPR`, `WWPR`, `WGPR`, `WWIR`, `WGIR` and `WBHP`, leaving out those that
  are zero for every well.
- `plot_well_placement` is a map of the wells at a report step. A well is drawn at its head,
  with its path through the connected cells, its name, its type (from `IWEL` in the restart
  file: producer, water, gas or oil injector) and whether it is open (filled marker) or shut
  (hollow). `array` colours the map with a cell property, taken from `layer` or else from the
  topmost active cell of each column. A 2D cross-section model is drawn as its section, with the
  wells coming down from above.
- `plot_cell_slices` draws up to 24 slices on one colour scale: `slice_indices` for several
  layers or sections, `report_steps` for one slice through time, or both (one row per report
  step, one column per slice). Without `slice_indices` it spreads up to six slices over the axis.
- `plot_grid_3d` draws the outer faces of the selected cells in 3D. `box` selects index ranges,
  `min_value` and `max_value` a value range of the plotted array or of `filter_array`. Depth
  points down and is stretched by `z_exaggeration` (by default until the model is about a third
  as high as it is wide). `elevation` and `azimuth` turn the camera.

## Limitations

- **Results from the log:** `simulation_result` returns the last well report from the DBG file.
  For time series and cell data, use `extract_summary` and `extract_cell_data`, which read the
  binary output.
- **Output formats:** the output tools read unified, unformatted files only (`EGRID`, `INIT`,
  `UNRST`, `SMSPEC`/`UNSMRY` or `ESMRY`). They don't read formatted (`F*`) files, separate restart
  files (`.X0001`) or LGRs. `MAPAXES` is ignored, so coordinates are in the grid's local system.
- **Plot slices:** `j` and `i` sections use x or y as the horizontal axis, which suits grids
  aligned with the axes. A heavily rotated grid would need a distance-along-section axis.
- **3D plots:** `plot_grid_3d` is drawn with matplotlib, which sorts whole faces by distance
  instead of hiding surfaces exactly. Faces can overlap wrongly in places, and wells are always
  drawn on top of the cells. It refuses more than 100 000 visible faces; narrow the selection
  with `box` or the cutoffs.
- **Restarts:** the `run_id` registry is lost when the server restarts (see
  [Running flow](#running-flow)).
- **Cancelling after a restart:** `cancel_run` needs the `run_id`, which a restart forgets. Use
  `kill <pid>` with the `pid` that `run_deck` returned.
- **Options:** `extra_args` takes flow options (`--…`) only.
