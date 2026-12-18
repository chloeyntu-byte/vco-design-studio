# Desktop interface

The entry point is `launch gui`; `--runtime` chooses an output directory separate from the program. Load the synthetic example or choose a family to inspect it. `--page topology|viewer|devices|guide|tools` selects the first page (`guide` opens the topology page with its structure notes, `tools` unfolds the advanced tools).

The shared theme is vendored unchanged in `vco_studio/fieldwork_tk.py`. Main and log windows use a header, neutral global actions and product-purple focus. Generate circuit files is the primary design action; native execution is separate. The status chip reports idle, running, completion, warning or error. Background work has a progress indicator and cancellation; errors and task receipts remain in the log. Drawings use the theme Canvas palette.

The header holds the global actions: **Open project**, **Save project**, **Structure packs** (install, remove,
verify and list structure packs, [PACKS.md](PACKS.md)) and **Passive structures…** (choose the magnetic structure of
each magnet cell and its pre-simulation model, [PASSIVE.md](PASSIVE.md)). A read-only line under the structure
buttons summarises the magnet selection; its full text is a tooltip. Without any installed pack the window opens
empty and the status says so.

## Pages

The main notebook has four pages, in this order; a newly chosen structure opens on the first one.

1. **Topology** — the selected variant drawn flat, the way its source paper draws it (drawings come from the
   structure pack, see [PACKS.md](PACKS.md)). Every device label is the instance path in the generated schematic
   (`GM/MN1`, `CT_MAIN`); selecting a device shows its module cell and the top-level net of each terminal.
   `./launch topology check <family> <variant>` extracts the drawing's nets with the same rules as the schematic plan
   and requires every top-level schematic instance to appear, so the drawing cannot show a connection the schematic
   lacks. The right panel gives the citation, figure number, PDF page and caption from the pack's paper index; figure
   images are not distributed (set `VCO_STUDIO_PAPER_FIGURES` to a folder with your own crops).
   **Structure notes…** opens the variant's mechanism and qualification text (overview, features, connectivity, use
   and calibration, reference data with its conditions, provenance) as a formatted dialog.
2. **Circuit graph** — the packaged hierarchy the native export builds: the top cell and each module cell below it
   (this release packages the flat hierarchy only). Pick a cell in **Hierarchy**, go **Up**, or double-click a module
   to open it. The drawing is an automatic channel layout: device cards sit on both sides of a routing channel, every
   net is a drawn wire with junction dots at the pins and its name at the wire end, cell ports are flags, and nets that
   span several rows run through a trunk on the left. No device is left with label-only connections
   (`graphview.check_layout` checks every pin). A card names the instance and the device it becomes: the binding role's
   library/cell, `ideal · analogLib/<cell>` for ideal primitives, and for a magnet cell its Flux structure (the project
   selection, else the pack default) and its pre-simulation model (ideal / quick / em / em_fit). Without a bound PDK
   devices are shown by role.
   Clicking a device fills the **Details** panel: instance path, cell, PDK library / cell / view, terminal -> net (and
   the other pins on that net), and every parameter as the netlist writes it — the generated value after the role's
   FinFET `fin` rule, its CDF name (`parameter_map`) and its Spectre name (`netlist_parameter_map`); mappings that the
   parameter recognition flags carry `[confirm]`, and the panel names the mapping source (the binding, or a user
   override file). Clicking a wire lists its connections. Ideal shorts (analogLib `iprobe`, `SHORT_*`) are drawn as
   taps on the wire they join; **Show ideal shorts** draws them as small devices. Devices of one family (the bits of
   an array) share a row. Names that do not fit are shortened with … and shown whole on hover. A cell opens fitted to
   the window (**Fit window**, **Fit width**); the wheel zooms, dragging pans. The draft follows the inputs (redrawn
   about 300 ms after an edit; **Redraw** at once); after **Generate circuit files**, and until the next edit, the
   generated design directory is drawn.
3. **Devices and nets** — every instance of the hierarchy as a tree table (device or structure, key parameters,
   terminal -> net). Double-click a row to open it in the circuit graph with the instance selected.
