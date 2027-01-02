# Automatic design: changelog

Versions of the automatic design (`./autodesign --version`). Design Studio keeps its own `VERSION` and `CHANGELOG.md` at
the repository root.

## Unreleased

- `describe --json`: command keys as typed (`step run`), stages with a role, `open`; the window also opens a task by its
  `freeze.json` or `delivery.json`; it appears in English when the site profile says `ui.language` `en`. The freeze and delivery records name `block` and `design_id`.
- A new design task is judged on the band its layout will leave: `layout_estimate.py` predicts the frequency after layout from the
  measured one and the parasitic elements of the array switches, by default a general estimate from their width and length
  ([docs/METHODS.md](../../docs/METHODS.md), "Layout estimate"). It is used by the array pre-tune, presize, the three codes, the
  PVT band and its raises, and the ranking of variants; the measured band stays beside it (`pre_layout`). The delivery chain is
  unchanged. `run --layout-context FILE` (`ic.layout_context.v1`) uses the elements of a layout instead,
  `--set cell.layout_estimate=false` switches it off. A task begun before keeps its judgement, and so does `autosize`.
  `step layout --task T [--post RESULTS.csv]` compares it with a post-layout measurement; the design folder in `artifacts.json`
  has it in `facts.layout_estimate`, the delivery report in "After layout (estimate)".
- A new design of a PDK with pre-layout model options (docs/NEW_PDK.md section 7) uses them, a design with a layout context whose
  elements hold the contacts against the gate (`includes: ["contact_gate"]`) does not. **Its readings differ from those of an
  earlier design of the same PDK**: disconnected array units have more capacitance, so the band is narrower before layout too.
  A design begun before keeps what it had. The seed step records what was applied (`pre_layout_models`) and that the lookup
  readings of a seed were taken without the options; an evaluation says when they were asked for and are not in the netlist.
  `cell.layout_estimate` does not touch them.
- The replaceable parts of a design (`slots[]` of `packaged.json`: main bank, aux bank, tail resistor array) are designed by
  strategies too: the slots `component:bank`, `component:aux_bank` and `component:tail_r`, one strategy per implementation
  (`bank.binary`, `aux_bank.binary`, `tail_r.binary`). Another kind of array needs a registered strategy and no change of
  the flow ([docs/PACKS.md](../../docs/PACKS.md), "Part strategies"). No design result changes.
  - A part whose implementation has no strategy stops the first step that needs it with exit code 2; nothing is written and the
    state stays at that step. `tail_r.thermometer` is known and refused: the testbench cannot drive it.
  - `--use component:tail_r=none` leaves the tail array out of the gain recovery; `--use component:bank=...` names another
    registered strategy.
  - The three codes and the code lists of the delivery follow the registers (bits, encoding, polarity) instead of one binary
    main code.
  - The cell record has `components` (part: strategy); `step list` shows the parts per step, `describe` lists them in
    `capabilities.component_slots`.
  - Moved, unchanged: `autosize._bank_pretune` to `bank_binary.py`, `_aux_*` to `aux_bank_binary.py`, `_tail_*` and `TAIL_*` to
    `tail_r_binary.py`.
- `T/artifacts.json` (`ic.artifacts.v1`) is written last by `run` and `step run`, also for a failed or cancelled run; its `result` is
  `pass`, `constraint_fail`, `infeasible` or `failed`. `status.json` names the tool `autodesign` and has `last_failure` (`kind`
  `retryable` when the same command may go on).
- The deliver step writes `T/accept/`: result table, bias record, measurement plan, acceptance checks. `step artifacts --task T
  [--measure-missing]` does it for a task delivered earlier, or for a copy of one.
- `run --until STEP` on a design that is already behind STEP ends at once with exit code 0; before, it went on to the end. A
  structure other than the task's, an unknown `cell.<key>` or a value it does not take, and a run on a copied task (its state names
  the folders of the original) are refused with exit code 2.
- The solver budget ending in a variant of the explore step no longer ends the flow of a design that passes: the design is kept,
  the step is `ok` with the diagnosis `BUDGET_STOPPED` and names the variants it did not evaluate, and the delivery chain runs. A
  design that does not pass ends the cell as before.
- A run that goes on after a retryable failure and succeeds ends with exit code 0; before, the old failure stayed in the state.
- Every measurement of the design steps and of the delivery chain goes through the two entries of the measure layer: the
  tests of the VCO TB Generator (`measure.tb.run_tests`) and Tank Scan Lab on the design's testbench
  (`measure.scan.scan`). Tools: VCO TB Generator 1.5.6 (1.5.8 for a project with HB oversampling, which new projects have),
  Tank Scan Lab API 1.3. The measurement code this replaces is gone.
  - The bank pre-tune measures with `BANK_AC`, the bias replica of a PVT condition with `BIAS_DC`, the CM tables of the 2f
    step, the DM resonance of the ratio design and the CMR network design with `CM2F_AC` and `OSC_HB`, every HB / PN point
    with `OSC_PN` / `OSC_HB`, the start-up probe with `OSC_START`.
  - The states of one sizing point (codes, aux codes, per-code bias, frequency guess, PVT conditions) are points of one
    design directory; every request keeps its generated directory as the record of the state (`sim/result.json`). The
    solver files are in the point cache `<design directory>/measure`. `prefetch` is one `run_tests` call per design with
    its points in parallel; a measurement waits for its own point only.
  - A solver crash is run once more. A request for a state that did not oscillate before is answered without a solver run
    and costs nothing. The DC power of a state that did not oscillate is measured by a tank scan where the flow asks for
    it. `power_mw` counts every register bit source of the testbench.
  - Every process is charged to the cell ledger and settled when it ends.
