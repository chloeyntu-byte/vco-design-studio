# Changelog

## v1.5.0

- **The follow setting of an auxiliary array is kept.** Opening a project in the window and then saving it or generating from it
  dropped the setting of the register (`track`, `offset`, `split`), and the design id did not show the difference. Hegazi and
  Murphy: only projects with `track` are affected; the circuit and the code of the project were right, but the auxiliary code no
  longer moved with the main code. Lim: only projects with an offset are affected; the auxiliary code still moved, but without the
  offset, so it was another one at every main code, the one of the project included. The window now keeps and shows the setting,
  `project-edit --set aux.track=…`, `aux.offset=…`, `aux.split=…` change it, and it is part of the design id of new projects
  (`register_rules`). RELEASE_NOTES.md says how to check and repair a design. Class-B, Du and Guo have no auxiliary array.
- **An opened project is written back as it was:** words, order and digits.
- **Changed default: `to-layout` only writes files.** Add `--launch` to open Layout RCopt as well.
- **Changed default: the layout hand-off asks for DRC** and, for a design with magnets, for the capacitance under the coil legs, in
  the window and on the command line. `--no-drc` and `--no-leg-caps` switch them off.
- **Changed default: no Virtuoso without being asked.** Without a work library the window does not start Virtuoso to read device
  values; **Read device values from the PDK** does it. The page says where the values come from. A library the site profile
  names, or the only design library of the workspace, counts as chosen.
- **The windows in Chinese or English:** `ui.language` (`zh` or `en`) of the site profile sets the language of the Studio and of the
  automatic design window; without it the Studio is in English and the automatic design window in Chinese, as before. The log
  and the figures keep the language they are written in.
- **The freeze evidence of a design is found by its design id:** a copied or moved task stays frozen.
- The layout hand-off names the modules of the design, its design id and a short measurement plan (`smoke-plan.json`) for a first
  check after layout. `./measure plan --smoke --design D` writes the same plan. Another file of that name beside the profile is
  kept: the hand-off then writes nothing and ends with exit code 2.
- `packaged.json`: `device_bindings` (the device cell behind every role and behind `switch_device`), `electrical.ground` and
  `electrical.pairs` (the differential net pairs, from the symmetry of the circuit, with the nets inside the modules under their
  full names).
- `generate` and `project-edit` take `--project P --out O`; the former spelling keeps working. `gui --project` also takes a
  generated design.
- `launch describe --json`: the keys of the commands are the words that are typed (`schematic cdl`), stages have a role, and `open`
  tells how to open a file in a window. A caller that looks commands up by the former keys has to follow.
- vco-shared 0.3.14: stopping a command no longer stops the Cadence name server of the account, which other sessions use.

## v1.4.1

- Structure packs 1.1.1 (autodesign packs 1.0.1): notes rewritten for readers outside the project, no measured sample in the
  topology files, no metal names in the magnet recipes. Circuits and design recipes are unchanged.
- **Opening a project keeps the work library.** A project without a stored work library took away the library the window had
  recognized, and Generate then wrote circuit files only. Now the library the project names is used, or the one of the window.
- Generate during the recognition of the work library waits and starts by itself; other actions say which task is running. An
  input changed during the recognition no longer discards its result.
- A skipped native build is shown as a warning, not as done.
- **Design hand-off:** opening another project clears the page; two new switches ask the layout flow for DRC and for the
  capacitance under the coil legs (`to-layout --drc --leg-caps`); the page says where other layout templates are chosen.
- **Security:** a structure pack zip with irregular file names is refused. Earlier versions could write files of such a zip
  outside the pack folder. Install packs from sources you trust, and update.
- vco-shared 0.3.12.
- The self-test of a pack is checked before it runs (schema, at least one case, names); `pack remove --root` refuses an id that
  is not a pack id.
- README: the default sizes and the coil of the Class-B pack come from an example design of ours. Earlier versions called all
  its values fictional. They contain no PDK files or models.
- README: where to get the structure packs and how to install them; how the three tools work together.

## v1.4.0

- **The public repository ships Class-B only.** The other structures are separate packs, one zip each with the schematic pack and
  the autodesign pack (`launch pack install <zip>`). A project of a structure that is not installed says which pack it needs.
- **Opening a project no longer changes its circuit.** The window dropped the array switch of the project and added a Q, an L,
  an octagonal tail inductor and the model options of new projects. Now the window and `./launch generate` give the same
  circuit. **Device binding** shows the array switch and the MOM capacitor that are really used.
- **Generate after a device edit** reads the terminals and CDF of the new device first, then generates.
- **Resolve terminals and CDF** keeps what a registered PDK declares besides (fabrication rules, array devices, seeds, limits).
- **Whole Passive_TOP EM in the window:** **Passive structures…** takes the interface and `.sNp` of Flux, and Generate builds the
  native views with it. Before, only the command line could.
- **Ideal first, EM later:** a design generated with ideal magnets takes the EM result in the same window. The PDK values written
  back by the first Generate made the check refuse the layout of the same design.
- `./measure stability` into the same `--out` no longer deletes the sweeps and the record of the run before, and a sweep without
  data is `review`, not `pass`. `launch native check` exits 1 when pins do not match.
- An opened project keeps the full digits of its L and Cfix; the window rounded them to what the field shows.
- The EM result of a Passive layout saved under another cell name (Flux: **Cell**) is accepted; the schematic keeps its own cell.
- Generate that could not write the library (no lock, a failed build) no longer ends with "completed" in the log.
- **Array switch:** after a try with another device, going back to the regular NMOS kept the old low-Vt switch in the circuit.
- A device without a CDL mapping no longer stops Generate: the check of the LVS source netlist is left out with a warning.
- Generate no longer asks to adopt values that the PDK only rounded to six digits, and to generate again for them.
- While a task waits for the device values of the PDK the status says Running; it said Ready.
- **EM views reach the testbench:** the hand-off to VCO TB Generator names the view of each cell with an EM model, and Generate
  writes the native views of the models of single magnets too.
- A wrong entry in the device settings is named and not applied.
- The testbench gets one corner per code of the bias table of the design (code and its bias), so one run gives the tuning range.
- **VCO TB Generator** opens a split design: the n-port cell has no schematic, the check before the hand-off asked for one.
- Windows follow the screen resolution: at 144 dpi the shield and ring switches of **Passive structures** were covered.
- The array preview works for split projects.
- **Split export of Guo:** the head coil (its own half windings, a tap on a net inside Passive_TOP, no model pack) no longer stops
  `native export`. A coil the magnet registry does not list borrows the fit template of its class.
- `native netlist-post --leg-caps` accepts a supply lead of a coil (`VDD__N`, `VSS__N`): its capacitance goes to the supply of the
  Active cell.
