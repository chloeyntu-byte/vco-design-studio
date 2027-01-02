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

- Browse LC VCO structures from installed **structure packs**: a paper-style topology drawing, a wired **circuit graph** of every cell of the packaged hierarchy (every net a drawn wire, a details panel with the PDK device and every parameter as the netlist writes it) and a device / net table. Packs are installed, verified, exported and removed with `launch pack ...` or the **Structure packs** dialog; this repository ships Class-B (NMOS, tail-biased and CMOS). Every other structure is a [separate pack to download](#structure-packs-where-to-get-them-and-how-to-install).
- Register PDKs by their **device binding**: supply levels come from the binding, identities do not depend on file paths, and `launch pdk check` reports what a binding still lacks for netlists, fabrication, native export or LVS source netlists. A new PDK is onboarded from a Virtuoso workspace with `launch pdk onboard`; its device parameters are **recognized** from the CDF (names, prompts, units), with fins and fingers kept apart for FinFET masters.
- Bind a project to a **work library** of your Virtuoso workspace: its technology attachment locks the matching registered PDK, native builds write the new cells into that library, and the Flux hand-off carries it (`launch worklib ...`).
- Choose the **magnetic structure** of every inductor and transformer cell in the **Passive structures…** dialog or with `launch passive ...` (needs Flux Studio v1.3.0 or later; without it the pack defaults stay, see Integrations). Centre taps follow the topology, and a magnet cell gets a GND pin only when it has a ground shield or ring.
- Pick a **pre-simulation model per magnet** — ideal, quick model, imported EM Touchstone or its segmented-leg fit — and carry it into the netlist and the native schematic views (`--magnet-views`). A geometry that differs from the design is a warning you can confirm.
- Generate Spectre circuit/testbench files and immutable manifests from one electrical graph, and export native OA build scripts that package each design into a reusable hierarchy with drawn symbols; the packaged netlist is checked to be identical to the electrical graph.
- Export the **Active / Passive split** (`--hierarchy split`, `--no-layout`): TOP with Active_TOP left and Passive_TOP right, per-magnet views on Passive_TOP, and file interfaces for an external layout tool, an optimizer and Flux ([contract](docs/INTERFACE_V1.md)).
- Open **VCO TB Generator** from Advanced tools: one click there writes the schematic, config and maestro of one TB cell in your work library; supply, bias, temperature and default codes are set there.
- Drive bounded design flows, evidence checks and qualification stages through the CLI, with nine agent workflow skills under `skills/`.

| Circuit graph with the details panel | Work library and PDK lock |
|---|---|
| ![Circuit graph](docs/screenshots/graph.png) | ![Work library](docs/screenshots/worklib.png) |
| **Structure packs** | **Passive structures** (shown with a stand-in structure library) |
| ![Structure packs dialog](docs/screenshots/packs.png) | ![Passive structures dialog](docs/screenshots/passive.png) |

## Requirements

Python **3.11+** and Tk **8.6** for the desktop UI, and NumPy. The application itself needs Python 3.11+ and Tk 8.6 (the vendored RF-FIELDWORK theme alone would also run on older versions; the application does not). No additional GUI framework is used. Linux is the tested platform.

Pack management, catalog browsing, graph inspection, passive-structure selection with the pack defaults, work-library selection from library files and example generation work without Cadence or Flux. The structure library and the Flux hand-off need Flux Studio v1.3.0 or later; passing the work library to Flux (`TFGEN_LIBRARY`) needs Flux Studio v1.3.1 or later. Native discovery/build and real simulation require your own compatible Cadence/Spectre installation, device libraries, models and license environment. Flux Studio, the magnetic fitting tool, Tank Scan Lab, Z11 and an external circuit optimizer are optional external tools configured in a site profile; none is bundled.

## Install / quick start

From a downloaded or cloned repository:

```sh
python3.11 -m pip install -r requirements.txt
export VCO_STUDIO_PYTHON="$(command -v python3.11)"
./launch pack list
./launch pdk list
./launch gui --runtime ../vco-runtime
```

Choose **Load example**, inspect the graph and click **Generate**. This writes a new design under the selected runtime directory; it does not run a simulator. The example binding has fictional device names, limits and supply levels; the circuit sizes are the defaults of the
Class-B pack (see below). Its placeholder include defines no working semiconductor models.

The same example from the CLI:

```sh
./launch project class_b --variant nmos --binding demo_a --output ../example-project.json
./launch generate --project ../example-project.json --out ../example-generated
./launch pack verify class_b
```

The bundled structure is Class-B with NMOS, tail-biased and CMOS variants; other structures are [separate packs](#structure-packs-where-to-get-them-and-how-to-install). The demo_a binding is fictional. The default sizes and the coil of Class-B are those of an example design of ours; they contain no
PDK files or models and are no measured result. Use your own measurements for comparisons.

Output directories must be new or empty. Keep runtime outputs outside the program directory.

## Structure packs: where to get them and how to install

This repository includes Class-B only. The other five structures are separate zips, one per structure, each with the
schematic pack and the recipes of the automatic design. They need VCO Design Studio **v1.4.0** or later. All links are
also on the [VCO Design Studio page](https://rf-fieldwork.com/vco/#packs).

| Structure | Variants | Download |
|---|---|---|
| **Hegazi: Tail second-harmonic filter** | `tail`, `top`, `voltage` | [ds-pack-hegazi-1.1.1.zip](https://pll-vco-hub.pages.dev/downloads/packs/ds/ds-pack-hegazi-1.1.1.zip) |
| **Murphy: Implicit common-mode resonance** | `nmos`, `cmos` | [ds-pack-murphy-1.1.1.zip](https://pll-vco-hub.pages.dev/downloads/packs/ds/ds-pack-murphy-1.1.1.zip) |
| **Lim: Inverse class-F, transformer coupled** | `inverse_f` | [ds-pack-lim-1.1.1.zip](https://pll-vco-hub.pages.dev/downloads/packs/ds/ds-pack-lim-1.1.1.zip) |
| **Guo: Wideband harmonic shaping** | `wideband` | [ds-pack-guo-1.1.1.zip](https://pll-vco-hub.pages.dev/downloads/packs/ds/ds-pack-guo-1.1.1.zip) |
| **Du: Dual core with automatic second-harmonic tracking** | `autotracking` | [ds-pack-du-1.1.1.zip](https://pll-vco-hub.pages.dev/downloads/packs/ds/ds-pack-du-1.1.1.zip) |

**How the download works.** The files are on the PLL / VCO knowledge site. Every post or reply in its
[forum](https://pll-vco-hub.pages.dev/forum/) earns one download credit, and each pack costs **two credits**, counted per pack. Requesting the same
file again within 30 minutes is not charged again. Credits belong to the browser: post and download with the same one. A
link opened without enough credits shows a page that explains this.

**Install in the window.** Click **Structure packs** in the header, then **Install zip…**, and choose the zip as
downloaded (do not unpack it). The structure button appears at once, no restart. Select the pack and click **Verify** to
check it.

**Install from the command line** (Hegazi as the example):

```sh
./launch pack install ds-pack-hegazi-1.1.1.zip
./launch pack verify hegazi                 # "status": "ok", self-tests included
./launch pack verify hegazi.autodesign
./launch project hegazi --variant tail --binding demo_a --output ../hegazi.json
./launch generate --project ../hegazi.json --out ../hegazi-generated
```

The packs hold data only, no Python code, so `--trust-code` is not needed. They go into `packs/` of the program folder. To
keep them when you replace that folder with a new version, install them in a folder of your own: set `VCO_PACKS_PATH` (or
`packs_dirs` in the site JSON) before you install and whenever you start the program:

```sh
mkdir -p ~/vco-packs
export VCO_PACKS_PATH=~/vco-packs
```

A new version of a pack does not replace the installed one: remove the old one first, the recipes before the structure:
`./launch pack remove hegazi.autodesign`, then `./launch pack remove hegazi`.

Check a download with `sha256sum`:

```
635af42802481865404351de94083503ef90eb04f2683aa8a7171f22820722f2  ds-pack-hegazi-1.1.1.zip
2947c7ae3658bfe30be5c2fb6ac40d8f745daa43918e48e8488f184c1f7b209e  ds-pack-murphy-1.1.1.zip
99885675ebcc1e85c1ec8aa436118e936d6f40f589fa107a93c6453c145f57b3  ds-pack-lim-1.1.1.zip
fe48e236b86c4c75a8b85806b2320b11dd6fe91e1e495eeeeeec7246aa8d8aca  ds-pack-guo-1.1.1.zip
55fad4001df50a622ab36fbb2bce0a7121867187798eaca0c8e5744b22107c7c  ds-pack-du-1.1.1.zip
```

The packs are under the MIT license. The circuits follow published papers; the packs contain no figures or text of the
papers. Citations are on the [web page](https://rf-fieldwork.com/vco/#packs), the pack format is in
[docs/PACKS.md](docs/PACKS.md).

## Working with Flux Studio and VCO TB Generator

Three tools, each installed on its own; they exchange files. This release pairs with Flux Studio v1.5.1 and VCO TB
Generator v1.10.0.

| Step | Tool | What happens |
|---|---|---|
| 1 | VCO Design Studio | Choose a structure, bind your PDK, **Generate**: netlist and native schematic, magnets still ideal. |
| 2 | [Flux Studio](https://github.com/chloeyntu-byte/flux-studio) | **Passive structures…** > **Hand off to Flux for EM…** passes each inductor or transformer on; size and solve it there. |
| 3 | VCO Design Studio | **Import EM result…** for one magnet, or **Use EM result…** for the whole Passive_TOP, then **Generate** again. |
| 4 | [VCO TB Generator](https://github.com/chloeyntu-byte/vco-testbench-generator) | **Advanced tools** > **Open VCO TB Generator** passes the design, its EM views and codes on; it writes schematic, config and maestro of the testbench. |

Flux has structure packs of its own: the public Flux includes the differential inductor, and a structure with a
transformer or an octagonal inductor needs the matching [Flux pack](https://rf-fieldwork.com/flux/#packs) for step 2.
Walk-through: [the tools together](https://rf-fieldwork.com/vco/#flow). File by file:
[docs/MANUAL_FLOW.md](docs/MANUAL_FLOW.md).

## Interface tour

The window has a header with the global actions (**Structure packs**, **Passive structures…**, **Open project**,
**Save project**), a row of structure-family buttons, a side panel and four pages. See [docs/UI.md](docs/UI.md).
Its texts are English, or Chinese with `"ui": {"language": "zh"}` in the site profile.

- **Side panel, Design**: topology variant, design frequency, tuning controls, tuning array units (the scaling
  parameter of each device with its real name and value), ideal passive configuration (L, Q) and the output
  target. **Generate** writes circuit files and builds native cells when a work library and Virtuoso are available.
- **Side panel, Device binding**: **Library and PDK detection** (work library, registered PDKs, device discovery) is
  folded behind one button with a one-line summary; the device rows (grouped by circuit module), model files and the
  **Device parameter mapping** table stay visible.
- **Topology** (first page; a newly chosen structure opens here): the variant drawn the way its paper draws it, labels
  = schematic instance paths. **Structure notes…** opens the mechanism, calibration, reference conditions and
  provenance as a formatted dialog.
- **Circuit graph**: one cell of the packaged hierarchy at a time (Hierarchy list, **Up**, double-click a module).
  Every net is a drawn wire; cards name the instance and its PDK device (or ideal primitive, or the Flux structure and
  model of a magnet). Click a device for the **Details** panel: path, PDK library/cell/view, terminal -> net and every
  parameter with its CDF and netlist names. The draft redraws as you edit; after Generate the generated design is shown.
- **Devices and nets**: the whole hierarchy as a table; double-click a row to open it in the circuit graph.
- **Advanced tools (optional)**: folded; nothing there is needed to generate the circuit (the testbench is written by
  Generate). **Open VCO TB Generator** hands the current design and selected work library to the
  [testbench editor](docs/TB_REQUEST.md), where you set the operating point and create all three native views.
  Results and receipts stay visible below.

| Devices and nets | Advanced tools (folded) | Structure notes |
|---|---|---|
| ![Devices and nets](docs/screenshots/devices.png) | ![Advanced tools](docs/screenshots/tools.png) | ![Structure notes](docs/screenshots/notes.png) |

## Using with Cadence

Write a binding for your PDK (start from `data/pdk_bindings/demo_a.json`, or run `launch pdk onboard --workspace /path/to/workspace` against a Virtuoso workspace) and put it in a directory listed in `binding_dirs` of your site JSON or in `$VCO_BINDINGS_PATH`. `launch pdk check <id>` lists the missing capabilities. See [adding a PDK](docs/NEW_PDK.md) and [binding configuration](docs/BINDINGS.md).

Set `VCO_STUDIO_NATIVE_PROFILE` (or `native_profile` in the site JSON) to a user JSON containing `virtuoso` and, if needed, `ocean`, `environment_script` and `runtime_root`; map each PDK to a workspace with `pdk_workspaces`. Set `VCO_SPECTRE` and optionally `VCO_CADENCE_ENV` for simulation. `VCO_SITE` selects the site JSON; `examples/site.example.json` documents its neutral shape. No machine profile or technology package is shipped.

Structure packs are [downloaded and installed](#structure-packs-where-to-get-them-and-how-to-install) one by one; the format and all commands are in [docs/PACKS.md](docs/PACKS.md). Flux Studio is found through `$VCO_FLUX_PATH` or `tools.flux`; see [passive structures](docs/PASSIVE.md).

## Work library and PDK lock

The Studio finds the workspace mapping by itself: a `cds.lib`, `cds.lib.<x>` or `cds_<x>.lib` in the folder holding
the Studio folder, in the Studio folder or in the current directory (only when none is found do you pick one). An
INCLUDEd mapping file that is missing or that you may not read (for example a colleague's) is skipped with a note;
only the library you choose has to be readable. Loading the mapping registers newly discovered PDKs in the
background. Choose a work library to recognize its PDK, load its models and lock the binding. On first use, the
Studio reads terminal and CDF mappings in Virtuoso when available. The file picker opens if no model file is found.
Since v1.5.0 the window does not start Virtuoso by itself while no work library is chosen: press **Read device values from the PDK**.

Devices are chosen **per circuit module**: gm core (nmos, pmos), main capacitor array (switch, capacitor, bias
resistor), aux capacitor array (the main array's devices unless you separate it) and the inductor / transformer, which
is always the ideal analogLib inductor (structures come from **Passive structures…**); ideal capacitors and resistors
are analogLib too. Each row lists every cell of the device library; a MOS row has a Vt list with the threshold-voltage
tiers that exist for that cell. The guess for a new PDK follows generic name rules: RF MOS for the gm core, the lvt
tier for the array switch, 3-terminal capacitors and resistors first, never a MOS master with more than four terminals.
A 3-terminal capacitor or resistor gets its substrate pin on the ground of its cell; a MOS with extra terminals is used
only after you confirm how they are wired. A binding with only global roles generates exactly what it did before.
Details: [docs/BINDINGS.md](docs/BINDINGS.md) "Devices by module".

Without a configured native runtime profile the Studio uses the `virtuoso` (and `ocean`) your shell finds on `PATH` or
under `$CDSHOME`; a profile is only needed for another Virtuoso or an environment script.

Pick an existing library as the project's **work library** (Device binding page, **Choose cds.lib…**, then the
library from the list). Use `launch worklib bind --cds-lib F --library L` to recognize and register its PDK from the
command line. Use `launch worklib set` to store the work library in a project JSON. PDK names match regardless of
case, and choosing a different binding after locking asks for confirmation.

The attachment is read from the library files immediately and checked by a read-only Virtuoso batch in the
background. The batch uses the site `sim_lock_command` when configured. **Generate** uses the selected work
library for native construction, protects existing cells with a confirmation, and reports why native construction
was skipped when necessary. `launch native export` without `--library` also uses the project's work library.
The Flux hand-off carries the workspace, `cds.lib` and library (`TFGEN_WORKSPACE`, `TFGEN_CDS_LIB`,
`TFGEN_LIBRARY`): Flux Studio v1.3.1 or later opens that library by itself; v1.3.0 works but does not load the library
automatically. `examples/make_work_library.py` writes a fictional example workspace (library `MY_VCO_LIB` attached to
`example_tech`, an alias of `demo_a`; see CLI for agents). Details: [docs/WORK_LIBRARY.md](docs/WORK_LIBRARY.md).

## Parameter recognition

When a binding is resolved from a workspace, every CDF parameter of a master (name, prompt, units, type, default and
the Spectre names) is scored against `data/pdk_param_aliases.json`, a table of generic parameter names per device kind:
MOS `l` / `w` / `nf` / `nfin` / `m`, MOM finger length and count, start and stop metal, MIM size, resistor `w` / `l` /
`segments`. The prompt's head noun decides ("fingers Width" is a width), a contradicting prompt or unit lowers the
score, and weak or prompt-only matches are never mapped silently: the **Device parameter mapping** table shows them
for confirmation. Double-click a row to fix a name; keep the edit in the binding or as a user override that is applied
whenever that PDK is loaded.

FinFET masters keep **fins per finger** (`nfin`) and **fingers** (`nf`) apart. A role states how the Studio's
per-finger width becomes fins (`"fin": {"parameter": "nfin", "w_per_fin": ...}`); the netlist and the native schematic
then write fins and fingers and no width. Bindings without that rule are unchanged. Details:
[docs/NEW_PDK.md](docs/NEW_PDK.md) "Parameter recognition".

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

Work library with the fictional example workspace (no Virtuoso: `--no-probe` reads the library files). The project is
locked to `demo_a`, and the native export without `--library` targets `MY_VCO_LIB`:

```sh
"$VCO_STUDIO_PYTHON" examples/make_work_library.py ../example-workspace
./launch worklib libs ../example-workspace
./launch worklib set ../example-project.json --cds-lib ../example-workspace --library MY_VCO_LIB --no-probe --output ../example-project-wl.json
./launch worklib show ../example-project-wl.json
./launch generate --project ../example-project-wl.json --out ../example-generated-wl
./launch native export ../example-generated-wl --cell MYVCO --output ../native-wl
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
./launch generate --project ../example-project.json --out ../example-generated-em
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

The automatic design has an entry of its own, `./autodesign` (`./autodesign describe --json`, its own version and [changelog](vco_studio/autodesign/CHANGELOG.md), [files in and out](docs/AUTODESIGN_FILES.md), `./autodesign ui`: its [window](docs/AUTODESIGN_UI.md)); `./launch <same command>` keeps working.

## Integrations

Flux Studio, the magnetic fitting tool, Tank Scan Lab, Cap Array Lab and an **external circuit optimizer** are optional external tools, supplied and configured by the user; none is bundled or required for offline browsing/generation. Set their compatible source roots under `tools.flux`, `tools.fmp`, `tools.caplab` and `tools.optimizer` in the site JSON selected by `VCO_SITE`.

- **Flux Studio v1.3.0 or later** (it ships `flux_api.py`, the interface the Studio calls) supplies the magnetic structure library and its offline checks for the passive-structure dialog, and the EM hand-off packages for the per-magnet models. With a work library the hand-off also passes the library (`TFGEN_LIBRARY`), which **Flux Studio v1.3.1 or later** loads by itself; v1.3.0 ignores it and you choose the library in Flux. Earlier Flux versions have no `flux_api.py` and are not found. Without Flux the Studio runs degraded: `launch passive status` reports Flux as not found, `launch passive show` and the dialog keep the structure pack's default magnets (no other structures can be chosen), `launch passive check` exits 1 and `launch passive handoff` exits 2 (Flux not found), and the ideal and imported EM (Touchstone) magnet models still work. The passive-structures screenshot above uses a stand-in structure library, not a Flux release.
- Cap Array Lab postprocesses measured two-port Y matrices and exports workbooks. Studio's `bank-ac` performs the solver-based AC measurement; a passive export alone is not measured data.
- The port impedance (`launch z11`) is a static estimate of the passive RLC/mutual-inductance network computed by the Studio itself, not of the full active oscillator or its phase noise. It also writes the network as a Z11 Studio file; `tools.z11` is only needed by the 2f network design (`launch cmr-design`).
- The external circuit optimizer requires compatible `circuit_optimizer` modules and an explicit evaluator with status, feasibility, violations and evidence. A search result is electrically qualified only by its evaluator measurements.
- Cap Array Lab, the optimizer and ISF Explorer run in processes of their own: a tool action is a file, `<output>/action.json`, and `launch tool-run <output>/action.json` runs the same action by hand and writes `result.json`.

Use `./launch site` to inspect configured tool roots. Missing tools make their optional functions unavailable; they do not affect the offline quick start.

## Split hierarchy, layout and hand-off

The native exporter builds Active_TOP and Passive_TOP under a common top. Use `--hierarchy split` for a
logical split or supply an external `vco.interface.v1` file to replay the physical partition and Passive model.
The layout tools are separate: [VCO Layout Generator](https://github.com/chloeyntu-byte/vco-layout-gen) v2.1.0, [rc-annot](https://github.com/chloeyntu-byte/rc-annot) v2.6.0 and
[Layout RCopt](https://github.com/chloeyntu-byte/layout-rcopt) v1.2.0 go with this release. The Studio writes file-based hand-offs for them and for Flux. To open
Layout RCopt from the hand-off page, put its folder into the site profile (`tools.lrcopt.root`,
[examples/site.example.json](examples/site.example.json)).
Since v1.5.0 `launch to-layout` only writes files: add `--launch` to open Layout RCopt as well. The hand-off asks for DRC and, for
a design with magnets, for the capacitance under the coil legs; `--no-drc` and `--no-leg-caps`, or the two checks of the page,
switch them off.
See the [interface contract](docs/INTERFACE_V1.md) and [chaining the tools by hand](docs/MANUAL_FLOW.md).

## Vendored libraries

`_vendor/vco_shared` is a verbatim copy of **vco-shared 0.3.14**: the `vco.interface.v1` hash rule and split naming
(`vcoif`), the cds.lib reader (`edautil.cdslib`), Touchstone passivity (`touchstone`), the pack rules (`packkit`) and
the desktop theme (`uikit`) shared with the layout tool, Flux and the other tools of the chain. DS imports it through `vco_studio/kernel/vendored.py`, which adds `_vendor` to
`sys.path` once and refuses any other copy. The golden vectors are not shipped; `tests/test_vendored.py` runs them
when `VCO_SHARED_GOLDEN` points at a vco-shared `golden/` folder (or a vco-shared checkout of the same version sits
next to this repository) and skips that check otherwise.

To update: in a vco-shared checkout at the new tag run
`python3 tools/vendor.py <DS>/_vendor/vco_shared --no-golden --force`, then
`python3 <DS>/_vendor/vco_shared/check_vendor.py <DS>/_vendor/vco_shared --expect-version <version> --golden golden`,
set `VCO_SHARED_VERSION` in `vco_studio/kernel/vendored.py` and run the tests. Never edit the copy itself.

## Validation scope

The example binding supports offline circuit generation and logical split. Device
models, calibrated magnetic models, qualified process rules and native tool profiles come from the
user environment. Physical replay, extraction and electrical signoff require those inputs and results.
