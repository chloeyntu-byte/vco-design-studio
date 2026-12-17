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

Optional site keys include `python`, `spectre`, `cadence_env`, `runs_root`, `native_profile`, `pdk_workspaces`, `binding_dirs`, `packs_dirs`, `tools`, `evidence_indexes`, `evidence_failure_files`, `path_map`, `kb`, `work_library` (a default work library, [WORK_LIBRARY.md](WORK_LIBRARY.md)) and `sim_lock_command` (an argv prefix, for example `["my-lock", "run", "eda", "--"]`: solver runs, the Studio's Virtuoso children — Discover devices, Resolve terminals and CDF, the work-library check — run under it with their timeout counted from the moment the lock is held, and a native build or an analysis tool started from the Studio holds it once for the whole run). `VCO_STUDIO_PYTHON`, `VCO_SPECTRE`, `VCO_CADENCE_ENV`, `VCO_RUNS_ROOT` and `VCO_KB_COMMAND` provide overrides. External tool paths belong to the user profile. License values are inherited from the user's environment and are never included in the repository.

## Calibration

A few design predictions use empirical coefficients that depend on the devices. None is shipped: the repository has
no measured data, and the demo binding declares none. Fit them on your own PDK and state them in the binding:

```json
"calibration": {
  "osc_power":  {"beta0": 0, "beta_p": 0, "smooth": 0, "beta_scale": 1.0, "conflict_tol": 0.1},
  "tail_stage": {"exp_width": 0, "exp_array": 0, "exp_balance": 0, "x_max": 1.0, "p_frac": 1.0,
                 "ron_eff": {"TT": 1.0, "H1": 1.0}}
}
```

(the zeros are placeholders for your fitted values).

- `osc_power`: the oscillating-power model of self-biased CMOS cores (`vco_studio/oscpower.py`), fitted from HB
  oscillating power against the DC tank scan of the same designs. Without all of `beta0`, `beta_p` and `smooth` the
  model is off: the presize steers on the scan DC power, the power/startup conflict and its early stop are not
  predicted, and the log says so. HB measurement decides as usual.
- `tail_stage`: the tail-resistor stage of the gain recovery (`autosize._tail_calibration`). Without `exp_width` and
  `x_max > 1` no wider realization is planned (power-target factor 1 only); the array exponents fall back to the
  square-law form (H1 ~ P^0.5); `p_frac` defaults to 1 (the spec power); `ron_eff` defaults to 1 (the bypass switch
  at its sized Ron). The measured tail points and their fit decide the table either way.
- A structure pack may override the tail exponents per family (`coefficients.json`, key `tail_exp`).

Method thresholds that are not fitted coefficients (acceptance margins, extrapolation penalties, search grids) are
named constants in the code and cell options; they are tunable choices, not measured properties.

## Optional tools and evidence

`tools` maps `caplab`, `z11` and `optimizer` to compatible user-supplied source roots. They provide Cap Array Lab, Z11 and external circuit optimizer adapters respectively. `tools.flux` (Flux Studio) and `tools.fmp` (the magnetic model tool) are optional for the passive-structure features ([PASSIVE.md](PASSIVE.md)); `launch site` reports configured tool roots. The optimizer expects `circuit_optimizer.optimizers.PopulationGenerator` with ask/tell, plus metrics and engineering modules. No external tool is bundled. Existing private configurations must use the public `optimizer` adapter ID for site keys, prepared actions and receipts.

`evidence_indexes` is a list of user JSONL measurement files in the `vco.evidence-point.v1` schema. `evidence_failure_files` optionally lists JSONL failure ledgers with `pdk`, `architecture`, `variant`, `target.frequency_ghz`, `target.power_mw`, `failure_class` and optional `run_dir`/`evidence`. Paths use the site path resolver (including `@name` tokens); relative file paths are based at the program directory. No default measurement index or failure ledger is loaded from the repository. Absent files yield unknown evidence or an empty nearby-failure list, not a performance conclusion.

For external knowledge search, configure `kb.command` as an executable argv list (or override with `VCO_KB_COMMAND`) and optionally `kb.timeout_s`. The command must accept `search <query> --mode <keyword|hybrid|semantic> --limit <N>` (with optional project/type filters), return JSON `results`, and accept `show <id>` returning a record. Structured cards and automatic flow consults remain available without this backend; direct external searches report a configuration error.
