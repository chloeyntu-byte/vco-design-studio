# Schematic packaging, placement and symbols

The simulation graph (the topology template of the structure pack) stays flat at the top and is never edited for
drawing. `vco_studio/kernel/schematic.py` packages it into a reusable hierarchy for Virtuoso and the
UI, following a conventional Class-B VCO cell hierarchy (top → gm core, capacitor array → unit →
inverter, inductor, tail):

| level | cell (suffix after the top cell name) | instance name at top | contents |
|---|---|---|---|
| top | `<TOP>` | — | module symbols + fixed caps / damping resistors, real wires |
| inductor | `IND_TANK`, `IND_TAIL`, `IND_XFMR`, `IND_HEAD` | `L_TANK`, `L_TAIL`, `L_XFMR`, `L_HEAD` | windings, series/parallel loss, all mutual couplings of that magnetic structure |
| gm | `GM`, `GM_N`, `GM_P` | `GM`, `GM_N`, `GM_P` | core transistors |
| bias | `BIAS` | `ISRC` | current-source device and its bypass cap |
| array | `CT_MAIN`, `CT_AUX` | `CT_MAIN`, `CT_AUX`, `CT_DM`, `CT_CMP` … | binary units `U<bit>_<k>` |
| unit | `CTU_MAIN`, `CTU_AUX` | `U<bit>_<k>` | `MSW`, `RBP`/`RBN`, `CP`/`CN`, `INV` |
| inverter | `INV` | `INV` | `MP`, `MN` |

One magnetic structure is one inductor cell: mutual couplings never cross a cell boundary
(Spectre `mutual_inductor` needs both windings in one scope). Inductor cells are drawn as
one-turn winding outlines (SNPFit style) so the symbol can later be swapped for an EMX/S-parameter
`nport` view with the same port names. An inductor cell may expose an internal floating node
(e.g. the Lim/Murphy-CMOS transformer centre `MID`) as a port for that purpose.

Electrical identity: `schematic.equivalence()` flattens the packaged hierarchy and the
electrical graph (with effective hierarchy parameters) and requires the same devices and
parameters, the same partition of device terminals into nets (internal nets stay scoped, so a
missing port is caught) and the same terminals on every top-level port. Native export refuses a
non-equivalent packaging, lays out with the pin geometry probed from the bound masters (and
their bound view), and fails on any error-severity Check marker.

Generated schematics and the Circuit graph put active blocks in vertical order with P on the left and N on
the right. Inputs and supplies sit in a left column and differential outputs sit in a right column. The split
layout roles place Active_TOP to the left of Passive_TOP. Inside Active_TOP every instance is centred on one
vertical axis, ordered from the supply to ground as the circuit stacks: the PMOS tail (resistor array or current
source), the PMOS core, the main and aux arrays, the fixed capacitors, the NMOS core, what sits on the NMOS source
node (a 2f array, a link capacitor), the NMOS current source and the NMOS tail resistor array; P before N within a
level. Fixed capacitors (C0, DECAP, fixed tank capacitors) lie across the axis, the P-leg net on the left. The tail
resistor array cells (TR_N / TR_P) draw one column per bit, MSB on the left and LSB on the right, evenly spaced: the
control word tap (and, on the NMOS side, the gate inverter) on top, the bit's series resistors in the middle and the
bypass switch at the bottom. The switches share one row that carries the series chain R -> MSB ... LSB -> S; each
bit's resistors bridge their switch through a left and a right lane, and the gate takes its net label (SWG<k>, or
the control bit on the PMOS side) because the resistors lie between the inverter and the switch. A parallel array draws
each branch vertically between two lines: S, resistor, switch, R on the NMOS side and R, switch, resistor, S on the PMOS
side.
Cap unit cells put the inverter above the switch and
mirror the capacitors and bias resistors around the switch. The bias rail connects to SW above the inverter,
and its output runs vertically to the switch gate. The P wire wraps below the device row and carries the P label.
The graph projects the same schematic plan and reads the saved plan from a matching native export when available.

The schematic and symbol expose one control pin per word at TOP, Active_TOP, and the array cells. A word
such as `MAIN<3:0>`, `AUX<3:0>` or `TAIL<2:0>` connects instance terminals over bus wires. A bank uses a
labeled bus spine with member taps to its units. External pins sit apart from the circuit and connect to the
wires by matching the net labels. [Naming](NAMING.md) lists the member names and DS Spectre aliases.

