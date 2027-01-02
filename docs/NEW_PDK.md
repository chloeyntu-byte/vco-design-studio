# PDK registry, binding onboarding and validation

The program runs on any PDK for which a **binding** is installed. No code edit is needed: the set of accepted PDKs is
the set of installed bindings (`vco_studio/kernel/pdkreg.py`). This page describes the registry, the binding capabilities
that `launch pdk check` validates, and the onboarding procedure.

A binding makes **schematic generation** (Spectre netlist, native Virtuoso schematic, CDL) correct for a PDK. Initial
device sizes are not part of a binding: structure templates are seeds, and sizes are designed on the target PDK.

The repository ships one binding, the **fictional generic example** `data/pdk_bindings/demo_a.json` (library
`example_devices`, cells `demo_nmos`, `demo_pmos`, `demo_cap`, `demo_res`; its model include defines no working
semiconductor model). Real PDK bindings are not included; write your own as described below.

## 1. Registry

A binding is a JSON file with `"schema": "vco.binding.v1"`. Bindings are found in this order (the first id wins;
`launch pdk list` shows shadowed files):

1. the directories in `$VCO_BINDINGS_PATH` (`os.pathsep`-separated),
2. the site profile's `binding_dirs` (`config/site.json` or the file in `$VCO_SITE`; relative to the repository),
3. the program's `data/pdk_bindings/`.

The registration block:

```json
"pdk": {"id": "mypdk", "aliases": ["My PDK RF"], "node_nm": 40, "vdd_default": 1.1}
```

- `id`: lowercase `[a-z][a-z0-9_]*`. The spec `pdk` field, `launch project --binding`, `select`, `seed`, `autosize`
  and the Studio registered-PDK list accept the id and every alias (case and space insensitive).
- Without the block the id comes from `fabrication.pdk`, the shipped catalog (`data/pdk_bindings/index.json`) or the
  file name (the validator warns).
- An unknown PDK gives an error that lists the registered ids.

`launch pdk list` prints the registry (id, aliases, supply, file, source); `launch bindings` lists the same entries.
`launch pdk profile [--runtime-root DIR] [--out F]` writes the native runtime profile of this machine, the JSON that
`launch native export --profile` takes; `--runtime-root` puts the run files elsewhere.

`launch pdk ids [--out F]` writes the table of ids and accepted aliases for other tools (schema `ic.pdk_ids.v1`): it
has no paths and no binding content, so every tool can resolve a PDK name to the same id.

## 2. Binding capabilities

`launch pdk check <binding-file | id> [--purpose P ...] [--text]` reports, per capability, `ok` / `missing` /
`warning` / `n/a` and what to fill:

| capability | purpose(s) | fill |
|---|---|---|
| `pdk.id`, `pdk.node_nm` | register | the `pdk` block above |
| `supply.vdd_nominal`, `supply.vdd_max` | register | core device rated supply and the highest core supply (V) |
| `supply.vdd_design` | register | optional `vdd_design {min, max, step, bank_logic_v}` with `max <= vdd_max`; else derived (section 4) |
| `supply.bank_logic_vdd` | register | logic level of the bank switch drivers / register bits (separate net `VDDB`) |
| `roles.nmos/pmos/cap/res/ind` | netlist | `model`, `netlist_terminal_order`, `netlist_parameter_map` (MOS: l, w, nf, m; cap: c, or l and w; res: r, or l and w); `ind` is the ideal analogLib inductor |
| `roles.<slot>@<module>` | netlist | the same for each per-module device of `module_roles` ([BINDINGS.md](BINDINGS.md) "Devices by module"); a MOS with unconfirmed `extra_terminals` is missing |
| `limits.<role>` | netlist (warning) | `roles.<role>.limits` from the model domain |
| `switch.bank` | netlist | the bank switch device (section 6) |
| `models.includes`, `models.sections`, `models.file` | netlist | `model_includes [{path, section}]`: every file readable (paths resolved like the generator: `@repo/`, site `path_map` tokens, `pack:` / `core:`), every section defined |
| `models.pre_layout` | netlist | only when the binding states `pre_layout_models`: its model file is readable (section 7) |
| `models.content` | simulate | the model files define device models (`model` / `subckt` / `section` / `include` statements); a comment-only placeholder such as the demo's is readable for `netlist` but missing here |
| `fabrication.grid`, `fabrication.fixed_cap`, `fabrication.decap` | fabrication | `fabrication {pdk, grid, rails, fixed_cap, decap_default}`; without it fixed capacitors stay ideal, no DECAP is added and the design is not an LVS source |
| `fabrication.mom` | mom | `fabrication.mom {role, model, w, s, stm, spm, n_range, bank_unit_nh}` and its role, for MOM capacitor arrays (the default array kind of new projects) |
| `resistor.fit` | fabrication | `roles.res` with an `r` parameter or a `resistance_model` |
| `resistor.tail` | tail_r | `roles.res_tail` for the switched tail-resistor array |
| `native.masters`, `native.workspace`, `native.profile` | native | `library/cell/view/terminals/parameter_map` per role, a workspace (`workspace` / `cds_lib`, or site `pdk_workspaces.<id>`) and a runtime profile (site `native_profile` or `$VCO_STUDIO_NATIVE_PROFILE`) |
| `native.capacitor` | native, mom | `native_capacitor` when the PDK has no MIM |
| `magnetics.fit` | native (warning) | `magnetics {fit_calibrated: true}` only when a magnetic fit calibration exists for the PDK (section 5) |
| `cdl.<role>` | cdl, lvs | `roles.<role>.cdl {model, terminal_order, parameters, defaults}` from the PDK's CDL conventions |
| `lvs.deck` | lvs | `lvs.deck`: the LVS rule file of the PDK |

