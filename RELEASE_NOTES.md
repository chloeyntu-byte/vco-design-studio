# VCO Design Studio v1.2.1

v1.2.1 adds a **work library** with a **PDK lock**, wider **device-parameter recognition**, and a reworked main
window: the topology first, a wired **circuit graph** of every cell with a details panel, a device / net table and
folded advanced tools.

- **Work library and PDK lock**: choose a library of your Virtuoso workspace (file dialog and library list, or
  `launch worklib libs|set|show`). Its technology attachment locks the registered binding that declares that name in
  `technology` or `pdk.aliases`; nothing is matched from built-in names. Native builds create the new cells in that
  library (existing cells only after confirmation or `--overwrite`; `launch native export` uses it when `--library` is
  omitted). The Virtuoso check is read-only, starts only through your native runtime profile and uses the site
  `sim_lock_command` prefix when set (then only on request). The example binding `demo_a` gained the fictional alias `example_tech`, and
  `examples/make_work_library.py` writes a fictional workspace that locks it. See docs/WORK_LIBRARY.md.
- **Site lock**: with a site `sim_lock_command`, the Virtuoso children the Studio starts run under it (timeout counted
  once the lock is held), and a native build or analysis tool holds it once for the whole run; cancelling while
  waiting works. Without it nothing changes.
- **Flux hand-off**: with a work library the hand-off names that library and passes `TFGEN_WORKSPACE`, `TFGEN_CDS_LIB`
  and `TFGEN_LIBRARY`. **Flux Studio v1.3.1 or later** is needed for Flux to load the library by itself; v1.3.0 still
  works with this release but does not load the library automatically.
- **Parameter recognition**: CDF parameters are scored against `data/pdk_param_aliases.json` (generic names only) using
  name, prompt (head noun first), units, value kind, default and Spectre names. Weak or prompt-only matches are listed
  for confirmation in the new **Device parameter mapping** table; edits go into the binding or a user override file.
  FinFET fins per finger and fingers are separate parameters; a `fin` rule in the role turns the per-finger width into
  fins for the netlist and the native schematic. Bindings without it write the same netlists as before.
- **Main window**: pages Topology -> Circuit graph -> Devices and nets -> Advanced tools (optional). The circuit graph
  draws the packaged (flat) hierarchy cell by cell with every net wired, names the PDK device of each card and shows
  every parameter with its CDF and netlist names; it follows the inputs as a draft and shows the generated design
  after Generate. The former Architecture guide tab is now the **Structure notes…** dialog of the Topology page.
  `launch gui --page devices` is new.

Requirements: Python 3.11+ and Tk 8.6. Flux Studio is optional (v1.3.0+ for the structure library, v1.3.1+ to pass
the work library).

Limitations: the work-library Virtuoso check, the native build into a work library and the parameter recognition have
been tested with synthetic data only, not with a real PDK or Virtuoso session. Native export remains the packaged (flat)
hierarchy only.

Product page and narrated film: https://rf-fieldwork.com/vco/?lang=en

---

## Previous release: v1.2.0

v1.2.0 turns the Studio into a framework of installable **structure packs** and **registered PDKs**, and adds a
**magnetic structure selection** with **per-magnet pre-simulation models**.

- **Structure packs**: `launch pack list|info|verify|install|remove|export|new` and a Structure packs dialog. Only a
  synthetic Class-B example pack ships (`packs/schematic/class_b`, fictional values); real structure packs are not
  part of this repository.
- **PDK registry**: a PDK is its binding. `launch pdk list|check|onboard` reports what a binding lacks; supply levels come
  from the binding; identities are path-independent; an uncalibrated PDK gets no fitted magnetic views.
- **Passive structures**: choose the structure of each inductor / transformer cell (Passive structures… dialog,
  `launch passive ...`, project field `magnetics`). Centre taps follow the topology; the GND pin follows the shield.
  The structure library needs Flux Studio v1.3.0 or later (it ships `flux_api.py`); without Flux the Studio runs
  degraded: the pack's default magnets stay, `launch passive check` exits 1 and `handoff` exits 2, ideal and imported EM models work.
- **Per-magnet models**: ideal / quick / em / em_fit per magnet (`launch passive model|handoff|import-snp|fit|adopt`);
  geometry differences are warnings you confirm; native export writes per-magnet views with `--magnet-views`.
- **Calibration from the binding**: device-dependent prediction coefficients (oscillating power of self-biased cores,
  tail-resistor stage) are read from the binding's optional `calibration` section; none ships, and without it those
  predictions are off or use the generic form (docs/BINDINGS.md "Calibration").
