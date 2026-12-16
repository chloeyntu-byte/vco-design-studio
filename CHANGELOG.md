# Changelog

## v1.2.0

### Structure packs
- Structure families now come from installed packs (`pack.json`, schema `vco.pack.v1`): `launch pack list|info|verify|install|remove|export|new` and the Studio **Structure packs** dialog (install from a folder or zip, verify, remove, refresh without restart). Pack roots: `$VCO_PACKS_PATH`, site `packs_dirs`, bundled `packs/` (`VCO_PACKS_BUNDLED=0` disables it). `verify` checks the schema, `files_sha256`, the declared files, `api.ds` and regenerates the selftest projects (generator only). Packs with Python hooks install only with `--trust-code`. See `docs/PACKS.md`.
- The repository bundles one synthetic example pack, `packs/schematic/class_b` (variants `nmos`, `tail`; fictional values), with a selftest on the example binding.

### PDK registry and portability
- PDKs are the installed bindings: `$VCO_BINDINGS_PATH`, site `binding_dirs`, `data/pdk_bindings/`. A binding declares its `pdk` block (id, aliases, default VDD) and supply fields; the spec default VDD and the supply levels come from the binding.
- `launch pdk list|check|onboard`: capability report per purpose (register, netlist, simulate, fabrication, MOM, tail resistor, native, CDL, LVS) with what to fill, and onboarding from a Virtuoso workspace merged into a similar registered binding. The Studio has a **Registered PDK** row, **Merge into registered binding** and **Check capabilities**.
- `pdk check` resolves model include paths like the generator (site tokens such as `@repo/`); a readable placeholder file passes `netlist` and is reported as `models.content: missing` for `simulate`.
- Free-VDD design levels never exceed `vdd_max`: `pdk check` reports a `vdd_design.max` above it as missing, and generation clips the level grid (`design.clipped`). The example binding's design range is 0.9-1.1 V. PVT supply offsets are separate test conditions.
- Device-dependent prediction coefficients come from the binding's optional `calibration` section (`osc_power`, `tail_stage`); without it the oscillating-power prediction is off and the tail stage plans no wider realization (docs/BINDINGS.md "Calibration").
- Design identities use logical model references and the model include closure, not file paths. A PDK whose binding does not declare a magnetic fit calibration gets no `schematic_fit` / `config_fit` views.

### Magnetic structure selection
- **Passive structures…** dialog and project field `magnetics` (only user-set values) choose the structure of every inductor / transformer cell within its class. `launch passive status|list|show|check`; `launch project --set magnetics.<cell>.<field>=...`.
- Centre taps are fixed by the topology; a magnet cell has a GND pin only with a ground shield or ring (magnetic port revision 2; flat export: VSS).
- Optional Flux Studio link (Flux Studio v1.3.0 or later, which ships `flux_api.py`): discovery (`$VCO_FLUX_PATH`, site `tools.flux`, sibling folders), presence check and graceful fallback to the pack defaults (without Flux `passive check` exits 1 and `passive handoff` exits 2).

### Per-magnet pre-simulation models
- `simulation.passive_model` selects ideal / quick / em / em_fit per magnet; `launch passive model|handoff|import-snp|fit|adopt`. Touchstone imports are checked (ports, roles, reference, passivity, band, technology); a geometry that differs from the design is a warning that `--accept` confirms.
- Native export `--magnet-views nport|fit|quick|both|all` writes per-magnet model views and configs on the packaged hierarchy.

### Other
- Core flow, generator, fabrication, naming and native export brought up to the current framework (design recipes from packs, MOM / MIM capacitor kinds, bank styles, tail-resistor array, solver budget, step registry). Export into an existing library is allowed; existing cells are protected unless `--overwrite`.
- User-facing text of the new dialogs and commands is English and the dialogs use the RF-FIELDWORK theme.
- Derived packaging (a structure without a packaging spec) names a single magnet cell `L_TANK` / `IND_TANK`, like the packs.
- Phase-noise guidance proposes the other variants of the same family when no other family is installed.
- Tests keep their temporary files in one folder removed at the end of the run; test-only fictional bindings live in `tests/fixtures/bindings`.

### Incompatible changes
- The example bindings `demo_b`, `demo_c`, `demo_d` and `examples/bindings/` are removed; the only shipped binding is `data/pdk_bindings/demo_a.json`. The site key `bindings` (name -> file) is replaced by `binding_dirs`. Migration: put your binding files (with a `pdk.id` block) in a folder and list it in `binding_dirs` (or `$VCO_BINDINGS_PATH`); refer to them by that id.
- `data/baselines/` and `examples/schematic-pack/` are replaced by the bundled pack `packs/schematic/class_b/`. Migration: move your own packaging specs into a pack (`launch pack new <family>`) or keep using `VCO_STUDIO_SCHEMATIC_DIR`.
- Bank switch choices are `nmos`, `switch_lvt` (a `bank_switch_role` the binding declares) and `rf_lvt_constructed`.

## v1.1.1

- Topology drawings: dot (same-polarity) marks on coils are now checked against the signed mutual couplings of the
  electrical graph (`topology_view.dot_check`, part of `launch topology check`): two dotted windings with k > 0 must
  have their dots on the same terminal, with k < 0 on opposite terminals. A wrongly dotted drawing fails the check.
- README: a section and a picture gallery for the VCO Structure Lab, an online tuning bench where the five structures
  can be compared and tuned in the browser (https://rf-fieldwork.pages.dev/vco-lab/?lang=en).

## v1.1.0

- Schematic packaging (`vco_studio/schematic.py`, `docs/SCHEMATIC.md`): every generated design is packaged into a reusable hierarchy with readable instance names and drawn symbols — one-turn winding inductor symbols whose pins stay compatible with an EM n-port view, cross-coupled gm, bias, switched-capacitor arrays, units and inverter — and a top-level plan. Per-variant packaging, plans and topology drawings come from user-provided structure packs (`VCO_STUDIO_SCHEMATIC_DIR`, example in `examples/schematic-pack/`); without a pack the packaging is derived from the circuit graph and laid out automatically. A flattened-netlist equivalence check and a geometric connectivity check run before any OA is written.
- Native export uses the packaged hierarchy, lays out with the pin geometry probed from the masters (and bound views) of the resolved binding, writes real wires, labels and symbol shapes, verifies the OA readback and the native netlist, and fails on error-severity schematic check markers.
- The equivalence check compares effective (hierarchy-resolved) parameters and the partition of terminals into nets, so an unconnected module port or a changed override is reported. Register widths other than the drawn plan get automatic bit pins and stubs; array symbols keep their power and signal pins in place for 1-9 bits.
- New commands: `launch schematic describe|check|preview` and `launch topology check|render`.
- New "Topology vs paper" page: a paper-style drawing (from a structure pack) whose device labels are schematic instance paths (checked against the packaged schematic), beside the citation, figure number and page of the source paper (`data/papers/index.json`). Figure images are not distributed; point `VCO_STUDIO_PAPER_FIGURES` at your own crops.

## v1.0.0

- First public release with five topology families, CLI and agent workflow skills.
- Apply the RF-FIELDWORK VCO theme, dark circuit plots, explicit status feedback and an offline example entry.
- Replace machine profiles, device bindings, measured evidence and private reference geometry with user configuration and synthetic fixtures.
- Document offline versus user-provided EDA capabilities in English and Chinese.