## Structure packs

Per-variant packaging, symbols and topology drawings come from the family's **structure pack**
(`schematic/<variant>.json` and `schematic/<variant>.ui.json` inside the pack, see [PACKS.md](PACKS.md)).
`VCO_STUDIO_SCHEMATIC_DIR` (one or more folders separated by `os.pathsep`, each laid out
`<dir>/<family>/<variant>[.ui].json`) overrides the pack's files. The bundled example pack
`packs/schematic/class_b` carries packaging specs for `nmos` and `tail`, and a topology drawing for `nmos`.
Schematic placement uses the generated layout rules with the selected symbols.

Without a pack the packaging is derived from the circuit graph: every magnetic structure (windings
joined by couplings, with their series/parallel loss) becomes an inductor cell, every cross-coupled
transistor pair a gm cell, arrays keep their own cells; module symbols are generic and the top
level follows the same placement, routing and connectivity checks.

Other files:

- `data/schematic/master_symbols.json` — pin positions of the analogLib/basic masters. Other
  masters get placeholder geometry for previews; native export probes the masters of the resolved
  binding and lays out with their real pin positions.
- `data/papers/index.json` — core part of the paper index (empty); each structure pack may carry its own
  `papers/index.json` fragment (paper, figure, physical PDF page, crop box). Images are not distributed with this
  repository; set `VCO_STUDIO_PAPER_FIGURES` to a folder with your own crops. Papers and their figures remain under
  their publishers' copyright; this repository's licence does not cover them.

The packaged hierarchy uses project hierarchy flat. Set hierarchy split with naming v2 to export Active_TOP and Passive_TOP under a common top. See [Native export](NATIVE.md).

## Bank styles

Project option `bank_style` (one value for every register, or `{register: style}`; `--set bank_style=...`,
`launch schematic check|preview|describe ... --bank-style S`):

| style | bit k of `CT_<REG>` | capacitor per side | switch / bias R / inverter |
|---|---|---|---|
| `replicate` | 2^k identical units `U<k>_<j>` | unit capacitor | one per unit |
| `replicate_mcap` (default of new projects) | one cell per bit, instance `IB<k>` | unit capacitor at `m = 2^k` | one per bit, sized × 2^k |
| `scaled` | one cell per bit, instance `IB<k>` | capacitor strip(s) grown from the unit | one per bit, sized × 2^k |

A project, frozen design or record **without** the key is read as `replicate`, so its `graph_hash` and results do not
change.

## Array sizing and ideal passives

Use the optional project keys below to set explicit unit values and ideal inductance/loss. Values use SI units,
except dimensionless counts and Q. A sizing parameter must have a resolved native CDF and netlist mapping.
`param` stores its canonical key, so projects retain the declared sizing intent when a binding maps it to
another name. The Design tab displays the name of the actual CDF property.

```json
{
  "array_scaling": {
    "array": {
      "switch": {"param": "nfin", "value": 2, "second": {"param": "m"}},
      "cap": {"param": "l", "value": 2e-6, "second": {"param": "m"}},
      "res": {"param": "w", "value": 3e-6, "second": {"param": "m"}}
    },
    "aux_array": {"switch": {"param": "nf", "value": 4}}
  },
  "ideal_passive": {"inductance_h": 2.4e-9, "q": 15}
}
```

- `array` addresses the main tuning register. `aux_array` addresses the auxiliary register. Slots are
  `switch`, `switch_p` (where present), `cap` and `res`. The override sets the bit-zero value. For
  `replicate`, every physical unit gets that value. The per-bit styles use the explicit parameter at
  `value × 2^k` and use `value / 2^k` for a resistor's length, resistance or series segment count. `"direction": "up"` or
  `"down"` beside `param` states the other way round (the value then grows or shrinks by 2 per bit). Automatic defaults use the
  existing legal geometry search, including finger width and multiplier fallbacks for switches, and
  length and multiplier fallbacks for resistors. For automatic capacitor sizing, `replicate_mcap`
  uses the multiplier where the master supports it. `scaled` grows finger count for converted MOM,
  strip length for MIM or native finger-length devices, or capacitance for a value-based primitive.
  MOS `nf` counts gate fingers. `nfin` counts fins per finger and uses the binding's fin rule when present.