Purposes: `register` (spec / project accept the PDK), `netlist`, `simulate`, `fabrication`, `mom`, `tail_r`, `native`, `cdl`,
`lvs`. Generation refuses a binding that misses a `netlist` capability of the roles the structure uses; the native
export refuses one that misses a `native` capability. The error is the validator's text (`BindingIncomplete`), not a
failure deep inside.

```
launch pdk check mypdk.json --text                  # every capability, table
launch pdk check mypdk.json --purpose netlist       # exit 2 when a netlist capability is missing
```

With the shipped demo, `./launch pdk check demo_a --purpose netlist` exits 0 (the placeholder model file is readable)
and `./launch pdk check demo_a --purpose simulate` exits 2 (`models.content`: the placeholder defines no models).

## 3. Onboarding procedure

1. Site profile on the new machine: copy `examples/site.example.json`, set `python`, `spectre`, `cadence_env`,
   `native_profile`, `runs_root`, add `"binding_dirs": ["/path/to/bindings"]`, point `$VCO_SITE` at it
   (`launch site` shows the result).
2. Read the workspace (live OA masters and effective CDF) and merge into an existing binding instead of starting from
   nothing. Engineered fields of the base (supply, limits, fabrication, CDL, resistance model ...) are kept. A probed
   value replaces the base's only when the probe resolved that role and the value is non-empty; the diff reports
   every kept value.

   ```
   ./launch pdk onboard --workspace /path/to/workspace --roles roles.json --from demo_a \
       --id mypdk --alias "My PDK RF" --node-nm 40 --out /path/to/bindings/mypdk.json
   ```

   Flags: `--roles` (`{"nmos": {"library": L, "cell": C, "view": "symbol"}, ...}`; without it the library/cell of
   `--from` are read again), `--model-includes includes.json` (`[{"path": P, "section": S}]`), `--model-root OLD=NEW`
   (move model paths to another root), `--profile`, `--force` (replace `--out`), `--dry-run` (diff and check only).
3. Fill what the check reports: `launch pdk check /path/to/bindings/mypdk.json --text`.
4. Create a project and generate: `launch project <family> --variant <v> --binding mypdk --output p.json`, then
   `launch generate --project p.json --out gen/`. A spec with `"pdk": "mypdk"` runs the spec-driven flow. A new PDK has no
   measured lookup: selection says so and lists the installed structures; coefficients fall back to their defaults.

In the Studio, choose a work library on the **Device binding** page to recognize and register its PDK.
The devices of the workspace are discovered by themselves once the PDK is locked (**Re-discover devices** runs it
again). Use **Resolve terminals and CDF**, **Merge into registered binding** and **Check capabilities**
to review or refine the device mapping.
Its device rows are grouped by circuit module (gm core, main and aux capacitor array); a module whose device differs
from the global role is stored in `module_roles` (`pdk resolve --roles` accepts the same keys, `"switch@array"`).

