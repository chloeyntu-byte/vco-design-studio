# PDK registry, binding onboarding and validation

The program runs on any PDK for which a **binding** is installed. No code edit is needed: the set of accepted PDKs is
the set of installed bindings (`vco_studio/pdkreg.py`). This page describes the registry, the binding capabilities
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

## 2. Binding capabilities

`launch pdk check <binding-file | id> [--purpose P ...] [--text]` reports, per capability, `ok` / `missing` /
`warning` / `n/a` and what to fill:

| capability | purpose(s) | fill |
|---|---|---|
| `pdk.id`, `pdk.node_nm` | register | the `pdk` block above |
| `supply.vdd_nominal`, `supply.vdd_max` | register | core device rated supply and the highest core supply (V) |
| `supply.vdd_design` | register | optional `vdd_design {min, max, step, bank_logic_v}` with `max <= vdd_max`; else derived (section 4) |
| `supply.bank_logic_vdd` | register | logic level of the bank switch drivers / register bits (separate net `VDDB`) |
| `roles.nmos/pmos/cap/res/ind` | netlist | `model`, `netlist_terminal_order`, `netlist_parameter_map` (MOS: l, w, nf, m; cap: c, or l and w; res: r, or l and w); `ind` may stay the ideal analogLib inductor |
| `limits.<role>` | netlist (warning) | `roles.<role>.limits` from the model domain |
| `switch.bank` | netlist | the bank switch device (section 6) |
| `models.includes`, `models.sections`, `models.file` | netlist | `model_includes [{path, section}]`: every file readable (paths resolved like the generator: `@repo/`, site `path_map` tokens, `pack:` / `core:`), every section defined |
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
   `launch generate p.json --output gen/`. A spec with `"pdk": "mypdk"` runs the spec-driven flow. A new PDK has no
   measured lookup: selection says so and lists the installed structures; coefficients fall back to their defaults.

The Studio **Device binding** page does the same: pick a registered PDK and **Load** it, or **Discover devices** in a
workspace and **Resolve terminals and CDF**, **Merge into registered binding** (shows the diff) and **Check capabilities**.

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

The project field `switch_device` selects the bank switch: `nmos` (default: the binding's `nmos` role), `switch_lvt`
(a dedicated low-Vt switch the binding declares as `bank_switch_role`, a role entry like `roles.nmos` with optional
`grid` and `junction {end_m, spacing_m}`), or `rf_lvt_constructed` (a binding `bank_switch` block naming a model file;
historical projects).

## 7. Model identity is path-independent

`graph_hash`, `physical_identity` and `binding_hash` contain no file-system paths. A model file enters by its logical
reference (`include.id` when the binding states one, else its file name) and section, plus its content SHA-256 in
`physical_identity` and `binding_hash`. Host fields (`workspace`, `cds_lib`, `profile`, provenance, notes, the `pdk`
registry block) are not identity. Moving the same files to another root (`launch pdk onboard --from mypdk --model-root
OLD=NEW --out moved.json`) keeps every identity; a changed model file changes `physical_identity` and `binding_hash`.

The model content also covers the files a listed file and section include (`vco_studio/modeldeps.py`, manifest
`model_closure`): Spectre `include` / `ahdl_include` and SPICE `.include` / `.inc` / `.lib` are followed recursively
from the listed section; each dependency enters by its path relative to the listed file and its SHA-256. Editing a
nested model file therefore changes `physical_identity`; moving the whole tree does not. The checks before a run
(`simulate`, `bank-ac`, flow evidence) use the same closure.

Model paths in a shipped binding may use the site token `@repo/...` (the repository root); the generator expands it
when the binding is loaded.
