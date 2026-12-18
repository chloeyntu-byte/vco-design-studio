# Schematic packaging, symbols and top-level plans

The simulation graph (the topology template of the structure pack) stays flat at the top and is never edited for
drawing. `vco_studio/schematic.py` packages it into a reusable hierarchy for Virtuoso and the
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

Register widths: array symbols keep P/N/VDD/VSS in place for 1–9 bits; when the widths differ
from a plan, its bit routing is replaced by automatic stubs, pins are added in a free column
and the top symbol's bit pins are regenerated in the drawn column.

## Structure packs

Per-variant packaging, symbols, top-level plans and topology drawings come from the family's **structure pack**
(`schematic/<variant>.json` and `schematic/<variant>.ui.json` inside the pack, see [PACKS.md](PACKS.md)).
`VCO_STUDIO_SCHEMATIC_DIR` (one or more folders separated by `os.pathsep`, each laid out
`<dir>/<family>/<variant>[.ui].json`) overrides the pack's files. The bundled synthetic example pack
`packs/schematic/class_b` carries a packaging spec and drawing for `nmos`; its `tail` variant has none and is derived
automatically. Real structure packs are not part of this repository.

Without a pack the packaging is derived from the circuit graph: every magnetic structure (windings
joined by couplings, with their series/parallel loss) becomes an inductor cell, every cross-coupled
transistor pair a gm cell, arrays keep their own cells; module symbols are generic and the top
level is laid out automatically with label stubs. The same equivalence and connectivity checks apply.

Other files:

- `data/schematic/master_symbols.json` — pin positions of the analogLib/basic masters. Other
  masters get placeholder geometry for previews; native export probes the masters of the resolved
  binding and lays out with their real pin positions.
- `data/papers/index.json` — core part of the paper index (empty); each structure pack may carry its own
  `papers/index.json` fragment (paper, figure, physical PDF page, crop box). Images are not distributed with this
  repository; set `VCO_STUDIO_PAPER_FIGURES` to a folder with your own crops. Papers and their figures remain under
  their publishers' copyright; this repository's licence does not cover them.

Hierarchy: this release exports the packaged hierarchy described above (project `hierarchy` = `flat`). The
Active_TOP / Passive_TOP split belongs to the layout chain, which is not included; a project or design that asks for
`split` is refused.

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
      "switch": {"param": "nfin", "value": 2},
      "cap": {"param": "m", "value": 1},
      "res": {"param": "w", "value": 3e-6}
    },
    "aux_array": {"switch": {"param": "nf", "value": 4}}
  },
  "ideal_passive": {"inductance_h": 2.4e-9, "q": 15}
}
```

- `array` addresses the main tuning register. `aux_array` addresses the auxiliary register. Slots are
  `switch`, `switch_p` (where present), `cap` and `res`. The override sets the bit-zero value. For
  `replicate`, every physical unit gets that value. The per-bit styles use the explicit parameter at
  `value × 2^k` and use `value / 2^k` for a resistor's length, resistance or series segment count. Automatic defaults use the
  existing legal geometry search, including finger width and multiplier fallbacks for switches, and
  length and multiplier fallbacks for resistors. For automatic capacitor sizing, `replicate_mcap`
  uses the multiplier where the master supports it. `scaled` grows finger count for converted MOM,
  strip length for MIM or native finger-length devices, or capacitance for a value-based primitive.
  MOS `nf` counts gate fingers. `nfin` counts fins per finger and uses the binding's fin rule when present.
- The all-on estimate treats conducting switches as shorts and combines capacitor devices at each bank's
  own P/N port. It adds the main and auxiliary bank totals, each counted once, and an explicit
  `fixed_parasitic_c_f` estimate when supplied in the project parameters or spec. A binding/CDF
  capacitance value takes precedence over the geometric estimate. Otherwise the calculation uses the
  binding's capacitance model or the Studio's textbook estimates for MOM and uncharacterized plate
  geometry. Fixed capacitors, off-state loading and any active-device parasitics outside the supplied
  estimate are excluded. The design frequency is `parameters.frequency_guess_ghz`, initialized to the
  target band center when the project is created from a spec. The suggested L is `1 / ((2πf)² C)`.
- `ideal_passive.inductance_h` scales the current ideal windings to the requested lossless differential
  inductance at the main array port, using their mutual coupling. `q` sets each ideal winding's Q at
  the design frequency using the circuit's existing series and/or parallel loss resistors. Where both
  resistors exist, they share the loss in the template's proportions at that frequency. The Studio
  initializes Q to 15. A generated project without these keys uses the template's parameters.
  Extracted and fitted passive models use their own model parameters.

## Capacitor kind

Project option `capacitor`: `"mom"` | `"mim"` for every capacitor, or `{"array": k, "fixed": k, "decap": k}` (a
missing group = `mim`); `--set capacitor=mom`, `launch schematic ... --capacitor mom|mim`. New projects state
`"mom"`; a project without the key is read as `mim`. MOM devices need the binding's `fabrication.mom` capability
([NEW_PDK.md](NEW_PDK.md)); a PDK without a MOM device may declare `fabrication.mom_fallback: "mim"` (MOM requests are
then built as MIM and the receipt says so). Bindings without fabrication rules keep ideal capacitors.

## Commands

```bash
./launch schematic describe <family> <variant> [--spec F]   # nets + pin offsets
./launch schematic check    <family> <variant> [--spec F]   # equivalence + connectivity
./launch schematic preview  <family> <variant> [--spec F] --out DIR [--all]
./launch topology  check    <family> <variant>              # UI drawing vs packaged schematic
./launch schematic cdl <generated_dir> --out F [--cell C]     # LVS source netlist (CDL) of a generated design
```

`check` extracts nets from the plan geometry with the schematic editor's rules: wire endpoints
and vertices join what they touch, including the middle of another wire (T junction); a device
or pin terminal lying in the middle of a wire is an error; crossings without a vertex do not
connect; a label names the wire group it lies on. Every terminal that no wire reaches gets an
automatic 0.25 stub and net label (used for control bits and repeated rails).

## Top plan format

```json
"top": {
  "instances": {"L_TANK": {"xy": [0, 3], "orient": "R0"}, "...": {}},
  "wires":  [{"net": "OUTP", "pts": [[-0.25, 1.875], [-0.25, 1.0], [-2.0, 1.0]]}],
  "labels": [{"net": "VDD", "xy": [0, 4.25]}],
  "pins":   {"OUTP": {"xy": [6, 1], "side": "R"}, "VDC": {"xy": [-6, -3], "side": "L"}},
  "notes":  ["why this arrangement"]
}
```

All coordinates are multiples of 0.0625 (schematic grid). Orientations: R0 R90 R180 R270 MX MY
MXR90 MYR90 (Cadence semantics; `MY` mirrors x). A pin with `side: L` gets a 0.5 stub to the
right unless a wire already ends on it.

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

## Drawing rules

1. Reproduce the paper figure's arrangement at the top level: magnetic structure on top (or as
   the paper places it), active core below, arrays across the nodes they load, bias/tail at
   the bottom centre; P side left, N side right, mirror-symmetric about the vertical axis.
2. Higher potential up, VSS down. Real wires for the oscillation nodes, tank, centre taps and
   tail/source nodes; labels for repeated rails and control buses.
3. Pins at the margins: controls and VDC on the left, outputs on the right, VDD top-left, VSS
   bottom-left.
4. No different-net T junctions, no terminal in mid-wire, no four-way junctions (offset one branch), as few crossings as possible.
5. The top symbol shows the family's structural signature; supplies top/bottom, controls left,
   outputs right.
