# Chaining the tools by hand

The Studio does not run the layout generator, the extractor or the passive tool for you. Each tool writes files, and
you open them in the next one. This page lists what the Studio reads and writes; the other tools have the same table.

A usual round:

1. **Generate** writes the design directory. The layout generator reads it (with `packaged.json` in it).
2. `launch schematic cdl` writes the LVS source and the black-box rules for the same design.
3. The layout generator returns `interface.json`. `launch native export --hierarchy split --interface interface.json`
   writes `Active_TOP` and `Passive_TOP` into a library.
4. Flux solves Passive_TOP from the same `interface.json` and gives the Touchstone file for `--snp`.
5. The extractor reads `active-cells.json` and writes the `av_extracted` views of the active cells.
6. `launch native netlist-post` writes the post-layout netlist, `launch postcal` measures codes on it.

The table is also in `launch describe --json` (`consumes`, `produces` of each command). A name with a version is a
document schema, the others are file formats. `ds.generated` is a generated design directory.

<!-- exchange:begin -->
| Input: from, file, argument | Command and window entry | Output: to, file, path |
|---|---|---|
| ds: vco.run.profile.v1 `--profile`<br>ds / autodesign / user: vco.project.v2 `--project` | `launch gui`<br>Design hand-off > Open profile… | - |
| ds / autodesign / user: vco.project.v2 `--project` (required) | `launch generate`<br>Generate | layout-gen / lrcopt / autodesign / measure / ds / user: ds.generated `--out`<br>layout-gen / rc-annot: ds.packaged.v1 `--out/packaged.json`<br>rc-annot / user: spectre `--out/circuit.scs` |
| ds / autodesign / user: vco.project.v2 `--project` (required) | `launch project-edit` | ds: vco.project.v2 `--out` |
| ds: ds.generated `generated` (required) | `launch simulate`<br>Advanced tools (optional) > Measure HB and noise | autodesign / user: json `--output/result.json`, measured result |
| user: json `--spec` (required), spec, launch spec-fields | `launch flow-init` | autodesign / measure / ds: vco.task.v2 `--workspace/task.json` |
| ds: ds.generated `--design` (required)<br>layout-gen / flux: vco.interface.v1 `--interface` | `launch to-layout`<br>Design hand-off > Save layout profile… | lrcopt / layout-gen / ds: vco.run.profile.v1 `--profile-out`<br>layout-gen / rc-annot: ds.packaged.v1 `packaged.json beside the profile`<br>lrcopt / measure: ic.measure.plan.v1 `smoke-plan.json beside the profile`, design.smoke_plan<br>icx: ic.artifacts.v1 `artifacts.json beside the profile` |
| ds: ds.generated `family` (required)<br>layout-gen: vco.interface.v1 `--decap-from`, or its DECAP receipt | `launch schematic cdl`<br>Design hand-off > LVS source… | layout-gen / rc-annot: cdl `--out`<br>layout-gen: svrf `--out stem .lvsbox.svrf`<br>rc-annot: vco.layout.mos_models.v1 `--out stem .mos_models.json` |
| ds: ds.generated `family` (required)<br>layout-gen / flux: vco.interface.v1 `--interface` | `launch schematic packaged` | layout-gen / rc-annot: ds.packaged.v1 `--out` |
| ds: ds.generated `generated` (required)<br>layout-gen / flux: vco.interface.v1 `--interface`<br>flux: vco.interface.v1 `--flux-interface`<br>flux / user: touchstone `--snp`, Passive_TOP<br>fmp: fmp.segleg.model.v1 `--segmented-fit`<br>layout-gen: vco.interface.v1 `--decap-from`, or its DECAP receipt | `launch native export`<br>Generate | rc-annot / user: oa `--library/--cell`<br>rc-annot: ds.active_cells.v1 `--output/active-cells.json`, split export<br>ds: vco.native.v2 `--output/native-receipt.json`<br>icx: ic.artifacts.v1 `--output/artifacts.json` |
| ds: vco.native.v2 `receipt` (required)<br>layout-gen / flux: vco.interface.v1 `--interface` (required)<br>rc-annot: oa `cells named by the receipt` (required), av_extracted views<br>rc-annot: rcannot.extract_list.v1 `--extraction`<br>layout-gen / lrcopt: vco.layout.leg_over_active.v1 `--leg-caps` | `launch native netlist-post`<br>Design hand-off > Post-layout netlist… | rc-annot / ds / user: spectre `--output`<br>measure / user: vco.post_netlist.v1 `--output/post_netlist/post.json`<br>icx / lrcopt: ic.artifacts.v1 `--output/artifacts.json` |
| ds / rc-annot: spectre `--netlist` (required)<br>user: json `--frequency-guesses` (required)<br>ds / autodesign: vco.lut.v1 `--lut`<br>ds: vco.project.v2 `--project` | `launch postcal`<br>Design hand-off > Measure codes on a netlist… | user: json `--output/lut-delta.json`<br>user: vco.tool.status.v1 `--output/status.json` |
| ds: vco.native.v2 `export_dir` (required)<br>ds: ds.generated `--design`<br>ds / autodesign: vco.lut.v1 `--lut` | `launch mco-variables`<br>Design hand-off > MCO variables… | mco: ds.mco_variables.v1 `--output` |
| ds: vco.project.v2 `--project` (required) | `launch tb`<br>Advanced tools (optional) > Open VCO TB Generator | tb-gen: vco.tb-request.v1 `--output/handoff/tb-request.json` |
| ds: ds.generated `generated` (required) | `launch bank-ac`<br>Advanced tools (optional) > Measure bank admittance | ds: vco.tool-action.v1 `--output/caplab/action.json`<br>ds: vco.tool-result.v1 `--output/caplab/result.json`<br>tank-scan: caplab-workbook `--output/caplab/caplab-workbook.json` |
| ds: ds.generated `generated` (required) | `launch caplab-export`<br>Advanced tools (optional) > Export bank workbook | ds: vco.tool-action.v1 `--output/action.json`<br>ds: vco.tool-result.v1 `--output/result.json`<br>tank-scan: caplab-workbook `--output/caplab-workbook.json` |
| ds: ds.generated `generated` (required) | `launch z11`<br>Advanced tools (optional) > Analyze passive port | user: vco.tool-action.v1 `--output/action.json`, record |
| ds: ds.generated `generated` (required)<br>user: json `--variables` (required) | `launch optimize`<br>Advanced tools (optional) > Optimize current controls | user: vco.tool-action.v1 `--output/action.json`, record |
| ds / user: vco.project.v2 `--project` (required) | `launch isf`<br>Advanced tools (optional) > Open ISF Explorer | ds: vco.tool-action.v1 `--output/explorer/action.json`<br>ds: vco.tool-result.v1 `--output/explorer/result.json` |
| ds: vco.tool-action.v1 `action` (required) | `launch tool-run` | ds: vco.tool-result.v1 `result.json beside the action` |
| ds: vco.task.v2 `task` (required) | `launch deliver` | signoff / user: vco.delivery.v1 `--output/delivery.json`<br>lrcopt / measure / ds: vco.lut.v1 `--output/lut.json` |
| ds: vco.project.v2 `project` (required)<br>layout-gen: vco.interface.v1 `--interface` | `launch passive handoff`<br>Passive structures… > Hand off to Flux for EM… | flux: ds.flux_handoff.v1 `package folder in the run root` |
| ds: vco.project.v2 `project` (required)<br>flux / user: touchstone `snp` (required)<br>flux: flux.emx.candidate.v1 `--flux-meta`<br>layout-gen / flux: vco.interface.v1 `--interface` | `launch passive import-snp`<br>Passive structures… > Import EM result… | ds: vco.project.v2 `project (updated)` |
| ds: vco.project.v2 `project` (required)<br>flux: flux.emx.candidate.v1 `--from`, this or the design<br>flux: tfgen.design.v2 `--from`, this or the candidate | `launch passive adopt`<br>Passive structures… > Adopt Flux structure… | ds: vco.project.v2 `project (updated)` |
| ds: vco.project.v2 `project` (required) | `launch passive fit`<br>Passive structures… > Fit EM result | ds: vco.project.v2 `project (updated)` |
| user / ds: vco.pack.v2 `source` (required) | `launch pack install`<br>Structure packs > Install zip… | - |
| - | `launch pack export`<br>Structure packs > Export zip… | ds / user: vco.pack.v2 `--out` |
| - | `launch pdk ids` | user: ic.pdk_ids.v1 `--out` |
| - | `launch pdk profile` | user / lrcopt: json `--out`, native runtime profile |
| pdk / user: oa `--workspace`, Virtuoso workspace with the PDK library | `launch pdk onboard`<br>Library and PDK detection > Re-discover devices of the workspace (Virtuoso) | ds / user: vco.binding.v1 `--out` |

Files the Studio reads after it ran the other tool itself; nothing to pass by hand:

- `launch passive fit` runs `fmp segleg-fit` and reads `fmp.segleg.model.v1`
<!-- exchange:end -->
