# Desktop interface

The entry point is `launch gui`; `--runtime` chooses an output directory separate from the program. Load the example or choose a family to inspect it. `--page topology|viewer|devices|guide|tools` selects the first page (`guide` opens the topology page with its structure notes, `tools` unfolds the advanced tools).

The theme is the shared one of all tools, `_vendor/vco_shared/uikit/fieldwork_tk.py` (never edited here). Main and log windows use a header, neutral global actions and product-purple focus. **Generate** writes circuit files and builds into the work library when Virtuoso is available. The status chip reports idle, running, completion, warning or error. Background work has a progress indicator and cancellation; errors and task receipts remain in the log. Drawings use the theme Canvas palette.

The header holds the global actions: **Open project**, **Save project**, **Structure packs** (install, remove,
verify and list structure packs, [PACKS.md](PACKS.md)) and **Passive structures…** (choose the magnetic structure of
each magnet cell, its PGS / GND ring switches and leg side, and its pre-simulation model; sizes are set in Flux,
[PASSIVE.md](PASSIVE.md)). A read-only line under the structure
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
2. **Circuit graph** — the schematic layout for the packaged flat or split hierarchy. Pick a cell in
   **Hierarchy**, go **Up**, or double-click a module. The graph uses the schematic's symbols, terminal positions,
   orthogonal wires, labels, pins and bus taps. A design with an export receipt opens the saved drawing, including
   the geometry probed from the bound masters when Virtuoso ran.
   Clicking a device fills the **Details** panel with its instance path, PDK mapping, connections and parameters.
   Clicking a wire lists its connections. Ideal shorts (analogLib `iprobe`, `SHORT_*`) appear as continuous links.
   **Show ideal shorts** shows their symbols at the same positions. Use **Fit window**, **Fit width**, the mouse wheel
   and drag to navigate. The draft redraws after edits and **Redraw** refreshes it immediately.
3. **Devices and nets** — every instance of the hierarchy as a tree table (device or structure, key parameters,
   terminal -> net). Double-click a row to open it in the circuit graph with the instance selected.
