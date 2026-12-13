# Installation and packaging

The README has the commands. This page describes what the launcher, the plugin manifests and the
packaging script do.

## The launcher

[scripts/launch.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/scripts/launch.py) is the
command an MCP client starts. It uses only the standard library, so it runs with any Python 3.12
or newer that has the `venv` module. It:

1. creates a virtual environment in a data directory,
2. runs `pip install -r requirements.txt` in it
   ([requirements.txt](https://github.com/kjetilly/opm-flow-mcp/blob/main/requirements.txt):
   `mcp`), then tries the packages of the output tools for the
   [`output_reader`](configuration.md#output_reader) of the configuration file:
   [requirements-opm.txt](https://github.com/kjetilly/opm-flow-mcp/blob/main/requirements-opm.txt)
   (`opm`, `numpy` and `matplotlib`; the default) or
   [requirements-resdata.txt](https://github.com/kjetilly/opm-flow-mcp/blob/main/requirements-resdata.txt)
   (`resdata`, `numpy` and `matplotlib`), in one pip command, so all of it or nothing is
   installed, and only warns if that fails. With `"none"` it installs nothing more,
3. starts `python -m opm_flow_mcp` with that environment, with `OPM_MCP_DATA_DIR` set to the data
   directory.

The launcher reads the configuration file the server will read: `--config`, else
`OPM_MCP_CONFIG`, else `config.json` in the data directory. If that file cannot be read or has a
bad `output_reader`, it warns and installs for the default, `opm` (the server then reports the
broken file). `--install-only` and `--reinstall` follow the same file, so give them the same
`--config` as the server command.

Steps 1 and 2 run only when a requirements file, the output reader or the Python version has
changed; the virtual environment is then made anew, so a change of reader also removes the
packages of the old one. Everything the launcher and pip print goes to stderr and to
`install.log` in the data directory, never to stdout, which belongs to the MCP protocol.

The data directory is `--data-dir`, else `$OPM_MCP_DATA_DIR`, else a per-user directory:
`~/.local/share/opm-flow-mcp` (or `$XDG_DATA_HOME/opm-flow-mcp`),
`~/Library/Application Support/opm-flow-mcp` on macOS, `%LOCALAPPDATA%\opm-flow-mcp` on Windows.
It holds the virtual environment, `install.log`, the server's `logs/` and the job store, and is
where the server looks for `config.json` when no configuration file is given.

A first installation with a cold pip cache can take longer than a client waits for a server to
start (often 30 to 60 s), which is why the README suggests `--install-only` before registering
the server.

## Agent Plugins 1.0.0 package

The repository root is a plugin in the vendor-neutral
[Agent Plugins 1.0.0](https://agent-plugins.org/specification) format, so a client that
implements that specification can load the directory as it is:

- [plugin.json](https://github.com/kjetilly/opm-flow-mcp/blob/main/plugin.json): the manifest
  (`$schema`, name `opm-flow-mcp`, version, description, author, repository, license, keywords).
- [mcp.json](https://github.com/kjetilly/opm-flow-mcp/blob/main/mcp.json): one stdio server,
  `python3 ${PLUGIN_ROOT}/scripts/launch.py`, with `--data-dir ${PLUGIN_DATA}`. The virtual
  environment, `install.log` and the server's logs therefore go to the data directory the client
  keeps for the plugin, which survives updates.

Both files validate against the published 1.0.0 JSON Schemas. Version 1.0.0 of the specification
has no user settings, hooks or install step, which has two consequences:

- **Configuration:** the packaged `mcp.json` cannot carry a path that is yours. The README lists
  the three ways to give the server its configuration file anyway.
- **First start:** the dependencies are installed when the server is first started, which may
  exceed the client's start-up timeout once. A [zip built with `--bundle-packages`](#redistributable-zip)
  avoids this.

## Redistributable zip

[package-for-dist.py](https://github.com/kjetilly/opm-flow-mcp/blob/main/scripts/package-for-dist.py)
builds a zip of the plugin, with a given `mcp.json` and configuration file, that a client such as
Claude or Codex can install as it is.

Its top level is the plugin root: `plugin.json`, the given `mcp.json`, the configuration file
under its own name, `scripts/launch.py`, `opm_flow_mcp/` and the `requirements*.txt` files.
`mcp.json` must pass the configuration file to the launcher as `${PLUGIN_ROOT}/<its name>`, for
example `"--config", "${PLUGIN_ROOT}/local-config.json"`. The script refuses an `mcp.json` that
does not, or that refers to any other `${PLUGIN_ROOT}/...` file the plugin does not have.

By default that is all: nothing is installed to build the zip, and the launcher installs the
Python packages with pip at the first start, as it does for a checkout (which needs network
access and may exceed the client's start-up timeout once). Such a zip has no compiled code, so it
works on every platform and Python version; it goes to `dist/opm-flow-mcp-<version>.zip` (or
`-o FILE`). The script does not start the server from it, since that would mean installing the
packages first.

### Leaving out the output tools

With `--no-output-tools` the zip has no output tools (`output_inventory`, `extract_*`, `plot_*`):
their code, `opm_flow_mcp/ext/output`, is not copied, and neither are the `requirements-<reader>.txt`
files. The launcher of such a plugin installs only `requirements.txt`, and `--bundle-packages`
bundles only that: no reader, numpy or matplotlib. The server validates, runs and monitors
simulations and tells the model that it has no output tools, whatever `output_reader` in the
configuration file says. (`"output_reader": "none"` also switches the tools off, but leaves their
code in the zip.)

### Bundling the Python packages

With `--bundle-packages` the Python packages are already installed in the zip, so the first start
does not need pip, network access, or the time either takes. The zip then also has
`site-packages/` with everything from `requirements.txt` and, where pip finds wheels,
`requirements-<reader>.txt` for the `output_reader` of the configuration file (`opm` by default,
`resdata`, or nothing with `"none"`). `bundle.json` records what `site-packages/` was built for,
the output reader, and the version of every package.

Compiled packages (numpy, matplotlib, pydantic-core, opm and others) only work with the Python
version and platform they were built for. The script builds for the Python that runs it, or for
`--python PYTHON`, so build one zip per operating system, processor and Python version you hand
out; it goes to `dist/opm-flow-mcp-<version>-py<X.Y>-<os>-<machine>.zip`. At start-up the
launcher uses the bundled packages with the Python that runs it if they fit.
Otherwise it looks for `pythonX.Y` on `PATH` (`py -X.Y` on Windows), so a `python3` of another
version still works when the right one is installed. Only when neither fits does it warn and fall
back to installing with pip, as without a bundle. It also falls back to pip when the
configuration file the server gets asks for another output reader than the bundle has (a bundle
without output tools, `"none"`, is never a reason to). The server then runs with `python -S`, on
the bundled packages only, unaffected by whatever else that Python has installed.

To bundle them, the script installs the packages into a scratch virtual environment, which
needs network access for pip. It copies them into the plugin without pip itself and precompiles
them (hash-checked `.pyc`, so nothing is written into the installed plugin at run time). Before it writes the zip,
it starts the server from the staged plugin with the `mcp.json` entry and checks that the server
answers and that the configuration file loads; `--no-check` skips this. The summary names the
output reader, lists the bundled packages and warns when the output tools would be missing.

### Bundling flow

`--flow DIR` bundles flow as well. The folder is copied into the plugin as `flow/`, with symbolic
links copied as the files they point to, because not every unpacker restores links from a zip.
The flow executable must be in it as `bin/flow`, as `flow`, or as the only file called `flow`
somewhere below. In the bundled copy of the configuration file, `local.flow_binary` is set to
that executable relative to the plugin root, for example `flow/bin/flow`, which the server
resolves against the folder that holds `opm_flow_mcp/`. The rest of the configuration is
unchanged; the cluster's `flow_binary` is the cluster's own flow and stays as it is. A zip with
flow is for the platform it was built on, so without `--bundle-packages` it goes to
`dist/opm-flow-mcp-<version>-<os>-<machine>.zip`. `bundle.json` lists the bundled executables
(with or without `--bundle-packages`), and the launcher makes them executable again if the
unpacker dropped their mode.

flow is as platform-specific as the Python packages, and it needs its shared libraries. The
folder must therefore hold everything flow needs that is not on every machine that uses the
plugin. The script lists the libraries flow loads from outside the folder and the operating
system's own directories (`otool -L` on macOS, `ldd` on Linux), since those must exist at the
same place on every such machine. A build tree usually links to many, such as Homebrew's boost,
suite-sparse and MPI on macOS; an installation made relocatable (RPATH `$ORIGIN` or
`@loader_path`) links to none. With `--bundle-packages`, the smoke test also checks that the
server uses the bundled flow, by asking it for flow's options, and reports whether flow runs on
the build machine.

### Bundling the ssh configuration

When the configuration file has `cluster.ssh_config`, the ssh configuration file it names is
copied into the plugin as `ssh_config`, and `cluster.ssh_config` in the bundled copy of the
configuration file is set to `"ssh_config"`, which the server resolves against the plugin root
and reads instead of `~/.ssh/config` (as `ssh -F` does). The file is looked up as a server running from the checkout would: an
absolute path (or `~/...`) as it is, a relative path relative to the checkout. The script stops
if the file does not exist. Only that one file is bundled: files it refers to, such as an
`IdentityFile`, are read on the machine that runs the plugin, so keys stay with
their users and never go into the zip.

## The output readers: `opm` and `resdata`

`output_inventory`, `extract_*` and `plot_*` need a reader of the output files (see
[Reading the output files](simulations.md#reading-the-output-files)), and numpy and matplotlib,
which are installed only together with it. `output_reader` in the configuration file picks it.

- **`opm`** (the default): `opm.io.ecl` from the `opm` package. PyPI has no `opm` wheel for every
  Python version (none for 3.15 at the time of writing; 3.12 works). On macOS the `opm` wheel
  from PyPI links against Homebrew libraries, so it also needs `brew install cjson fmt`, on every
  Mac that uses the plugin, bundled or not. On Linux the wheel is self-contained.
- **`resdata`**: Equinor's resdata package. Its wheels are self-contained on macOS and Linux, but
  it brings pandas and scipy along, so a bundle with it is about twice as large (a macOS arm64
  zip for Python 3.13 was 108 MiB, against 55 MiB with opm). It reads summaries from
  `SMSPEC`/`UNSMRY`, not from `ESMRY`.
- **`none`**: no reader, no numpy or matplotlib, and no output tools.
