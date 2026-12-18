# Passive structure selection and per-magnet models

Each magnetic cell of the current VCO structure (for example `L_TANK`, `L_TAIL`, `L_XFMR`) can use any structure
that the **Flux** structure library registers for its class. Flux (RF-FIELDWORK Flux Studio, v1.3.0 or later: it
ships `flux_api.py`) is an optional external tool: DS reads its catalog, registry and offline checks through that
interface and never bundles or requires it. Earlier Flux versions have no `flux_api.py` and are not found.
The graph fixes the class: ports P / N [/ CT] make an inductor, P1 P2 / S1 S2 [/ PCT SCT] make a transformer.

Code: `vco_studio/fluxlink.py` (discovery and library), `vco_studio/passive_select.py` (project field, checks,
records, CLI), `vco_studio/passive_model.py`, `passive_em.py`, `passive_metrics.py` (per-magnet models),
`vco_studio/ui_passive.py`, `ui_passive_model.py` (Studio dialog).

## Finding Flux

The first folder that holds `flux_api.py` is used. Folders are searched in this order:

1. `$VCO_FLUX_PATH` (an empty value disables Flux for the process),
2. site `tools.flux` (`config/site.json` or `$VCO_SITE`; a path string or `{"root": ...}`, relative = repository-relative),
3. `<DS root>/flux`,
4. `<DS root>/../flux`,
5. other sibling folders of the DS root that hold `flux_api.py` (names starting with `flux` first). When several
   match, the status says so; pin one with `tools.flux`.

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
  "L_TANK": {"class": "inductor", "structure": "octagonal_inductor", "mode": "footprint",
             "params": {"width": 10}, "legs": {"layout": "same_side", "leg_length": 20},
             "pgs": {"enabled": true, "width": 1.0}, "ring": {"enabled": false}}
}
```

- Only values the user set are stored; everything else is the stock magnet: the pack's `magnets.json` recipe of the
  structure, else the Flux class default.
- `params`: coil body and tap parameters. `legs`: a port-layout id of the Flux registry plus leg fields. `pgs` /
  `ring`: the registry's shared short names (`enabled`, `extent`, `width`, `shape`, ...).
- `mode`: `footprint` (default; Flux fits the coil to the old outer size), `mean_diameter` or `exact` (as given).
- Optional `layers.<role>` names the metals of the realized design for the pre-simulation and the EM hand-off.

**Identity.** The ideal L, k and losses come from the electrical graph, so `graph_hash`, `physical_identity` and
`binding_hash` do not change with the selection. The selection is recorded as `passive_selection`
(`vco.passive_selection.v1`, with its own digest) in `manifest.json` and in the native request and receipt. A project
without `magnetics`, or with stock entries only, generates and hashes exactly as before.

**Checks.** The dialog and `launch passive check` evaluate Flux's form rules (hidden fields keep their value; numbers
follow the parameter type; an empty string is null) and run Flux's offline `check()`. Wrong types, ranges or options
are refused when the value is stored (`--set`, `passive check`, generate: exit 2).

## Centre taps follow the topology

The structure's topology decides each magnet's centre taps (CT; PCT / SCT), not the user
(`passive_select.tap_policy`). A tap net that other devices use is on; a floating centre keeps the stock magnet's
switch. A selection that sets a tap switch against the topology is refused, and so is a structure that cannot give a
required tap. With `tap_capability()` in Flux, a structure that is not capable of the needed taps is refused, a
condition is shown when it is capable only away from its defaults, and an undetermined result is allowed with a
warning. The dialog shows the tap state read-only; tap geometry fields are editable only when the tap exists.

## GND pin (magnetic port revision 2)

A magnet cell has a `GND` pin only when its design has a patterned ground shield (PGS) or a GND ring; an absent
`pgs_enabled` / `ring_enabled` means on. In the packaged (flat) native schematic the magnet instance's `GND` goes to
`VSS`. In `schematic_ideal` the pin is open (ideal windings have no ground); in a per-magnet model view the model's
substrate / reference goes to the cell's `GND` when shielded, else to `gnd!`. The symbol gets the GND pin on a free
side, and the receipt records `magnet_ports {revision: 2, ground: {cell: GND}}`. The electrical graph, `graph_hash`
and `physical_identity` do not change; the packaged graph and the native CDL / OA of shielded magnet cells gain the
port.

## Studio

The header button **Passive structures…** opens a dialog with one tab per magnet: the class, the structures of that
class, the size mode and a parameter form generated from the catalog (groups coil body, legs, centre tap, PGS, GND
ring). Fields whose condition does not hold are disabled; Flux checks the values offline while you edit and reports
reason codes. **Reset** returns to the stock magnet, an outline sketch shows the geometry, **OK** / **Apply** write
`magnetics` into the project and mark the design changed, **Cancel** discards the edits. Changing the variant clears
the selection. The main window shows one read-only summary line (full text as tooltip).

## CLI

```bash
launch passive status                                       # Flux discovery, revision, catalog sha256
launch passive list [--class inductor|transformer] [--structure ID]
launch passive show class_b --variant nmos [--project P]    # magnets, class, stock, selection, allowed structures
launch passive check P                                      # offline Flux check of P's selection (exit 2 on an error)
launch project class_b --variant nmos --binding demo_a --output P \
    --set magnetics.L_TANK.structure=octagonal_inductor --set magnetics.L_TANK.pgs.enabled=false