4. **Advanced tools (optional)** — folded by default. Generating the circuit needs nothing here: Generate also writes
   the testbench. **Show advanced tools** unfolds three groups, one line of purpose per tool: static analysis without a
   simulator (passive port analysis, bank workbook), testbench export (VCO testbench, levels L-a…L-d) and simulator
   measurements (HB and noise at the current codes, bank admittance AC, external optimizer at the current codes).
   **Measure HB and noise** logs f0, power, PN and the FoM in the positive convention
   (`-PN + 20*log10(f0/offset) - 10*log10(P/1 mW)`, the same expression as the TB Generator's Maestro output).
   **Results and receipts** below stays visible: tool, diagnosis and PDK discovery outputs are written there.

## Side panel

The **Design** page holds the topology variant, design frequency, tuning controls, the **Circuit modules** and the
output target. **Circuit modules** are collapsible sections, all collapsed by default, so the whole design is
visible at a glance: **gm core** (NMOS W / L), **Main array** and **Aux array** (C_LSB and the all-on C_total),
**Tail R array** (R_LSB and the all-codes R_total, only with `tail_r` enabled) and **Inductor** (L and Q). Click a
header to expand it. An expanded module lists its bound devices, one line each: role and cell, the first and second
scaling parameter (actual CDF names, `(Auto)` when the construction decides), the PDK value read back for a
capacitor or resistor, the fixed parameters, and a **Settings…** button. The array modules end with the **Inverters**
that drive their switches (below). The main array also holds the array
construction (shared by every bank), the MOM / switch unit fields and the capacitance estimate; the inductor section
holds the differential L, the winding Q, **Cfix** and **Recompute L**, which restores the estimate at the displayed design
frequency.

**Cfix, differential (fF)** is everything on the tank except the main array, as one capacitor from P to N: devices,
wiring, off switches, the aux array and the fixed capacitors of the schematic (a capacitor from each side to ground
counts half). With it the automatic L is `1/((2π·f0)²·(Cfix + Cmain))`: f0 is the design frequency and Cmain the main
array at its middle code. The line below shows the values, the unit and the code used, and what L means for coupled
windings. An L you typed is never replaced; **Recompute L** goes back to the automatic value. An empty field keeps the
earlier rule (all bits on at f0). See [project fields and estimate assumptions](SCHEMATIC.md#array-sizing-and-ideal-passives).

**Settings…** opens the device settings dialog (one window per device). **Binary scaling** (array devices only):
the first parameter (or **Auto** for the construction's sizing rules), whether it gets **larger or smaller as the bit
grows** (Auto: a resistor's length, resistance and segments shrink, everything else grows), and the **Second**
parameter from the master's count fields (default: the multiplier). Only these change per bit; the line below shows
the first parameter bit by bit. **CDF parameters** lists every CDF parameter of the bound master with its prompt,
units and the value the generator writes for bit 0. The first and second parameter are edited there, in their own rows
(marked 1st / 2nd): the value is that of bit 0. Edit any other field to fix it for every bit of the module (marked ●;
**Reset** returns to the generated value). An edit changes only its own field: the other fields, the design and the
diagram wait for **Apply** or **OK**, which take all edits at once. With a Virtuoso workspace attached, the PDK's CDF
callbacks then run on the new values in the background; fields the callbacks compute (the total C or R) show the new
value, the **PDK value** column shows what the PDK keeps and a clamp is shown as a warning. A field the PDK computes from
others, such as the finger width of a FinFET from its fins, is marked **set by the PDK from …** and cannot be edited.
Nothing blocks: the PDK value is used at export. **Apply** keeps the window open; **Apply** / **OK** store the settings in the project
(`device_parameters`, [SCHEMATIC.md](SCHEMATIC.md#fixed-device-parameters)); **Cancel**, or closing the window, drops them.

**Inverters › Settings…** sizes the inverters of a module: finger width (fins on a FinFET), length, fingers and
multiplier of the NMOS and the PMOS at bit 0, and for each of the two whether it grows with the bit or has one size for
all bits. An empty field takes the size of the topology. The devices are those of **Logic circuits** in **Device
binding**. See [logic circuit sizes](SCHEMATIC.md#logic-circuit-sizes).

**Tuning controls** holds the register widths and, for a structure with a tail attachment, the **Tail resistor
array** checkbox with its style (binary or thermometer) and connection (parallel or series); see
[which structures support it](SCHEMATIC.md#tail-resistor-array). The array uses PDK devices; its ideal LSB stays a
project / CLI value. Unticking it removes the array, its sizing and its fixed device parameters. The Passive
structures dialog leaves it unchanged. With `tail_r` enabled, **Tail R array** lists the bypass MOS and resistor
devices and reports the resistor LSB and the resistance of the network for all eight codes, per
side, labelling the CDF source or the sizing estimate. See [tail weighting and estimates](SCHEMATIC.md#tail-resistor-array).

The **Device binding** page, top to bottom:

- **Work library** — select a workspace mapping and one of its libraries. The Studio reads the attachment
  immediately and recognizes, registers and locks the PDK. A background Virtuoso job checks the attachment
  and reads uncached device mappings. **Re-check with Virtuoso** repeats detection. See [WORK_LIBRARY.md](WORK_LIBRARY.md).
- **Registered PDK** — use the chooser inside **Library and PDK detection** to override automatic selection.
- **Devices by module** — the device library (default: the technology library) and view (default `symbol`), then one
  group per circuit module: **gm core** (nmos, pmos), **Main capacitor array** (switch, capacitor, bias resistor),
  **Aux capacitor array** (same as the main array until **separate** is ticked), **Tail resistor array** (only with
  `tail_r` enabled; choose **separate** to edit its bypass switches and resistor), **Inductor / transformer** (the ideal
  analogLib inductor, fixed; structures in **Passive structures…**), **Logic circuits** (nmos, pmos of every inverter;
  the same as the gm core until you choose others, **Plain devices** picks the non-RF standard-threshold pair). Each row is a cell of the device library (type
  `lib/cell` for another library); a MOS row has a Vt list with the threshold-voltage tiers that exist in the library
  for that cell, and choosing one switches the cell to the same name with that tier. Ideal C / R are analogLib, fixed.
  [BINDINGS.md](BINDINGS.md) "Devices by module".
- **Re-discover devices of the workspace** (the discovery runs by itself once the work library locks the PDK, cached
  per PDK and `cds.lib`, [WORK_LIBRARY.md](WORK_LIBRARY.md)), model files, **Resolve terminals and CDF** (each master read once; a MOS with more than four
  terminals asks before its extra terminals are wired), **Load binding** / **Save binding**, **Merge into registered
  binding** (diff against a similar binding) and **Check capabilities** (the same report as `launch pdk check`,
  [NEW_PDK.md](NEW_PDK.md)).
- **Device parameter mapping** — per role: canonical parameter, CDF name, netlist name and source (`binding`, `found`,
  `confirm`). Double-click to edit; **Save as user override** keeps the edits in `<runtime>/pdk-param-overrides/` for
  that PDK ([NEW_PDK.md](NEW_PDK.md) "Parameter recognition").

The **Advanced tools** page has **Check library pins**: it reads the generated cells of the design from disk in a new
Virtuoso process, compares every instance with the pins of its symbol, and restores connections that a Virtuoso session
with earlier symbols dropped ([NATIVE.md](NATIVE.md) "After a regeneration").

## Screenshots

Screenshots show the default sizes of the Class-B pack with the fictional `demo_a` binding, no measured result: empty.png,
example.png (topology page), graph.png (circuit graph with the details panel), devices.png, tools.png (advanced tools
folded), notes.png (structure notes), worklib.png (Device binding page with a synthetic work library, made by
`examples/make_work_library.py`), parammap.png (the Device parameter mapping of `demo_a`), running.png and result.png
(generation into the work library, scripts only). The running view captures actual background file generation,
without a solver.
A second size check uses 1280×800 (compact.png). No real EDA session is used. `tools/capture_ui.py` reproduces them.
See [SCHEMATIC.md](SCHEMATIC.md) for the packaged hierarchy and top-level plans.

`vco_studio/studio/ui_fonts.py` matches the kit font preferences without case sensitivity for X servers exposing lowercase family names. The theme source is unchanged. Screenshot capture requires Pillow only for development; normal use does not.
