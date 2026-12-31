# User device bindings

The shipped binding `data/pdk_bindings/demo_a.json` is a fictional generic example. Its library `example_devices`,
cells `demo_nmos`, `demo_pmos`, `demo_cap` and `demo_res`, dimensions, limits and supply levels are invented, and its
model include (`examples/placeholder.scs`) contains comments only. It permits graph validation and code generation,
never meaningful simulation. The registry, the capability check and the onboarding of a new PDK are described in
[NEW_PDK.md](NEW_PDK.md).

Supply a `vco.binding.v1` JSON. Its `roles` map canonical roles to user masters: canonical-to-actual `terminals`,
`parameter_map`, `netlist_terminal_order`, `netlist_parameter_map`, a model identifier and explicit
`seed_parameters`. Set `status` to `resolved` only after checking those mappings. `model_includes` is a list of
`{ "path": "/path/to/device-model.scs", "section": "tt" }`; paths may use `@repo/` for repository-relative files.
Example limits are not technology rules. Encode only limits verified from your device documentation.

## Devices by module

The global `roles` (`nmos`, `pmos`, `cap`, `res`, `ind`) are the devices of every part of the circuit. A gm core, a
capacitor array and its switch often need different devices, so `module_roles` overrides them per circuit module
(`vco_studio/kernel/modules.py`):

```json
"module_roles": {
  "array":     {"switch": {<role entry>}, "cap": {<role entry>}, "res": {<role entry>}},
  "aux_array": {"cap": {<role entry>}}
}
```

| Module | Slots (graph role) | Devices in the graph | Falls back to |
|---|---|---|---|
| `gm` | `nmos`, `pmos` | top-level MOS (the cross-coupled core) | global roles |
| `array` | `switch` (nmos), `cap`, `res` (bias resistor), `switch_p` (pmos) | the cells of register `main` (`CT_R3U_main`, `CT_R3B<k>_main`) | global roles |
| `aux_array` | same as `array` | the cells of every other register | `array`, then global roles |
| `bias` | `nmos`, `pmos` | top-level `MB*` (tail / bias) | global roles |
| `logic` | `nmos`, `pmos` | every logic circuit: the inverters of the capacitor banks and of the tail array | global roles |
| `driver` | `nmos`, `pmos` | the bank driver inverters only (`inv`, `inv_x<k>`); for bindings that already have it | `logic`, then global roles |
| `tail_array` | `switch`, `switch_p`, `res` | the tail resistor array cells (`TR_N`, `TR_P`) | global roles |
| `fixed` | `cap`, `res` | top-level non-ideal capacitors / resistors | global roles |

A role entry has the same fields as a global role. An entry with the same library / cell / view as the role it falls
back to may be partial (it inherits the rest); an entry of another master is complete (resolved). On generation each
device of an overridden module gets the binding role `<graph role>@<module>` (for example `nmos@array`) and that entry
is added to the generated `binding.json`; the netlist, the native export and the CDL use it. The array switch
uses the module choice and falls back to the global NMOS. A device that already has a specialized role when module
selection runs (such as a tail resistor) keeps that role. Module
entries that change nothing change nothing: a binding with only global roles generates exactly what it generated
before (the same netlist, `graph_hash`, `physical_identity` and `binding_hash`), and `module_roles` itself is not part
of any identity; the devices it realizes are.

**Logic circuits.** `module_roles.logic` is the one place for the NMOS and PMOS of digital cells. The Studio proposes the
plain pair of the library (not RF, standard threshold, by the words in the cell name) for a new PDK; a stored binding
without the entry keeps its devices. Another design system that reads the same binding (DTC, TDC) takes its logic devices
from `vco_studio.kernel.modules.effective(binding, 'logic', 'nmos')` (and `'pmos'`), which returns the role key and the
complete role entry with the fallback applied; without the Studio code, read `module_roles.logic.<slot>` and fall back to
`roles.<slot>`.

**Ideal elements are fixed.** An ideal inductor, capacitor or resistor is always `analogLib` `ind` / `cap` / `res`;
`roles.ind` must stay `analogLib/ind` (magnetic structures are chosen in **Passive structures…**). The Studio writes
`roles.ind` itself and shows no inductor row.

