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
| ds: vco.task.v2 `--task`, a task of launch flow-init; or --design<br>measure: ic.layout_context.v1 `--layout-context`, what a layout of the structure adds; default: a general estimate<br>autodesign: vco.design.state.v1 `--design`, design directory of an autosize cell; or --task | `./autodesign run` | autodesign / user: vco.design.state.v1 `T/design/state.json`, the design state of the flow<br>user: vco.design.step.v1 `T/design/steps/NNN-<step>/step.json`<br>user: vco.autosize.v2 `T/design/work/autosize.json`, the cell record<br>signoff / user: vco.delivery.v1 `T/delivery/delivery.json`, full chain, with the delivery chain<br>ds / measure / lrcopt / user: vco.lut.v1 `T/delivery/lut.json`, full chain, with the delivery chain<br>signoff / user: ic.results.v1 `T/accept/results.csv`, what the delivery chain measured on the frozen design<br>measure: ic.measure.plan.v1 `T/accept/plan.json`, with T/accept/bias.json<br>signoff: ic.checks.v1 `T/accept/checks.json`<br>icx / user: ic.artifacts.v1 `T/artifacts.json`, the finished artifacts, written last<br>user / console: vco.tool.status.v1 `T/status.json (--design: D/status.json)` |
| ds: vco.task.v2 `--task`, open this task; also by one of its files, for example freeze.json<br>autodesign: vco.design.state.v1 `--task`, output directory of autosize | `./autodesign ui` | user: json `T/spec.json`, spec of a new task; launch flow-init reads it |
| ds: vco.task.v2 `--task` | `./autodesign step list` | - |
| ds: vco.task.v2 `--task` | `./autodesign step show` | - |
| ds: vco.task.v2 `--task` (required), or a design directory with a design state | `./autodesign step run` | autodesign / user: vco.design.state.v1 `T/design/state.json`, the design state of the flow<br>user: vco.design.step.v1 `T/design/steps/NNN-<step>/step.json`<br>icx / user: ic.artifacts.v1 `T/artifacts.json`, the finished artifacts, written last<br>user / console: vco.tool.status.v1 `T/status.json` |
| ds: vco.task.v2 `--task` (required) | `./autodesign step context` | - |
| ds: vco.task.v2 `--task` (required) | `./autodesign step record` | - |
| ds: vco.task.v2 `--task` (required) | `./autodesign step status` | - |
| ds: vco.task.v2 `--task` (required) | `./autodesign step artifacts` | signoff / user: ic.results.v1 `T/accept/results.csv`, what the delivery chain measured on the frozen design<br>measure: ic.measure.plan.v1 `T/accept/plan.json`, with T/accept/bias.json<br>signoff: ic.checks.v1 `T/accept/checks.json`<br>icx / user: ic.artifacts.v1 `T/artifacts.json`, the finished artifacts, written last |
| ds: vco.task.v2 `--task` (required)<br>user: ic.results.v1 `--post`, of ./measure run --post<br>measure: ic.layout_context.v1 `--layout-context`, what a layout of the structure adds; default: a general estimate | `./autodesign step layout` | - |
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

## Acceptance files

The deliver step of a frozen task writes `T/accept/` from the records of the chain (`vco_studio/delivery/accept.py`; nothing is
simulated for it):

| File | Content |
|---|---|
| `results.csv`, `results.manifest.json` | `ic.results.v1`: every code at 21 harmonics (`corner` TT), the convergence checks (`fidelity` converge), the PVT grid under the names of its conditions (H1, H2, H3, else for example `TT_25C_+0pct`), the loop gain `startup_gain` and the start-up transient at H1. Only the frozen design, one row per key; a point without a detected steady state is `failed` |
| `bias.json` | the bias of every state and condition the chain measured |
| `plan.json` | the standard measurement plan; it names `bias.json`, so `./measure run --plan T/accept/plan.json --design GEN --post POST --out O` measures the post-layout netlist only |
| `checks.json` | `ic.checks.v1`: the acceptance rule as limits, before and after layout (`views`); an acceptance tool compares the table with them |
| `spec.json` | the spec of the task |

`T/artifacts.json` lists the finished artifacts with their hashes: `spec`, `design_dir`, `freeze`, `lut` (facts `f_min_hz`,
`f0_hz`, `f_max_hz`), `plan`, `checks`, `results` (facts `role` `accept`; the table of the design stage has `design`) and
`delivery`. It is written last by every run, also a failed or cancelled one; `result` is the conclusion of the design (`pass`,
`constraint_fail`, `infeasible`, `failed`), `state` whether the run ended. `./autodesign step artifacts --task T
[--measure-missing]` forms both again for a task delivered earlier; it also works on a copy of a task, where `run` refuses.

The same `./autodesign run --task T … --until STEP` goes on after a failure and returns at once when STEP has run. A failure the
command may pass the next time has `last_failure.kind` `retryable` in `T/status.json`.

## Measurements of the delivery steps, by hand

The delivery steps of `./autodesign run` (regress … verify) are `launch flow-*` commands of the task. Their HB / PN
measurements are points of the OSC_PN test (VCO TB Generator) on the candidate directory; each Spectre process takes the
sim lock itself, so the commands are not wrapped in it.

| Step | Command | What it measures |
|---|---|---|
| regress | `launch flow-sweep T CAND --codes codes.json` | the codes as points of one call, side by side, 21 harmonics |
| calibrate | `launch flow-calibrate T CAND --codes mains.json` | per main code: the aux candidates as points (a bracket in one call), the CM table by the CM2F_AC and OSC_HB tests |
| converge | `launch flow-converge T CAND --results picked.json` | the picked states again with 32 harmonics, tstab 120 ns |
| freeze | `launch flow-freeze T CAND --results adopted.json --convergence conv.json` | no solver: the audit of every result against its receipts, run file, log and netlist |
| verify | `launch verify T --stage pvt` | the PVT grid: the conditions as points of the candidate, the H1 loop gain by the tank scan, the start-up transient at H1 by OSC_START, the bias replica by BIAS_DC |
| one state | `launch flow-measure T CAND` | the candidate's controls; a wrong frequency guess is probed by the OSC_START test |

A state the solver leaves without a detected steady state (SPCRTRF-15311) is a failed point. Every state keeps its record
`…/simulation-<time>/result.json`; the solver files are below `CAND/measure/`.
The Maestro run of the delivery testbench is the VCO TB Generator too.

A cell keeps the rows of its measurements in `T/design/work/evidence/results.csv`
(ic.results.v1, with `results.manifest.json`); the files of the evidence pack beside it are formed from those rows.
