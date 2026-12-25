# Automatic design: files in and out

The automatic design (`./autodesign`, the same commands also answer under `./launch`) does not start the layout,
extraction or passive tools. It reads and writes files; this page lists them for chaining the tools by hand. The table
is also in `./autodesign describe --json` (`consumes`, `produces` of each command). A name with a version is a
document schema, the others are file formats; `ds.generated` is a generated design directory. Design Studio's own
table is [Chaining the tools by hand](MANUAL_FLOW.md).

The window `./autodesign ui` ([AUTODESIGN_UI.md](AUTODESIGN_UI.md)) shows the table with the paths of the open task.

A usual round: write a spec, `launch flow-init` creates the task, `./autodesign run --task T` designs it step by step.
`./autodesign seed` or `ratio-design` give a `project.json` to open in Design Studio.

<!-- exchange:begin -->
| Input: from, file, argument | Command | Output: to, file, path |
|---|---|---|
| ds: vco.task.v2 `--task`, a task of launch flow-init; or --design<br>autodesign: vco.design.state.v1 `--design`, design directory of an autosize cell; or --task | `./autodesign run` | autodesign / user: vco.design.state.v1 `T/design/state.json`, the design state of the flow<br>user: vco.design.step.v1 `T/design/steps/NNN-<step>/step.json`<br>user: vco.autosize.v2 `T/design/work/autosize.json`, the cell record<br>signoff / user: vco.delivery.v1 `T/delivery/delivery.json`, full chain, with the delivery chain<br>ds / lrcopt / user: vco.lut.v1 `T/delivery/lut.json`, full chain, with the delivery chain<br>user / console: vco.tool.status.v1 `T/status.json (--design: D/status.json)` |
| ds: vco.task.v2 `--task`, open this task<br>autodesign: vco.design.state.v1 `--task`, output directory of autosize | `./autodesign ui` | user: json `T/spec.json`, spec of a new task; launch flow-init reads it |
| ds: vco.task.v2 `--task` | `./autodesign step list` | - |
| ds: vco.task.v2 `--task` | `./autodesign step show` | - |
| ds: vco.task.v2 `--task` (required), or a design directory with a design state | `./autodesign step run` | autodesign / user: vco.design.state.v1 `T/design/state.json`, the design state of the flow<br>user: vco.design.step.v1 `T/design/steps/NNN-<step>/step.json`<br>user / console: vco.tool.status.v1 `T/status.json` |
| ds: vco.task.v2 `--task` (required) | `./autodesign step context` | - |
| ds: vco.task.v2 `--task` (required) | `./autodesign step record` | - |
| ds: vco.task.v2 `--task` (required) | `./autodesign step status` | - |
| ds: vco.task.v2 `--task` (required) | `./autodesign step mode` | - |
| ds: vco.task.v2 `--task` (required) | `./autodesign step prune` | - |
| ds: vco.task.v2 `--task` (required) | `./autodesign step init` | autodesign / user: vco.design.state.v1 `T/design/state.json`, the design state of the flow |
| ds: vco.task.v2 `--task` (required) | `./autodesign step tool` | user: vco.design.step.v1 `T/design/steps/NNN-<step>/step.json` |
| autodesign / user: json `--seed-from`, lookup table results.jsonl (default: shipped) | `./autodesign autosize` | user: vco.autosize.v2 `O/autosize.json`<br>autodesign / user: vco.design.state.v1 `O/design/state.json`, O/design: run --design<br>user: vco.design.step.v1 `O/design/steps/NNN-<step>/step.json`<br>user / console: vco.tool.status.v1 `O/status.json` |
| user: json `grid` (required), grid JSON | `./autodesign campaign` | autodesign / user: json `O/results.jsonl`, lookup table rows<br>user: vco.autosize.v2 `O/cells/<key>/autosize.json` |
| ds / user: ds.generated `generated` (required), each with sim/result.json | `./autodesign ratio-design` | ds / user: vco.project.v2 `O/project_ratio.json`<br>user: json `O/ratio_design.json` |
| user: json `--spec`, spec JSON (launch spec-fields)<br>ds: vco.task.v2 `--task` | `./autodesign select` | - |
| user: json `--spec`, spec JSON (launch spec-fields)<br>ds: vco.task.v2 `--task` | `./autodesign seed` | ds / user: vco.project.v2 `--output` |
| autodesign / user: json `--results`, results.jsonl (default: shipped) | `./autodesign table` | user: json `--output`, markdown or CSV with --format |
| user: json `--spec` (required), spec JSON (launch spec-fields) | `./autodesign plan` | user: json `--output` |
| ds: vco.task.v2 `--task` | `./autodesign kb cards` | - |
| ds: vco.task.v2 `--task` | `./autodesign kb search` | - |
| ds / user: json `result` (required), result.json of a measured design<br>user: json `--spec` (required), spec JSON (launch spec-fields) | `./autodesign diagnose-result` | - |
| autodesign / user: vco.evidence-point.v1 `--index`, default: site evidence_indexes<br>user: json `--bands` | `./autodesign evidence-query` | - |
| ds / user: json `result` (required), result.json of a measured design | `./autodesign evidence-point` | autodesign / user: vco.evidence-point.v1 `--output` |
<!-- exchange:end -->

The commands that only read and write their own task directory or print to stdout are not in the table.

## Measurements of the delivery steps, by hand

The delivery steps of `./autodesign run` (regress … verify) are `launch flow-*` commands of the task; run by hand they
measure as the table says. `--measure-entry NAMES` takes the names of the cell option `measure_entry`
(`launch run --set cell.measure_entry=...`): with `chain` the HB / PN measurements are points of the OSC_PN test of
the measure-layer entry on the candidate directory; without it (`none`) each state is one `launch simulate`. The default is every name.

| Step | Command | With `--measure-entry none` | Default (`chain` among the names) |
|---|---|---|---|
| regress | `launch flow-sweep T CAND --codes codes.json` | one HB + noise run per code (21 harmonics), each on its generated directory | the codes as points of one call, side by side; each Spectre process takes the sim lock itself, so the command is not wrapped in it |
| calibrate | `launch flow-calibrate T CAND --codes mains.json` | per main code: aux candidates one run each, the CM table by the CM test | the aux candidates as points (a bracket in one call); with `chain,cm` the CM table by the CM2F_AC and OSC_HB tests |
| converge | `launch flow-converge T CAND --results picked.json` | the picked states again with 32 harmonics, tstab 120 ns | the same states as points at the converge fidelity with 32 harmonics, tstab 120 ns |
| freeze | `launch flow-freeze T CAND --results adopted.json --convergence conv.json` | no solver: the audit of every result against its receipts and raw evidence | the same audit; a result of the entry is checked against the entry receipt, its run file, log and netlist |
| verify | `launch verify T --stage pvt` | the PVT grid, each point generated and measured | `--measure-entry pvt,gain,bias`: the grid points as condition points of the candidate |
| one state | `launch flow-measure T CAND` | one run at the candidate's controls; a wrong frequency guess is probed by a short transient | the OSC_PN point; the probe is the OSC_START test |

A state the solver leaves without a detected steady state (SPCRTRF-15311) is a failed point with `chain`. Every state
keeps its record `…/simulation-<time>/result.json`; with `chain` the solver files are below `CAND/measure/`.
The Maestro run of the delivery testbench is the VCO TB Generator in both cases.

A cell whose measurements go through the entries keeps their rows in `T/design/work/evidence/results.csv`
(ic.results.v1, with `results.manifest.json`); the files of the evidence pack beside it are formed from those rows.