- `second.param` stores a distinct canonical count key. The dropdown shows actual CDF names. When omitted,
  Studio prefers `m`, then another mapped count. A second-only entry such as `{"second": {"param": "nf"}}`
  keeps the first parameter in Auto, and `{"param": "m", "value": 2}` also sets its bit-zero value. Device limits may be declared on the role or learned from CDF callbacks
  ([binding format](BINDINGS.md#callback-limits)). When the requested primary is outside those limits, Studio picks
  the smallest integral split that fits both parameter ranges. A primary target of 8 µm with a 6.8 µm maximum
  can use two units of 4 µm. Counts remain integral and the MOM finger grid stays even. With no known limit,
  the original sizing request is retained. The Design page shows the parameter values for bits that split.
- The all-on estimate treats conducting switches as shorts and combines capacitor devices at each bank's
  own P/N port. It adds the main and auxiliary bank totals, each counted once, and an explicit
  `fixed_parasitic_c_f` estimate when supplied in the project parameters or spec. A binding/CDF
  capacitance value takes precedence over the geometric estimate. Otherwise the calculation uses the
  binding's capacitance model or the Studio's textbook estimates for MOM and uncharacterized plate
  geometry. Fixed capacitors, off-state loading and any active-device parasitics outside the supplied
  estimate are excluded (`ideal_passive.cfix_f` below counts them). The design frequency is `parameters.frequency_guess_ghz`, initialized to the
  target band center when the project is created from a spec. The suggested L is `1 / ((2πf)² C)`.
- `ideal_passive.inductance_h` scales the current ideal windings to the requested lossless differential
  inductance at the main array port, using their mutual coupling. `q` sets each ideal winding's Q at
  the design frequency using the circuit's existing series and/or parallel loss resistors. Where both
  resistors exist, they share the loss in the template's proportions at that frequency. The Studio
  initializes Q to 15.
- `ideal_passive.cfix_f` (farad, differential at the main array port) stands for everything on the tank except the main
  array: devices, wiring, off switches, the aux array and the fixed capacitors of the schematic. Without `inductance_h`,
  L is then `1 / ((2πf)² (cfix_f + C_main))` with C_main the main array at code `2^(n-1)`; the all-on estimate and
  `fixed_parasitic_c_f` are not used, so nothing counts twice. `inductance_h` wins when both are given.
  `"inductance_from": "cfix"` marks an `inductance_h` the Studio computed this way and keeps up to date. With coupled
  windings, L is the one seen at the main array port with the others open, and all windings scale by one factor; a
  separate magnet (a tail or head inductor) scales by the same factor and is not computed from `cfix_f`.
- A generated project without these keys uses the template's parameters.
  Extracted and fitted passive models use their own model parameters.

### Logic circuit sizes

`logic_sizes` sizes the inverters that drive the switches, per module and polarity:

```json
{
  "logic_sizes": {
    "array": {"nmos": {"w": 1e-6, "l": 6e-8, "bits": "same"}, "pmos": {"nf": 4}},
    "tail_array": {"nmos": {"nfin": 4}}
  }
}
```

- Modules: `array`, `aux_array`, `tail_array`. Fields: `w` (finger width), `nfin` (fins per finger, where the binding has a
  `fin` rule), `l`, `nf`, `m`, all at bit 0. A field left out keeps the size of the topology.
- `bits`: `scale` makes the device `2^k` times as wide at bit k, `same` gives every bit one size. Defaults: `scale` in the
  capacitor banks, `same` in the tail array. A `replicate` bank has one inverter per identical unit, so `bits` does not
  apply; the graph notes say so.
- Cells: `inv` and `inv_x<2^k>` belong to the main array. A module with other sizes gets its own, `inv_aux…` and
  `inv_tail…`; follow the `cell` of the instance in `packaged.json`, not a fixed name.
- The devices are `module_roles.logic` ([BINDINGS.md](BINDINGS.md#devices-by-module)). Values outside the declared
  limits of the device take the limit, with a note. A project without the key generates the same graph as before.

### Fixed device parameters

`device_parameters` holds, per circuit module and device, CDF parameters the designer fixed in the Design tab's
device settings dialog. Keys are the actual CDF names of the bound master; values are CDF text, numbers or booleans
(for a boolean CDF field).

```json
{
  "device_parameters": {
    "array": {"switch": {"l": "60n", "sd": "200n"}, "cap": {"lay": "7"}},
    "gm": {"nmos": {"lr": "120n", "grRing": false}}
  }
}
```

- Modules and slots: `gm` (`nmos`, `pmos`), `array` and `aux_array` (`switch`, `switch_p`, `cap`, `res`),
  `tail_array` (`switch`, `switch_p`, `res`; dropped with `tail_r`).
- The generator applies them after the array construction, the explicit sizing (`array_scaling`) and the tail
  array, to every realized instance of the module and slot, so every bit gets the same value. Binary scaling changes
  only the first and second sizing parameters per bit; those (and any parameter whose value differs between the
  realized bits) stay the scaling's, and a fixed value for one of them is reported in the graph notes.
- A CDF name the binding maps to a canonical parameter replaces that value (netlist and OA). Any other name is written
  to the OA as is and to the Studio netlist when the CDF's simulation info lists it (`instParameters`); a boolean is
  OA only. The PDK's callbacks may still change a value at export: it is adopted like any other non-scaling
  parameter (`cdf_parameter_overrides`), never blocking.
- A project without the key generates the same graph and hashes as before.

## Optional modules

A design can do without some of its modules, and some can be added. The switch has the name of the module in
`packaged.json` (`modules[].name`):

```bash
./launch project-edit --project P.json --set modules.C0=off --out Q.json
./launch project-edit --project Q.json --set modules.RTAIL_N=on --out R.json
```

One switch changes the circuit, the schematic, the Active_TOP / Passive_TOP split, the LVS source netlist and
`packaged.json` together. The project key `modules` holds only what differs from the default of the structure, for example
`{"C0": "off"}`: switching a module back removes the entry and gives the original circuit and `graph_hash`. A project
without the key is unchanged.

| Module | Default | Effect |
|---|---|---|
| fixed capacitors the structure pack names in `electrical.modules` (`C0`; also `CFP` of Murphy CMOS, `CDD` and `CDP` with `CDN` of Guo) | on | off leaves the capacitor out; its nets stay. The frequency rises, nothing is retuned. In Du `C0` and `C0B` go together |
| `DECAP` | on | off is the same as `layout.decap.count` 0; the size the project states is kept |
| `RTAIL_N`, `RTAIL_P` | off | the same as `tail_r=on` / `off` (next section), both sides together. Off, the core sources return to their rail |
| `CGMSRC` | off | the same as `layout.gm_src_decap`: supply decoupling (VDD-VSS) beside the gm source; Lim and Du |

The gm pairs, the tuning banks, the current sources and the magnets cannot be taken out: the command names the modules
that can be switched. On the Design page the checkboxes are under **Tuning controls** > **Optional modules**.

## Tail resistor array

On a structure with a declared tail attachment, set `tail_r` to enable the array. For example, use
`"tail_r": {"connection": "parallel", "r_lsb_ohm": 70, "style": "binary"}` on Murphy CMOS to create `TR_N` and `TR_P`.

`connection` selects the circuit:

- `parallel` (every new array): each bit is one resistor in series with its own switch, and all bits are in parallel
  between the core sources and the rail. The switch is at the rail: on the NMOS side the resistor is on top and the
  switch goes to VSS, on the PMOS side the switch goes to VDD on top and the resistor is below it. Bit k has 2^k times
  the conductance of bit 0, so with 3 bits R = `r_lsb_ohm` / (7 - code): 10 Ω at code 0 (every branch on) to 70 Ω at code 6 (the LSB
  branch alone) with the default. Code 7 would turn every branch off and leave the core without a current path; it is
  refused in `code` and `table`. By default the resistor multiplier and the switch width follow the bit weight, and a
  switch is sized to 0.2 of its branch resistance (`ron_frac`).
- `series` (a `tail_r` without the key, so that earlier projects keep their circuit): the segments are in series and a
  switch bypasses each of them; code 0 is 0 Ω and code k is k LSB.

In both, a control bit at 1 turns its switch off and a higher code is a larger resistance. The automatic design models
and writes the series array with 3 bits; it leaves the codes of a project with a parallel one, or with another number of
bits, as they are.

`bits` sets the number of bits, 1 to 5 (default 3). A parallel array has 2^bits - 1 usable codes, a series array 2^bits.

`res_w_um` sets the strip width of the unit resistor (default: the widest the PDK allows, because in series the whole core
current flows through every unit). The length follows from the resistance, so the area of the array falls with the square of
the width. In a parallel array the current divides over the branches that are on: check the current density at the highest
code the design uses, where the fewest branches carry it.

The Design page has a **Tail resistor array** checkbox with style, bits and connection fields under **Tuning controls** (the
array uses PDK devices; the ideal LSB `r_lsb_ohm` is a project / CLI value); from
the command line use `launch project-edit --project P --out P2 --set tail_r=on` (parallel, LSB 70 Ω, edit it with
`--set tail_r.r_lsb_ohm=12`, `--set tail_r.style=thermometer`), or `--set 'tail_r={"r_lsb_ohm": 8}'`.
`--set tail_r=off` (or unticking the checkbox) removes the array and its sizing `array_scaling.tail_array`.

Structures with a tail attachment (`electrical.tail_r` in the structure pack): Class-B NMOS and CMOS, Murphy
NMOS and CMOS, Lim inverse-F, Guo wideband, Du auto-tracking and Hegazi voltage-biased. Class-B CMOS gets the NMOS
side only: its PMOS side keeps the top current source. Structures whose current source sets the core current
(Class-B tail, Hegazi tail and top) refuse it. The checkbox appears only for supported structures;
`launch project-edit` names the reason for the others. Class-B is the reference baseline, so its attachment is a
designer option only (`auto_stage: false`): autosize does not add the tail-code stage there by itself.

With the array on, the Topology tab draws it: the moved source pins meet on the source net (`SN` / `SP`), which
reaches the rail through `RTAIL_N` / `RTAIL_P` (and the Lim link capacitor `CL_T`). The drawing follows the checkbox
at once and is checked against the generated schematic like the base drawing.
Both sides follow register `tail`. With 3 bits a binary array has three segments (branches) with weights 1, 2 and 4. A
thermometer array has seven of weight 1 and uses a decoded control input for each.

The switches inherit the main capacitor array's NMOS and PMOS masters. A three-terminal resistor's
substrate connects to VSS on either side. The NMOS gate inverter uses the shared driver cell, and any structure
source-link capacitor is outside the array. By default the tail resistor inherits the main array resistor.
An existing dedicated `roles.res_tail` still takes precedence with `tail_r.resistor: "auto"`. To choose separate
masters, set the applicable slots `switch`, `switch_p` and `res` under `binding.module_roles.tail_array`.
The independent resistor choice takes precedence over the legacy dedicated role.

The slots in `array_scaling.tail_array` accept the same first and second settings as the tuning banks. In
**Tuning array units** the tail resistor and switch rows list the bound PDK device's CDF names, values and the PDK
value probe like the capacitor arrays; `r_lsb_ohm` sizes the ideal fallback only when no PDK resistor is bound. A
value the PDK's CDF callbacks change is shown as a warning on the row; it never blocks generation or export.
Device parameters need CDF and Spectre mappings. A parallel CDF count can also be used to select a series
split when the PDK has no series multiplier. Length and width are in metres.
In a parallel array the first parameter scales as in the tuning banks: `l`, `r` and `segments` shrink with the bit weight,
`w`, `m` and the switch's `nf` grow, and `direction` can turn it.
The automatic series array uses identical series resistors and uniformly sized bypass switches. With an explicit
edit, the generator handles the segment weight of a series array as follows:

- Resistor `r`, `l` or `segments` multiplies the selected parameter by the segment weight. When the first
  parameter reaches its limit and the second has parallel semantics, the bit uses a series chain of equal resistors.
  The receipt labels this count as `series_copies`; each resistor keeps its device multiplier.
- Resistor `w`, `m` or `parallel` applies the edit to every identical resistor in the original series chain.
- Bypass switch `nf`, `nfin` or `m` multiplies the selected parameter by the segment weight. An edited switch on one
  side does not change the other side. Counts must be whole numbers, and devices must fit the binding's declared domain.

Spectre and native export consume the same generated geometry. The Design page reports the unbypassed bit-zero
resistor LSB and the total resistance of each side for every code. It uses the realized resistance parameter,
a binding/CDF value adjusted for geometry and segment counts, or the binding's sheet model. Without those values
it estimates from L/W and the segment counts using a generic 100 Ω/square. A series array sums the selected
segments of each code and code 0 is 0 Ω; a parallel array adds the conductances of the branches that are on. Native simulation includes the bound MOS devices in the circuit.

## Capacitor kind

Project option `capacitor`: `"mom"` | `"mim"` for every capacitor, or `{"array": k, "fixed": k, "decap": k}` (a
missing group = `mim`); `--set capacitor=mom`, `launch schematic ... --capacitor mom|mim`. New projects state
`"mom"`; a project without the key is read as `mim`. MOM devices need the binding's `fabrication.mom` capability
([NEW_PDK.md](NEW_PDK.md)); a PDK without a MOM device may declare `fabrication.mom_fallback: "mim"` (MOM requests are
then built as MIM and the receipt says so). Bindings without fabrication rules keep ideal capacitors.

### Capacitor unit

Project option `capacitor_unit` (MOM banks only): `{"nh": N}` (even LSB finger count) or `{"aspect": a}` (body H / W),
optional `"tol"` (largest relative C error of the unit, default 0.01). Without the key the LSB follows the binding's
`fabrication.mom.bank_unit_nh`. The receipt `fabrication.bank_caps.unit` lists the chosen units.

### Layout-support project keys

Keys used by the column layouts of the external layout tool. All are absent by default; a project without them
generates byte for byte as before (graph, netlists, receipts).

| Key | Value | Effect |
|---|---|---|
| `capacitor_unit.scale_axis` | `nh` (default) or `nv` | the axis a `scaled` bit grows along; `nv` keeps the LSB's `nh` (one column height) |
| `capacitor_unit.main_only` | boolean | the unit applies to the main bank only; the auxiliary bank keeps the `bank_unit_nh` rule |
| `capacitor_unit.aux_nh` | positive even integer | the auxiliary bank's LSB finger count (same `tol`); not with `main_only` |
| `aux_capacitor_unit` | same shape as `capacitor_unit` | a full unit of its own for the auxiliary bank; needs an auxiliary bank; not with `main_only` / `aux_nh` |
| `layout.gm_src_decap` | `true` or `{"nv": N, "nh": N}` | adds one generated MOM `CGMSRC` (VDD-VSS, layout role `GM_SRC_DECAP`) beside the gm source; `true` = 30 x 288 fingers; Du or Lim with MOM decap; receipt `fabrication.gm_src_decap` |

## Commands

```bash
./launch schematic describe <family> <variant> [--spec F]   # nets + pin offsets
./launch schematic check    <family> <variant> [--spec F]   # equivalence + connectivity
./launch schematic preview  <family> <variant> [--spec F] --out DIR [--all]
./launch topology  check    <family> <variant>              # UI drawing vs packaged schematic
./launch schematic cdl <generated_dir> --out F [--cell C] [--hierarchy flat|split] [--decap-from R]
                                                            # LVS source netlist (CDL) of a generated design
./launch schematic packaged <generated_dir> --out F [--cell C] [--interface I]
                                                            # packaged graph file (docs/INTERFACE_V1.md)
```

The check extracts nets from the generated geometry using the editor's junction and label rules. It also checks
grid alignment, instance and label overlap, wire clearance, detached pins and their circuit labels. The router labels nets when a
direct connection would cross another net or require a long wire.

## Explicit symbols

Explicit symbol format (`symbols.<CELL>` or `top_symbol`):

```json
{"shapes": [{"t": "line", "pts": [[x,y],...]}, {"t": "rect", "box": [x0,y0,x1,y1]},
            {"t": "ellipse", "box": [...]}, {"t": "arc", "box": [...], "start": -90, "stop": 90},
            {"t": "poly", "pts": [...]},
            {"t": "label", "xy": [x,y], "text": "P", "h": 0.05, "just": "centerLeft", "layer": "pin"},
            {"t": "label", "xy": [x,y], "text": "[@instanceName]", "layer": "instance"}],
 "pins": {"P": [x, y], "N": [x, y]}}
```

Pins must sit on the grid and match the cell ports exactly.

## Drawing coordinates

Coordinates are multiples of 0.0625. Orientations follow Cadence conventions (`R0`, `R90`, `R180`, `R270`,
`MX`, `MY`, `MXR90` and `MYR90`). The topology drawing in the pack retains its illustrated arrangement.
