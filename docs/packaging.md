# Installation and packaging

For a checkout, follow the [README](https://github.com/kjetilly/opm-flow-mcp#readme) to
connect a harness. The launcher installs Python dependencies. Supply the Flow executable
separately for local runs, or [bundle Flow](#bundling-flow) in a plugin. The job tools
need Bash on the execution host and an MPI launcher for multi-process jobs.

## The launcher

Run these commands from the checkout with Python 3.12 or newer and `venv`. Omit
`--config /path/to/config.json` in both commands to use the default configuration.

```sh
python3 scripts/launch.py --install-only --config /path/to/config.json
python3 scripts/launch.py --config /path/to/config.json
```

The first command prepares the environment before the harness tries to connect. The
second shows the stdio command for the harness. Use an absolute path to the script in
the harness because its working directory may differ from yours.

| Launcher option | Effect |
|---|---|
| `--config FILE` | Select the [server configuration](configuration.md#the-configuration-file), including the output reader to install. |
| `--data-dir DIR` | Set the directory for the environment, installation log and server data. |
| `--install-only` | Install if needed, then exit. |
| `--reinstall` | Recreate the launcher environment, install again and exit. A compatible bundle needs no installation with either flag. |
| `--quiet` | Suppress routine launcher and pip output. Errors, some warnings and the server's own diagnostics can still appear on stderr. |

[scripts/launch.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/scripts/launch.py)
uses only the standard library. Without a compatible bundle it does the following.

1. Create a virtual environment under `venv/` in the data directory and upgrade pip.
2. Install `mcp` and `fabric` from
   [requirements.txt](https://github.com/kjetilly/opm-flow-mcp/blob/main/requirements.txt).
3. Try to install the [selected reader](#the-output-readers-opm-and-resdata), NumPy and
   Matplotlib in a separate pip invocation. A failure here leaves the core tools available.
4. Start `python -m opm_flow_mcp` with the virtual environment's interpreter and
   `OPM_MCP_DATA_DIR` set. Standard output is reserved for MCP messages.

The launcher reads `output_reader` from `--config`, then `OPM_MCP_CONFIG`, then
`config.json` in the data directory, using the first file selected. It warns and uses
`opm` if it cannot read or decode that file or the reader name is invalid. The server
validates the full configuration at startup.

The launcher reuses the environment while the Python major and minor version, reader
and contents of the applicable requirements files match `venv.stamp`. It records the
stamp even if installing the optional packages fails. Check `install.log` for pip
output and use `--reinstall` after fixing the cause. Use separate data directories for
harnesses that need different readers or Python versions.

The data directory comes from `--data-dir`, then `OPM_MCP_DATA_DIR`, then a platform default.

| Platform | Default |
|---|---|
| Linux and other Unix systems | `$XDG_DATA_HOME/opm-flow-mcp` or `~/.local/share/opm-flow-mcp` |
| macOS | `~/Library/Application Support/opm-flow-mcp` |
| Windows | `%LOCALAPPDATA%\opm-flow-mcp` or `~/AppData/Local/opm-flow-mcp` |

## Install as a Python package

To manage the environment yourself, install the project from the checkout. The
`opm-flow-mcp` entry point and `python -m opm_flow_mcp` both start the stdio server.
They accept `--config` and use the [server environment variables](configuration.md#environment-variables).

```sh
python3 -m venv .venv
.venv/bin/python -m pip install ".[opm]"
.venv/bin/opm-flow-mcp
```

Use `".[resdata]"` with a configuration that sets `"output_reader": "resdata"`, or
install `.` for just the core dependencies. With uv the equivalent command for the
default reader is

```sh
uv run --directory /path/to/opm-flow-mcp --extra opm opm-flow-mcp
```

## Agent Plugins 1.0.0 package

The repository root contains an [Agent Plugins 1.0.0](https://agent-plugins.org/specification)
manifest, [plugin.json](https://github.com/kjetilly/opm-flow-mcp/blob/main/plugin.json).
The checked-in [mcp.json](https://github.com/kjetilly/opm-flow-mcp/blob/main/mcp.json)
defines one stdio server, `opm-flow`. A plugin host expands the placeholders in its command.

```text
python3 ${PLUGIN_ROOT}/scripts/launch.py --config ${PLUGIN_ROOT}/local-config.json --data-dir ${PLUGIN_DATA}
```

**Review the configuration before loading the plugin.** The checked-in
`local-config.json` contains paths and a cluster specific to one installation.
Replace it with your own configuration in the plugin, or change the filename in
`mcp.json`. The explicit `--config` takes precedence over `OPM_MCP_CONFIG`. Remove
both the flag and its argument to use the environment variable, a `config.json` in
`${PLUGIN_DATA}`, or the built-in defaults. The launcher uses `${PLUGIN_DATA}` for
the environment and logs.

## Redistributable zip

[scripts/package-for-dist.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/scripts/package-for-dist.py)
builds a plugin from a manifest and a server configuration. The following examples
use your own `local-config.json` with the filename expected by the checked-in `mcp.json`.
Run one command from the repository root.

```sh
python3 scripts/package-for-dist.py mcp.json /path/to/local-config.json
python3 scripts/package-for-dist.py mcp.json /path/to/local-config.json --flow /path/to/opm-install
python3 scripts/package-for-dist.py mcp.json /path/to/local-config.json --bundle-packages
python3 scripts/package-for-dist.py mcp.json /path/to/local-config.json --no-output-tools
```

The zip contains `plugin.json`, `README.md`, `LICENSE`, your `mcp.json`, the configuration
under its own filename, `scripts/launch.py`, `opm_flow_mcp/` and the requirements files.
For a different configuration filename, pass a matching `mcp.json` with
`"--config", "${PLUGIN_ROOT}/<filename>"` in the launcher arguments. The build checks
that the manifest references the configuration and that its `${PLUGIN_ROOT}/…` paths exist.

By default the build neither installs packages nor starts the server. It writes
`dist/opm-flow-mcp-<version>.zip`. Use `-o FILE` to choose the output path. The launcher
installs dependencies at first start, just as it does for a checkout.

### Leaving out the output tools

Use `--no-output-tools` to omit `opm_flow_mcp/ext/output` and the two reader
requirements files. The launcher or `--bundle-packages` installs only the core
requirements. Inventory, extraction and plots are then unavailable regardless
of `output_reader`. Validation, direct runs, jobs and log tools remain in the
plugin. Setting `"output_reader": "none"` also disables the output tools but keeps
their code.

### Bundling the Python packages

With `--bundle-packages`, the plugin can start offline on a compatible system.
Its `site-packages/` contains the core requirements and any successfully installed
dependencies for the selected reader. The `bundle.json` manifest records the build
platform, interpreter, output reader, package versions and missing optional packages.

Build for each target operating system, processor and Python version. The script
uses the interpreter running it unless you specify `--python PYTHON`. The default
filename is `dist/opm-flow-mcp-<version>-py<X.Y>-<os>-<machine>.zip`.

At startup the launcher compares the interpreter's Python extension suffix and machine
architecture with the bundle. It tries the current Python, then `pythonX.Y` on `PATH`
and, on Windows, `py -X.Y`. If no interpreter matches, or the configuration requests
a different reader, the launcher warns and falls back to pip. A configuration requesting
`"none"` accepts any bundled reader. With a compatible bundle the launcher runs
Python with `-S -P` and adds the bundled `site-packages/` explicitly.

Building with `--bundle-packages` needs access to a pip package source. The script
installs into a scratch environment, copies the packages without pip, and precompiles
checked-hash `.pyc` files. Before writing the zip it starts the staged launcher, checks
the configuration and lists the tools. The summary warns if the requested output
tools are unavailable. Use `--no-check` to skip this smoke test. Both `--no-check` and
`--python` require `--bundle-packages`.

### Bundling flow

Use `--flow DIR` to copy an installation into `flow/` inside the plugin. The script
looks for `flow` or `flow.exe` in `bin/` and the top level, then accepts a single match
elsewhere under the folder. It copies symlink targets as regular files. The bundled
configuration points `local.flow_binary` at the executable relative to the plugin
root, for example `flow/bin/flow`. The cluster keeps its own `flow_binary`. Bundling
Flow leaves `local.enabled` unchanged. If it is false, `validate_deck` requires local
`opmi` even when the plugin includes Flow.

A zip with Flow targets the build platform. Without `--bundle-packages` it defaults
to `dist/opm-flow-mcp-<version>-<os>-<machine>.zip`. The launcher uses the
`executables` list in `bundle.json` to restore executable permissions after unpacking.

Include any shared libraries that the target machines lack. The script uses
`otool -L` on macOS or `ldd` on Linux to report dependencies outside the bundled
folder and system library directories. A relocatable installation can use
`@loader_path` or `$ORIGIN` to locate its libraries. With `--bundle-packages` and
local runs enabled, the smoke test asks `flow_options` which local executable the
server uses and reports whether it runs on the build machine.

### Bundling the SSH configuration

If `cluster.ssh_config` is set, the script copies that file into the plugin as
`ssh_config` and updates the bundled setting to match. Relative source paths resolve
from the checkout. Absolute paths and paths starting with `~/` are also accepted.
A missing file stops the build.

The [SSH runner](configuration.md#how-the-ssh-connection-is-made) reads this copy in
place of the user and system SSH configuration files. The packaging script does
not follow references such as `IdentityFile`. Those paths must work on the machine
running the plugin.

## The output readers: `opm` and `resdata`

The [output tools](simulations.md#reading-the-output-files) share a reader, NumPy and
Matplotlib. Set [`output_reader`](configuration.md#output_reader) to choose the packages.

- **`opm`** is the default.
  [requirements-opm.txt](https://github.com/kjetilly/opm-flow-mcp/blob/main/requirements-opm.txt)
  includes the `opm` bindings. Wheel availability depends on Python and platform.
  If the macOS wheel reports missing Homebrew libraries, try `brew install cjson fmt`.
  You can also [use a local build of the bindings](development.md#a-development-checkout).
- **`resdata`** uses
  [requirements-resdata.txt](https://github.com/kjetilly/opm-flow-mcp/blob/main/requirements-resdata.txt).
  It can be useful where an `opm` wheel is unavailable. It reads `SMSPEC`/`UNSMRY`
  summaries and cannot read `ESMRY`.
- **`none`** skips the optional installation and disables all nine output tools.
  The tools that read Flow's text logs remain available.
