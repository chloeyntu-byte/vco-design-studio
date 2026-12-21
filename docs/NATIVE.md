# Native schematic export

Generate a design before exporting it. For a standalone logical split with the bundled Class-B CMOS seed:

    ./launch project class_b --variant cmos --output example-project.json
    ./launch generate example-project.json --output example-design
    ./launch native export example-design --hierarchy split --no-layout --library Demo --cell VCO --workspace . --output native-out

The exporter writes SKILL, the packaged graph, a names table and a request receipt before native execution.
Active_TOP contains the core and tuning devices. Passive_TOP contains the magnet cells and the connections that return
the independent Active contacts to the tank. The top level instantiates and connects both.

Pass `--interface` with a [vco.interface.v1](INTERFACE_V1.md) file from the external layout tool. Both bare
`--hierarchy split` and `--hierarchy split --no-layout` can prepare a logical split. The latter ignores
a neighboring interface file. Provide `--snp` for the Passive n-port and --segmented-fit for its
segmented model. --decap-from accepts a DECAP or layout receipt with matching identity. --flux-interface cross-checks
the Active interface used for EM. --magnet-views selects the magnet electrical model configurations.

Use native netlist-post with a verified split receipt and an interface carrying the extracted Active deck and frozen
Passive data. It checks the port order and source digests before exporting the composite netlist. Use postcal --dry-run
to inspect the control sweep and fixture ports before running extracted-netlist calibration.

## Symbol and schematic consistency

Every native build reads the generated cells back from OA (`vco_studio/symcheck.py`) against its generation
manifest (receipt `planned_writes`: every cell and view the build's SKILL writes, the split / model-view auxiliaries
`_SNP`, `_SNP_OPEN`, fmp, `_FIT` and `_QM` helpers included): each required view exists and opens (a cell with a
symbol alone fails), each cell has a symbol view, the terminals of each schematic view (`schematic`,
`schematic_ideal`, `schematic_lvs` and the model views a config build adds) equal the symbol's terminals in name,
direction and bus width, and every instance connects every terminal of its master by name to a net that exists in the
cell, with the terminal's width. After the config build each config view is read back as saved (`expand.cfg`: top
cell view, view list, stop list and every cell binding) and must equal what was written; a binding to a view no
native run of the export writes is a failure unless it waits for an external step, which is listed under
`symbol_consistency.pending` (config_post: the Active `av_extracted` view of the extraction). A difference fails the
build with the cell, view and terminals named, and the work library is restored. The receipt records the result as
`symbol_consistency` (`readback`: the TSV of the readback).

In a work library the build also reads the other cells' schematic views that instantiate a regenerated cell (a
testbench, a hand-made cell, a cell of an earlier generation such as the Active / Passive cells of a previous split
export). An instance whose connections no longer match the new terminals (a wider register bus, a new tail-array
bus, a removed VDC pin, a magnet's GND pin) is a warning naming the cell, the instance and the terminals, with "no
longer used by the design" for a cell the Studio offers to remove; `symbol_consistency.users` lists them. These are
not the build's cells, so they do not fail it.

An interactive Virtuoso session that had cells of the work library open still holds their previous versions after a
regeneration. The receipt's `virtuoso_refresh` names `refresh-virtuoso.il` of the run folder; `load` it in that
session's CIW to reload the regenerated cellviews it holds (read-only, unmodified ones, and only the cellviews this
build wrote, not a hand-made view of a regenerated cell) and redraw its windows. It reloads nothing in a session whose
library of that name is another physical library (another workspace). The
Studio log and the command line (on stderr) name the command after a build that replaced cells.
