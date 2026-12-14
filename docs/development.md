# Development

## A development checkout

Use Python 3.12 or newer. From the repository root, install the core dependencies
and pytest with [uv](https://docs.astral.sh/uv/).

```sh
uv sync
```

The [launcher](packaging.md#the-launcher) has its own environment. For development,
run the checkout directly. Include the extra for your
[`output_reader`](configuration.md#output_reader) if you want to use the output tools.

```sh
uv run --extra opm opm-flow-mcp
uv run --extra resdata opm-flow-mcp --config /path/to/resdata-config.json
```

The second command assumes a file containing `{"output_reader": "resdata"}`.
Installing an extra alone leaves the reader selection unchanged.

For the default reader, the server looks for `opm.io.ecl` in
`../build/opm-common/python` before trying the installed `opm` package. To use
bindings from an existing OPM build, compile them for the same Python interpreter
as the project environment. For example, from the repository root with the OPM
build already configured in `../build`, run

```sh
cmake -DOPM_ENABLE_PYTHON=ON -DPython3_EXECUTABLE="$PWD/.venv/bin/python" ../build
cmake --build ../build --target opmcommon_python
```

Use `OPM_PYTHON_PATH` for bindings built elsewhere. With these bindings you can
supply NumPy and Matplotlib via `uv run --with numpy --with matplotlib` in place
of `uv run --extra opm`.

## Tests

For setup, packaging and protocol checks without a local OPM build, run

```sh
uv run pytest -q tests/test_setup.py tests/test_plugin.py tests/test_protocol.py
```

The full local suite uses Flow in `../build/opm-simulators/bin/flow`, local
`opmi` (by default `../build/opm-common/bin/opmi`) and
[opm-data](https://github.com/OPM/opm-data) in `../opm-data`. It requires the
`opm` reader, NumPy and Matplotlib. Use one of these commands depending on where
you get the bindings.

```sh
# Installed opm package
uv run --extra opm pytest -s

# Matching opm-common build
uv run --with numpy --with matplotlib pytest -s
```

[test_opm_flow_mcp.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_opm_flow_mcp.py)
starts the server as a stdio subprocess with the SDK's `Client` and calls the
simulation and output tools. It runs `SPE1CASE1.DATA` and a temporary copy with
the misspelled keyword `EQLDIMSWRONG`. It also plots `PERMX` after a dry run of
the 2D cross-section `spe10model1/SPE10_MODEL1_CP.DATA` (100×1×20).
It runs once with the `opm` reader and, when resdata is installed in the
environment, once more with the `resdata` reader. To exercise both installed readers
use `uv run --extra opm --extra resdata pytest -s tests/test_opm_flow_mcp.py`.

- [test_protocol.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_protocol.py)
  checks the [wire protocol](protocol.md) with raw JSON lines, including discovery,
  capabilities, error responses and the older handshake.
- [test_setup.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_setup.py)
  exercises the Flow dry-run fallback, disabled or missing readers and plugin-relative
  executable paths.
- [test_plugin.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_plugin.py)
  checks manifest structure, version consistency, launcher output, dependency
  selection, plain and bundled plugins, and packaging with Flow, an SSH configuration
  or the output extension omitted.
- [test_cluster.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_cluster.py)
  exercises local jobs, [fake LSF](https://github.com/kjetilly/opm-flow-mcp/tree/main/fake_lsf),
  SLURM command parsing, cancellation and MCP tasks. It tests mapped paths with the
  same machine standing in for both sides. The Fabric integration test starts a
  temporary SSH daemon on loopback with its own keys and skips if the required
  programs are missing or the daemon cannot start.

### Testing a SLURM cluster

The SLURM end-to-end test submits real jobs and is skipped unless
`OPM_MCP_TEST_SLURM_HOST` is set. Supply the host, deck path, queue and core count
for your cluster. Use at least two cores for the MPI assertion. The test also accepts `OPM_MCP_TEST_SLURM_FLOW` and
`OPM_MCP_TEST_SLURM_WORKDIR` for the remote executable and work directory.

```sh
OPM_MCP_TEST_SLURM_HOST=cluster.example.com \
OPM_MCP_TEST_SLURM_DECK=/reservoir/spe1/SPE1CASE1.DATA \
OPM_MCP_TEST_SLURM_QUEUE=normal OPM_MCP_TEST_SLURM_CORES=4 \
uv run pytest -s tests/test_cluster.py -k slurm_end_to_end
```

### Testing a deployment

[test_deployment.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/tests/test_deployment.py)
starts the server with your configuration and exercises the available tools on
`SPE1CASE1.DATA`. **It submits real jobs** including one single job, a two-member
ensemble and one job it tries to cancel immediately. Run it as a script or opt in
explicitly with pytest.

```sh
OPM_MCP_CONFIG=/path/to/config.json uv run python tests/test_deployment.py
OPM_MCP_CONFIG=/path/to/config.json OPM_MCP_DEPLOYMENT_TEST=1 uv run pytest -s tests/test_deployment.py
```

| Variable | Meaning |
| --- | --- |
| `OPM_MCP_TEST_DECK` | `SPE1CASE1.DATA` as seen from this machine (translated with `path_map`), or its path on the cluster. Default: `../opm-data/spe1/SPE1CASE1.DATA`. |
| `OPM_MCP_TEST_OUTPUT_DIR` | Writable base for job output. When omitted, the server chooses [job directories](clusters.md#submitting-jobs). |
| `OPM_MCP_TEST_QUEUE`, `OPM_MCP_TEST_CORES` | Queue (default: the default queue) and cores per job (default 1). |
| `OPM_MCP_TEST_TIMEOUT` | Seconds to wait for the jobs, pending time included. Default 900. |
| `OPM_MCP_TEST_SERVER` | `launcher` (default) or `module` (`python -m opm_flow_mcp` with this Python). |

Each step reports PASS, FAIL or SKIP. The script exits with code 1 if a step fails.
Local runs require an accessible deck and an enabled `run_deck` tool. Validation is
attempted whenever the deck is readable locally, even with local runs disabled.
It skips if neither local executable exists. With only Flow installed and local
runs disabled, the dry-run fallback is forbidden and validation fails.

Output checks skip if the server omits those tools or no finished case is readable.
The test first tries the direct run, then the single job's `output_dir_local` if
it contains `SPE1CASE1.SMSPEC`. For a remote job this requires a working
[`path_map`](clusters.md#finding-job-output) and a shared file system.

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
builds on pushes to `main`, pull requests and manual dispatches. It treats warnings as
errors and publishes successful builds from `main` to GitHub Pages outside pull requests.
