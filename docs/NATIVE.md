# Native schematic export

Generate a design before exporting it. For a standalone logical split with the bundled Class-B CMOS seed:

    ./launch project class_b --variant cmos --output example-project.json
    ./launch generate --project example-project.json --out example-design
    ./launch native export example-design --hierarchy split --no-layout --library Demo --cell VCO --workspace . --output native-out

The exporter writes SKILL, the packaged graph, a names table and a request receipt before native execution.
Active_TOP contains the core and tuning devices. Passive_TOP contains the magnet cells and the connections that return
the independent Active contacts to the tank. The top level instantiates and connects both.

Pass `--interface` with a [vco.interface.v1](INTERFACE_V1.md) file from the external layout tool. Both bare
`--hierarchy split` and `--hierarchy split --no-layout` can prepare a logical split. The latter ignores
a neighboring interface file. Provide `--snp` for the Passive n-port and --segmented-fit for its
segmented model. --decap-from accepts the layout interface (vco.interface.v1), a DECAP or a layout receipt with matching identity. --flux-interface cross-checks
the Active interface used for EM. --magnet-views selects the magnet electrical model configurations.

Use native netlist-post with a verified split receipt and an interface carrying the extracted Active deck and frozen
Passive data. It checks the port order and source digests before exporting the composite netlist. Use postcal --dry-run
to inspect the control sweep and fixture ports before running extracted-netlist calibration.

### Cross-tool checks are warnings

The exporter refuses only what makes its own output wrong (an interface of another design or top cell, an Active
section that does not match its hash, a changed frozen release in netlist-post, mismatched extraction and n-port
identities). Rules that belong to other tools are recorded, never enforced here; a caller policy (the optimizer
workbench, a script) decides whether they block:

- **EM freshness.** Flux is the only judge of whether its EM result is current. native export and netlist-post
  record `em_status` (`missing` / `current` / `stale` / `unknown`) in the receipt (netlist-post: in its result) with
  a line in `warnings[]`. Without Flux the status is `unknown` and the export goes on. With `--flux-interface` the
  delivered Active section must still match the one Flux solved; Flux being unavailable for that check is a warning.
- **Magnet structure selection.** When the interface draws other magnet structures than the project selection, the
  export uses the interface; `passive_selection.applied` is `mismatch`, `passive_selection.mismatch` lists the
  differences and each is a warning.
- **CDF preflight.** When the PDK CDF probe itself cannot run (Virtuoso batch failure, incomplete readback),
  `--no-cdf-preflight` exports without it; the receipt carries a warning. PDK callback results are warnings as before.
  A check that times out (no new output for 180 s, usually a busy host) is run again later instead.

## Symbol and schematic consistency

Every native build reads the generated cells back from OA (`vco_studio/kernel/symcheck.py`) against its generation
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

### After a regeneration

An interactive Virtuoso session that had cells of the work library open still holds their previous versions after a
regeneration. The receipt's `virtuoso_refresh` names `refresh-virtuoso.il` of the run folder; `load` it in that
session's CIW to reload the regenerated cellviews it holds (read-only, unmodified ones, and only the cellviews this
build wrote, not a hand-made view of a regenerated cell) and redraw its windows. It reloads nothing in a session whose
library of that name is another physical library (another workspace), and it names the cellviews it left because they are
open for edit; `virtuoso_refresh.changed_pins` lists the cells whose pins differ from the previous export. The
Studio log and the command line (on stderr) name the command after a build that replaced cells.

Do this before any **Check and Save**. A session that still holds the earlier symbol of a cell drops the connections to
the pins that symbol does not have, and saves the schematic without them: the drawing looks right, a restart and a full
netlist keep the short instance line, and Spectre stops with, for example, "requires 4 terminals, but has only 3". The
connections are found and restored by

```sh
./launch native check --workspace DIR --library LIB --cell TOP --output NEW_DIR [--no-repair]
```

which reads the cells the last verified export recorded, in a new Virtuoso process. The Studio runs the same check from
**Advanced tools › Check library pins** and before it opens the TB Generator on a DUT that is already in the library. A cell
open for edit is reported and left alone. The exit code is 1 when pins do not match or the library holds no record of the design.

Cells the previous export of the design wrote and the new one does not need (the tail array cells after the array is
switched off) move to `unused-cells` of the run folder; copy them back to undo. Only recorded cells are moved: a cell of
your own, one another cell of this library still uses, or one that is open in Virtuoso stays, with a warning in the last
two cases. Other libraries are not searched: when one of them places such a cell, use `--keep-unused` or copy the cell back.
`--keep-unused` leaves them all.

