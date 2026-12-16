[简体中文](README.zh-CN.md)

# VCO Design Studio

An LC VCO topology and circuit-generation workbench for engineers and agents.

> **Try the structures first:** compare and tune all five in the browser in the [VCO Structure Lab](https://rf-fieldwork.com/vco-lab/?lang=en).

![VCO Design Studio](docs/screenshots/example.png)

## Try every structure online: VCO Structure Lab

**Compare the five structures and tune them yourself in the browser — no install, no Cadence:**
**https://rf-fieldwork.com/vco-lab/?lang=en**

The lab puts one design of each structure on a tuning bench, backed by more than 400 harmonic-balance and
phase-noise simulations (65 nm CMOS, inductor Q = 20). Each structure shows only the knobs it really has.

[![Tuning bench: schematic, knobs, readouts and six live charts](docs/screenshots/lab-bench.png)](https://rf-fieldwork.com/vco-lab/?lang=en)

- **Click an element on the schematic** (drawn after the paper and checked against the simulated netlist) to pick its
  knob: 4-bit capacitor bank, source capacitor, tail inductor, transformer coupling, drain/gate banks, head network,
  cross capacitor, supply.
- **Watch the effect live**: phase-noise spectrum, FoM at 10 kHz / 100 kHz / 1 MHz, alignment maps (code × knob) and
  the first and second resonance vs frequency. Every readout says whether it is a simulated point or an
  interpolation.
- **Tuning challenges** with a "Show answer" button, a six-design comparison and a performance survey across
  5 / 10 / 20 GHz targets.

| Six structures, one bench | What a knob does, across codes |
|---|---|
| [![Six structures](docs/screenshots/lab-structures.png)](https://rf-fieldwork.com/vco-lab/?lang=en) | [![Knob response, alignment maps, first and second peak](docs/screenshots/lab-charts.png)](https://rf-fieldwork.com/vco-lab/?lang=en) |
| **Six designs side by side** | **Which structure fits which target** |
| [![Compare](docs/screenshots/lab-compare.png)](https://rf-fieldwork.com/vco-lab/?lang=en) | [![Survey](docs/screenshots/lab-survey.png)](https://rf-fieldwork.com/vco-lab/?lang=en) |

It also works on a phone:

<img src="docs/screenshots/lab-phone.png" alt="VCO Structure Lab on a phone" width="300">

## What it does

- Browse LC VCO structures from installed **structure packs**, with hierarchical circuit graphs, concept diagrams and paper-style topology drawings. Packs are installed, verified, exported and removed with `launch pack ...` or the **Structure packs** dialog; the repository bundles one synthetic Class-B example pack.
- Register PDKs by their **device binding**: supply levels come from the binding, identities do not depend on file paths, and `launch pdk check` reports what a binding still lacks for netlists, fabrication, native export or LVS source netlists. A new PDK is onboarded from a Virtuoso workspace with `launch pdk onboard`.
- Choose the **magnetic structure** of every inductor and transformer cell in the **Passive structures…** dialog or with `launch passive ...` (needs Flux Studio v1.3.0 or later; without it the pack defaults stay, see Integrations). Centre taps follow the topology, and a magnet cell gets a GND pin only when it has a ground shield or ring.
- Pick a **pre-simulation model per magnet** — ideal, quick model, imported EM Touchstone or its segmented-leg fit — and carry it into the netlist and the native schematic views (`--magnet-views`). A geometry that differs from the design is a warning you can confirm.
- Generate Spectre circuit/testbench files and immutable manifests from one electrical graph, and export native OA build scripts that package each design into a reusable hierarchy with drawn symbols; the packaged netlist is checked to be identical to the electrical graph.
- Drive bounded design flows, evidence checks and qualification stages through the CLI, with nine agent workflow skills under `skills/`.

| Structure packs | Passive structures (shown with a stand-in structure library) |
|---|---|
| ![Structure packs dialog](docs/screenshots/packs.png) | ![Passive structures dialog](docs/screenshots/passive.png) |

## Requirements

Python **3.11+** and Tk **8.6** for the desktop UI, and NumPy. The application itself needs Python 3.11+ and Tk 8.6 (the vendored RF-FIELDWORK theme alone would also run on older versions; the application does not). No additional GUI framework is used. Linux is the tested platform.

Pack management, catalog browsing, graph inspection, passive-structure selection with the pack defaults and example generation work without Cadence or Flux. The structure library and the Flux hand-off need Flux Studio v1.3.0 or later. Native discovery/build and real simulation require your own compatible Cadence/Spectre installation, device libraries, models and license environment. Flux Studio, the magnetic fitting tool, Tank Scan Lab, Z11 and an external circuit optimizer are optional external tools configured in a site profile; none is bundled.

## Install / quick start

From a downloaded or cloned repository:

```sh
python3.11 -m pip install -r requirements.txt
export VCO_STUDIO_PYTHON="$(command -v python3.11)"
./launch pack list
./launch pdk list
./launch gui --runtime ../vco-runtime
```

Choose **Load example**, inspect the graph and click **Generate circuit files**. This writes a new design under the selected runtime directory; it does not run a simulator. The example has fictional device names and geometry. Its placeholder include defines no working semiconductor models.

The same example from the CLI:

```sh
./launch project class_b --variant nmos --binding demo_a --output ../example-project.json
./launch generate ../example-project.json --output ../example-generated
./launch pack verify class_b
```

The bundled pack `packs/schematic/class_b/` (variants `nmos` and `tail`) and the binding `data/pdk_bindings/demo_a.json` are **synthetic**: every value is fictional and none comes from a real design or PDK. Use your own measurements for comparisons.

Output directories must be new or empty. Keep runtime outputs outside the program directory.

## Using with Cadence

Write a binding for your PDK (start from `data/pdk_bindings/demo_a.json`, or run `launch pdk onboard --workspace /path/to/workspace` against a Virtuoso workspace) and put it in a directory listed in `binding_dirs` of your site JSON or in `$VCO_BINDINGS_PATH`. `launch pdk check <id>` lists the missing capabilities. See [adding a PDK](docs/NEW_PDK.md) and [binding configuration](docs/BINDINGS.md).

Set `VCO_STUDIO_NATIVE_PROFILE` (or `native_profile` in the site JSON) to a user JSON containing `virtuoso` and, if needed, `ocean`, `environment_script` and `runtime_root`; map each PDK to a workspace with `pdk_workspaces`. Set `VCO_SPECTRE` and optionally `VCO_CADENCE_ENV` for simulation. `VCO_SITE` selects the site JSON; `examples/site.example.json` documents its neutral shape. No machine profile or technology package is shipped.

Real structure packs go into a directory listed in `packs_dirs` or `$VCO_PACKS_PATH` (`launch pack install <zip|dir>`); see [structure packs](docs/PACKS.md). Flux Studio is found through `$VCO_FLUX_PATH` or `tools.flux`; see [passive structures](docs/PASSIVE.md).

## CLI for agents

Every command below runs as written from the repository root after the quick start (the project and generated
directories are the ones it wrote next to the repository). Commands that need an external tool are listed separately.

```sh
./launch --help
./launch catalog
./launch describe class_b --variant tail
./launch pack list
./launch pack info class_b
./launch pack verify class_b
./launch pdk list
./launch pdk check demo_a --purpose netlist        # exit 0: the placeholder model file is readable
./launch pdk check demo_a --purpose simulate       # exit 2: the placeholder defines no device models
./launch passive status                            # reports whether Flux was found
./launch passive show --project ../example-project.json
./launch project class_b --variant nmos --binding demo_a \
    --set magnetics.L_TANK.structure=differential_inductor --output ../p2.json
./launch spec-check examples/spec.json
./launch kb check
./launch schematic check class_b nmos
./launch topology check class_b nmos
```

Native export of the ideal views (the default; no simulator or Virtuoso is run). `--workspace` must be a directory
that contains a `cds.lib` file (an empty one is enough for the export scripts; executing them needs your Virtuoso
workspace):

```sh
mkdir -p ../ws && touch ../ws/cds.lib
./launch native export ../example-generated --library MYLIB --cell MYVCO --workspace ../ws --output ../native
```

Per-magnet EM views (`--magnet-views nport`) need an imported EM Touchstone for every magnet, and a design generated
after the import (a directory generated before it has no EM record). `../L_TANK.s3p` stands for your own EM result of
the `L_TANK` cell (ports in file order P, N, CT; reference `stack_bottom`); see [PASSIVE.md](docs/PASSIVE.md):

```sh
./launch passive import-snp ../example-project.json ../L_TANK.s3p --magnet L_TANK --ports P,N,CT --reference stack_bottom --accept --enable
./launch generate ../example-project.json --output ../example-generated-em
./launch native export ../example-generated-em --library MYLIB --cell MYVCO --workspace ../ws --output ../native-nport --magnet-views nport
```

A design task (workspace created by `flow-init`, then the next step):

```sh
./launch flow-init --spec examples/spec.json --workspace ../task
./launch flow-next ../task
```

Pack export and re-install round trip. The bundled copy has the same id, so the check below turns the bundled packs
off and searches only the new directory:

```sh
./launch pack export class_b --out ../class_b.zip
mkdir -p ../packs
VCO_PACKS_BUNDLED=0 VCO_PACKS_PATH=../packs ./launch pack install ../class_b.zip --to ../packs
VCO_PACKS_BUNDLED=0 VCO_PACKS_PATH=../packs ./launch pack verify class_b
```

Needs Flux Studio v1.3.0 or later (see Integrations); without it the command exits 1 and says Flux was not found:

```sh
./launch passive check ../example-project.json
```

Read [the entry skill](skills/eda-vco-design/SKILL.md) before running a design flow. `./launch quickstart` describes the flow commands. Use your own measured evidence; the release includes no measured lookup table or ranking. Empty evidence remains unknown. Solver-dependent commands are documented separately from the offline quick start.

## Integrations

Flux Studio, the magnetic fitting tool, Tank Scan Lab, Z11 and an **external circuit optimizer** are optional external tools, supplied and configured by the user; none is bundled or required for offline browsing/generation. Set their compatible source roots under `tools.flux`, `tools.fmp`, `tools.caplab`, `tools.z11` and `tools.optimizer` in the site JSON selected by `VCO_SITE`.

- **Flux Studio v1.3.0 or later** (it ships `flux_api.py`, the interface the Studio calls) supplies the magnetic structure library and its offline checks for the passive-structure dialog, and the EM hand-off packages for the per-magnet models. Earlier Flux versions have no `flux_api.py` and are not found. Without Flux the Studio runs degraded: `launch passive status` reports Flux as not found, `launch passive show` and the dialog keep the structure pack's default magnets (no other structures can be chosen), `launch passive check` exits 1 and `launch passive handoff` exits 2 (Flux not found), and the ideal and imported EM (Touchstone) magnet models still work. The passive-structures screenshot above uses a stand-in structure library, not a Flux release.
- Tank Scan Lab postprocesses measured two-port Y matrices and exports workbooks. Studio's `bank-ac` performs the solver-based AC measurement; a passive export alone is not measured data.
- Z11 analyzes a static passive RLC/mutual-inductance projection, not the full active oscillator or its phase noise.
- The external circuit optimizer requires compatible `circuit_optimizer` modules and an explicit evaluator with status, feasibility, violations and evidence. A search result is electrically qualified only by its evaluator measurements.

Use `./launch site` to inspect configured tool roots. Missing tools make their optional functions unavailable; they do not affect the offline quick start.

## Limitations

- Native export is the packaged (flat) hierarchy only. The Active/Passive split hierarchy, the logical split (`--no-layout`) and everything that needs the layout chain (layout generation, layout packs, the magnet structure switch drawn in a layout, Passive_TOP n-ports, the leg-length plan) are not part of this release. `--magnet-views` applies to the flat export.
- The magnetic structure selection is recorded with the design and its native receipt; in the schematic the magnet cells keep their ideal models unless a per-magnet model view is requested.
- Quick magnet models and fitted (`schematic_fit`) views need a calibration that your binding declares (`magnetics.quick_calibrated`, `magnetics.fit_calibrated`); the example binding declares none, so those views are omitted.
- Synthetic geometry is for software demonstration, with no startup, tuning-range, phase-noise, reliability or PVT guarantee. Concept diagrams omit some detail; the circuit graph is authoritative.
- External tool adapters require compatible user installations. Sparse representative controls do not establish full-band coverage. The program does not perform physical layout, DRC/LVS signoff or extraction. Real EDA execution has not been validated for this public release.

## Not included in this repository

The following are not part of this repository:

- Real structure packs (the paper structures and their drawings, lookup rows, evidence and magnet recipes). Only the synthetic Class-B example pack ships, in `packs/schematic/class_b/`.
- Device bindings for a real PDK. `data/pdk_bindings/demo_a.json` is fictional; replace it with your own verified binding (see [docs/NEW_PDK.md](docs/NEW_PDK.md)).
- The layout chain: layout generator, layout packs, split hierarchy, layout-parasitic tools.
- Knowledge, evidence and lookup data from real designs.
- The optional external tools (Flux Studio, the magnetic fitting tool, Tank Scan Lab, Z11, an external circuit optimizer) and your Cadence and Spectre environment.

If you need one of these, or an example for your setup, please open a [GitHub issue](https://github.com/chloeyntu-byte/vco-design-studio/issues); the maintainer will reply there.

## RF-FIELDWORK

- Lab home (all tools, narrated films and progress): https://rf-fieldwork.com/?lang=en
- This tool's page (with a narrated film): https://rf-fieldwork.com/vco/?lang=en
- VCO Structure Lab (tune the structures in the browser): https://rf-fieldwork.com/vco-lab/?lang=en

Other open-source tools:

- [Flux Studio](https://github.com/chloeyntu-byte/flux-studio): parametric RF passives, EMX sweeps, multi-objective search and SNPFit
- [Tank Scan Lab](https://github.com/chloeyntu-byte/tank-scan-lab): LC tank scans (f0, Rp, gm, startup margin, loss shares), capacitor-array C/Q and resonance
- [Layout 3D Viewer](https://github.com/chloeyntu-byte/layout-3d-viewer): read IC layouts in 3D, locate pins and trace connections
- [VCO ISF Explorer](https://github.com/chloeyntu-byte/vco-isf-explorer): ISF, flicker-noise up-conversion and phase-noise contributions
- [Crescendo](https://github.com/chloeyntu-byte/crescendo): automatic device-size optimization inside Cadence Maestro

## License

MIT. See [LICENSE](LICENSE).