- **A Virtuoso that hangs** no longer costs the whole timeout. While it starts, 120 s without output stop it and it is started
  again, up to twice (`start_retries` in the worker's receipt). A netlister that hangs in its job, silent and without processor
  time for 120 s, runs again in a new folder (`netlist-worker-retry`, `-retry2`; `retry` with reason `stalled`). Workers that
  write to a library are not repeated once their job has begun. Only the worker's own processes are stopped; edit locks stay.
- An S-parameter file with the EM tool's `nport.json` beside it is refused when the interface lists its ports in another order.
- **Start-up test:** an oscillation more than three times away from the frequency guess no longer passes (`start_osc` 0, flag
  `other_mode`). Before, a parasitic mode at 60 GHz counted as a start.
- **`./measure stability`** looks for such modes up to 90 GHz, on a design or on its post-layout netlist, and says `pass`, `review`
  or `fail`. On the netlist of a split layout it probes the pair at its own contacts (`split.contacts`).
- **Device settings** change nothing before **Apply** or **OK**; closing the window drops the edits.
- **FinFET with fins and finger width:** the width the PDK computes from the fins is read from its callbacks, shown and no
  longer editable, and the netlist and the schematic follow the fins. Before, a width set on its own reached the netlist and
  the model refused it.
- **Cfix** in the Inductor section: the differential L from `1/((2π·f0)²·(Cfix + main array at its middle code))`
  (`ideal_passive.cfix_f`).
- **Logic circuits** have their own NMOS and PMOS in **Device binding** (`module_roles.logic`), for every inverter of the
  design. A new PDK starts with the plain devices; stored bindings are unchanged.
- The reference CDL carries fingers × multiplier for a master that needs it in any module, not only in the bank switches;
  the native export refused such a device as an inverter.
- **Inverter sizes** per module (`logic_sizes`): width or fins, length, fingers and multiplier of NMOS and PMOS, each growing
  with the bit or the same for all bits.
- **Wrong terminal counts after a regeneration** ("requires 4 terminals, but has only 3"): a Virtuoso session with the earlier
  symbols could save a schematic without the connections of new pins. `launch native check` and **Check library pins** find
  and restore them, and the Studio checks before it opens the TB Generator. After an export, cells the design no longer uses
  move out of the library (`unused-cells` of the run).
- **TB Generator requests** ask for a noise sweep from 100 kHz to 10 MHz and a saved DC operating point.
- **Optional modules:** `launch project-edit --set modules.<name>=on|off`, or **Tuning controls** > **Optional modules**, takes a
  module out of a design or puts it in: fixed capacitors such as `C0`, the DECAP, the tail resistor array and the decoupling at
  the gm source. Circuit, schematic, split view, LVS netlist and `packaged.json` follow; switching back restores the circuit.
- **Tail resistor array:** 1 to 5 bits (`tail_r.bits`, default 3) and the strip width of its resistors (`tail_r.res_w_um`).
- **Guo has the Active_TOP / Passive_TOP split** with two magnets, the drain-gate transformer `L_XFMR` and the head `L_HEAD`.
- **Simulate with the EM model of the whole passive block:** `launch project-edit P.json --passive-nport INTERFACE.json` writes the
  project setting; the steps are in docs/PASSIVE.md.
- `measure run --post` accepts the package of a design that was generated again with an EM model of its magnets
  (`ideal_magnet_identity` in `manifest.json`; generate such a design again to get it).
- **A phase-noise point whose noise analysis fails** after a good steady state is a failed point of `measure run`, with failed
  `pn` rows; it was counted as measured before.
- Site key `solver_environment`: variables every command sets for the solvers it starts.
- **The centre taps of the Murphy CMOS and Lim transformers (`MID`) stay inside Passive_TOP:** a net that only magnet terminals share
  is in `split.joined` and has no Passive port or feed (`MID__PCT`, `MID__SCT` before). The circuit is unchanged; a layout interface drawn
  before with these ports is refused, with the ports named: draw the layout again.
- **Metal resistor:** a binding can name one (`metal_resistor`) for a resistor of a few ohm in the core, such as the 10 Ω between
  the coil taps of Du. New projects use it when the binding has one; stored projects keep theirs.
- `packaged.json`: `split.magnet_dots` names the dotted terminals of every magnet with two coupled windings, so that layout and
  EM can check their polarity.
- `packaged.json`: `tail_arrays` (bits, devices and resistance of every code), `module_options`, and `role` and `removable` for
  every module. The resistor between two coil taps is now a row of `modules`. A parallel tail array states its polarity as
  `zero_all_on`; it said `zero_all_off`.
- `launch native netlist-post --leg-caps FILE` adds the capacitance between the coil legs and the Active metal under them
  (`vco.layout.leg_over_active.v1`) to the post-layout netlist; `post.json` and the results manifest say so.
- Start-up gain of a design with an EM model that has one port per contact: an NMOS and a PMOS pair at different contacts of the
  same net were taken for two cores and refused.
- `capacitor_unit.nh`: a finger count whose narrowest device is slightly larger than the wanted capacitance is accepted when it is
  within `tol`; it was refused.
- A design whose capacitor units are a series chain can be packaged and exported again.
- Passive structures dialog: a port layout that is not the default of its structure is kept when the dialog is opened again.
  Before, the next OK, Apply, hand-off or adopt fell back to the default layout without a message.
- **Hand off to Flux** asks before it opens a Flux that does not accept the selection, for example because a structure pack
  is not installed. The message names Flux windows that are still open with an earlier design, and a selection that is not in
  the project yet.
- **Generate and Open VCO TB Generator wait for the PDK values** of the devices when a project was just opened. The automatic
  L rests on them; before, a task started at once used an estimate of the array capacitance (in one design 0.58 nH instead
  of 1.15 nH), and its results were then dropped as outdated. A project saved before the values arrive leaves the L automatic.
  PDK limits that do not change a device no longer make a running task or the generated design outdated.
- **Open VCO TB Generator** says when the DUT in the library comes from an earlier version of the design, and stops when its pins
  differ. Before, the testbench silently used the earlier circuit.
- **Adopt Flux structure** lists what the Flux design still lacks, such as a centre tap the circuit needs.

## v1.3.8

- **Tail resistor array:** a new array is parallel (`tail_r.connection`): one resistor in series with one switch per bit, the
  switch at the rail (NMOS side to VSS, PMOS side to VDD). A project whose `tail_r` has no `connection` keeps the series
  array and its hashes. In a parallel array code 7 opens the source path and is refused.
- **Device settings window:** Apply keeps the window and the device lines (nothing closes or flickers); fields the PDK
  callbacks compute, such as the total C or R, follow every edit, the first scaling parameter included; the first and second
  parameter are edited in their own rows; a new choice states whether the first parameter gets larger or smaller as the bit
  grows (`array_scaling.<module>.<slot>.direction`), and the second parameter can have its own bit-0 value (`second.value`).
- **Inductor symbols:** a native export without a layout gives a magnet the GND pin of its PGS / GND ring and the symbol of the
  selected structure, flat and split. Before, only an export with a layout did.
- A device whose CDF names the placeholder `subcircuit` as its Spectre component gets the model name of the CDF's `macro` /
  `model` parameter; bindings stored with the placeholder are repaired when they are read.
- The native netlist check accepts a resistor with several series segments that the PDK's netlister writes as a chain of
  instances with internal nets, and the LVS source CDL states the total length (or width) of such a resistor.
- vco-shared 0.3.4: `artifacts.json` knows the kinds `layout_context` and `layout_targets`; net classes `clock`, `output`, `supply`.
- A PDK binding can name a model file of pre-layout options (`pre_layout_models`, docs/NEW_PDK.md section 7), for models that
  leave a parasitic to the extraction. The project key of the same name turns it on or off; new projects of such a PDK have it
  on, a project without the key stays as it was, and a PDK without the block is not affected. Extracted views and the
  post-layout netlist package never contain it.
- New Hegazi projects with tail bias state an octagonal tail inductor (`magnetics`, from `new_projects` of the pack's
  `magnets.json`). A project without a selection keeps the stock magnets, and its EM results stay valid.
- The automatic design judges tuning range and band center as the layout will leave them (docs/METHODS.md "Layout estimate";
  changelog of `vco_studio/autodesign`).
- Tests, tools, documents and data name every module of `vco_studio` by its present place (`vco_studio.<layer>.<module>`).
  `tools/check_imports.py` refuses a mention of an old place, or of a module that does not exist, anywhere in the
  repository; histories, archived evidence and test records are left as they were written.
- **Import paths:** the 122 forwarding files at the top of `vco_studio` are gone. A program that imports Design Studio uses
  `vco_studio.<layer>.<module>`, for example `vco_studio.kernel.generator` instead of `vco_studio.generator` (the same for
  `python -m`). The commands `launch`, `autodesign` and `measure` are unchanged. VCO TB Generator reads the present place
  from 1.5.10 on.
- `./measure` (also `launch measure`): a measurement plan (`ic.measure.plan.v1`) carried out on a generated design and, with
  `--post`, on the package of `launch native netlist-post`, with one result table, a bias record, `status.json` and
  `artifacts.json` (docs/MEASURE.md). `measure plan` writes the standard plan of a frozen task. The post-layout part needs
  VCO TB Generator 1.5.9. The tool has its own version and changelog (`vco_studio/measure`).
- A delivered task has a folder `T/accept/` (docs/AUTODESIGN_FILES.md "Acceptance files"): the result table of everything the
  delivery chain measured on the frozen design, the bias record, the standard measurement plan and the acceptance checks
  (`ic.checks.v1`); `T/artifacts.json` lists the finished artifacts of the task. The PVT grid of `launch verify` also measures
  the start-up transient of the lowest code at H1; a design that does not start fails the judgement (docs/RULES.md).
- `toolstatus.Run` and `artifacts.write` take the name and version of the tool that runs (default: Design Studio).
- Automatic design: the capacitor banks and the tail resistor array are designed by strategies chosen from `slots[]` of the
  design (`component:bank`, `component:aux_bank`, `component:tail_r`; docs/PACKS.md "Part strategies"). An implementation
  without a strategy is refused by the step that needs it (exit code 2). Design results are unchanged.
- The earlier measurement code is gone (`cell.measure_entry` and `--measure-entry` with it: setting them is refused). The
  design steps and the delivery chain measure through `measure.tb.run_tests` and `measure.scan.scan` only; `docs/METHODS.md`
  §10 of an installation lists what does not and why, and `tests/test_layers.py` keeps that list.
  - `launch tank-scan`, `launch cm-test` and `launch cmr-design` are thin commands on the same entries. They need Tank Scan
    Lab API 1.3 or VCO TB Generator 1.5.4 (1.5.8 for a project with HB oversampling)
    and stop with exit code 2 and the missing tool or version before they write a file or start a solver. They take no
    simulation lock of their own, as before. `tankscan.json` keeps its schema `vco.tankscan.v1`; `--engine legacy` is
    refused. Without Tank Scan Lab `launch loopgain --f-ghz F --at-z21-peak` estimates the startup margin of one code.
  - The passive curve of the CM test needs the bank logic on a net of its own. A design whose banks sit on VDD (the default of
    `launch project`) is generated once more with that net for the test; before, `launch cm-test` powered only the
    switch driver of the lowest bit for such a design, so its passive curve hardly followed the aux code.
  - `measure.PUBLIC` lists the names of the measure layer other layers and tools may call.
  - `launch bank-ac`, `launch loopgain` and `launch simulate` are unchanged. `launch representative` and the evaluator of
    `launch optimize --codes` measure their codes as points of one design.
  - Moved: `measure/compat.py` is `measure/flow_records.py`; the netlist analysis of `measure/tankscan_lab.py` is
    `measure/tank_model.py`; its own scan is removed. Results and freezes of the earlier code are read as before.
  - **Release note:** the next public release of Design Studio has to come with Tank Scan Lab API 1.3 or newer and VCO TB
    Generator 1.5.9 or newer (public today: API 1.1 and 1.5.0).
- Passive preview: an empty PGS or ring extent is drawn 10 um or 30 um outside the winding, as Flux builds it.
- Measure layer: a design with a register the testbench would drive with the wrong bits (a thermometer-coded tail array) is
  refused by `measure.tb.run_tests` instead of being simulated at another state.
- HB oversampling reaches every measurement of the design stage: `simulation.oversample` is stated in the testbench of the
  measure layer (profile field of the VCO TB Generator, 1.5.8 or newer: a project with it is refused by an older one),
  and the large-signal Z2 of a CM table takes the HB settings of its design. The delivery measurements (21 harmonics) and
  the independent check run without it.
- `launch to-layout`, `launch native export` and `launch native netlist-post` write `artifacts.json` (`ic.artifacts.v1`): what they produced, its
  content hash and what it was made from. vco-shared 0.3.2.
- `launch native netlist-post` also writes the netlist as a device under test (`post_netlist/dut.scs` and `post.json`,
  `vco.post_netlist.v1`, docs/INTERFACE_V1.md): one subcircuit with the name and ports of the design, with the model
  sections of each process corner and `layout_id`, the hash of what is simulated. The command writes `status.json` and `netlist-post.json`, and the netlister's run
  moved to `netlist-worker/` of the output folder (`path` in the result names the netlist as before). An output folder
  that is not empty is refused. A native export receipt records the design it was made from (`design`).
- `launch pdk profile [--runtime-root DIR] [--out F]` gives the native runtime profile `launch native export --profile`
  takes, and `launch pack resolve REF ...` the path of a pack reference or of an old repository path, so that another
  tool needs no import of Design Studio for them.
- A `control/cancel` file left in a run directory by an earlier run no longer cancels the next one: a file older than
  the new process is removed at the start.
- Design Studio opened from a desktop takes the variables of the site key `ui_environment` that are not set.
- Project setting `simulation.oversample` (positive integer): from 2 on the HB analysis of the generated testbench
  states `oversample=[N]`. Missing or 1 leaves the testbench as it was.
- Testbench request: the start-up kick is that of the generated testbench for a structure without a kick rule of its
  own too (its template's initial conditions, following VDD). Lim is now kicked on the drain side as well.
- The design recipes left the structure packs. A structure pack states the circuit only: the bundled packs are version
  1.1.0, their topology files have no `design_recipe` and the packs no `coefficients.json`. The recipes are the packs
  `<family>.autodesign` (`packs/autodesign/<family>/recipes/<variant>.json`, [docs/PACKS.md](docs/PACKS.md)), which the
  automatic design reads. Without them Design Studio, the testbench request and the measurements work as before and
  give the same files; the design commands name the missing pack. A structure pack 1.0.0 is read as before. No graph,
  netlist or design-identity change.
- Pack commands: `launch pack verify | install | remove | export` and `verify --write-manifest` work on autodesign
  packs when the automatic design is installed (`packs.HANDLERS`); `launch pack list` keeps listing them as `external`,
  and a broken one, or a broken supplement beside one, is a warning that does not change the status of the list.
  `launch pack verify` of a structure pack checks the circuit facts (`electrical`) and reports `recipes: not_declared`
  for a pack without a recipe of its own. A zip may hold a structure pack and its autodesign pack.
- `catalog.parameter_names(family, variant)`: the project parameters of a structure, with the optional scales the
  generator reads (`catalog.OPTIONAL_SCALES`). `catalog.recipe()` is kept for structure packs 1.0.0 and returns the
  circuit facts only for a pack without `design_recipe`.
- `launch cmr-design --spec FILE` takes the design variables of the 2f network from a file; by default they come from
  the structure's design recipe. `launch recipe` is a command of the automatic design (`vco_studio/autodesign/flows.py`).

- The automatic design has its own entry `./autodesign`, `describe`, version and changelog; its changes are recorded in
  `vco_studio/autodesign/CHANGELOG.md` from now on. `./launch <same command>` is unchanged, and `launch describe --json`
  marks those commands `provided_by: autodesign`.
- Measure layer: the result table is `ic.results.v1` second draft (JSON columns `state`, `params`, `qual` with a fixed
  header and an export view, `kind` and `flags` columns, vco-shared role words, supply roles and fixture types in the
  manifest). `power` follows the design rule and `fom` uses it (needs VCO TB Generator 1.5.2 for the control-source and
  register outputs); what the TB Generator reports as FoM is `fom_supply`. A table of the first draft is not read.
- Measure layer: `measure.tb.plan(...)` names the cache key and directory of every point of a `run_tests` call without
  running it; `measure.tb.solver_files(record)` lists the solver processes of a point (log, netlist, exit status);
  `measure.points.own_point(facts)` is the point a generated directory netlists by itself, stated in full.
  `measure.flow_records` gives the records of the flow for the oscillator tests: `osc_result` (the `result.json` of
  `launch simulate` from an OSC_PN / OSC_HB point, with the failure classes read from the solver log),
  `probe_record` (OSC_START as the start-up probe) and `osc_settings` (harmonics, tstab and oscic of a project as
  fidelity and `analysis`).
- Measure layer: `measure/osc.py` (states of a design measured as points of the entry with the record directory of
  `launch simulate`, the phase-noise recheck policy, the start-up probe, solver receipts for entry processes);
  `measure.tb.load_point` (a finished point read back from its directory, for the audit); `measure.results.append`
  writes at the end of the table; the row flag `unsteady` (SPCRTRF-15311 with a converged HB) and `warned` for an
  unconfirmed steady state; the manifest of a table lists the flag words.
- Measure layer, the two entries (`measure.tb.run_tests`, `measure.scan.scan`):
  - `before_run(kind, cwd)` is called before every solver process (kinds of the cell ledger: `hb_pn`, `probe`, `dc_ac`)
    and refuses it by raising; `cancel_event` ends the running processes and returns the points as `cancelled`;
    `timeout_s` is the time limit of one process. A refused or cancelled point leaves no result to reuse. These need
    VCO TB Generator 1.5.4 and Tank Scan Lab API 1.3; an older tool is refused with a message.
  - `scan`: `f_hint` gives the sweep window (f / 6 … f × 6, 60 points per decade; default: the frequency guess of the
    testbench); with Tank Scan Lab 1.3 the rows hold the DC operating point: `supply_power`, `supply_current` per source
    and `power_dc` by the design rule. The code record keeps the full engine record.
  - The role of a supply comes from `electrical.supplies` of the design's packaged.json; a directory generated before
    that section falls back to the testbench request (`measure.tb.supply_roles(spec)` is unchanged).
  - Fixture types of the table manifest: `dut`, `component`, `aux` (`BIAS_DC`: the bias replica).
  - A result point carries `diagnostics` (warnings of the solver log, message codes, balance of the fundamental); the
    noise attachment holds the groups and classes of `kernel/noise.py`.
  - `measure/pvtcond.py` holds the verification grid `GRID` beside the design points.
  - `after_run(kind, cwd, record)` (T5b-2a): called once for every solver process that started, when its run has
    ended or the call was interrupted; `record` = state, exit status, stop reason, start and elapsed time
    (`tb.process_record`, `scan.process_record`). The pair of `before_run`: a caller that keeps a ledger closes the
    entry it opened. `pid` is stated when the tool gives it (VCO TB Generator 1.5.6).
  - `tb.noise_summary` calls `kernel.noise.summarize` (the public grouping); same output.
- Delivery: the PVT grid rows, `pvt_grid.csv` and the H1 judgement carry `gain_method` (how the loop gain was
  measured: the two-step loopgain at the HB frequency or at its Re Z21 peak, Tank Scan Lab at a given frequency or at
  the tank resonance); the delivery report states it on the H1 line.
- Circuit facts have their own section: `electrical` in each topology file (`output_dc`, `ic_rule`, `cm_modes`,
  `winding_scales`, `power_knob`, `tail_r`), read through `catalog.electrical()`; `design_recipe` keeps what the design flow
  decides. A pack with these fields in `design_recipe` still reads the same. The bundled packs need DS 1.3.8 or later.
  No graph or netlist changes.
- `packaged.json` exports the facts: `electrical` (with the bias form), `slots` (banks, tail-resistor array and magnets
  with their implementation, options, registers and nets), and a complete `modules` table: arrays, current sources, fixed
  capacitors and DECAP have rows, and rows carry the magnet role, the register, the connection-point use and the ports
  through which the operating current flows ([field list](docs/INTERFACE_V1.md#electrical-facts-and-slots)).
- `packaged.json` `electrical.supplies` gives the role of every supply, bias source and register bit source.
- The testbench request takes its `structure` section from these facts. `two_f.scheme` is gone: `cm_modes` lists the
  common-mode modes a network is tuned in and `two_f.sweep_register` the register swept with them. This needs VCO TB
  Generator 1.5.1; an older one is refused where it would leave out the 2f tests.
- `describe --json` reports contract v1.6: `blocks`, `kinds`, `depends`, and for every command the files it reads and
  writes with the tool they come from or go to; the same table is in [Chaining the tools by hand](docs/MANUAL_FLOW.md).
- The Design hand-off page has a form for each command that exchanges files with other tools: LVS source, post-layout
  netlist, codes measured on a netlist, MCO variables. A form runs the `launch` command of the same name. The structure
  pack window can export a pack.
- A native export started with a relative `--workspace` records the full path: `launch native netlist-post` and
  `launch native workspace` on its receipt work from any folder, also for receipts written before.
- The modules of `vco_studio` are in folders by layer (`kernel`, `measure`, `studio`, `autodesign`, `delivery`);
  the old import paths are gone (see above).
- A project with an older stored binding that lacks the low-Vt bank switch says how to load the PDK again.
- With only the automatic design left out, the commands of the delivery parts built on it say so; everything else runs.
- A Virtuoso job of the Studio (CDF check, discovery, schematic export) times out when it stops writing output, not after a
  fixed total time: a long CDF check on a busy host is no longer ended while it is still working.
- Design Studio works without its automatic design and delivery parts: `describe` then lists only what can run, and a
  command of a missing part ends with exit code 2 (`missing_dependency`) and the name of the part. The layers of the
  package and the imports allowed between them are a table (`data/ownership.json`, `tools/check_imports.py`,
  [Layers](CONTRIBUTING.md#layers)). `launch diagnose-result` and all other commands are unchanged.
- The advanced tools no longer run inside the Studio process. Cap Array Lab, the circuit optimizer and the ISF Explorer
  hand-off run in processes of their own; a tool action is a file (`action.json`) that also runs by hand
  (`launch tool-run`), Cancel ends the process, and what the tool prints is in `tool.log`. The static port
  impedance (`launch z11`) is computed by the Studio and needs no external tool; same results. The optimizer's package name
  can be given in the site profile (`"optimizer": {"root": ..., "package": ...}`).
  `launch isf` reads the library definitions of the design's own PDK (work library, `pdk_workspaces`) before the
  `isf_native` fallback of the site profile, which could belong to another PDK.
- The remaining imports against the layers are gone (code moved, no behaviour change): the tail-code selection of the
  tail-resistor array is `tailsel.py`, the PVT condition definitions `pvtcond.py`, the judgement of results
  `metricrules.py`; the old names still work. `tank-scan` and `loopgain` run without automatic design (no evidence CSV
  then), and without the delivery chain its steps of a task block with `NO_DELIVERY_CHAIN`.
- An advanced tool that is not configured says which site key to set, on its button and as exit code 2, before anything is
  written; bank admittance checks this before the solver runs. ISF finds the VCO TB Generator as its own button does.
- vco-shared 0.2.2: colours of file dialogs, menu buttons and disabled entries.
- Three flow options, on by default (`launch run --set cell.<name>=false` gives the behaviour before):
  `cmr_device_caps`: the CMR network design of the `cmr_z11` 2f strategy reads a design variable that is a PDK fixed
  capacitor from the device's modelled value. Before, the design failed with `KeyError 'c'` on every structure whose
  network capacitor is realized as a PDK device (the generated graph has no parameter `c`), so the 2f network was never
  re-designed. `variant_power_keep`: the lower-power variant of the explore step keeps its power target through its 2f
  step (the 2f re-shape used the cell's target, which made the variant another full-power design); the variant records
  `p_target_mw` and `p_center_mw`. `variant_2f_quick`: a variant of a design whose 2f strategy reports it aligned
  keeps the inherited 2f factors while its own detune stays within the alignment bound (ratio: no grid search).
- Strategy slots (`vco_studio/strategies.py`): what differs between structures in the design flow is in four slots
  filled by strategies registered by name: `bias` (`current_source`, `self_biased`), `harmonic_2f` (`none`,
  `aux_per_code`, `ratio`, `cmr_z11`), `gain_knobs` (`registry`) and `candidates` (`recipe_list`, `none`). A structure
  pack chooses in one line, `design_recipe.strategies`; the fields `power_knob`, `two_f`, `gain_knobs` and
  `base_candidates` keep the parameters and still describe a pack without that line. The steps call the slot methods
  and no longer branch on the kind of structure. `launch run --use harmonic_2f=none` (also `launch autosize --use`)
  overrides the pack's choice for one design and is recorded; a pack can register its own strategy in its hooks
  module (docs/PACKS.md "Design strategies"). `launch step list --family F` shows the strategy of each slot per step.
  The bundled packs declare their strategies (files_sha256 refreshed). No design result changes.
- Flow table (`vco_studio/flowtable.py`): the design steps, their stage (prepare / tank / core / qualify / harmonic /
  review / deliver / learn), whether a step may be skipped, the strategy slots it calls and "decision -> next step" are
  one data table. A step function returns a decision; the engine looks the next step up, with an explicit return stack
  (state `return_stack`) for a step that is called from several places (pvt from gain and recover). States written
  before it continue (the one-shot return address becomes a frame). No design result changes.
- Skipping is a request to the engine: `launch run --skip twof,multistart` (kept in the design state, `--skip none`
  clears), `launch step run <step> --skip` (managed; `--set skip=true` still works), `launch autosize --skip`, or a task
  setting. A skipped step is recorded (`status: skipped`, who, why), autosize.json lists it in `skipped_steps`, and
  the flow continues as if the step had produced nothing; a step the table does not let skip is refused (exit 2).
- `launch step list` groups the steps by stage and gives the execution order; `launch step show` has the step's row
  (`flow`: stage, skippable, slots, next steps, the verdicts and diagnosis codes the step can give). Step records
  carry `stage`. The verdict of a step is computed by the step itself; the engine no longer branches on the step name.
- `launch run`, `launch step run` and `launch autosize` keep `status.json` (schema `vco.tool.status.v1`: the stages of
  the flow table with their steps, state, verdict, candidate and round; heartbeat; `control/cancel` or SIGTERM cancels
  with exit code 3 and the state resumes at the interrupted step). `describe --json` lists `run`, `step_run`,
  `step_list` and the flow stages.
- Tool contract v1.5 alignment: `describe --json` reports `contract` `vco.tool.contract.v1.5` (`contract_revision`
  kept), the installation's `dirty` state, and per command its lock `resources` (`spectre` / `virtuoso` / none) and
  `external_eda` (also as `eda`); the commands that run Spectre or Virtuoso (`simulate`, `bank_ac`, the `flow_*` measurements, `autosize`,
  `verify`, `pdk_onboard`, `worklib_set`, `tb`, ...) are listed. Exit codes are 0/1/2/3 only: a solver timeout now exits 1
  (was 4; `failure_class` says `timeout`) and Ctrl-C exits 3 like SIGTERM (was 130).
- An explicitly configured Flux folder (`VCO_FLUX_PATH`, else site `tools.flux`) is the only one used: when it is not
  a Flux folder, Flux is unavailable and the reason names the source and path (it no longer falls back silently to a
  sibling copy). Automatic discovery runs only when nothing is configured.
- Native export with the default CDF preflight accepts the layout interface of the design as generated when the
  preflight changed no layout parameter: a statistics or model switch the PDK sets (`mismatchflag`, `sigma`, ...) is
  a non-scaling value adopted silently, and the interface / layout receipt check also accepts the generated design's
  graph hash. A changed layout parameter (W, L, nf, m, capacitor / resistor geometry, master) still refuses, naming
  each change.
- Contract v1.5 command hook: every Virtuoso child of native export (CDF probe, geometry, build, config, OCEAN
  netlist and si/auCdl workers) runs under the command wrapper with `{resource}` = `virtuoso`; the Spectre runs that
  take the wrapper get `spectre` (`simulate` and the other single solver commands stay locked by the caller,
  `describe` `wrapped_by`); `pdk onboard` takes an explicit wrapper; `{library}` is the work library (empty when none). The wrapper is parsed with the vendored vco-shared
  `edautil.command_wrapper`; an empty wrapper means no prefix.
- Batch Virtuoso / OCEAN children (`-nograph`) get a private virtual display through `CDS_NOGRAPH_DISPLAY`, started by
  the process on first use and stopped at its end (vendored vco-shared 0.1.4 `edautil.nograph_display`): they ignore
  `DISPLAY` and shared Cadence's `cdsXvnc :80` with every job of the account, so netlisting could hang or die with
  `IO Error ... on Display "<host>:80"`. A `CDS_NOGRAPH_DISPLAY` the caller set is kept; without Xvfb / Xvnc, or with
  `VCO_NOGRAPH_DISPLAY=shared`, Cadence's shared display is used. No `DISPLAY` is needed.
- Cancelling a native run (control/cancel, SIGTERM) stops the whole child tree, also a Virtuoso that left its process
  group (SIGTERM, SIGKILL after 5 s); only the Studio's own children are signalled, never a
  `cdsXvnc` they started (other jobs may use it).
- netlist-post compares the interface sections by `geometry_hash` (and connection points; the section `hash` only
  for an interface without one) and the Passive ports: a later Flux delivery that only changes keepout flags,
  clearance text or the port order (without a frozen Touchstone model) is a warning, not a refusal. Its input errors
  print the JSON error of the other commands (exit 2), not an argparse usage.
- `native-receipt.json` carries `producer` {tool, version, commit, dirty}; paths inside the export folder are written
  relative to it and listed in `relative_paths` (JSON pointers): a reader makes them absolute against the receipt's
  folder, older receipts keep absolute paths. `design_graph_hash` is the `manifest.json` graph hash of the design
  the export was called with (`source_graph_hash` stays the graph exported, which a CDF preflight may have
  regenerated) and `preflight_changes` {layout, other} lists what the preflight changed (empty when nothing). `status.json` writes absolute output paths and the process `exit_code`.
- Docs: recommended tool order in docs/INTERFACE_V1.md; `project --set hierarchy=flat|split`; `--decap-from` takes
  the layout interface.
- `to-layout` without `--no-launch` exits 2 when Layout RCopt cannot be started (the profile is still written,
  `status` `written_not_launched`, `error` says why); with `--no-launch` nothing changes.
- Structure packs: `vco.pack.v2` manifests are read (and written by `pack new`); a pack root shared with other tools no
  longer makes `pack list` fail, packs of the other kinds (`layout`, `autodesign`, `passive`, `pdk`) are listed as
  `external` and never checked or removed. `requires` and `api.ds` take version ranges. `pack export` adds
  `PACK_SHA256SUMS`, `pack install` checks it and accepts a zip with several packs.
- `packaged.json`: `split.native_nets` maps the Passive_TOP nets of the split view to their names in the native
  schematic (`SN` is `SN__GM` there), which the names table did not say.
- Vendored vco-shared 0.2.0: the pack rules and the desktop theme come from it; `vco_studio/fieldwork_tk.py` is gone.
- `launch pdk ids`: table of PDK ids and aliases for other tools (`ic.pdk_ids.v1`).
- Disk slimming: measured points drop their raw psf after extraction (`evidence_purged` in result.json, hashes kept;
  `VCO_KEEP_PSF=1`, site `keep_psf` or `simulation.keep_psf` keeps it; top-20 noise contributors and the fundamental
  balance are stored in result.json); `launch step prune` and an automatic prune after a successful deliver remove step
  snapshots no rerun needs; the delivery package hard-links the Maestro run/results files and the duplicate tbgen
  `response.json` is removed after `results.json` reads back.
- Flow options of the cell design (`vco_studio/flowopts.py`, all on by default; `launch run --set cell.<name>=false`,
  `launch autosize --flow-opt <name>=false`; off = the flow before, call for call): `pvt_prior` (first TT TR target and
  TT gain targets from the per PDK x structure coefficients `pvt_shrink` / `pvt_gain_ratio`, when the coefficient
  tables have them; the measured rounds still correct them; `autosize.json` `pvt.prior`), `checks_first` (codes ->
  gain -> pvt -> multistart -> twof; only a candidate that passes gets the last two, a design they change is adopted
  with its own PVT points), `recover_prune` (gain-recovery knob tiers, prediction pruning, first HB of the verified
  probes started together), `redesign_warm` (a PVT TR redesign starts from the current design and reuses bank-ac
  measurements and aux codes), `hb_dedupe` (the realize HB that can converge runs with noise). The tank-scan cache
  left `state.json` (process-local, index on disk). Fixes: the recovery probe ranking honours a cell `pvt_gain_min`;
  `cellflow.DELIVERY_NEXT` removed. With these options every comparison that decides whether a changed design is
  adopted records its decision and criterion in step.json; the supply plan keeps the start supply when the best level
  is within `vdd_plan_tie` (3 %) of it; the 2f ratio grid continues past its edge while the best trial is on that
  edge and the 2f resonance is more than 5 % off (`two_f_ratio_extend`, at most 2 rounds).
- Vendored vco-shared 0.1.1 (`_vendor/vco_shared`, README "Vendored libraries"; golden vectors not shipped,
  `tests/test_vendored.py` runs them with `VCO_SHARED_GOLDEN`). The interface hash rule, canonical JSON,
  shared-ground normalisation, schema and the split naming (`split_packaged`, pin / feed names, magnet roles,
  `is_magnetic`) are now the vendored `vcoif`; `hierarchy.py` and `interface_v1.py` re-export them (same results).
  cds.lib files are read with the vendored `cdslib` rules measured on Virtuoso IC 6.1.8: `./#models`,
  `DEFINE L #models` and `"./q # 1"` stay paths as before; now also `SOFTDEFINE` is read, a word starting with `--`
  is always a comment (`DEFINE L --models` defines nothing, `INCLUDE --x.cds` includes nothing) and single quotes
  are ordinary characters, as in Virtuoso; an INCLUDEd file that cannot be read is skipped with a note (only the chosen
  work library must be readable). Passive Touchstone passivity uses the shared rule
  `min eig(I - S^H S) >= -1e-6` (the EM producer's): a model between that and the former
  `sigma_max <= 1 + 1e-6` limit is accepted with a warning (pre-simulation identity and `netlist-post` warnings),
  above it is refused as before; the EM import check (`passive import`) warns on the shared rule.

- MCO variable profile: every native export writes `mco-variables.json` (`ds.mco_variables.v1`) next to the receipt:
  the device parameters that change PN, f0, power or start-up gain with ranges on the PDK grid, P/N and bank-bit link
  groups with equal step counts, VDC, the register codes of the all-on / center / all-off corners and the spec limits
  with FoM targets. `launch mco-variables <export>` regenerates it (docs/NATIVE.md "MCO variable profile").
- `launch generate` writes `packaged.json` (`ds.packaged.v1`): the packaged graph, module and names tables, the
  Active_TOP / Passive_TOP split view with its naming, the control words and the naming v1 view. `launch to-layout`
  writes it beside the profile (`design.packaged`); `launch schematic packaged` writes it for an existing design.
  A packaging problem is recorded and never refuses the design. See docs/INTERFACE_V1.md "Packaged graph".
- `launch schematic cdl --hierarchy flat|split` selects the source CDL hierarchy.
- `launch to-layout` writes design facts only: the profile no longer carries `layout.hierarchy`, `layout.drc`,
  `run.name` or other tools' entries, and the Studio no longer reads the site `layout_profile` for Flux and
  rc-annot pins. Layout RCopt adds run policy and tool pins (`lrcopt profile new --from-ds`).
- Tool contract v1.5: `launch describe --json` lists the native export, netlist-post, postcal and passive commands
  with their input and output files, the stages with their kind, the exit codes and probes of the optional tools.
  `native export` and `postcal` keep `<output>/status.json` with a heartbeat; SIGTERM or `<output>/control/cancel`
  cancels them. Exit code 3 now means cancelled only: a failed measurement or an incomplete post-layout calibration
  exits with 1 (was 3). `--command-wrapper PREFIX` / `VCO_COMMAND_WRAPPER` runs Virtuoso and Spectre under the
  caller's lock prefix in place of the site `sim_lock_command`. See docs/TOOL_INTEGRATIONS.md.
- `active-cells.json` carries `schema: ds.active_cells.v1`; its fields and the extracted `av_extracted` view the
  extraction tool writes for `native netlist-post` are documented in docs/INTERFACE_V1.md "Active cells".
- `ds.flux_handoff.v1`: `ds_handoff.geometry` is `none` (was `flux`), the value Flux reads as a hand-off without
  geometry.
- Layout-support project keys for the external layout tool's column layouts (docs/SCHEMATIC.md "Layout-support
  project keys"): `capacitor_unit.scale_axis` / `main_only` / `aux_nh`, `aux_capacitor_unit` and
  `layout.gm_src_decap` (a generated MOM `CGMSRC`). All default off: existing designs generate byte for byte as
  before. The UI keeps these keys when the bank unit fields are edited.
- Cross-tool rules are warnings (docs/NATIVE.md "Cross-tool checks are warnings"): native export and netlist-post no
  longer refuse a stale or unchecked EM result; they record `em_status` (`unknown` without Flux) and a warning. An
  interface whose magnet structures differ from the selection is exported with `passive_selection.applied:
  mismatch` and the differences as warnings. `launch native export --no-cdf-preflight` skips a CDF preflight that
  cannot run, with a warning; the preflight failure names this escape.
- fmp features come from `fmp info --json` (its capability list) instead of reading fmp's source files; an fmp
  without `info` is probed through its CLI help, with a warning (docs/PASSIVE.md "fmp features").
- cds.lib parsing: `#` / `--` start a comment only at the start of a line or as a stand-alone word outside quotes
  (native export library lookup, work-library list and its mapping fingerprint). `./#models` was cut to `./` and a
  quoted path with `#` dropped its library. The unused non-grid-snapping `hierarchy.canonical` / `section_hash` are
  removed (`interface_v1.section_hash` is the interface hash).

## v1.3.7

- Work library transaction: each native run starts by recording which of the export's cells exist
  (`cell-transaction-*.tsv`); a failed build moves aside only the cells this export created, while their folder is
  the one it made. A same-name cell made by someone else after the replacement was agreed is never moved: it stops
  the build before anything is written, and the rollback leaves it and names it (`rollback.left_alone`, warning,
  `rollback.log`). The build no longer deletes cells itself.
- Every cell and view a native export writes is listed before writing (receipt `planned_writes`), the split and
  model-view auxiliaries (`_SNP`, `_SNP_OPEN`, fmp helpers, `_FIT`, `_QM`) and the config views included; existing
  ones are part of the replace confirmation, the backup and the rollback.
- The post-build check follows that manifest: every required view must exist and open (a symbol-only cell fails),
  and each config view is read back as saved (top, view list, stop list, bindings). A binding to the Active
  `av_extracted` view of config_post is reported as pending the extraction (`symbol_consistency.pending`).
- `refresh-virtuoso.il` reloads only the cellviews the build wrote, and only in a session whose library is the work
  library's physical path.
- Tail resistor array: a series chain whose terminals are offset sideways (a `res_tail` master with shifted pins) is
  drawn with orthogonal dog-legs instead of diagonal wires that failed the build.

- Device discovery runs by itself once the work library locks the PDK: a read-only Virtuoso batch in the background
  fills the device rows' library and cell lists, cached per PDK and `cds.lib` (`~/.vco-design-studio/device-discovery/`).
  The button, in the folded Library and PDK detection section, is now **Re-discover devices of the workspace**.
  One background worker per PDK and `cds.lib`: repeated clicks attach to the running one, a discovery for another
  work library cancels the earlier one, at most two live at once, and the wait for the site `sim_lock_command` is
  bounded (15 min). Closing the window cancels it and kills the Virtuoso child's process group (also at interpreter
  exit), so no background Virtuoso outlives the Studio. Reopening a project whose PDK is locked starts the discovery
  too. The cache is valid only while the effective library mapping is unchanged: a fingerprint of `cds.lib` and every
  file of its INCLUDE chain (contents, size, mtime) and the libraries they resolve to, so an in-place edit of
  `cds.lib` discovers again.
- Symbol / schematic consistency after every native build: for every generated cell the symbol terminals equal the
  pins of each schematic view (names, directions, bus widths) and every instance connects every terminal of its
  master to an existing net of the right width (Virtuoso readback of `cv~>terminals` / `instTerms`). A mismatch fails
  the build with a clear message and restores the library; the receipt records `symbol_consistency`. Other cells of
  the work library that instantiate a regenerated cell with connections that no longer match (a testbench, the
  Active / Passive cells of an earlier split export) are named in a warning each (`symbol_consistency.users`).
- Regenerating into the same work library: the library on disk was consistent, but a Virtuoso session that had the
  replaced cells open kept the old symbols in memory (instance masters stay loaded after their window closes), so a
  reopened parent schematic showed old symbol terminals that no longer matched the new pins (register width, tail
  array, removed VDC, magnet GND pin, split). Each build that replaced cells now writes `refresh-virtuoso.il` (receipt
  `virtuoso_refresh`) and names `load("...")` for the CIW in the log, the status bar and on stderr.
- Schematic placement: Active_TOP puts every instance on one central vertical axis, ordered top to bottom from the
  supply to ground (PMOS tail, PMOS core, arrays, fixed capacitors, NMOS core, source-node blocks, NMOS current
  source / tail array); pins stay label-only in the left / right columns. Fixed capacitors are drawn across the
  axis with the P-leg net on the left. TR_N / TR_P are drawn as evenly spaced bit columns, MSB left to LSB right:
  control tap (and gate inverter) on top, series resistors in the middle, bypass switch at the bottom, switches on
  one row carrying the chain R -> S; a resistor's bulk stub leaves through the nearest edge of its symbol. The
  connectivity matrix test checks these placements for every structure (binary and thermometer arrays).

## v1.3.6

- Schematic connectivity: every net of every cell is one connected piece (drawn wire or same-name label) for all
  structures, with and without the tail-resistor array. Fixed: the substrate pin of a 3-terminal PDK resistor in the
  switched-capacitor unit was not drawn ("RBP.b (VSS) is unconnected", "VSS is split into 7 unnamed pieces"); the
  generic placeholder geometry put an extra MOS terminal on the gate pin; a pin escape could run over another pin
  and a pin boxed in by the pins of its own master had no escape (it now steps half-way and turns out of the device).
  New test matrix over every structure x tail_r x 2-/3-terminal passives x extra MOS terminals x PMOS symbol drawn
  like an NMOS x bank style x logical split, with generic and synthetic probed pin geometry.
- Hegazi voltage with the tail-resistor array: the new node between the tail inductor and the array is `TAIL_N`
  (was `TAIL`, which Virtuoso renamed next to the control bus `TAIL<k:0>`: native connectivity mismatch). The
  connectivity check now rejects a scalar net with the base name of a bus in the same cell.
- Hand off to Flux: a Flux that cannot start is no longer silent. Its output goes to a launch log; an early exit
  shows "Flux did not open" with the command, exit code and the tail of its stderr and launch log (dialog + log;
  `--open-flux` exits 1). The `--design` path is absolute, a Flux folder without `launch.sh` runs with the Studio's
  Python (never a bare `python3`), and versioned sibling folders (`flux-studio-1.3.3`) rank newest first.
- PDK-set values of non-scaling parameters (e.g. a MOS length 60n -> 180n) are adopted silently: an INFO log line
  and the receipt's `notes`, no warning, dialog or status-bar note. Changed scaling values keep their warning.
- Design tab: the circuit modules (gm core, main / aux capacitor array, tail resistor array when enabled, inductor /
  ideal passives) are collapsible sections, all collapsed by default. Each header shows the module's key numbers
  (C_LSB / C_total, R_LSB / R_total, L / Q, the gm W / L); an expanded module lists its bound devices, one line each
  (role, cell, first / second scaling parameter, PDK value, fixed parameters) with **Settings…**.
- Device settings dialog (one window per device): the first and second binary-scaling parameter, and every CDF
  parameter of the bound master (prompt, units, the value written for bit 0, editable). The PDK's CDF callbacks run
  on the edited values in the background when a workspace is attached; the dialog shows the PDK's values and any
  clamp as a warning and never blocks. Edited fields are stored per module and device in the new project key
  `device_parameters` and applied by the generator, the Studio netlist and the native export to every bit; the
  per-bit scaling parameters stay the scaling's. Projects without the key are unchanged.
- The tail resistor array's ideal LSB field (`tail_r.r_lsb_ohm`) is no longer on the Design tab (the array uses PDK
  devices); the value stays in the project file and `launch project-edit --set tail_r.r_lsb_ohm=...`.
- A boolean CDF field is written as a boolean property and a `TRUE` / `FALSE` readback equals a written `t` / `nil`.

## v1.3.5

- Model discovery searches the `models` / `model` folders up to five levels deep in a preferred order (Spectre
  folders, the newest dated or versioned folder, entry files such as `toplevel.scs`, hspice-only files last) within a
  time and file budget instead of keeping the first 300 files of a sorted list.
- An entry model file that only includes sectioned decks (`include "deck.scs" section=tt`) is accepted: its sections
  are the referenced ones, and the binding lists each deck with its nominal section (`tt`, `tt_*`, `typical`, `nom`).
- A model file chosen in the file picker is remembered per PDK and reused without asking again until a file of the
  choice is no longer readable.
- PDK CDF callbacks never block generation or the native export. A parameter that is not a scaling parameter (a MOS
  length the PDK allows only at its own value, e.g. a seed length below the PDK minimum) is adopted from the PDK,
  logged and recorded in the receipt and the project (`cdf_parameter_overrides`), so the Studio netlist matches the
  OA (the preflight now also probes the PDK devices outside the arrays); a failing length callback takes the CDF
  default length. A scaling value the split cannot keep is adopted with
  its bit-weight error. Without an exact split the closest legal one is used and its bit-weight error is warned.
  The final array readback warns instead of failing.
- Values written to CDF fields are clean SI text (`60n`, not `6.000000000000001e-08`); the array UI shows the same
  form. Comparisons keep their relative tolerance.
- Class-B NMOS and CMOS have a tail resistor attach point (NMOS sources to VSS; CMOS the NMOS side only, its PMOS
  top current source stays). The Tuning controls checkbox appears for both; Class-B tail still refuses it. As the
  reference baseline, Class-B offers it as a designer option only (`design_recipe.tail_r.auto_stage: false`):
  autosize does not add the tail-code stage by itself. Pack selftests cover both variants with the array.
- Topology tab: with the tail resistor array on, the drawing shows `RTAIL_N` / `RTAIL_P` (and the Lim link
  capacitor) between the core sources and the rail for every structure that supports it, and follows the checkbox
  live. The drawing passes the same connectivity check as the base drawing against the generated schematic.
- Tuning array units: the tail switch rows also offer the switch's width and length CDF names (like the capacitor
  array switches), so a width or length sizing follows the bit weight; before only finger and multiplier counts were
  offered.
- Tuning array units: a parameter the PDK's CDF callbacks change on a device of a row (probe readback) is shown as a
  warning on that row; it never blocks generation or export.

## v1.3.4

- Callback-derived totals: a master whose CDF netlists a total (total width from fingers x finger width, total
  multiplier from m x array counts) under the per-unit Spectre name is sized by the per-unit field; the netlist and the
  native netlist check carry the product (`derived_parameters`). Bindings resolved earlier are repaired on use.
- Capacitor count parameters (`m`, array counts) can be the second sizing parameter. Splits land on the
  manufacturing grid and keep every bit exact; MOS fingers on an even-only step keep the total width. The array
  probe stores only verified limits, reads the manufacturing grid, finger parity and tied fields, and accepts a
  length the CDF only snapped to the grid.
- Resolve terminals and CDF keeps confirmed mapping edits, fin rules, declared limits, the user override file and the
  separate aux / tail device choices.
- The array preview names the bit and limit an edit breaks and keeps the preview without the edit.
- **Tail resistor array** checkbox in Tuning controls, with LSB and style, for structures whose pack declares a
  tail attach point. `launch project-edit --set tail_r=on|off|{...}` and `--set tail_r.<field>=...` work. Confirming
  the Passive structures dialog keeps the array. Switching it off also drops `array_scaling.tail_array`.
- The Passive structures dialog has no geometry: no sizes, size modes, footprint fitting or quick-model run. It
  keeps the structure, port layout (leg side), PGS / GND ring switches, the topology's centre taps and the ports with
  their roles. Sizes are set in Flux. Older projects with magnet sizes still load; the sizes are ignored and one
  log line names them.
- The Flux hand-off `ds.flux_handoff.v1` carries no geometry: structure, switches, port layout, ports and roles,
  work library, EM frequency hint and technology id. Importing an EM compares the structure and switches with the
  selection; sizes chosen in Flux never count as a difference. **Adopt Flux structure…** replaces
  **Adopt Flux geometry…**.
- EM import without Flux metadata reads the Touchstone port names (comment lines, an EMX command line in or beside
  the file, an EMX log header), shows the file's port order and maps it to P / N / CT. A declaration that
  contradicts the file is refused, and nothing is proposed when the file names no ports. GND_PGS / GND_RING follow
  one protocol: held at 0 V, never S-parameter ports.
- The VDC pin exists only for structures whose devices use the bias (tail / top current source, gate bias).
  Class-B NMOS, Murphy, Lim, Du and Hegazi voltage have no VDC pin in the symbol, netlist, OA or TB request, and
  the Studio testbench has no bias source for them.
- **Measure HB and noise** logs f0, power, PN and the positive FoM.
- Find VCO TB Generator in versioned sibling folders by content, remember the folder chosen in the dialog, and
  accept the folder that contains the release with one OK.
- Replace `{library}` in the site `sim_lock_command` in every native call (build, CDF probe, discovery, Flux
  launch, TB Generator), not only for the TB Generator.
- Ask about replacing work-library cells only after every check has passed, and list only the cells the build
  writes. A failed build restores the previous cells and removes partly written ones. After a regenerate, list
  the cells the design no longer uses and offer to move them out of the library.
- Replacing work-library cells is transactional: each successful move is recorded and a failed move restores only
  the cells already moved; a rollback after a failed preparation leaves untouched cells in place.
- Cells offered for removal come only from the generated-cell record of the previous verified build
  (`.vco-studio-generated.json` in the library); hand-made cells named like the design are never offered, and
  references are checked again on disk right before the move.
- EM import trusts port names only from the file itself or from a sidecar tied to it (its name on the EMX command
  line); an unrelated `emx.log` no longer orders the columns.
- An EM run whose command line leaves the GND_PGS / GND_RING pin of a switched-on PGS / ring floating is imported
  as reference only (protocol mismatch) and cannot be enabled or accepted.
- Resolve terminals and CDF keeps one source per Spectre field: a user-confirmed mapping wins over a derived total
  of the same field, and the log names each conflict it resolved.
- Comboboxes change with the mouse wheel only while focused; the wheel scrolls the panel otherwise.
- Hide the MOM finger and aspect fields when the array capacitor is a MIM, and state that explicit unit sizing
  overrides the array construction.
- Put run products of a Studio session under its runtime folder instead of `./vco-runs`.
- Log the completion or failure of every background task, including Resolve terminals and CDF.
- The status bar and the Device binding page read the same binding state.
- SIGTERM closes the Studio (after cancelling a running task).
- The Passive structures dialog fits a 1600 px screen.

## v1.3.3

- Choose a second count parameter for each tuning-array device. When an observed or declared PDK limit would
  clip the first parameter, use the smallest exact split that fits both parameters. The Design page and the
  native receipt show the affected bits. Native export checks the sizing in scratch before building the cells.
- Tail resistor code values sum the selected resistor segments. Code 0 is 0 Ω in the resistor network.

## v1.3.2

- Native export runs PDK CDF callbacks and records the requested and actual instance dimensions, R/C values, and
  callback errors. Review changed values in the Studio log and adopt them into the project when applicable.
- The Design page uses background PDK value probes for tuning capacitor LSB and all-on capacitance, tail
  resistor codes, and device parameter previews. Values stay marked as estimates while a probe is unavailable.

- Bind the tail resistor array's bypass switches and resistor independently. Edit its bit-zero sizing and
  per-bit scaling from the Design page, and see the estimated resistor LSB and all eight code resistances
  for each tail side.

## v1.3.1

- Choosing a work library recognizes and locks its PDK. A background scan registers technology libraries from the
  workspace and reads terminal and CDF mappings on first use when Virtuoso is available. Use `launch worklib bind`
  for the same workflow from the command line.
- Work-library switches replace the model list. Legacy user bindings that captured Studio example models are repaired
  from the PDK, with a backup. A file picker handles models that discovery could not find.
- **Generate** writes the circuit files and builds native cells in the selected work library when the runtime is
  available. Parallel devices in scaled capacitor units are retained in the schematic.

## v1.3.0

- **Active / Passive split.** `launch native export --hierarchy split` writes TOP with Active_TOP on the left and
  Passive_TOP on the right; `--no-layout` gives the logical split without a layout interface. Passive_TOP carries the
  per-magnet views (ideal, quick, em, em_fit, nport) and the no-layout pre-simulation (one port at the leg end, the
  other taps shorted).
- **Interfaces for other tools.** `--interface` reads a `vco.interface.v1` from an external layout tool; `--snp`,
  `--segmented-fit`, `--decap-from`, `native netlist-post`, `postcal`, the optimizer run profile (`launch to-layout`,
  **Design hand-off** page) and the Flux hand-off. The layout generator itself is a separate tool, not part of the
  Studio. Contract: docs/INTERFACE_V1.md.
- **Structure packs**: Class-B, Du, Guo, Hegazi, Lim and Murphy schematic packs (all variants).
- **VCO TB Generator.** Advanced tools → **Open VCO TB Generator** (or `launch tb`) exports the DUT into the work
  library and opens VCO TB Generator (found next to the Studio folder, or chosen once) with a `vco.tb-request.v1`.
  One click there writes schematic, config and maestro of one TB cell in the same work library. Supply, bias,
  temperature and default codes are set in the TB Generator; the Studio keeps the design frequency.
- **Tuning array units.** For the chosen array construction each device (MOS switch, capacitor, bias resistor) shows
  the parameter that scales, its real CDF name from the binding and its value; a list picks another parameter
  (e.g. fins instead of fingers). Stored as `array_scaling`, used by the netlist and the native export.
- **Ideal passive configuration.** The capacitor LSB is read from the device's capacitance parameter when it has one
  (otherwise a rough estimate), the tank's differential capacitance with every bit on gives the ideal inductance at
  the design frequency; L (nH) and Q are editable and used by the ideal tank.
- **Array switch** is chosen with the per-module devices on the Device binding page (the separate list is gone).
- **Readable schematics.** Inputs and supplies in a left pin column, outputs on the right; Active_TOP top to bottom
  with the P side left and the N side right; CT unit cells mirror-symmetric (control on top, inverter, bias resistors,
  switch, capacitors left and right). Pins are not wired: they join the circuit by net name. Every multi-bit control
  is one bus pin at every level (`MAIN<n:0>`, `AUX<m:0>`); bit nets are `MAIN<k>` in OA and netlists (mapping to the
  Studio's Spectre names in docs/NAMING.md). The circuit graph draws the same placement as the native schematic.

## v1.2.4

- Devices by circuit module: a binding's `module_roles` overrides the global roles per module (`gm`, `array`,
  `aux_array`, and `bias`, `driver`, `tail_array`, `fixed` for later rows), by slot (`array.switch`, `array.cap`,
  `array.res` ...). The aux array falls back to the main array, every module to the global roles. The module of a device
  comes from the graph structure in one place (`vco_studio/modules.py`); generation gives each device of an overridden
  module the binding role `<role>@<module>`, so the netlist, the native export and the CDL use its master and parameter
  map. Bindings with only global roles are untouched: the same netlist, `graph_hash`, `physical_identity` and
  `binding_hash` as v1.2.3 (tested against the v1.2.3 values of the example); `module_roles` is not identity by itself.
- Device binding page: the device rows are grouped by module (gm core: nmos, pmos; main capacitor array: switch,
  capacitor, bias resistor; aux capacitor array: same as the main array until separated; inductor / transformer: the
  ideal analogLib inductor, fixed). Each row is a cell of the device library (view `symbol`); MOS rows have a Vt list
  with the tiers that exist for that cell. **Resolve terminals and CDF** reads each master once. Ideal inductors,
  capacitors and resistors are always analogLib; the Studio writes `roles.ind` itself.
- New-PDK device guess per module with generic name rules: MOS = n / p with a MOS word, a Vt tier or a digit; never
  thick-oxide I/O devices or masters named with more than four terminals; gm prefers RF, the array switch the lvt tier;
  capacitors and resistors prefer 3-terminal versions, then 2-terminal / unsuffixed ones, RF first.
- 3-terminal passives: a third CDF pin that is a substrate / bulk pin is recorded as `bulk_terminal` and wired to the
  ground net of the device's cell (`graph.json` `tied_terminals`); the Spectre netlist writes it when the component's
  `termOrder` lists it, the native schematic always, the CDL when `cdl.terminal_order` lists it (an `R` element as its
  third node, like auCdl; the auCdl comparison checks it). 2-terminal passives are unchanged.
- MOS masters with more than four terminals: the extra terminals are recorded as `extra_terminals`, the role stays
  unresolved and the Studio asks before wiring them (to the cell ground); generation refuses an unconfirmed device.
- Native schematic layout: placed devices keep their binding role, so a device whose master differs from the plain
  role (a per-module device, a 3-terminal resistor) gets every pin wired (found on a real 180 nm workspace).
- Without a configured native runtime profile the Studio uses the `virtuoso` / `ocean` on `PATH` or under `$CDSHOME`
  (`pdk.auto_profile`); a clear error says what to do when none is found.

## v1.2.3

- New PDK straight from the work library: when no registered binding declares the library's technology library, that
  library is taken as the device library. The device rows are filled from its cells (read from the library folders,
  no Virtuoso: nmos / pmos / cap / res guessed, RF devices preferred), and a Spectre model file found in a `models`
  folder near it is proposed. After "Resolve terminals and CDF" the binding is saved as a registered PDK named after the
  technology library in the user binding folder (`~/.vco-design-studio/bindings`, or `$VCO_USER_BINDINGS`), and the work
  library matches and locks it from then on.
- Device binding page: library and PDK detection (work library, registered PDKs, device discovery) is folded behind the
  **Library and PDK detection** button with a one-line summary; the device rows, model files and parameter mapping stay
  visible. The duplicate workspace path field is gone (the work-library panel holds the one cds.lib path).

## v1.2.2

- The workspace mapping is found by itself: `cds.lib`, `cds.lib.<x>` or `cds_<x>.lib` (backup copies ignored) in the
  folder holding the Studio folder, the Studio folder or the current directory; the file dialog accepts the same names.
  With one design library in the workspace it is taken as the work library.
- INCLUDE / SOFTINCLUDE files that are missing or not readable by the user are skipped with a note instead of stopping
  the load; only the chosen work library has to be readable.
- Every device-binding setting of the Device binding page is folded behind the **Device binding settings** button.

## v1.2.1

### Work library and PDK lock
- `launch worklib libs|set|show` and the **Work library** panel of the Device binding page: a project binds one
  library of a Virtuoso workspace (`cds.lib` with INCLUDE / SOFTINCLUDE / UNDEFINE, quoted paths, `$VARS`). Stored as
  `work_library` in the project; a site default may be given as `work_library` in the site JSON.
- The technology attachment is read from the library's `data.dm` at once, and by a read-only Virtuoso batch through
  the user's native runtime profile (site `sim_lock_command` prefix when set; `pdk.run_skill` takes a `lock` argv
  prefix). With a site lock the check is not started automatically when a library is picked (button only). It is matched only against the registered bindings: `technology`, device libraries, `pdk.aliases`, id.
  Ambiguous matches lock nothing. A matched PDK is loaded and locked; changing it asks first. No match offers the
  onboarding.
- Native export writes into the work library; existing cells are refused unless confirmed (UI) or `--overwrite`.
  `launch native export` defaults `--library` to the project work library.
- Flux hand-off: `design.library` = the work library, `ds_handoff.workspace`, and `TFGEN_WORKSPACE` /
  `TFGEN_CDS_LIB` / `TFGEN_LIBRARY` for the Flux GUI (needs Flux Studio v1.3.1+ to load the library; v1.3.0 ignores it).
- `demo_a` gained the fictional alias `example_tech`; `examples/make_work_library.py` writes a fictional workspace whose library
  `MY_VCO_LIB` is attached to it.

### Site lock for Studio-started EDA children
- With a site `sim_lock_command` (a generic argv prefix), Discover devices, Resolve terminals and CDF and the
  work-library check run their Virtuoso child under it; the timeout counts from the moment the lock is held.
- The native build and the analysis tools started from the Studio hold the lock once for the whole run
  (`runner.site_locked`: one helper child under the lock; waiting is logged and can be cancelled); children inside
  such a block do not queue again. Without a site lock nothing changes.
- The Flux start message says when Flux starts under the site lock and may wait for a free slot.

### Parameter recognition
- `data/pdk_param_aliases.json` (`vco.pdk-param-aliases.v1`, generic names only) and `vco_studio/pdkparams.py`: CDF
  parameters of mos / mom / mim / res masters are scored by name, prompt (head noun), units, value kind, default range
  and Spectre simInfo; one CDF parameter per canonical parameter; matches below 0.7 and prompt-only matches are flagged.
  `pdk resolve` / `onboard` read CDF prompts and units and record `parameter_recognition` per role; recognition only
  adds parameters the exact aliases did not find.
- FinFET: `nfin` and `nf` are separate; a role's `fin` rule (`w_per_fin`, rounding, min / max, `keep_w`) converts the
  per-finger width to fins for the netlist, the native schematic and the netlist check. Resolving a FinFET master
  without the rule leaves the role unresolved with what to add; `pdk check` reports an incomplete rule. Roles without
  it are unchanged.
- **Device parameter mapping** table (double-click to edit, Save binding, Save as user override); overrides in
  `<runtime>/pdk-param-overrides/<pdk>.json` are applied when the registered PDK is loaded.

### Main window
- Pages: Topology (first; a new structure opens there) -> Circuit graph -> Devices and nets -> Advanced tools
  (optional, folded). `launch gui --page topology|viewer|devices|guide|tools`.
- `vco_studio/graphview.py`: the packaged hierarchy cell by cell as a channel layout in which every net is a drawn
  wire (checked pin by pin), cards with the PDK device / ideal primitive / Flux structure and model tier, a details
  panel with terminal nets and every parameter (value after the fin rule, CDF and netlist names, `[confirm]` flags,
  mapping source), ideal shorts as taps on the wire (or as devices), array bits on one row, names shortened with hover
  text, fit window / fit width, debounced redraw of the draft and the generated design after Generate.
- Devices and nets: tree table of the hierarchy; double-click opens the row in the circuit graph.
- Structure notes…: the former Architecture guide tab (concept diagram and text) is a formatted dialog of the
  Topology page.
- Advanced tools: grouped with one line of purpose per tool; results and receipts always visible.
- Side panel: Merge into registered binding and Check capabilities on separate rows (the second was cut off).

### Tests
- New: `tests/test_graphview.py`, `tests/test_pdkparams.py`, `tests/test_worklib.py` (synthetic CDF data, synthetic
  workspaces; the test-only binding `demo_b` declares the fictional technology library `demo_b_tech`); `test_ui.py`
  covers the page order, the guide dialog, the folded tools and the circuit graph.

## v1.2.0

### Structure packs
- Structure families now come from installed packs (`pack.json`, schema `vco.pack.v1`): `launch pack list|info|verify|install|remove|export|new` and the Studio **Structure packs** dialog (install from a folder or zip, verify, remove, refresh without restart). Pack roots: `$VCO_PACKS_PATH`, site `packs_dirs`, bundled `packs/` (`VCO_PACKS_BUNDLED=0` disables it). `verify` checks the schema, `files_sha256`, the declared files, `api.ds` and regenerates the selftest projects (generator only). Packs with Python hooks install only with `--trust-code`. See `docs/PACKS.md`.
- The repository bundles one synthetic example pack, `packs/schematic/class_b` (variants `nmos`, `tail`; fictional values), with a selftest on the example binding.

### PDK registry and portability
- PDKs are the installed bindings: `$VCO_BINDINGS_PATH`, site `binding_dirs`, `data/pdk_bindings/`. A binding declares its `pdk` block (id, aliases, default VDD) and supply fields; the spec default VDD and the supply levels come from the binding.
- `launch pdk list|check|onboard`: capability report per purpose (register, netlist, simulate, fabrication, MOM, tail resistor, native, CDL, LVS) with what to fill, and onboarding from a Virtuoso workspace merged into a similar registered binding. The Studio has a **Registered PDK** row, **Merge into registered binding** and **Check capabilities**.
- `pdk check` resolves model include paths like the generator (site tokens such as `@repo/`); a readable placeholder file passes `netlist` and is reported as `models.content: missing` for `simulate`.
- Free-VDD design levels never exceed `vdd_max`: `pdk check` reports a `vdd_design.max` above it as missing, and generation clips the level grid (`design.clipped`). The example binding's design range is 0.9-1.1 V. PVT supply offsets are separate test conditions.
- Device-dependent prediction coefficients come from the binding's optional `calibration` section (`osc_power`, `tail_stage`); without it the oscillating-power prediction is off and the tail stage plans no wider realization (docs/BINDINGS.md "Calibration").
- Design identities use logical model references and the model include closure, not file paths. A PDK whose binding does not declare a magnetic fit calibration gets no `schematic_fit` / `config_fit` views.

### Magnetic structure selection
- **Passive structures…** dialog and project field `magnetics` (only user-set values) choose the structure of every inductor / transformer cell within its class. `launch passive status|list|show|check`; `launch project --set magnetics.<cell>.<field>=...`.
- Centre taps are fixed by the topology; a magnet cell has a GND pin only with a ground shield or ring (magnetic port revision 2; flat export: VSS).
- Optional Flux Studio link (Flux Studio v1.3.0 or later, which ships `flux_api.py`): discovery (`$VCO_FLUX_PATH`, site `tools.flux`, sibling folders), presence check and graceful fallback to the pack defaults (without Flux `passive check` exits 1 and `passive handoff` exits 2).

### Per-magnet pre-simulation models
- `simulation.passive_model` selects ideal / quick / em / em_fit per magnet; `launch passive model|handoff|import-snp|fit|adopt`. Touchstone imports are checked (ports, roles, reference, passivity, band, technology); a geometry that differs from the design is a warning that `--accept` confirms.
- Native export `--magnet-views nport|fit|quick|both|all` writes per-magnet model views and configs on the packaged hierarchy.

### Other
- Core flow, generator, fabrication, naming and native export brought up to the current framework (design recipes from packs, MOM / MIM capacitor kinds, bank styles, tail-resistor array, solver budget, step registry). Export into an existing library is allowed; existing cells are protected unless `--overwrite`.
- User-facing text of the new dialogs and commands is English and the dialogs use the RF-FIELDWORK theme.
- Derived packaging (a structure without a packaging spec) names a single magnet cell `L_TANK` / `IND_TANK`, like the packs.
- Phase-noise guidance proposes the other variants of the same family when no other family is installed.
- Tests keep their temporary files in one folder removed at the end of the run; test-only fictional bindings live in `tests/fixtures/bindings`.

### Incompatible changes
- The example bindings `demo_b`, `demo_c`, `demo_d` and `examples/bindings/` are removed; the only shipped binding is `data/pdk_bindings/demo_a.json`. The site key `bindings` (name -> file) is replaced by `binding_dirs`. Migration: put your binding files (with a `pdk.id` block) in a folder and list it in `binding_dirs` (or `$VCO_BINDINGS_PATH`); refer to them by that id.
- `data/baselines/` and `examples/schematic-pack/` are replaced by the bundled pack `packs/schematic/class_b/`. Migration: move your own packaging specs into a pack (`launch pack new <family>`) or keep using `VCO_STUDIO_SCHEMATIC_DIR`.
- Bank switch choices are `nmos`, `switch_lvt` (a `bank_switch_role` the binding declares) and `rf_lvt_constructed`.

## v1.1.1

- Topology drawings: dot (same-polarity) marks on coils are now checked against the signed mutual couplings of the
  electrical graph (`topology_view.dot_check`, part of `launch topology check`): two dotted windings with k > 0 must
  have their dots on the same terminal, with k < 0 on opposite terminals. A wrongly dotted drawing fails the check.
- README: a section and a picture gallery for the VCO Structure Lab, an online tuning bench where the five structures
  can be compared and tuned in the browser (https://rf-fieldwork.pages.dev/vco-lab/?lang=en).

## v1.1.0

- Schematic packaging (`vco_studio/schematic.py`, `docs/SCHEMATIC.md`): every generated design is packaged into a reusable hierarchy with readable instance names and drawn symbols — one-turn winding inductor symbols whose pins stay compatible with an EM n-port view, cross-coupled gm, bias, switched-capacitor arrays, units and inverter — and a top-level plan. Per-variant packaging, plans and topology drawings come from user-provided structure packs (`VCO_STUDIO_SCHEMATIC_DIR`, example in `examples/schematic-pack/`); without a pack the packaging is derived from the circuit graph and laid out automatically. A flattened-netlist equivalence check and a geometric connectivity check run before any OA is written.
- Native export uses the packaged hierarchy, lays out with the pin geometry probed from the masters (and bound views) of the resolved binding, writes real wires, labels and symbol shapes, verifies the OA readback and the native netlist, and fails on error-severity schematic check markers.
- The equivalence check compares effective (hierarchy-resolved) parameters and the partition of terminals into nets, so an unconnected module port or a changed override is reported. Register widths other than the drawn plan get automatic bit pins and stubs; array symbols keep their power and signal pins in place for 1-9 bits.
- New commands: `launch schematic describe|check|preview` and `launch topology check|render`.
- New "Topology vs paper" page: a paper-style drawing (from a structure pack) whose device labels are schematic instance paths (checked against the packaged schematic), beside the citation, figure number and page of the source paper (`data/papers/index.json`). Figure images are not distributed; point `VCO_STUDIO_PAPER_FIGURES` at your own crops.

## v1.0.0

- First public release with five topology families, CLI and agent workflow skills.
- Apply the RF-FIELDWORK VCO theme, dark circuit plots, explicit status feedback and an offline example entry.
- Replace machine profiles, device bindings, measured evidence and private reference geometry with user configuration and synthetic fixtures.
- Document offline versus user-provided EDA capabilities in English and Chinese.