4. **Advanced tools (optional)** — folded by default. Generating the circuit needs nothing here: Generate also writes
   the testbench. **Show advanced tools** unfolds three groups, one line of purpose per tool: static analysis without a
   simulator (passive port analysis, bank workbook), testbench export (VCO testbench, levels L-a…L-d) and simulator
   measurements (HB and noise at the current codes, bank admittance AC, external optimizer at the current codes).
   **Results and receipts** below stays visible: tool, diagnosis and PDK discovery outputs are written there.

## Side panel

The **Design** page holds the topology variant, operating point, tuning controls, tuning-array construction and
the output target. **Tuning array units** shows the actual bound parameter names and bit-zero values for the switch,
capacitor and bias resistor. Choose an explicit parameter or edit its unit value, or select **Auto** to restore the
construction's sizing rules. Switch masters are selected under **Device binding**. The **Ideal passive configuration**
directly below shows the calculated differential inductance and winding Q. **Recompute L** restores the estimate at
the displayed design frequency. See [project fields and estimate assumptions](SCHEMATIC.md#array-sizing-and-ideal-passives).

The **Device binding** page, top to bottom:

- **Work library** — choose a workspace `cds.lib` (file dialog) and one of its libraries (list, design libraries
  first). The technology library it is attached to and the matched PDK are shown at once, and the matching registered
  binding is loaded and locked; **Check with Virtuoso** re-reads the attachment through your native profile. Native
  builds then write into this library (existing cells only after you confirm), and the Flux hand-off carries it. A
  library whose technology no registered binding declares offers **New PDK: onboard…**. See
  [WORK_LIBRARY.md](WORK_LIBRARY.md).
- **Registered PDK** — pick a registered PDK and **Load** it (the synthetic `demo_a` ships).
- **Devices by module** — the device library (default: the technology library) and view (default `symbol`), then one
  group per circuit module: **gm core** (nmos, pmos), **Main capacitor array** (switch, capacitor, bias resistor),
  **Aux capacitor array** (same as the main array until **separate** is ticked), **Inductor / transformer** (the ideal
  analogLib inductor, fixed; structures in **Passive structures…**). Each row is a cell of the device library (type
  `lib/cell` for another library); a MOS row has a Vt list with the threshold-voltage tiers that exist in the library
  for that cell, and choosing one switches the cell to the same name with that tier. Ideal C / R are analogLib, fixed.
  [BINDINGS.md](BINDINGS.md) "Devices by module".
- **Discover devices**, model files, **Resolve terminals and CDF** (each master read once; a MOS with more than four
  terminals asks before its extra terminals are wired), **Load binding** / **Save binding**, **Merge into registered
  binding** (diff against a similar binding) and **Check capabilities** (the same report as `launch pdk check`,
  [NEW_PDK.md](NEW_PDK.md)).
- **Device parameter mapping** — per role: canonical parameter, CDF name, netlist name and source (`binding`, `found`,
  `confirm`). Double-click to edit; **Save as user override** keeps the edits in `<runtime>/pdk-param-overrides/` for
  that PDK ([NEW_PDK.md](NEW_PDK.md) "Parameter recognition").

## Screenshots

Screenshots use only synthetic data (the Class-B example pack and the fictional `demo_a` binding): empty.png,
example.png (topology page), graph.png (circuit graph with the details panel), devices.png, tools.png (advanced tools
folded), notes.png (structure notes), worklib.png (Device binding page with a synthetic work library, made by
`examples/make_work_library.py`), parammap.png (the Device parameter mapping of `demo_a`), running.png and result.png
(generation into the work library, scripts only). The running view captures actual background file generation,
without a solver.
A second size check uses 1280×800 (compact.png). No real EDA session is used. `tools/capture_ui.py` reproduces them.
Generated Virtuoso views from an earlier release: virtuoso-top-hegazi-tail.png, virtuoso-top-lim.png,
virtuoso-top-du.png (top levels), virtuoso-symbol-top.png (top symbol) and virtuoso-symbol-transformer.png (one-turn
transformer symbol); topology.png shows a topology from a structure pack that is not part of this repository. See
[SCHEMATIC.md](SCHEMATIC.md) for the packaged hierarchy and top-level plans.

`vco_studio/ui_fonts.py` matches the kit font preferences without case sensitivity for X servers exposing lowercase family names. The theme source is unchanged. Screenshot capture requires Pillow only for development; normal use does not.
