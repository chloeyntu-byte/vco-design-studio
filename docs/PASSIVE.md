# Passive structure selection and per-magnet models

Each magnetic cell of the current VCO structure (for example `L_TANK`, `L_TAIL`, `L_XFMR`) can use any structure
that the **Flux** structure library registers for its class. Flux (RF-FIELDWORK Flux Studio, v1.3.0 or later: it
ships `flux_api.py`) is an optional external tool: DS reads its catalog, registry and offline checks through that
interface and never bundles or requires it. Earlier Flux versions have no `flux_api.py` and are not found.
The graph fixes the class: ports P / N [/ CT] make an inductor, P1 P2 / S1 S2 [/ PCT SCT] make a transformer.

Code: `vco_studio/kernel/fluxlink.py` (discovery and library), `vco_studio/kernel/passive_select.py` (project field, checks,
records, CLI), `vco_studio/kernel/passive_model.py`, `passive_em.py`, `passive_metrics.py` (per-magnet models),
`vco_studio/studio/ui_passive.py`, `ui_passive_model.py` (Studio dialog).

## Finding Flux

The first folder that holds `flux_api.py` is used. Folders are searched in this order:

1. `$VCO_FLUX_PATH` (an empty value disables Flux for the process),
2. site `tools.flux` (`config/site.json` or `$VCO_SITE`; a path string or `{"root": ...}`, relative = repository-relative),
3. `<DS root>/flux`,
4. `<DS root>/../flux`,
5. other sibling folders of the DS root that hold `flux_api.py` (names starting with `flux` / `transformer` first; of
   versioned release folders such as `flux-studio-1.3.3` the newest version first, numerically). When several match,
   the status says so; pin one with `tools.flux`.

Flux is never imported into the Studio process: every call runs in a child interpreter (`-B -I`, scratch folder
`$VCO_FLUX_SCRATCH`, else a per-user temporary folder). The library is cached per folder and revision stamp. Optional
Flux entries (`version()`, `form_rules()`, `sketch()`, `tap_capability()`, `extent()`, `feasible_layouts()`,
`design_digest()`, `quick_model()`, parameter labels and help) are feature-detected; without them DS falls back to
the catalog conditions, `check()` and a symbol-shape outline.

**Without Flux** the Studio shows "Flux structure library not found", the pack's default magnets stay (no other
structure can be chosen), `launch passive check` exits 1 and `launch passive handoff` exits 2, and everything else (generation,
simulation, native export with ideal or imported EM magnet models) works as before. `launch passive status` prints every
candidate folder, the chosen one, the revision and the catalog SHA-256. Flux provenance (folder, revision, dirty flag,
catalog SHA-256) is written to records and never enters a hash.

## Project field `magnetics`

```json
"magnetics": {
  "L_TANK": {"class": "inductor", "structure": "octagonal_inductor",
             "legs": {"layout": "same_side"}, "pgs": {"enabled": true}, "ring": {"enabled": false}}
}
```

DS selects only what changes the magnet cell's symbol and pins; the geometry is Flux's job.