**Substrate pin of a passive.** A capacitor or resistor master with three terminals whose third pin is a substrate /
bulk pin (`B`, `BULK`, `SUB`, `PSUB`, `NW` ...) records it as `bulk_terminal`. The generator wires it to the ground net
of the cell the device is in (`VSS`), records each such connection in `graph.json` `tied_terminals`, and writes it in
the netlist when the Spectre component lists it (CDF `termOrder`), in the native schematic always, and in the CDL when
the role's `cdl.terminal_order` lists it (an `R` element gets it as the third node, `R<name> a b <sub> <ohm>`, the form
the auCdl netlister writes). Two-terminal passives (and masters without a substrate pin) are
unchanged.

**MOS with more than four terminals.** A MOS master with extra terminals (a 6-terminal RF device with deep n-well and
substrate pins) records them as `extra_terminals` and stays unresolved until you confirm them: the Studio asks once per
device whether to wire them to the ground net of its cell (**Yes**) or to keep the device unresolved and choose a
4-terminal one (**No**). Nothing is wired silently; generation refuses an unconfirmed device. The device guess never
proposes such a master.

Register a binding by putting it in a directory listed in the site JSON's `binding_dirs` or in `$VCO_BINDINGS_PATH`
(its `pdk.id` and aliases then work everywhere: `launch project --binding <id>`, the spec `pdk` field, the Studio's
registered-PDK list), or pass a binding file path directly. Supply values come from the binding (`vdd_nominal`,
`vdd_max`, `vdd_design`, `pdk.vdd_default`). No aliases for commercial processes are built in. `launch pdk check
<binding>` reports what is missing for each purpose.

A work library ([WORK_LIBRARY.md](WORK_LIBRARY.md)) locks the binding that declares its technology library: put the
technology library name in `technology` (or in `pdk.aliases`). The example `demo_a` lists the fictional `example_tech`
as an alias. A FinFET MOS role adds a `fin` rule (`{"parameter": "nfin", "w_per_fin": ...}`) so the per-finger width
becomes fins per finger; see [NEW_PDK.md](NEW_PDK.md) "Parameter recognition".

Native discovery needs a workspace with a valid user `cds.lib` and a user runtime profile selected by `VCO_STUDIO_NATIVE_PROFILE`. Its executable paths and optional environment setup are user inputs. Construction creates isolated outputs; an existing library of the workspace is accepted, but its existing cells are protected unless `--overwrite` is given. A netlist match is separate from oscillation/noise qualification.

