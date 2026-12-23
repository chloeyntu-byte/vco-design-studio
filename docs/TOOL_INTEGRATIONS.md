# Tool inputs and outputs

See [Integrations](INTEGRATIONS.md) for configuration and [the interface contract](INTERFACE_V1.md) for file hand-offs to the external layout tool.
Use the run profile to preserve the generated design identity and chosen template between tools. Native export
uses the split interface, a DECAP receipt and optional Touchstone / segmented-fit inputs. Native netlist-post
uses a verified export receipt. Post-layout calibration reads the extracted deck and explicit code and frequency inputs.

## Tool contract

`./launch describe --json` describes the Studio for a caller (contract `vco.tool.contract.v1.5`; `contract_revision` v1.5; `commit` and `dirty` of the installation): every
command a caller can start with its usage, input and output files, the lock resources it uses (`resources`:
`spectre`, `virtuoso`, or none; `external_eda` true when it runs an external EDA tool (`eda`: the same value under its former name); `wrapped_by` `tool` when it puts the
command wrapper in front of each external process, `caller` when the caller must run the command under its lock) (`generate`, `to_layout`, `schematic_cdl`,
`schematic_packaged`, `native_export`, `native_netlist_post`, `native_workspace`, `postcal`, the `passive_*`
commands, and the commands that run Spectre or Virtuoso: `simulate`, `bank_ac`, `representative`, `optimize`, the
`flow_*` measurements, `autosize`, `campaign`, `loopgain`, `cm_test`, `tank_scan`, `verify`, `pdk_onboard`,
`worklib_set`, `tb`), the stages with their kind (`native_export` is `schematic`; `netlist_post` and `postcal` are `sim` and are
started by a console or a user only), the exit codes, and cheap probes of the optional tools in
`requires.optional_tools` (`flux`, `fmp`, `virtuoso`, `spectre`, `lrcopt`: `available`, path or reason, and the
commands that need the tool). A probe never starts a tool, and a failing probe is reported, not raised.

Exit codes of every command:

| Code | Meaning |
|---|---|
| 0 | done |
| 1 | failed, including a measurement that ran but failed, a solver timeout and an incomplete post-layout calibration |
| 2 | invalid input or missing dependency |
| 3 | cancelled (SIGTERM to the process group, `control/cancel`, or Ctrl-C) |

No other exit code is used.

`native export` and `postcal` keep `<output>/status.json` (`vco.tool.status.v1`) while they run: state, `pid`,
`pgid`, a heartbeat every 5 s, stages, progress, outputs and the error. Cancel a run by sending SIGTERM to its process
group or by creating `<output>/control/cancel`; the command stops its Spectre and Virtuoso children, rolls back
what the native build wrote, writes the state `cancelled` and exits with 3.

A caller that schedules the external commands itself passes its lock prefix with `--command-wrapper "PREFIX"`
(anywhere before a `--`) or the environment variable `VCO_COMMAND_WRAPPER`. It replaces the site `sim_lock_command`
in the commands with `wrapped_by` `tool`; `{resource}` becomes `virtuoso` or `spectre`, `{library}` the work library;
an empty prefix runs them without a wrapper. The single solver commands (`wrapped_by` `caller`, e.g. `simulate`) never
lock by themselves. Without either, the site `sim_lock_command` applies as before.
