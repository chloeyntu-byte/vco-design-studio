# Tool inputs and outputs

See [Integrations](INTEGRATIONS.md) for configuration and [the interface contract](INTERFACE_V1.md) for file hand-offs to the external layout tool. [Chaining the tools by hand](MANUAL_FLOW.md) lists every file a command reads or writes and which tool it comes from or goes to.
Use the run profile to preserve the generated design identity and chosen template between tools. Native export
uses the split interface, a DECAP receipt and optional Touchstone / segmented-fit inputs. Native netlist-post
uses a verified export receipt. Post-layout calibration reads the extracted deck and explicit code and frequency inputs.

## Tool contract

`./launch describe --json` describes the Studio for a caller (`contract` and `contract_revision` name its format; `commit` and `dirty` of the installation): every
command a caller can start with its usage, input and output files, the lock resources it uses (`resources`:
`spectre`, `virtuoso`, or none; `external_eda` true when it runs an external EDA tool (`eda`: the same value under its former name); `wrapped_by` `tool` when it puts the
command wrapper in front of each external process, `caller` when the caller must run the command under its lock). The key of a
command is what is typed after `launch`, with one space between the words: `generate`, `to-layout`, `schematic cdl`, `native export`,
`native netlist-post`, `postcal`. The description also lists the stages with their kind (`native_export` is `schematic`;
`netlist_post` and `postcal` are `sim` and are started by a console or a user only) and their `role`, one of the fixed words
`draw`, `passive`, `assemble`, `verify`, `export`, `extract`, `netlist`, `measure`, `tune`, `report` (also in `status.json`);
`open`, the artifacts the window shows with the command that opens it on one (`{"kind": "run_profile", "argv": ["gui", "--profile",
"{path}"]}`); the exit codes, and cheap probes of the optional tools in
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

The design flow keeps the same file: `launch run --task T` writes `T/status.json` (`--design D`: `D/status.json`),
`launch step run --task T` likewise, `launch autosize --output O` writes `O/status.json`. Its `stages` are the stages
of the flow table (`launch step list`: prepare, tank, core, qualify, harmonic, review, deliver, learn), each with
`steps`: the state of every step (`pending`, `running`, `done`, `skipped`, `failed`, `cancelled`), its verdict, the
base candidate and PVT round it last ran for, how often it ran (`runs`) and its solver processes; `current` names the
running step and `flow` the chain, the next step, the skip list and the strategy overrides. A cancel stops the solver
children and leaves the design state at the start of the interrupted step: the same `launch run` continues from it. A
`control/cancel` left by an earlier run (older than the new process) is removed at the start.

A caller that schedules the external commands itself passes its lock prefix with `--command-wrapper "PREFIX"`
(anywhere before a `--`) or the environment variable `VCO_COMMAND_WRAPPER`. It replaces the site `sim_lock_command`
in the commands with `wrapped_by` `tool`; `{resource}` becomes `virtuoso` or `spectre`, `{library}` the work library;
an empty prefix runs them without a wrapper. The single solver commands (`wrapped_by` `caller`, e.g. `simulate`) never
lock by themselves. Without either, the site `sim_lock_command` applies as before.

## Optional tools

Cap Array Lab, ISF Explorer, VCO TB Generator and the circuit optimizer are optional. An entry of the advanced tools page
whose tool is not configured says so, and its button names the site key to set (`tools.caplab`, `tools.isf`,
`tools.tbgen`, `tools.optimizer`, [BINDINGS.md](BINDINGS.md)); the command refuses with exit code 2 before anything is
written or a solver starts. The other entries are not affected. The port impedance needs no tool.

The Studio does not import these tools. It writes the request into the new output folder and starts a process that runs it:

| File | Schema | Content |
|---|---|---|
| `action.json` | `vco.tool-action.v1` ([schema](../data/schemas/vco.tool-action.v1.schema.json)) | tool, generated design with its hashes, options |
| `result.json` | `vco.tool-result.v1` ([schema](../data/schemas/vco.tool-result.v1.schema.json)) | `result`, or `error` with `type`, `message`, `invalid` |
| `receipt.json` | `vco.tool-receipt.v1` | status, input and result identity, tool sources, limits of the result (not for `isf`) |
| `tool.log` | - | what the tool printed |

`launch tool-run <output>/action.json` runs an action of Cap Array Lab or ISF Explorer by hand and writes its files beside the
action file (copy `action.json` into a new folder to keep the first result; ISF needs a new folder); it refuses a design
that changed since. The optimizer asks the Studio for every measurement and the port impedance is computed
in the Studio: their `action.json` is a record only. Cancel ends the process of the tool.
