# Tool inputs and outputs

See [Integrations](INTEGRATIONS.md) for configuration and [the interface contract](INTERFACE_V1.md) for file hand-offs to the external layout tool.
Use the run profile to preserve the generated design identity and chosen template between tools. Native export
uses the split interface, a DECAP receipt and optional Touchstone / segmented-fit inputs. Native netlist-post
uses a verified export receipt. Post-layout calibration reads the extracted deck and explicit code and frequency inputs.

## Tool contract

`./launch describe --json` describes the Studio for a caller (contract `vco.tool.contract.v1`, revision v1.5): every
command a caller can start with its usage, input and output files (`generate`, `to_layout`, `schematic_cdl`,
`schematic_packaged`, `native_export`, `native_netlist_post`, `native_workspace`, `postcal`, the `passive_*`
commands), the stages with their kind (`native_export` is `schematic`; `netlist_post` and `postcal` are `sim` and are
started by a console or a user only), the exit codes, and cheap probes of the optional tools in
`requires.optional_tools` (`flux`, `fmp`, `virtuoso`, `spectre`, `lrcopt`: `available`, path or reason, and the
commands that need the tool). A probe never starts a tool, and a failing probe is reported, not raised.

Exit codes of every command:

| Code | Meaning |
|---|---|
| 0 | done |
| 1 | failed, including a measurement that ran but failed and an incomplete post-layout calibration |
| 2 | invalid input or missing dependency |
| 3 | cancelled |
| 4 | solver timeout |
| 130 | interrupted from the keyboard |

`native export` and `postcal` keep `<output>/status.json` (`vco.tool.status.v1`) while they run: state, `pid`,
`pgid`, a heartbeat every 5 s, stages, progress, outputs and the error. Cancel a run by sending SIGTERM to its process
group or by creating `<output>/control/cancel`; the command stops its Spectre and Virtuoso children, rolls back
what the native build wrote, writes the state `cancelled` and exits with 3.

A caller that schedules the external commands itself passes its lock prefix with `--command-wrapper "PREFIX"`
(anywhere before a `--`) or the environment variable `VCO_COMMAND_WRAPPER`. It replaces the site `sim_lock_command`
for every Virtuoso and Spectre command of that process and its children; an empty prefix runs them without a
wrapper. Without either, the site `sim_lock_command` applies as before.