launch project-edit P --output P2 --set magnetics.L_TANK=null          # back to the stock magnet
```

`--set` keys: `magnetics.<M>.structure | mode`, `magnetics.<M>.params | legs | pgs | ring.<name>`,
`magnetics.<M>=<structure | {...} | null>`, `magnetics=null`.

## Electrical model of each magnet (pre-simulation)

Without a layout, the DS pre-simulation (`circuit.scs`: HB, phase noise, code sweeps, flows) can replace the ideal
members of each magnet by a model of the selected geometry. Project field `simulation.passive_model`
(`vco.passive_model.v1`; `base` = the folder holding `passive-models/`):

| `kind` | model in `circuit.scs` | made by |
|---|---|---|
| `ideal` | the graph members (as before) | the electrical graph |
| `quick` | a subcircuit fitted by the optional magnetic model tool | `launch passive model quick` |
| `em` | `nport` of a single-magnet EM Touchstone (`interp=linear causality=fmax thermalnoise=yes`) | `launch passive import-snp` |
| `em_fit` | a segmented-leg subcircuit fitted to that Touchstone | `launch passive fit` |

The generator removes the magnet's members and places one instance on the same nets; the substrate and every
Touchstone port reference go to `VSS`. Every leg has one port at its end; the other contacts of a leg are tied
ideally, and there is no coupling between magnets. The result is a **pre-layout estimate, never a post-layout
result**; freeze and delivery reports say so.

**Realized design.** One geometry per magnet serves the quick model, the hand-off, the import check and the native
views: the selection, sized by Flux `switch_structure` (footprint / mean diameter) or taken as given (exact), with
the topology's tap switches and the leg length, then Flux `check()`. Its identity is a design digest (Flux's
`design_digest()` when available, else the DS implementation of the same rules).

**Legs** (one total length per main leg, from the coil edge to the leg end): `lead` (default; the magnet's own Flux
lead `leg_length`) or `estimate` (the user's values, else the pack recipe of the same structure, else a given
interface file, else 0 µm with a warning). Plan mode reads leg lengths from the external layout tool through `vco.interface.v1`. Studio uses an estimate with a warning when the interface or leg data is missing.

**Quick model.** Runs the optional magnetic model tool (`$VCO_FMP`, else site `tools.fmp`) or Flux `quick_model()`.
Shown at f0 and 2 f0: L / Q / k / SRF, deviation from the graph target and uncertainty. It is available only when the
project's binding declares `magnetics.quick_calibrated: true` (docs [NEW_PDK.md](NEW_PDK.md)); otherwise the status
is `unsupported_technology` and the EM path is the way. A model whose fit gate failed, that is out of its domain, or
that Flux reports as a proxy for another technology is used only after `--accept`, and never becomes a native view.

**EM.** `launch passive handoff` writes `passive-models/<M>/handoff-<d8>.json` (`ds.flux_handoff.v1`: realized
design, legs, expected ports, EM frequency hint, technology). `--open-flux` (the Studio button **Hand off to Flux for
EM…**) only opens the Flux GUI when you ask for it, with the package (Flux's `--design FILE` when it takes one, else
load it with Load JSON). Nothing after that is automatic: you run the EM in Flux, may change the geometry there, and
bring the result back with `import-snp` (**Import EM result…**). DS and Flux are two tools; the files between them
are listed in "File interface with Flux" below.

`launch passive import-snp` checks the Touchstone. Correctness checks refuse; alignment with the DS selection only
warns:

| check | rule | on failure |
|---|---|---|
| file | port count = suffix = data; SHA-256 equals the candidate / job record when given | refused |
| ports | port labels map to the cell's main ports and the taps the topology has on | refused |
| reference | structured fixed-ground-pin protocol (shield / ring grounds undriven) | refused |
| technology | candidate / job technology is the project PDK and they agree | refused |
| band | top frequency >= 2 f0 (refused below); coverage of [0.5 f_lo, 3 f_hi] and a low-frequency point | warnings |
| geometry | candidate digest = current realized digest -> `exact`; else `differs` (with the differing keys) or `unverified` | warning |
| passivity, status | sigma_max <= 1 + 1e-6, candidate status | warnings |

A geometry that is not `exact` can be enabled after the user confirms it: `--accept` (or later
`launch passive model em P --magnet M --accept`, or the dialog's confirmation). The record keeps `geometry_match`,
the differences and the acceptance; freeze and delivery reports carry them. `launch passive adopt` writes a Flux
candidate's geometry into `magnetics.<M>` (size mode exact), after which an EM imported from that candidate is
`exact`. Without candidate metadata the user declares the ports and the reference (`--ports P,N,CT --reference
stack_bottom`; geometry `unverified`, usable). `--reference-only` imports for reference only.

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
launch passive handoff P --magnet L_TANK [--legs ...] [--open-flux]
launch passive import-snp P RESULT.s3p --magnet L_TANK --flux-meta c00001-candidate.json [--accept] [--enable]
launch passive import-snp P RESULT.s3p --magnet L_TANK --ports P,N,CT --reference stack_bottom [--enable]
launch passive model em P --magnet L_TANK --accept
launch passive adopt P --magnet L_TANK --from c00001-candidate.json
launch passive fit P --magnet L_TANK [--accept] [--enable]
launch project-edit P --output P2 --set simulation.passive_model.magnets.L_TANK.kind=em
```