### Device guess of a new PDK

For a technology library that no binding declares, the rows are filled from its cell names by generic rules
(`modules.guess`; no vendor name is built in): a MOS is `n` / `p` followed by a MOS word (`mos`, `ch`, `fet`), a
threshold-voltage tier (`lvt`, `svt`, `hvt`, `ulvt` ...) or a digit; thick-oxide I/O devices (25 / 33 / 50) and masters
named with more than four terminals (`_6t`) are never proposed. The gm core prefers RF devices, then the lvt / standard
tier; the array switch prefers the lvt tier, then RF. A capacitor (`mom`, `mim`, `cap`) prefers `3t`, then `2t` or no
suffix, RF first; a resistor prefers `3t`. The aux array starts as the main array. Each MOS row's Vt list offers the
tiers that exist for the same cell name.

Model discovery follows the technology library's real path and looks for sectioned `.scs` and `.lib` decks
in the `models`, `model`, `spectre` and `hspice` directories of that folder and its parents, up to five levels deep.
Files are read in a preferred order within a time and file-count budget (no fixed cut of the file list): Spectre
folders first, the newest dated or versioned folder (`2025_12_10`, `20251210`, `v1.2`), entry files (`toplevel*`,
`top*`, `*_top*`, then names containing the technology's name), `.scs` before `.lib`, hspice-only folders last. A
nominal section (`tt`, a `tt` token such as `tt_lib`, `typical`, `nom`) is preferred, with the nominal sections
matching CDF device models when they can be identified. An entry file that defines no section and only includes
sectioned decks (`include "deck.scs" section=tt`, the include resolved from the entry file's folder) counts with the
sections it references; the binding then lists each included deck with its nominal section, so corners still derive
from the deck. Legacy Studio example includes in the user registry are replaced when a PDK model is found. The
original is kept as `<binding>.json.bak-YYYYMMDD-HHMMSS`. Choose a model in the file picker if discovery cannot
resolve it: the choice is remembered per PDK (`model-choices.json` next to the user binding folder) and reused for
every later binding of that PDK until one of its files is no longer readable.

### Parameter recognition

`pdk onboard` and **Resolve terminals and CDF** read every CDF parameter of a master with its prompt, units, type and
default, and the Spectre `simInfo` (`instParameters`, `propMapping`). Each parameter is scored against the alias table
`data/pdk_param_aliases.json` (`vco_studio/kernel/pdkparams.py`): per device kind (`mos`, `mom`, `mim`, `res`) it lists the
canonical parameters of the Studio with candidate names, name patterns, prompt words, the expected CDF unit and value
kind, and a plausible default range.

| Kind | Canonical parameters |
|---|---|
| mos | `l`, `w` (width of one finger), `total_w` (derived), `nf` (gate fingers), `nfin` (fins per finger, FinFET), `m` |
| mom | `l` (finger length), `nf` (finger count), `nv` / `nh` (two-direction finger counts), `w`, `s`, `stm` / `spm` (lowest / highest finger metal), `layers`, `c`, `m` |
| mim | `l`, `w`, `c`, `nf`, `layer`, `m`, `nx` / `ny` (array counts) |
| res | `l`, `w` (segment), `segments` (series), `parallel`, `r`, `m` |

Scoring: an exact candidate name scores highest, a name pattern less; a prompt confirms. The prompt's head noun
decides ("fingers Width" is a width, "Number of Fins" a fin count), and a prompt or unit that contradicts the name
lowers the score. Boolean, button and label parameters are penalised so that they are not matched. Each CDF parameter is assigned to at most one canonical
parameter. A match below `confirm_below` (0.7) is never mapped silently: it is listed in the role's
`parameter_recognition.review` and shown for confirmation. A match from the prompt alone always needs confirmation.

The recognition only **adds** canonical parameters the exact name match did not find; it never replaces a mapping.
Each resolved role records `parameter_recognition` (CDF name, Spectre name, confidence, finfet). The shipped table
lists only generic, vendor-neutral names; if your PDK uses other spellings, add them to a copy of the table or map them
by hand (below).

**Device parameter mapping** (Device binding page) lists every role's canonical parameter with its CDF name, its
netlist (Spectre) name and where it comes from (`binding`, `found` = recognized but not yet in the binding,
`confirm` = needs your confirmation). Double-click a row to set the CDF and netlist names; the edit is marked
confirmed. **Save binding** writes the edits into the binding; **Save as user override** writes them to
`<runtime>/pdk-param-overrides/<pdk>.json`, which is applied every time that registered PDK is loaded. The circuit
graph names the source of the mapping (the binding, or the override file).

#### Derived totals

A PDK callback can compute an aggregate field from the fields the user edits: a MOS total width (finger width x
fingers), a capacitor's total multiplier (`m` x array counts). When the CDF `simInfo` netlists that aggregate under the
name of the per-unit value (`propMapping` `w <total field>`: the Spectre `w` is the total width), the field's name or
prompt says *total* / *sum*, and the master has an editable per-unit field, the role maps the canonical parameter to
the per-unit field (`w` -> the finger width, `m` -> the multiplier) and records the aggregate in
`derived_parameters`:

```json
"derived_parameters": {"total_w": {"cdf": "<total field>", "netlist": "w", "product": ["w", "nf"]}}
```

The Studio never writes the derived field: the native schematic writes the per-unit fields and the callback fills
the total; the Spectre netlist (and the native netlist check) carries the product. Bindings resolved before this rule
are repaired when a design is made, unless the user confirmed the canonical parameter on the total field. The array
probe also detects such fields at run time: a written field whose read value moves when only another field changes is
reported as tied to that field and never yields a range limit.

#### FinFET: fins and fingers are separate

Fins per finger (`nfin`) and gate fingers (`nf`) are two canonical parameters with disjoint candidate names; one is
never taken for the other. The Studio sizes devices by the width of one finger `w`, so a FinFET role says how `w`
becomes fins:

```json
"fin": {"parameter": "nfin", "w_per_fin": 5e-08, "rounding": "round", "min": 1, "max": 64}
```

`w_per_fin` is the effective width per fin from your PDK documentation (the number above is only an illustration);
`rounding` is `round`, `ceil` or `floor`; `keep_w: true` also writes `w`. The netlist and the native schematic then
write `nfin` (fins per finger) and `nf` (fingers) and no width. A FinFET master without this rule stays unresolved
with a message that says what to add. Roles without `fin` are untouched: their netlists are byte-identical to before.

Some FinFET masters have both a fin count and a finger width, and their callbacks compute the width from the fins. Setting
the width alone then writes a value that belongs to no fin count, and the model refuses it. The Studio reads that relation
from the PDK itself: it steps the fins of a scratch instance, runs the callbacks and records the rule on the role, with the
field name in `fin.width` and a constant part in `fin.w_offset` (width = `w_offset` + fins × `w_per_fin`). The netlist
and the schematic then carry the fins, and the width the PDK computes. This happens once per binding, in the background of
the **Design** page and before a native export; a master whose width is independent is marked `fin_checked`.

### CDF callbacks and value fields

Native export writes parameters on the OA instance and runs the CDF form initialization, callbacks for the
written parameters in CDF order, and the form completion procedure. The PDK can round or clamp geometry.
The native receipt's `cdf_readback` lists requested and actual parameters, the R/C value field and its readback,
and any failed callbacks for each PDK instance. Review `PDK limit` warnings in the Studio log. After adopting
numeric corrections, generate again to apply them to the circuit files and native views. Adopted values are
scoped to the matching source instance, device master, parameter mapping, and original request.
The binding's `native_derived` rules apply to masters without callbacks.

**Resolve terminals and CDF** records the observed CDF geometry names and the verified value field in each
passive role's `cdf_value`. Identification uses CDF names, units and prompts. The scratch probe checks that
perturbing the geometry changes the reported value. A device with a directly writable R/C value and no
geometry can be verified by perturbing that value. If the PDK does not return a responsive field, the role
records the geometry and an unverified value status.

The Design page batches probes in a scratch library under the user runtime, using the same site lock as
other Virtuoso workers. It caches results for the selected binding and instance sizing and shows an estimate
while the probe runs or when Virtuoso or the value is unavailable. **PDK** identifies the CDF result.
The capacitance calculation treats conducting bank switches as shorts. Tail code resistance sums its
selected resistor segments.

For tuning arrays, the probe looks for repeatable clamps and stores the observed bounds in the binding's
`cdf_limits`. An executing native export probes the array in scratch, applies any discovered limits and repeats
the readback before writing native cells; the other PDK devices (gm core, bias, buffers) are probed as written in the
same scratch run. If sizing changes, the native receipt points to the regenerated
`resolved_design` alongside the original circuit. PDK callbacks never block generation or the native export: a
value a callback still changes is adopted as the PDK's value. A parameter that is not one of the split's scaling
parameters (a MOS length the PDK allows only at its own value, e.g. 60n -> 180n; any parameter of a device outside the
arrays) is adopted silently: one INFO line in the Studio log and the receipt's `notes`, no warning, no dialog and no
status-bar note. A scaling value (the split's first or second parameter; for a bank sized without an explicit split,
every parameter but the MOS length) the split could not keep is adopted with its bit-weight error and stays a
warning; a callback failure is a warning too, and a failing callback on a MOS length takes the CDF default length.
The adopted values are written to the project's `cdf_parameter_overrides` (each with `scaling: true|false`; the
Studio keeps them, so the next Studio netlist matches the OA) and listed in the receipt's `warnings` (scaling) or
`notes` (PDK-set) and `cdf_parameter_overrides`; the generation's `validation.json` lists them the same way. A change
seen only in the final readback is kept in the OA and reported (`pdk_changed`, `weight_error_rel`); the native
netlist check compares against the values the CDF kept. The receipt associates each array instance with its bit and
any second-parameter split. **Adopt PDK values** asks only for readback changes of scaling values; PDK-set values of
the readback are taken without asking (INFO).

When no exact split exists (a second parameter at its limit, or none mapped), the closest legal split is used: the
bit's `array_sizing` record carries `warning` and `weight_error_rel`, the validation warnings and the Tuning array
note name the bit and its error. Values written to CDF fields are clean SI text (`60n`, `4.04u`), compared with a
relative tolerance.

Only verified bounds are stored: a bound that another probe of the same master contradicts (a value kept outside it,
or a minimum above the maximum) is dropped, and a field tied to another one (a total that follows the fingers, a plate
length raised to the width) yields no bound. The probe also reads the technology's manufacturing grid (`_grid`), the
parity of count fields (`step` 2 when only even values are kept) and the ties between fields (`_ties`). A split
then prefers the smallest multiplier whose unit lands on the grid (whole nanometres when it is unknown), so every bit
stays exact; a MOS whose finger count has no exact split on the finger step keeps its total width with the finger
width carrying the remainder; a plate capacitor whose length is tied to its width gets the larger side as length.
A length the CDF only snapped to the grid (within half a step) is accepted and the native netlist check uses the
read value. **Resolve terminals and CDF** keeps confirmed mapping edits of the same master, a fin rule, declared
limits, the user override file of the PDK and the separate aux / tail device choices.

## 4. Supply comes from the binding

`pdkreg.supply(binding)` returns `nominal` (`vdd_nominal`), `max` (`vdd_max`), `default` (`pdk.vdd_default`, else
nominal: the VDD a new project or an open spec starts from), `design` (the explicit `vdd_design`, else derived:
min = `vdd_min` or nominal, max = `vdd_max`, step = `vdd_step` or 0.05 V), `design.levels` (min + k·step up to the
last point not above max), `bank_logic` (`bank_logic_vdd`, else `vdd_design.bank_logic_v`) and `raise_max`
(`vdd_raise_max`, else `vdd_max`). No supply value is built into the program: projects, specs and the Studio take
them from the active binding.

A free-VDD design level never exceeds `vdd_max`; registration and generation share this rule
(`pdkreg.vdd_design_excess`). `launch pdk check` reports a `vdd_design.max` above `vdd_max` as `missing` for
`register`; the generator clips the level grid to `vdd_max` and records `design.clipped {declared, limit}`. The PVT
conditions (VDD -5 % / +5 %) are test conditions around a design level and are not limited by this rule.

## 5. Magnetic model calibration

Two binding flags gate the magnetic models that need a per-technology calibration:

- `magnetics.fit_calibrated: true`: the native export may build the template `schematic_fit` / `config_fit` views.
  Without it the receipt records `schematic_fit: skipped` with the reason, and the other configs are built.
- `magnetics.quick_calibrated: true`: the per-magnet quick model is available ([PASSIVE.md](PASSIVE.md)). Without it
  the quick model reports `unsupported_technology`; EM models (imported Touchstone files) and their fits still work.

`magnetics.flux_technology` optionally names the Flux technology file of the PDK (repository-relative or a site
token); without it Flux uses its own nominal stack. The shipped `demo_a` declares neither calibration.

## 6. Bank switch device

Choose the switch under **Device binding**. The binding uses `module_roles.array.switch` and, for a separate
auxiliary switch, `module_roles.aux_array.switch`. The default falls back to `roles.nmos`. The Studio logs and ignores
a stored `switch_device` when opening a project. Legacy command-line generation still accepts `nmos`, `switch_lvt`
with a dedicated `bank_switch_role`, or `rf_lvt_constructed` with the historical `bank_switch` block.

## 7. Pre-layout model options (optional)

Some PDKs have device models that leave a parasitic to the layout extraction and offer an option that estimates it before
there is a layout. Put the option in a small model file and name it in the binding:

```json
"pre_layout_models": {"include": "data/pdk_models/<file>.scs", "note": "what it adds, and where the PDK states it"}
```

`include` is an absolute path, a site token (`@repo/...`) or a path in the repository or overlay root. The file is included
without a section after every other model file, by the command-line solver and by Maestro alike. When the PDK models define
the parameter already, the file needs `<name> options redefinedparams=warning`; Spectre then takes the last definition, but it
also accepts any other parameter that is defined twice (with a warning, of which the log shows the first few).

The project key `pre_layout_models` (`true` / `false`) decides per design:

- New projects of a PDK with the block get `true`. No key means off, so earlier projects and frozen designs stay as simulated.
  A PDK without the block ignores the key: same netlist, same identities.
- Set `false` when the circuit carries back-annotated or extracted parasitics; the option would count them twice.
- `manifest.json` and `result.json` record `pre_layout_models`: applied or not, the file, its hash and its parameter values.
- `physical_identity` and `binding_hash` differ between on and off; `graph_hash` does not, the circuit is the same.
- Native schematic exports, `config_post`, the package of `launch native netlist-post` and `launch verify --stage postsim`
  never contain the file. A Maestro testbench made by `launch tb` does: take the file out of its model files before it
  simulates an extracted view.

## 8. Metal resistor (optional)

A circuit can state a resistor by its value: Du has 10 Ω between its two coil taps. A poly resistor needs tens of parallel
strips for that. When the PDK has a metal resistor, name one in the binding as a role entry of its own:

```json
"metal_resistor": {"library": "...", "cell": "...", "model": "...", "resistance_model": {"sheet_ohm": 0.1, "...": 0},
                   "limits": {"w": [5e-07, 4e-06], "l": [1e-06, 3e-04]}, "seed_parameters": {"l": 5e-05, "w": 5e-07, "m": 1}}
```

The entry has the fields of `roles.res`, its CDL included. New projects of such a structure then carry `metal_resistor: true`;
a project without the key keeps the array resistor, and so does a binding without the entry. The device gets the narrowest
legal strip. Check with the PDK's documents that its width carries the RF current.

## 9. Model identity is path-independent

`graph_hash`, `physical_identity` and `binding_hash` contain no file-system paths. A model file enters by its logical
reference (`include.id` when the binding states one, else its file name) and section, plus its content SHA-256 in
`physical_identity` and `binding_hash`. Host fields (`workspace`, `cds_lib`, `profile`, provenance, notes, the `pdk`
registry block) are not identity. Moving the same files to another root (`launch pdk onboard --from mypdk --model-root
OLD=NEW --out moved.json`) keeps every identity; a changed model file changes `physical_identity` and `binding_hash`.

The model content also covers the files a listed file and section include (`vco_studio/kernel/modeldeps.py`, manifest
`model_closure`): Spectre `include` / `ahdl_include` and SPICE `.include` / `.inc` / `.lib` are followed recursively
from the listed section; each dependency enters by its path relative to the listed file and its SHA-256. Editing a
nested model file therefore changes `physical_identity`; moving the whole tree does not. The checks before a run
(`simulate`, `bank-ac`, flow evidence) use the same closure.

Model paths in a shipped binding may use the site token `@repo/...` (the repository root); the generator expands it
when the binding is loaded.
