"""Sphinx configuration for the opm-flow-mcp documentation.

Build it from the repository root with

    pip install -r docs/requirements.txt -r requirements.txt
    sphinx-build -W --keep-going docs docs/_build/html

The pages are Markdown (MyST). Mermaid diagrams are written as ```mermaid fences, so they render
both here and when the files are browsed on GitHub.
"""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path
from typing import Annotated, get_args, get_origin, get_type_hints

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # for the module reference (autodoc)

PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
PLUGIN = json.loads((ROOT / "plugin.json").read_text())

project = PYPROJECT["name"]
author = PLUGIN["author"]["name"]
copyright = f"%Y, {author}"
release = version = PYPROJECT["version"]

extensions = [
    "myst_parser",
    "sphinx.ext.autodoc",
    "sphinxcontrib.mermaid",
]

source_suffix = {".md": "markdown"}
exclude_patterns = ["_build", "requirements.txt"]
# Keep "straight" quotes: the text quotes JSON keys, paths and command lines.
smartquotes = False

# MyST: anchors for headings down to ### (for links such as configuration.md#the-cluster-section),
# and ```mermaid fences as the mermaid directive, the syntax GitHub renders too.
myst_heading_anchors = 3
myst_fence_as_directive = ["mermaid"]

# The recorded protocol messages are shortened with `…`, which is not valid JSON; Pygments then
# highlights them in relaxed mode, which is what we want, so that warning is not an error.
suppress_warnings = ["misc.highlighting_failure"]

# The docstrings are plain text with `code` in single backticks.
default_role = "literal"
autodoc_member_order = "bysource"
autodoc_typehints = "description"
autodoc_default_options = {"show-inheritance": True}
# The output readers (opm.io.ecl, resdata) are optional at run time and not installed to build
# the documentation.
autodoc_mock_imports = ["opm", "resdata"]

html_theme = "furo"
html_title = f"{project} {release}"
html_theme_options = {
    "source_repository": PLUGIN["repository"],
    "source_branch": "main",
    "source_directory": "docs/",
}


def literal_indented_blocks(app, what, name, obj, options, lines: list[str]) -> None:
    """The docstrings are plain text, not reStructuredText: an indented block in them (a table
    of names, a command line, an example) is meant exactly as it is written. Turn every such
    block into a plain-text literal block, which is how docutils keeps it."""
    out: list[str] = []
    in_block = False
    for line in lines:
        indented = line[:1].isspace() and line.strip()
        if indented and not in_block:
            if out and out[-1].strip():
                out.append("")
            out += [".. code-block:: text", ""]
            in_block = True
        elif line.strip() and not indented and in_block:
            if out[-1].strip():
                out.append("")
            in_block = False
        out.append(line)
    lines[:] = out


# id(function) -> (function, [(parameter, description)])
_field_descriptions: dict[int, tuple[object, list[tuple[str, str]]]] = {}


def unwrap_field_annotations(app, obj, bound_method: bool) -> None:
    """The MCP tools declare their parameters as Annotated[type, Field(description=...)].
    Show the bare type, and keep the description for annotate_parameters below. This only
    changes the annotations in the documentation build; the tools are registered by then."""
    try:
        hints = get_type_hints(obj, include_extras=True)
    except Exception:  # noqa: BLE001 - not every object has resolvable annotations
        return
    descriptions = []
    for name, hint in hints.items():
        if get_origin(hint) is Annotated:
            base, *extras = get_args(hint)
            obj.__annotations__[name] = base
            text = next(
                (e.description for e in extras if getattr(e, "description", None)), None
            )
            if text and name != "return":
                descriptions.append((name, text))
    if descriptions:
        _field_descriptions[id(obj)] = (obj, descriptions)


def annotate_parameters(app, what, name, obj, options, lines: list[str]) -> None:
    """Add the Field descriptions found by unwrap_field_annotations as :param: entries. They
    are plain text, so * (as in the wildcard WBHP:*) must not start emphasis."""
    found = _field_descriptions.get(id(obj))
    if found and found[0] is obj:
        lines += [""] + [
            f":param {p}: {text.replace('*', chr(92) + '*')}" for p, text in found[1]
        ]


def setup(app):
    app.connect("autodoc-before-process-signature", unwrap_field_annotations)
    app.connect("autodoc-process-docstring", literal_indented_blocks)
    app.connect("autodoc-process-docstring", annotate_parameters)