Optional site keys include `python`, `spectre`, `cadence_env`, `runs_root`, `native_profile`, `pdk_workspaces`, `binding_dirs`, `packs_dirs`, `tools`, `evidence_indexes`, `evidence_failure_files`, `path_map`, `kb`, `work_library` (a default work library, [WORK_LIBRARY.md](WORK_LIBRARY.md)), `ui_environment` (variables for Design Studio opened as a window and for the commands the [automatic-design window](AUTODESIGN_UI.md) starts, when they are not set), `solver_environment` (variables every command sets for the solvers it starts, when they are not set; Spectre 18.1 on some AMD processors needs `{"MKL_DEBUG_CPU_TYPE": "5"}`, without it AC and noise analyses with a large nport can end with an illegal instruction) and `sim_lock_command` (an argv prefix, for example `["my-lock", "run", "eda", "--"]`: solver runs, the Studio's Virtuoso children — Discover devices, Resolve terminals and CDF, the work-library check — run under it with their timeout counted from the moment the lock is held, and a native build or an analysis tool started from the Studio holds it once for the whole run). `VCO_STUDIO_PYTHON`, `VCO_SPECTRE`, `VCO_CADENCE_ENV`, `VCO_RUNS_ROOT` and `VCO_KB_COMMAND` provide overrides. `VCO_COMMAND_WRAPPER` (or `--command-wrapper`) replaces `sim_lock_command` with a caller's lock prefix ([Tool contract](TOOL_INTEGRATIONS.md#tool-contract)). External tool paths belong to the user profile. License values are inherited from the user's environment and are never included in the repository.

## Callback limits

`roles.<role>.limits` accepts a `[min, max]` pair for a sizing parameter, with `null` for an unknown bound.
The tuning-array probe records repeatable CDF limits under the master and the actual CDF field name:

```json
"cdf_limits": {
  "example_devices/demo_cap/symbol": {"l": {"max": 0.0000068}}
}
```

Values are in SI units or dimensionless counts. Each field may contain `min`, `max`, or both, and a count field
`step` (2: even values only). `_grid` `{"mfg": <m>}` is the technology's manufacturing grid and `_ties`
`{field: [fields]}` lists fields the callbacks move together.
A probe identifies a boundary when an out-of-range request and a farther request return the same value, the field
is not tied to another one, and no other probe of the master kept a value beyond it.
Save the device binding from Studio to reuse those bounds, or use the native output's `resolved-binding.json`.
The same master limits apply when a module selects that master through an inherited role or an override.

## Calibration

A few design predictions use empirical coefficients that depend on the devices. None is shipped: the repository has
no measured data, and the demo binding declares none. Fit them on your own PDK and state them in the binding:

```json
"calibration": {
  "osc_power":  {"beta0": 0, "beta_p": 0, "smooth": 0, "beta_scale": 1.0, "conflict_tol": 0.1},
  "tail_stage": {"exp_width": 0, "exp_array": 0, "exp_balance": 0, "x_max": 1.0, "p_frac": 1.0}
}
```

(the zeros are placeholders for your fitted values).

- `osc_power`: the oscillating-power model of self-biased CMOS cores (`vco_studio/autodesign/oscpower.py`), fitted from HB
  oscillating power against the DC tank scan of the same designs. Without all of `beta0`, `beta_p` and `smooth` the
  model is off: the presize steers on the scan DC power, the power/startup conflict and its early stop are not
  predicted, and the log says so. HB measurement decides as usual.
- `tail_stage`: the tail-resistor stage of the gain recovery (`vco_studio/autodesign/tail_r_binary.py`). Without `exp_width` and
  `x_max > 1` no wider realization is planned (power-target factor 1 only); the array exponents fall back to the
  square-law form (H1 ~ P^0.5); `p_frac` defaults to 1 (the spec power). The measured tail points and their fit determine the table.
- An autodesign pack may override the tail exponents per family (`coefficients.json`, key `tail_exp`, under `"*"`).

Method thresholds that are not fitted coefficients (acceptance margins, extrapolation penalties, search grids) are
named constants in the code and cell options; they are tunable choices, not measured properties.

## Optional tools and evidence

`tools` maps `caplab`, `z11` and `optimizer` to compatible user-supplied source roots. They provide Cap Array Lab, Z11 Studio (2f network design only) and the external circuit optimizer; Cap Array Lab and the optimizer run in processes of their own. `tools.flux` (Flux Studio) and `tools.fmp` (the magnetic model tool) are optional for the passive-structure features ([PASSIVE.md](PASSIVE.md)); `launch site` reports configured tool roots. The optimizer expects `circuit_optimizer.optimizers.PopulationGenerator` with ask/tell, plus metrics and engineering modules; a package of another name is given as `"optimizer": {"root": "<folder>", "package": "<name>"}`. No external tool is bundled. Existing private configurations must use the public `optimizer` adapter ID for site keys, prepared actions and receipts.

`evidence_indexes` is a list of user JSONL measurement files in the `vco.evidence-point.v1` schema. `evidence_failure_files` optionally lists JSONL failure ledgers with `pdk`, `architecture`, `variant`, `target.frequency_ghz`, `target.power_mw`, `failure_class` and optional `run_dir`/`evidence`. Paths use the site path resolver (including `@name` tokens); relative file paths are based at the program directory. No default measurement index or failure ledger is loaded from the repository. Absent files yield unknown evidence or an empty nearby-failure list, not a performance conclusion.

For external knowledge search, configure `kb.command` as an executable argv list (or override with `VCO_KB_COMMAND`) and optionally `kb.timeout_s`. The command must accept `search <query> --mode <keyword|hybrid|semantic> --limit <N>` (with optional project/type filters), return JSON `results`, and accept `show <id>` returning a record. Structured cards and automatic flow consults remain available without this backend; direct external searches report a configuration error.
