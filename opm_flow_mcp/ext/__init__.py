"""Optional parts of the server, one package each. The server works without any of them: it
looks for each at start-up and offers its tools only when the package is there and the Python
packages it needs are installed. scripts/package-for-dist.py can leave an extension out of a
plugin altogether.

  output/   reading, extracting and plotting the output files of a simulation (needs a reader
            of the files, opm or resdata, and numpy and matplotlib)
"""