- **Supply rule**: free-VDD design levels never exceed the binding's `vdd_max` (`pdk check` reports a larger
  `vdd_design.max`; generation clips the grid). `pdk check --purpose simulate` tells a readable placeholder model file
  apart from one that defines device models.

Requirements: Python 3.11+ and Tk 8.6.

Limitations: native export is the packaged (flat) hierarchy only. The split hierarchy, `--no-layout` and the layout chain are not included.
Quick and fitted magnet models need a calibration declared by your binding. No real PDK binding, structure pack,
lookup table or evidence ships.

Incompatible changes: only the `demo_a` example binding remains (`data/pdk_bindings/demo_a.json`), and the site key
`bindings` is replaced by `binding_dirs`. `data/baselines/` and `examples/schematic-pack/` moved into the bundled
example pack. See CHANGELOG.md for migration.

Product page and narrated film: https://rf-fieldwork.com/vco/?lang=en

---

## Previous release: v1.1.1

**Compare and tune the five structures in your browser: [VCO Structure Lab](https://rf-fieldwork.pages.dev/vco-lab/?lang=en).**
Each structure sits on a tuning bench backed by more than 400 harmonic-balance and phase-noise simulations
(65 nm CMOS, inductor Q = 20): click an element on the schematic, move its knob and watch phase noise, FoM,
alignment maps and the first and second resonance respond. The README now has a gallery of the lab.

Changes in this release:
- `launch topology check` now also verifies that the dot marks on coils agree with the signs of the mutual couplings.
- README gallery and links for the VCO Structure Lab.

Product page and narrated film: https://rf-fieldwork.pages.dev/vco/

---

## Previous release: v1.1.0


v1.1.0 adds a packaged schematic hierarchy, layout-driven native export and a "Topology vs paper" page.

- Every generated design is packaged into a reusable hierarchy with readable instance names and drawn symbols: one-turn winding inductor cells (pins compatible with an EM n-port view), cross-coupled gm, bias, switched-capacitor arrays, units and inverter, and a top symbol that shows the structure.
- Top-level placement comes from user-provided structure packs (`VCO_STUDIO_SCHEMATIC_DIR`; a Class-B example ships in `examples/schematic-pack/`). Without a pack the packaging is derived from the circuit graph and laid out automatically.
- Before any OA is written, a flattened equivalence check (devices, effective parameters, partition of terminals into nets, top-level ports) and a geometric connectivity check (T junctions, no terminal mid-wire, no four-way junctions) must pass.
- Native export lays out with pin geometry probed from the bound masters, writes real wires, labels and symbol shapes, verifies the OA readback and native netlist, and fails on error-severity check markers.
- New commands: `launch schematic describe|check|preview` and `launch topology check|render`.
- The topology page draws each structure in paper style, labels devices with their schematic instance paths, and shows the citation, figure and page of the source paper. Figure images are not distributed (`VCO_STUDIO_PAPER_FIGURES` points at your own crops).

Not included: real structure packs (beyond the Class-B example), real-PDK bindings, real-design knowledge/evidence/lookup data, and the Cadence environment. See CHANGELOG.md for details and README.md for the quick start.

Product page and narrated film: https://rf-fieldwork.pages.dev/vco/

---

## Previous release: v1.0.0

The public release provides a Python 3.11+ desktop and CLI workbench for browsing LC VCO structures and generating circuit files. The UI uses the shared RF-FIELDWORK theme.

All bundled device names, geometry, domain limits and PSF-format samples are fictional software fixtures. No working semiconductor model, measured performance table or host configuration is included. Existing calculation and workflow contracts are exercised with synthetic inputs; optional installed-tool tests require user configuration. Real Cadence, solver and physical signoff validation remain outside this release.

The Class-B files in `data/baselines/class_b/` are rewritten synthetic examples with `provenance.kind: synthetic_example`, not measured baselines. Their component values support software demonstration only.

See README.md for the offline quick start and docs/BINDINGS.md for user configuration (including the optional calibration section).

Agent skills include the public specification-to-delivery workflow and specialist diagnosis, control calibration and qualification criteria. Measurement indexes and failure ledgers come only from user configuration. Optional external integrations are documented in README; the external circuit optimizer uses the public `optimizer` site/action/receipt identifier. Validation of this revision discovered 114 tests: 107 passed and 7 optional installed-tool tests skipped.
