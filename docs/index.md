# opm-flow-mcp

opm-flow-mcp is a stdio [MCP](https://modelcontextprotocol.io) server for
[OPM Flow](https://opm-project.org). An AI assistant uses it to check decks, run simulations on
this machine or on a SLURM or LSF cluster, follow their progress, and extract and plot the
results.

The [README](https://github.com/kjetilly/opm-flow-mcp#readme) says how to install, register and
configure the server, and lists the tools. These pages describe how it works:

- [Architecture](architecture.md): the parts of the server, a session from prompt to answer, and
  where each part lives in the source.
- [Simulations on this machine](simulations.md): how decks are validated, how flow is started
  and watched, and how the output files are read.
- [Jobs and clusters](clusters.md): runners and submitters, the job script, what is read from
  SLURM and LSF, and how errors are reported.
- [Configuration](configuration.md): every key of the configuration file, the environment
  variables, and the log file.
- [How an MCP client talks to the server](protocol.md): the stdio transport, the protocol
  versions served, and the actual messages.
- [Installation and packaging](packaging.md): what the launcher does, the Agent Plugins package,
  and the redistributable zip.
- [Development](development.md): a development checkout, the tests, and building these pages.
- [Module reference](reference.md): the Python modules, from their docstrings.

```{toctree}
:hidden:
:maxdepth: 2

architecture
simulations
clusters
configuration
protocol
packaging
development
reference
```