- Loop gain: the tank scan evaluated at the HB frequency of a code, at the tank resonance for a design point that does not
  oscillate ([docs/RULES.md](../../docs/RULES.md), Startup gain). The thresholds 3.0 / 2.5 are unchanged; on Lim it reads
  6-8 % less than `launch loopgain`. `h1_no_osc_gain: z21_peak` reads a point that does not oscillate at the Re Z21 peak of
  `launch loopgain`. Every gain record says how it was measured (`method`, `gain_method`). The coefficient `scan_hb` is the
  ratio for this instrument (site data).
- Delivery steps: regress and converge are one `launch flow-*` child each, calibrate one per main code; the children take the
  simulation lock for every Spectre process themselves and measure their states side by side. A stopped step asks for what is
  missing. A converged HB whose tstab ended without a detected steady state (SPCRTRF-15311) is a failed code
  (`steady_state`), the rule the Maestro side already followed. The audit of a stored result (`flow-freeze`, `deliver`)
  checks the hashes of the run file, log and netlist and reads the metrics again; results of the earlier form pass as before.
  `supply_power_mw` of a result is keyed by the sources of the testbench (VDD, VDDB, VDC, REG_main ...).
- A cell or task that was started with the earlier measurement code resumes: its results stay, the steps from there on measure
  again the states they need, and the log says so.
- Evidence pack: the rows of every measurement are kept in `<workdir>/evidence/results.csv` (`ic.results.v1` with
  `results.manifest.json`; `results.requests.jsonl` logs what the flow asked for), and the files of the pack are a view of
  that table (`evidence_pack.export_row`, `evidence_pack.export`). `hb.csv` `dc_power_mw` of a point that did not oscillate is
  the `power_dc` row of the scan that measured it; `tank_scan_devices.csv` holds gm, gds, id, vgs and vds.
- A cancel ends the step that measures. The bank pre-tune, the trials of the 2f step, the ranking of recovery probes and a
  few other places read it as a failed trial and went on with one result less. A cancelled call of the measure layer is a
  cancel too, not a failed point (`measure.flow_records.ended`).
- A window, `./autodesign ui` ([docs/AUTODESIGN_UI.md](../../docs/AUTODESIGN_UI.md)): new task, run with progress, cancel and
  continue, results, the delivery steps, and the files for the next tool. It only starts the commands and reads
  `status.json` and the records. It opens without Design Studio; what is not installed is not shown.
- `describe --json`: the command `ui`, `pages`, and `capabilities.design_studio` (is Design Studio installed).
- Site key `ui_environment`: variables for the commands the window starts, when they are not set.
- Rows of a point whose steady state the solver did not confirm are flagged in the long table: `warned` for
  SPCRTRF-15310, `warned unsteady` for SPCRTRF-15311 with a converged HB (the design steps read such a point as measured,
  the delivery chain as failed).

## 1.1.0 - 2026-12

- Design recipes are packs of the automatic design: `<family>.autodesign` (`packs/autodesign/<family>/`, pack kind
  `autodesign`, `recipes/<variant>.json`), read by `vco_studio/autodesign/recipes.py`. The recipes are those the
  structure packs carried; the design of every structure is unchanged. A structure pack 1.0.0 with its own
  `design_recipe` still works. See [docs/PACKS.md](../../docs/PACKS.md).
- A structure without a recipe: `autosize`, `run`, `step run | init | context | tool`, `campaign`, `ratio-design`,
  `flow-calibrate` and `recipe --family` stop before they write or start a solver (exit code 2, missing dependency, the
  name of the pack). `describe --json` lists under `blocks` the structures that have one.
- `./autodesign pack list | info | verify | install | remove | export`: the pack command of `launch`; `pack list` shows
  the autodesign packs in full (usable or not and why, a private supplement that could not be merged).
- `./autodesign recipe` (it was a command of the delivery chain).
- Named recipes: a pack may hold several recipes of one structure (`profiles`); the default is read unless a name is
  given to `recipes.recipe()`. No command chooses one yet.
- Coefficients: numbers measured on a PDK are read from the site's `data/coefficients.json` only; an autodesign pack
  gives technology-neutral ones (`"*"`).
- `cmr-design --spec FILE`.

## 1.0.0 - 2026-12

The first version of its own; this round added:

- An entry of its own, `./autodesign` (or `python -m vco_studio.autodesign`), with its own `describe --json` (tool
  contract v1.6) and version. The same commands keep answering under `./launch`. The files it reads and writes are listed
  in [docs/AUTODESIGN_FILES.md](../../docs/AUTODESIGN_FILES.md).
- A flow table: every design step in one table, grouped in eight stages; skippable steps (`run --skip`); `step list` and
  `step show` print it.
- Flow options of the cell design (`run --set cell.KEY=VALUE`, `autosize --flow-opt`).
- Strategy slots (bias, second harmonic, gain knobs, base candidates) a structure pack or one run (`--use`) chooses.
- `status.json` of `run`, `step run` and `autosize` with one entry per stage, heartbeat and cancel.
- `step` commands work when the delivery chain is not installed (before, every command failed then).