## File interface with Flux

DS and Flux each work on their own, and DS never drives Flux. The only process DS starts is the Flux GUI, when you
click **Hand off to Flux for EM…** (or give `--open-flux`); every later step is yours, or a higher-level tool's. What
crosses between the two tools is files:

| direction | file | command | constraints |
|---|---|---|---|
| DS -> Flux | hand-off package `ds.flux_handoff.v1` (`passive-models/<M>/handoff-<d8>.json`) | `launch passive handoff P --magnet M [--legs ...]`; Flux reads it with `--design FILE` or Load JSON | `design` = the realized geometry (library `DS_EM_<project>`, cell `<M>_<d8>`); `ds_handoff` = id, project, family / variant, magnet, class, selection and realized digests, legs, expected ports (roles, pins, fixed-ground-pin protocol), `em_hint` (frequencies, f0, band), technology (PDK id, Flux technology file and its SHA-256), revisions. Writing it needs the Flux structure library (the realized geometry is Flux's) |
| Flux -> DS | Touchstone `.sNp` + port declaration | `launch passive import-snp P FILE --magnet M (--flux-meta CANDIDATE \| --ports R1,R2,.. --reference stack_bottom)` | the correctness checks above refuse; with Flux metadata the ports map by label, never by position; without it you declare the role of each file column and the stack-bottom reference (`provenance: user_declared`, geometry `unverified`). Works without Flux |
| Flux -> DS | optional Flux metadata: the candidate JSON (`c<id>-candidate.json`, with `c<id>/job.json` beside it) | `import-snp --flux-meta` | read: the network record (Touchstone SHA-256, port definitions and order), technology, status, the design and its hand-off record (design digest, modified keys); from the job the Touchstone SHA-256, technology and process qualification. Geometry alignment with the DS selection is a **warning** only (`exact` / `differs` / `unverified`, confirmed with `--accept`); the metadata is never required |
| Flux -> DS | Flux candidate or design JSON | `launch passive adopt P --magnet M --from FILE` (**Adopt Flux geometry…**) | only on your request; writes `magnetics.<M>` (size mode exact, the values that differ from the stock design; taps stay the topology's; legs = the Flux lead). Needs the Flux structure library |
| DS reads Flux | the structure library (catalog, registry, checks, sketch, tap capability, quick model, digest) in a child interpreter | `vco_studio/fluxlink.py` | optional: without Flux the pack's default magnets stay and generation and simulation run as before; Flux provenance goes into records, never into a hash |

**Frozen**: the import of Flux metadata, the geometry alignment check, `adopt` and the candidate matching stay as they
are; they are kept as an interface and not extended.

**Without Flux** (`VCO_FLUX_PATH=` empty, no site `tools.flux`, no Flux next to DS) the path project -> generate ->
HB / PN pre-simulation -> `import-snp --ports ... --reference stack_bottom --enable` -> pre-simulation with the EM
model runs. The **Passive structures…** dialog then shows "Flux structure library not found" and no magnet tabs, so
the import is a command-line step; `handoff`, `adopt` and the quick model need the realized geometry from Flux and
stop with that message.

## Native export

`launch native export <generated> --library L --cell C --workspace W --output DIR [--execute]
[--magnet-views nport|fit|quick|both|all]` exports the packaged hierarchy ([SCHEMATIC.md](SCHEMATIC.md)). The
magnetic selection is recorded in the receipt. The external layout tool applies the switch request. Supply its
`vco.interface.v1` file to native export. Studio checks the delivered structures, shielding and selected parameters.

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
Set simulation.passive_nport to the frozen interface and Touchstone record to use that model in Spectre. Use
simulation.passive_model for the mutually exclusive per-magnet mode. See [Native export](NATIVE.md).
