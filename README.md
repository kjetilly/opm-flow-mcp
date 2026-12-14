# opm-flow-mcp

[![Documentation](https://github.com/kjetilly/opm-flow-mcp/actions/workflows/docs.yml/badge.svg)](https://github.com/kjetilly/opm-flow-mcp/actions/workflows/docs.yml)

Give your AI assistant access to [OPM Flow](https://opm-project.org) through
[MCP](https://modelcontextprotocol.io). Your harness starts the server as a local stdio
process. Simulations can run on the same machine or on a SLURM or LSF cluster.

> Validate `/models/SPE1CASE1.DATA`. If it passes, run it locally and report the field's
> cumulative oil production.

## What you can ask for

| Action | Example |
|---|---|
| [Check a deck](docs/simulations.md#validating-a-deck) | Find input errors and explain which stage failed. |
| [Run a simulation](docs/simulations.md#running-flow) | Look up Flow options, start a run, check progress, stop it or read the latest well report. |
| [Manage jobs](docs/clusters.md) | Check queues, submit one deck or an ensemble, monitor or cancel jobs and list output files. |
| [Explore results](docs/simulations.md#reading-the-output-files) | Inspect existing output, export time series or cell data as CSV, JSON or NPZ, and plot well curves, maps, slices or a 3D grid. |

Inventory, exports and plots need a reader for Flow's binary files. The launcher tries
to install `opm` by default. You can also [choose `resdata` or disable these tools](docs/configuration.md#output_reader).

## Connect your harness

Use Python 3.12 or newer with `venv` and access to PyPI for the first install. For local
runs, make `flow` available on the server's `PATH` or [configure its path](docs/configuration.md).
Validation uses `opmi` when available and can fall back to a local Flow dry run.

```sh
git clone https://github.com/kjetilly/opm-flow-mcp.git
cd opm-flow-mcp
python3 scripts/launch.py --install-only
```

Installing once up front avoids a timeout on first connection. Register the launcher
**without** `--install-only`. Use the absolute path to your checkout and the same Python
interpreter you used above.

### Claude Code or Codex

Run the command for your harness from the project where you want to use Flow.
Replace `/path/to/opm-flow-mcp` with the checkout path.

```sh
claude mcp add opm-flow -- python3 /path/to/opm-flow-mcp/scripts/launch.py
```

```sh
codex mcp add opm-flow -- python3 /path/to/opm-flow-mcp/scripts/launch.py
```

For Codex you can also add the entry to `~/.codex/config.toml` directly.

```toml
[mcp_servers.opm-flow]
command = "python3"
args = ["/path/to/opm-flow-mcp/scripts/launch.py"]
```

### JSON configuration

For harnesses that use `mcpServers`, add the following entry. For VS Code's
`.vscode/mcp.json`, use `"servers"` as the top-level key.

```json
{
  "mcpServers": {
    "opm-flow": {
      "command": "python3",
      "args": ["/path/to/opm-flow-mcp/scripts/launch.py"]
    }
  }
}
```

## Check where jobs will run

Reconnect your harness and ask it to call `list_queues`. With no configuration, both
direct runs and submitted jobs run locally. The job tools use Bash and a single queue
named `local`. To check that the server can run Flow without starting a simulation,
ask it to list Flow options matching `threads`.

To choose a Flow executable, output reader or cluster, create a
[configuration file](docs/configuration.md). For a cluster, start with
[config.example.json](config.example.json). Append
`--config /absolute/path/to/config.json` to **both** the install and server commands.
In a TOML or JSON `args` list, append `"--config", "/absolute/path/to/config.json"`.
Restart the server and check the host and queues before submitting a job.

See the [tool guide](docs/index.md), [configuration reference](docs/configuration.md),
[installation and plugin packaging](docs/packaging.md) and [development guide](docs/development.md).

## License

[GPL-3.0-or-later](LICENSE).