## MCO variable profile

Every native export also writes `mco-variables.json` (schema `ds.mco_variables.v1`, `vco_studio/kernel/mco_profile.py`) next
to `native-receipt.json` and records it in the receipt as `mco_variables` (path, digest, design directory, counts). A
testbench generator reads it to give the MCO optimizer of the Maestro view its variables, links and corners. Regenerate
it from an existing export directory, optionally with the task spec and the adopted code table:

    ./launch mco-variables native-out --spec task.json --lut delivery/lut.json

The profile is derived from the export's own data, with no per-family rules: the packaged graph (hierarchy, roles,
values, bank bit cells, registers), `names.json` (paths, net pairs, split/flat path aliases), the receipt (OA cell
names, library, cell), the binding (CDF names from `parameter_map`, `limits`, `fabrication.grid`, derived CDF fields)
and the project (VDC, per-code bias table, structure recipe).

- `variables`: one entry per tuned instance parameter (path below the DUT instance, OA cell and instance, master,
  CDF name, value, min / max / step, unit, `link_group` and `link_ratio`, `effects` among pn / f0 / power /
  loop_gain, `role`, the `derived` CDF fields the PDK callback recomputes from it). Tuned: core and bias MOS (w, nf,
  l), fixed and bias capacitors, the unit capacitor, switch (w, nf) and bias resistor (w) of every bit of every bank,
  plus VDC as a design variable when it is a plain value (a per-code bias table makes it an expression of the code:
  skipped).
- `derived`: the CDF fields the PDK callback recomputes from that parameter (a MOS total width, a resistor's
  summed length / width, a switch's diffusion area / perimeter / squares). MCO writes instance parameters without the
  callbacks, so these fields are not recomputed; each such entry carries a `note` saying so, and one warning repeats
  it. The testbench generator / MCO decide how to handle them (callback-driven writes or updating the fields).
- `default_selected`: whether the optimizer selects the entry by default. A bank switch sized by both w and a finger
  count has one redundant degree of freedom (its total width): the w group is selected, the finger-count group is
  offered unselected (its `reason` says why). Every other entry, VDC included, is selected.
- Links: P/N mirror devices (same cell, same device and values, nodes swapped by the net pairs) and the same device of
  every bit of a bank register share a group. Each member's min / max / step is the base member's times its ratio to
  the base value, so every member has the same number of steps. Ratios that are not integers on a gridded parameter
  make the group continuous (no step, warning).
- Range: the current value x [0.5, 2], clipped to the limits of every member (binding limits, CDF probe limits,
  fabrication grid ranges), anchored on the current value with the PDK grid step (MOM finger counts even).
- Replicated banks (`bank_style` replicate: every bit instantiates one unit cell, and only that register's bank cell
  instantiates it): each unit-cell parameter is one `kind: "master"` row for all copies, in the MCO master scope
  (`parameter_id` = `m_` + sha1 of the compact JSON `["master", library, cell, "schematic", instance, name]`, with
  `implementation_library` / `_cell` / `_view` / `_instance` and `name`, `occurrences`). P/N mirrors inside the unit
  cell share a link group; no bit links (the unit is every bit). Cells reused for other functions (switch drivers,
  DECAP) stay skipped. Per-bit cells (scaled, replicate_mcap) give per-instance rows as above.
- `status`: `complete`, or `incomplete` with `errors` when the generated design directory or the PDK binding is not
  found (an export kept away from its design: pass `--design`). The CLI then exits 1; the export hook still writes
  the file and adds a receipt warning.
- `registers`: bits, code variable, active level (from the circuit: switch type and inverters between the bit pin and
  the gate; the declared level otherwise), the codes with every capacitor on / off, the center code 2^(N-1), the
  follower registers and the main code's LUT when a `vco.lut.v1` table is available.
- `spec`: band ends, power limit, PN targets and the FoM targets computed from them at the band center and the power
  limit; null with the reason when no spec is found (`task.json` / `spec.json` above the export, or `--spec`).
- `skipped`: inductor / transformer cells, cells instantiated more than once (switch drivers, DECAP), supply
  decoupling capacitors, bank driver logic, kept parameters, each with its reason.

A missing input gives a warning; the export itself never fails because of the profile.
