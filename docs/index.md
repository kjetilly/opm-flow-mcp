# opm-flow-mcp

This [MCP](https://modelcontextprotocol.io) server lets a harness work with
[OPM Flow](https://opm-project.org) over stdio. Start with the
[README](https://github.com/kjetilly/opm-flow-mcp#readme) to register the server, or see
[Installation and packaging](packaging.md) for other ways to install it.

## Tool guide

Ask the harness to list the tools on your server. The list depends on your
[configuration](configuration.md) and the packages available at startup.

| Goal | Tools |
|---|---|
| [Check a deck](simulations.md#validating-a-deck) or [look up Flow options](simulations.md#running-flow) | `validate_deck`, `flow_options` |
| [Start or stop a direct run](simulations.md#running-flow) | `run_deck`, `cancel_run` |
| [Follow progress](simulations.md#run-states) and [read the latest report](simulations.md#reading-results-from-the-log-files) | `simulation_status`, `simulation_result` |
| [Choose a queue and submit decks](clusters.md#submitting-jobs) | `list_queues`, `submit_job`, `submit_ensemble` |
| [Monitor jobs](clusters.md#checking-job-status), [cancel them](clusters.md#cancelling) or [locate results](clusters.md#finding-job-output) | `job_status`, `cancel_job`, `list_job_output_files` |
| [Inspect and export data](simulations.md#reading-the-output-files) | `output_inventory`, `extract_summary`, `extract_cell_data` |
| [Plot time series and wells](simulations.md#plots) | `plot_summary`, `plot_well_curves`, `plot_well_placement` |
| [Plot grid properties](simulations.md#plots) | `plot_cell_property`, `plot_cell_slices`, `plot_grid_3d` |

**For a direct run**, pass the `run_id` from `run_deck` to `simulation_status` and
`simulation_result`. Save the returned `dbg_file` and `output_dir` if you might restart
the server. The run ID lives only in that server process.

**For a job**, pass the `job_id` from `submit_job` or the `ensemble_id` from
`submit_ensemble` as `job_id` to `job_status`. Job records persist across restarts.
List output files with an individual member's job ID.

**For existing results**, give `simulation_result` a locally readable `dbg_path` or
give `output_inventory` a `case_path` such as `/results/SPE1CASE1.UNRST`. You can
analyse a case without starting a new simulation. Inventory, extraction and plotting
require the [output extension and a reader](configuration.md#output_reader).

## Further reading

- [Configuration](configuration.md) covers the JSON file, environment variables, SSH and logs.
- [Architecture](architecture.md) follows a request through the server and lists the source files.
- [How an MCP client talks to the server](protocol.md) shows the messages exchanged over stdio.
- [Development](development.md) explains the test suites and how to build these pages.
- [Module reference](reference.md) includes the tool signatures and parameter descriptions.

```{toctree}
:hidden:
:maxdepth: 2

packaging
configuration
simulations
clusters
architecture
protocol
development
reference
```
