"""The output tools: what is in the output files of a simulation (output_inventory), the
numbers in them (extract_*) and plots of them (plot_*).

  readers.py   the package that reads the binary files: opm.io.ecl or resdata
  results.py   locating the files, grid geometry, extraction, and the two basic plots
  plots.py     well curves, well placement, several slices, 3D view
  tools.py     the tools as the server offers them

Importing this package needs nothing beyond what the server itself needs. The reader, numpy
and matplotlib are imported when they are used; require_packages() says whether they are there.
"""

from .readers import PACKAGES
from .results import require_packages
from .tools import TOOL_NAMES, register

# Added to the server's instructions when the tools are offered.
INSTRUCTIONS = (
    "To work with the output files of a finished (or running) simulation: output_inventory "
    "lists what is available, extract_summary / extract_cell_data return the numbers "
    "(or write CSV/JSON/NPZ files), and the plot tools make PNG plots: plot_summary "
    "(summary vectors), plot_well_curves (wells compared, one panel per vector), "
    "plot_well_placement (map of the wells), plot_cell_property (one slice of a cell array), "
    "plot_cell_slices (several slices or report steps on one colour scale) and plot_grid_3d "
    "(3D view, cut open with a box or value cutoffs). "
    "Point them at a run with run_id, case_path, or deck_path (+ output_dir)."
)

__all__ = ["INSTRUCTIONS", "PACKAGES", "TOOL_NAMES", "register", "require_packages"]
