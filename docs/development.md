# Development

## A development checkout

The project is a [uv](https://docs.astral.sh/uv/) project:

```sh
cd opm-flow-mcp
uv sync
```

By default the server expects to sit next to an OPM build: flow in
`../build/opm-simulators/bin/flow`, opmi in `../build/opm-common/bin/opmi` (see
[How flow and opmi are found](configuration.md#how-flow-and-opmi-are-found)).

The output tools need a reader of the output files, chosen with
[`output_reader`](configuration.md#output_reader) in the configuration file. With `opm` (the
default) that is the opm-common Python bindings (`opm.io.ecl`) in `build/opm-common/python`,
compiled for the **same Python as this venv** (3.12 or newer; the example uses 3.13). If that
import fails, the server falls back to an installed `opm` package (`uv sync --extra opm`, or
`pip install opm`). With `resdata` it is the resdata package (`uv sync --extra resdata`). numpy
and matplotlib are needed too and are not installed by default: both extras have them, with a
build tree install them yourself (`uv pip install numpy matplotlib`):

```sh
cd build
cmake . -DOPM_ENABLE_PYTHON=ON -DPython3_EXECUTABLE=/opt/homebrew/opt/python@3.13/bin/python3.13
ninja opmcommon_python          # -> build/opm-common/python/opm/opmcommon_python.cpython-313-darwin.so
```

This also enables the opm-simulators bindings (`ninja BlackOil GasWater OnePhase` →
`build/opm-simulators/python/opm/simulators`). The server finds the opm package by itself. You
don't need to set `PYTHONPATH`.

To use the checkout from an MCP client, register `uv run --directory /path/to/opm-flow-mcp opm-flow-mcp`
as the server command, for example:

```sh
claude mcp add opm-flow -- uv run --directory /path/to/opm-flow-mcp opm-flow-mcp
```

## Tests

```sh
uv run pytest -s
```

[test_opm_flow_mcp.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_opm_flow_mcp.py)
starts the server as a stdio subprocess with the SDK's `Client` and calls the simulation and
output tools (`cancel_run` is tested in test_cluster.py). It runs `SPE1CASE1.DATA` from `../opm-data` and a broken copy of it (with
`EQLDIMSWRONG`, written to a temp directory), then extracts and plots its output. It also plots
`PERMX` on a dry run of the 2D corner-point cross-section `spe10model1/SPE10_MODEL1_CP.DATA`
(100×1×20). It does all this once with the `opm` reader and, when resdata is installed in the
venv (`uv sync --extra resdata`), once more with the `resdata` reader.

The other test files:

- [test_protocol.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_protocol.py) checks
  how a connection opens, with raw JSON lines over stdio: `server/discover` and the per-request
  envelope of protocol 2026-07-28, the capabilities advertised, the `-32602`/`-32022` refusals,
  and the 2025-11-25 `initialize` handshake for older clients.
- [test_setup.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_setup.py) checks how
  the server adapts to what is installed: validation with a dry run of flow when opmi is missing,
  and no output tools without the configured reader (`opm` or `resdata`) or with
  `output_reader` `"none"` (flow is a stand-in script there).
- [test_plugin.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_plugin.py) checks the
  packaging: the Agent Plugins manifests against the rules of the 1.0.0 specification, that all
  version numbers agree, that the launcher keeps stdout clean, that it takes `output_reader`
  from the configuration file and installs the matching requirements file, that it runs a bundled
  plugin without installing anything (unless the bundle has another reader than the
  configuration asks for; it also restores the mode of bundled executables), and that
  `package-for-dist.py` checks the `mcp.json` it is given, makes a zip without Python packages
  by default, and bundles a flow folder with the configuration pointed at it.
- [test_cluster.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_cluster.py) covers
  the job tools. LSF is tested against a dummy LSF in
  [fake_lsf/](https://github.com/kjetilly/opm-flow-mcp/tree/main/fake_lsf) (`bsub`, `bjobs`,
  `bqueues`, `bkill` that run the job with bash and answer in LSF's JSON), on this machine and
  without ssh. The ssh connection (fabric) is tested against an sshd that the test starts on
  127.0.0.1 with keys of its own; that test is skipped where there is no `sshd`. `cancel_run` and `cancel_job` are tested with a stand-in flow that sleeps until it
  is stopped, so the test can check that the process is really gone. The SLURM test needs a real
  host and is skipped unless you name one:

  ```sh
  OPM_MCP_TEST_SLURM_HOST=pilatusslurm uv run pytest -s tests/test_cluster.py -k slurm
  ```

Not tested: reading cluster output through a mapped local path, which needs a file system shared
between this machine and the cluster.

### Testing a deployment

[test_deployment.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_deployment.py) tests
the real setup: it starts the server the way a client does (through `scripts/launch.py`), with
your configuration, and calls every MCP tool once on SPE1CASE1 from opm-data. It submits real
jobs: one single job, an ensemble of two, and one job that it cancels right away. Run it as a script with the server's Python (it
needs only the `mcp` package), or with pytest, where it is skipped unless asked for:

```sh
OPM_MCP_CONFIG=/path/to/config.json python tests/test_deployment.py
OPM_MCP_DEPLOYMENT_TEST=1 pytest -s tests/test_deployment.py
```

| Variable | Meaning |
| --- | --- |
| `OPM_MCP_TEST_DECK` | `SPE1CASE1.DATA` as seen from this machine (translated with `path_map`), or its path on the cluster. Default: `../opm-data/spe1/SPE1CASE1.DATA`. |
| `OPM_MCP_TEST_OUTPUT_DIR` | Base directory for the jobs' output, writable from the cluster. Default: the configured `work_dir`. |
| `OPM_MCP_TEST_QUEUE`, `OPM_MCP_TEST_CORES` | Queue (default: the default queue) and cores per job (default 1). |
| `OPM_MCP_TEST_TIMEOUT` | Seconds to wait for the jobs, pending time included. Default 900. |
| `OPM_MCP_TEST_SERVER` | `launcher` (default) or `module` (`python -m opm_flow_mcp` with this Python). |

Each step ends as PASS, FAIL (with the tool's full error text) or SKIP with the reason. Steps are
skipped when the setup rules them out: `run_deck` and `validate_deck` when local runs are
disabled or the deck is not on this machine, and the output tools (`output_inventory`,
`extract_*`, `plot_*`) when the server does not offer them (no `opm` package) or when no finished
run has its files visible here, i.e. the cluster's output directory is not covered by
`path_map`. The exit code is 1 if a step failed.

## Building this documentation

The pages are Markdown in [docs/](https://github.com/kjetilly/opm-flow-mcp/tree/main/docs), built
with [Sphinx](https://www.sphinx-doc.org), [MyST](https://myst-parser.readthedocs.io) and
[sphinxcontrib-mermaid](https://github.com/mgaitan/sphinxcontrib-mermaid). Diagrams are
` ```mermaid ` fences, which GitHub renders as well. The [module reference](reference.md) imports
the server, so its requirements are needed too:

```sh
uv run --with-requirements docs/requirements.txt sphinx-build -W --keep-going docs docs/_build/html
```

or, with pip:

```sh
pip install -r requirements.txt -r docs/requirements.txt
sphinx-build -W --keep-going docs docs/_build/html
```

Open `docs/_build/html/index.html`. The
[Documentation workflow](https://github.com/kjetilly/opm-flow-mcp/blob/main/.github/workflows/docs.yml)
builds the pages the same way on every push and pull request, treats warnings as errors, and
publishes them to GitHub Pages from `main`.