- `structure`: a Flux structure of the class the graph fixes.
- `legs.layout`: a port layout id of the Flux registry (leg direction and the side / order of the terminals).
- `pgs.enabled`, `pgs.connect_ring`, `ring.enabled`: the PGS shield and GND ring switches (they add or remove the
  cell's GND pin).
- Centre taps follow the topology (below) and are not selected.
- Only values the user set are stored; everything else is the stock magnet: the pack's `magnets.json` recipe of the
  structure, else the Flux class default.

Sizes (turns, widths, diameters, spacing, leg lengths, metals), size modes and footprint fitting are not part of DS.
Set them in Flux. A project from an earlier version that stores `mode`, `params`, `layers` or other leg / PGS / ring
fields still loads; those values are ignored and the Studio log names them in one line. `--set` refuses them.

**Identity.** The ideal L, k and losses come from the electrical graph, so `graph_hash`, `physical_identity` and
`binding_hash` do not change with the selection. The selection is recorded as `passive_selection`
(`vco.passive_selection.v1`, with its own digest) in `manifest.json` and in the native request and receipt. A project
without `magnetics`, or with stock entries only, generates and hashes exactly as before.

**Checks.** The dialog and `launch passive check` run Flux's offline `check()` on the structure at its default size
with the selected switches and port layout. A switch that is not true / false, an unknown port layout or a
structure of another class is refused when the value is stored (`--set`, `passive check`, generate: exit 2).

## Centre taps follow the topology

The structure's topology decides each magnet's centre taps (CT; PCT / SCT), not the user
(`passive_select.tap_policy`). A tap net that other devices use is on; a floating centre keeps the stock magnet's
switch. A selection that sets a tap switch against the topology is refused, and so is a structure that cannot give a
required tap. With `tap_capability()` in Flux, a structure that is not capable of the needed taps is refused, a
condition is shown when it is capable only away from its defaults, and an undetermined result is allowed with a
warning. The dialog shows the tap state read-only.

## GND pin (magnetic port revision 2)

A magnet cell has a `GND` pin only when its design has a patterned ground shield (PGS) or a GND ring; an absent
`pgs_enabled` / `ring_enabled` means on. In the packaged (flat) native schematic the magnet instance's `GND` goes to
`VSS`. In `schematic_ideal` the pin is open (ideal windings have no ground); in a per-magnet model view the model's
substrate / reference goes to the cell's `GND` when shielded, else to `gnd!`. The symbol gets the GND pin on a free
side, and the receipt records `magnet_ports {revision: 2, ground: {cell: GND}}`.

A native export without a layout follows the project's magnets the same way, in the flat and in the split hierarchy
(split: `GND` goes to Passive_TOP's `PGS_GND`, which exists only when a magnet has the pin): the entry in `magnetics`,
else the stock magnet, decides the switches and, for another structure than the stock one, the symbol shape. Untick
both the PGS and the GND ring in **Passive structures…** to get a magnet without the pin. The electrical content is
still the ideal winding.

The electrical graph, `graph_hash`
and `physical_identity` do not change; the packaged graph and the native CDL / OA of shielded magnet cells gain the
port.

## Studio

The header button **Passive structures…** opens a dialog with one tab per magnet: the class (fixed by the graph),
the structures of that class, the port layout of the legs (direction / terminal side, with the side and order of
each port), the PGS shield and GND ring switches, the centre taps the topology sets (read-only) and the cell's ports
with their roles (`P = L1`, `N = L2`, `CT = CTAP`; GND pin present or not). There are no size fields, no size mode
and no footprint fitting: sizes are set in Flux. Flux checks the selection offline while you edit and reports reason
codes. **Reset** returns to the stock magnet, an outline sketch shows the structure at its default size, **OK** /
**Apply** write `magnetics` into the project and mark the design changed, **Cancel** discards the edits. The dialog
never changes other project fields (the tail resistor array stays as it is). Changing the variant clears the
selection. The main window shows one read-only summary line (full text as tooltip).

## CLI

```bash
launch passive status                                       # Flux discovery, revision, catalog sha256
launch passive list [--class inductor|transformer] [--structure ID]
launch passive show class_b --variant nmos [--project P]    # magnets, class, stock, selection, allowed structures
launch passive check P                                      # offline Flux check of P's selection (exit 2 on an error)
launch project class_b --variant nmos --binding demo_a --output P \
    --set magnetics.L_TANK.structure=octagonal_inductor --set magnetics.L_TANK.pgs.enabled=false
launch project-edit --project P --out P2 --set magnetics.L_TANK=null          # back to the stock magnet
```

`--set` keys: `magnetics.<M>.structure`, `magnetics.<M>.legs.layout`, `magnetics.<M>.pgs.enabled | connect_ring`,
`magnetics.<M>.ring.enabled`, `magnetics.<M>=<structure | {...} | null>`, `magnetics=null`.

## Electrical model of each magnet (pre-simulation)

Without a layout, the DS pre-simulation (`circuit.scs`: HB, phase noise, code sweeps, flows) can replace the ideal
members of each magnet by a model of the selected geometry. Project field `simulation.passive_model`
(`vco.passive_model.v1`; `base` = the folder holding `passive-models/`):

| `kind` | model in `circuit.scs` | made by |
|---|---|---|
| `ideal` | the graph members (as before) | the electrical graph |
| `quick` | a subcircuit fitted by the optional magnetic model tool (recorded models; the dialog no longer runs it) | `launch passive model quick` |
| `em` | `nport` of a single-magnet EM Touchstone (`interp=linear causality=fmax thermalnoise=yes`) | `launch passive import-snp` |
| `em_fit` | a segmented-leg subcircuit fitted to that Touchstone | `launch passive fit` |

The generator removes the magnet's members and places one instance on the same nets; the substrate and every
Touchstone port reference go to `VSS`. Every leg has one port at its end; the other contacts of a leg are tied
ideally, and there is no coupling between magnets. The result is a **pre-layout estimate, never a post-layout
result**; freeze and delivery reports say so.

**Realized design.** The geometry DS knows for a magnet is the structure at its stock / Flux default size, with the
selected port layout and PGS / ring switches and the topology's taps, checked by Flux `check()`. DS does not size it
(no footprint or mean-diameter fitting); it serves the optional quick model and the native views. The real geometry
is the one you set in Flux.

**Quick model.** Runs the optional magnetic model tool (`$VCO_FMP`, else site `tools.fmp`) or Flux `quick_model()`
on that default geometry (`launch passive model quick`); the Passive structures dialog does not run it, because the
size that matters is set in Flux. Shown at f0 and 2 f0: L / Q / k / SRF, deviation from the graph target and
uncertainty. It is available only when the project's binding declares `magnetics.quick_calibrated: true`
(docs [NEW_PDK.md](NEW_PDK.md)); otherwise the status is `unsupported_technology` and the EM path is the way.

**fmp features.** DS learns what the fmp in use can do from its CLI only: `fmp info --json` returns `capabilities`,
a list of subcommands and subcommand options (`"quick-model"`, `"views:--snp-ports"`; a `{name: bool}` map is read
too). DS uses `quick-model`, `segleg-fit`, `segleg-fit:--flux-candidate`, `views:--snp-ports`, `views:--open-pin`,
`segleg-cell:--open-pin`, `quick-cell` and `views:--nport-read`; a missing one turns the matching feature off (the DS
writers are the fallback). An fmp without `info` is probed through its `--help` texts, with a warning (`launch
passive status` field `fmp.warnings`, native receipt `warnings`). DS never reads fmp's source files.

**EM.** `launch passive handoff` writes `passive-models/<M>/handoff-<d8>.json` (`ds.flux_handoff.v1`, no geometry:
structure, PGS / GND ring and tap switches, port layout and port sides, expected ports and roles, work library, EM
frequency hint, technology id). `--open-flux` (the Studio button **Hand off to Flux for EM…**) only opens the Flux
GUI when you ask for it, with the package (Flux's `--design FILE` with an absolute path when it takes one, else load
it with Load JSON). Flux starts with its `launch.sh` (it chooses its own Python), else `app.py` with `$VCO_FLUX_PYTHON`
or the Studio's interpreter. Its output goes to a launch log in the Flux scratch folder; when Flux exits with an error
in its first 30 s (the window never appeared) the Studio shows **Flux did not open** with the command, the exit code,
the tail of its output and of Flux's own launch log, and logs the same (ERROR). `launch passive handoff --open-flux`
waits 8 s and exits 1 with the same text in `open_flux.state.message`.
Flux applies the structure, switches, leg side and work library to its own defaults or your sizes. Nothing after
that is automatic: you size and run the EM in Flux and bring the result back with `import-snp`
(**Import EM result…**). DS and Flux are two tools; the files between them
are listed in "File interface with Flux" below.

`launch passive import-snp` checks the Touchstone. Correctness checks refuse; alignment with the DS selection only
warns:

| check | rule | on failure |
|---|---|---|
| file | port count = suffix = data; SHA-256 equals the candidate / job record when given | refused |
| ports | port labels map to the cell's main ports and the taps the topology has on | refused |
| reference | fixed-ground-pin protocol: reference at the stack bottom, GND_PGS / GND_RING held at 0 V and not S-parameter ports | refused |
| technology | candidate / job technology is the project PDK and they agree | refused |
| band | top frequency >= 2 f0 (refused below); coverage of [0.5 f_lo, 3 f_hi] and a low-frequency point | warnings |
| geometry | EM structure and its PGS / ring / tap switches = the DS selection -> `exact`; else `differs` (with the differences) or `unverified`; sizes are Flux's and never differ | warning |
| passivity, status | sigma_max <= 1 + 1e-6, candidate status | warnings |

An EM that is not `exact` can be enabled after the user confirms it: `--accept` (or later
`launch passive model em P --magnet M --accept`, or the dialog's confirmation). The record keeps `geometry_match`,
the differences and the acceptance; freeze and delivery reports carry them. `launch passive adopt` (**Adopt Flux
structure…**) writes a Flux candidate's structure, PGS / ring switches and port layout into `magnetics.<M>`, after
which an EM imported from that candidate is `exact`. `--reference-only` imports for reference only.

**Without candidate metadata** DS reads the port names of the Touchstone file and shows the file's port order:
comment lines (`! Port 1 = P`, `! Port names: P N CT`), an EMX command line written into the file with
`--include-command-line`, an EMX command line in a script or log beside the file that names it, or the column header
of an EMX log beside it whose EMX command line names this file. A log that cannot be tied to the file (another run's
`emx.log`) is ignored: then the user declares the order. EMX writes the solved ports sorted by port name: `--port=P=L1 --port=N=L2 --port=CT=CTAP`
gives the columns CT, N, P. A port maps to a role by its layout label (`L1` -> P, `L2` -> N, `CTAP` -> CT) or by its
own name. When the file gives the roles, `--ports` may be left out; a `--ports` that contradicts the file is
refused, and a file that names nothing needs `--ports` (the dialog proposes nothing then, no P, N, CT default). The
reference is declared with `--reference stack_bottom` (geometry `unverified`, usable, `provenance: user_declared`).

**Shield and ring grounds (one protocol).** GND_PGS and GND_RING are ground pins, never S-parameter ports: in the EM
run they are held at 0 V against the stack-bottom reference (defined as EMX ports and left out of the solve, as Flux
does with `--port=P003=GND_PGS` without `--include=P003`). A manual run with the cell's labels:
`emx ... --cadence-pins=1 --include-command-line -p P=L1 -p N=L2 -p CT=CTAP -p G1=GND_PGS -p G2=GND_RING -i P -i N
-i CT` (columns CT, N, P). When the file's command line shows a run that leaves the ground pin of a switched-on PGS
or ring undefined (floating), the result is a protocol mismatch: it is imported for reference only and cannot be
enabled or accepted until EMX is rerun with the pin grounded.

Model files are copied content-addressed under `passive-models/<M>/`, so another project or a recomputation never
overwrites a recorded file. `launch passive fit` fits the imported Touchstone in f0 ± 50 % (gate L <= 2 %, Q <= 10 %);
above the gate it needs `--accept`.

**Identity and staleness.** `graph_hash` and `binding_hash` never change. A non-ideal magnet adds
`passive_model_sha256` to the conditions of `physical_identity`, and `circuit.scs` changes. With every magnet ideal,
`circuit.scs`, `tb.scs` and every hash are byte-identical to a project without the field. A selection or legs
changed after a model was recorded is a **warning** (stale), not a refusal; a model file changed after generation is
refused by the run checks.

```bash
launch passive model status P
launch passive model quick P [--magnet L_TANK] [--legs lead | estimate:130 | estimate:P=..,N=..] [--accept] [--no-enable]
launch passive handoff P --magnet L_TANK [--open-flux]
launch passive import-snp P RESULT.s3p --magnet L_TANK --flux-meta c00001-candidate.json [--accept] [--enable]
launch passive import-snp P RESULT.s3p --magnet L_TANK [--ports CT,N,P] --reference stack_bottom [--enable]
launch passive model em P --magnet L_TANK --accept
launch passive adopt P --magnet L_TANK --from c00001-candidate.json
launch passive fit P --magnet L_TANK [--accept] [--enable]
launch project-edit --project P --out P2 --set simulation.passive_model.magnets.L_TANK.kind=em
```

## File interface with Flux

DS and Flux each work on their own, and DS never drives Flux. The only process DS starts is the Flux GUI, when you
click **Hand off to Flux for EM…** (or give `--open-flux`); every later step is yours, or a higher-level tool's. What
crosses between the two tools is files:

| direction | file | command | constraints |
|---|---|---|---|
| DS -> Flux | hand-off package `ds.flux_handoff.v1` (`passive-models/<M>/handoff-<d8>.json`) | `launch passive handoff P --magnet M`; Flux reads it with `--design FILE` or Load JSON | no geometry. `design` = `model` (the structure), `parameters` with only the switch values (PGS / GND ring, centre taps, the port layout's leg values), `library` (the work library, else `DS_EM_<project>`) and `cell` `<M>_<d8>`; `ds_handoff` = id, project, family / variant, magnet, class, `geometry: none`, structure, `pgs` / `ring` flags, `taps`, `legs` (port layout id and port sides), selection digest, expected ports (roles, pins, fixed-ground-pin protocol), `em_hint` (frequencies, f0, band), technology id, work library, revisions. Writing it needs the Flux structure library (switch names and port layouts are Flux's) |
| Flux -> DS | Touchstone `.sNp` + port declaration | `launch passive import-snp P FILE --magnet M (--flux-meta CANDIDATE \| [--ports R1,R2,..] --reference stack_bottom)` | the correctness checks above refuse; with Flux metadata the ports map by label, never by position; without it DS reads the file's port names when it has them and you declare the stack-bottom reference (`provenance: user_declared`, geometry `unverified`). Works without Flux |
| Flux -> DS | optional Flux metadata: the candidate JSON (`c<id>-candidate.json`, with `c<id>/job.json` beside it) | `import-snp --flux-meta` | read: the network record (Touchstone SHA-256, port definitions and order), technology, status, the design (structure and switches); from the job the Touchstone SHA-256, technology and process qualification. Structure alignment with the DS selection is a **warning** only (`exact` / `differs` / `unverified`, confirmed with `--accept`); the metadata is never required |
| Flux -> DS | Flux candidate or design JSON | `launch passive adopt P --magnet M --from FILE` (**Adopt Flux structure…**) | only on your request; writes `magnetics.<M>` (structure, PGS / ring switches, port layout; taps stay the topology's; the sizes stay in Flux). Needs the Flux structure library |
| DS reads Flux | the structure library (catalog, registry, checks, sketch, tap capability, quick model) in a child interpreter | `vco_studio/kernel/fluxlink.py` | optional: without Flux the pack's default magnets stay and generation and simulation run as before; Flux provenance goes into records, never into a hash |

The import of Flux metadata, the structure alignment check, `adopt` and the candidate matching are kept as an
interface and not extended.

**Without Flux** (`VCO_FLUX_PATH=` empty, no site `tools.flux`, no Flux next to DS) the path project -> generate ->
HB / PN pre-simulation -> `import-snp --ports ... --reference stack_bottom --enable` -> pre-simulation with the EM
model runs. The **Passive structures…** dialog then shows "Flux structure library not found" and no magnet tabs, so
the import is a command-line step; `handoff`, `adopt` and the quick model need the Flux structure library and stop
with that message.

## Native export

`launch native export <generated> --library L --cell C --workspace W --output DIR [--execute]
[--magnet-views nport|fit|quick|both|all]` exports the packaged hierarchy ([SCHEMATIC.md](SCHEMATIC.md)). The
magnetic selection is recorded in the receipt. The external layout tool applies the switch request. Supply its
`vco.interface.v1` file to native export. Studio compares the delivered structures, shielding and selected
parameters with the selection; a difference is a warning (`passive_selection.applied: mismatch`, docs/NATIVE.md
"Cross-tool checks are warnings").

`--magnet-views` adds per-magnet views from `simulation.passive_model` (both = nport + fit, all = the three):
`schematic_nport` for a magnet with a usable EM, `schematic_fit` for a usable fit, `schematic_quick` for a quick model
of status `ok`. Each kind gets its own config (`config_magnet_nport`, `config_magnet_fit`, `config_magnet_quick`)
binding only the magnet cells to that view; every other cell stays `schematic_ideal`. Each config is netlisted and the
magnet view is compared with the DS model in one Spectre SP run at f0 / 2 f0 (receipt `magnet_verification`). The fit
and quick views need the optional magnetic model tool. On a PDK whose binding does not declare
`magnetics.fit_calibrated: true`, the receipt records `schematic_fit: skipped` with the reason.


## Whole Passive_TOP model

Use a split interface and a leg-end Touchstone file with native export. The pre-simulation freezes the reduced model
with its port order and content digest, leaves designated open ports unloaded and preserves the Active connections.
See [Native export](NATIVE.md).

In the window: **Passive structures…** > **Whole Passive_TOP** > **Use EM result…**, choose the interface JSON that Flux wrote on
its Passive_TOP page (it names the `.sNp`; otherwise the file is asked for). The result is checked against the design, the target
cell becomes the cell of the interface, and **Generate** writes the native views with the model (`config_nport`). **Open VCO TB
Generator** hands that view over: it is preset under **DUT views** there. It replaces the per-magnet models; **Clear** goes back to them.

To simulate the schematic with it from the command line, before there is an extracted layout:

```bash
./launch project-edit --project PROJECT.json --passive-nport INTERFACE.json --out PROJECT-nport.json
./launch generate --project PROJECT-nport.json --out DESIGN
./measure run --plan PLAN.json --design DESIGN --out RUN --parallel 3
```

- `INTERFACE.json` is the interface of the layout the EM run was made for; it must belong to the same circuit. The Touchstone
  file is the one it records in `passive.em.touchstone`; name another as the second value of `--passive-nport`. Give the
  complete file with every port, not a reduced one: the generator opens the unloaded ports itself and writes the reduced
  model beside the source, so that folder must be writable.
- The project key is `simulation.passive_nport`. It excludes the per-magnet `simulation.passive_model`, which the command removes.
- The plan ([Measurements](MEASURE.md)) lists the codes. This one gives the frequency at the lowest, middle and highest code;
  views stay `schematic`, because the active part is the schematic:

```json
{"schema": "ic.measure.plan.v1", "id": "tuning", "code_table": null,
 "conditions": {"TT": {"process": "tt", "temp_c": 27, "vdd_rel": 0}},
 "groups": [{"id": "tr", "test": "OSC_HB", "fidelity": "design", "states": ["min", "mid", "max"],
             "conditions": ["TT"], "views": ["schematic"]}]}
```

- `RUN/results.csv` has `f0` of each code. `measure run` takes the site's simulation slot itself: do not wrap it in a lock.
- Expect a higher frequency than with the ideal magnets: a bank whose contacts sit between the coil and the gm pair sees less
  inductance than the gm pair does.

Structures whose magnets only connect to each other on a net (Guo: `HEAD`) keep that connection inside Passive_TOP. It has no pin,
so the EM model has to contain the metal.
