# Automatic design: files in and out

The automatic design (`./autodesign`, the same commands also answer under `./launch`) does not start the layout,
extraction or passive tools. It reads and writes files; this page lists them for chaining the tools by hand. The table
is also in `./autodesign describe --json` (`consumes`, `produces` of each command). A name with a version is a
document schema, the others are file formats; `ds.generated` is a generated design directory. Design Studio's own
table is [Chaining the tools by hand](MANUAL_FLOW.md).

A usual round: write a spec, `launch flow-init` creates the task, `./autodesign run --task T` designs it step by step.
`./autodesign seed` or `ratio-design` give a `project.json` to open in Design Studio.

<!-- exchange:begin -->
| Input: from, file, argument | Command | Output: to, file, path |
|---|---|---|
| ds: vco.task.v2 `--task`, a task of launch flow-init; or --design<br>autodesign: vco.design.state.v1 `--design`, design directory of an autosize cell; or --task | `./autodesign run` | autodesign / user: vco.design.state.v1 `T/design/state.json`, the design state of the flow<br>user: vco.design.step.v1 `T/design/steps/NNN-<step>/step.json`<br>user: vco.autosize.v2 `T/design/work/autosize.json`, the cell record<br>signoff / user: vco.delivery.v1 `T/delivery/delivery.json`, full chain, with the delivery chain<br>ds / lrcopt / user: vco.lut.v1 `T/delivery/lut.json`, full chain, with the delivery chain<br>user / console: vco.tool.status.v1 `T/status.json (--design: D/status.json)` |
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
