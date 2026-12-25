# Automatic design: changelog

Versions of the automatic design (`./autodesign --version`). Design Studio keeps its own `VERSION` and `CHANGELOG.md` at
the repository root.

## Unreleased

- `measure_entry` is on by default: every name (`bank, bias, scan, cm, gain, osc, pvt, chain`). `cell.measure_entry=none`
  (`--measure-entry none`) keeps the earlier measurement code. `flow_options.measure_entry` is always recorded. The tools
  this needs: VCO TB Generator 1.5.8, Tank Scan Lab API 1.3.
- A cancel ends the step that measures. The bank pre-tune, the trials of the 2f step, the ranking of recovery probes and a
  few other places read it as a failed trial and went on with one result less. A cancelled call of the measure layer is a
  cancel too, not a failed point (`measure.compat.ended`).
- A measurement of a point that was started ahead (`prefetch`) waits for that point only, not for the group it was started
  with, and a request the point cache answers is not charged to the HB budget.
- A window, `./autodesign ui` ([docs/AUTODESIGN_UI.md](../../docs/AUTODESIGN_UI.md)): new task, run with progress, cancel and
  continue, results, the delivery steps, and the files for the next tool. It only starts the commands and reads
  `status.json` and the records. It opens without Design Studio; what is not installed is not shown.
- `describe --json`: the command `ui`, `pages`, and `capabilities.design_studio` (is Design Studio installed).
- Site key `ui_environment`: variables for the commands the window starts, when they are not set.
- Cell option `measure_entry` (`flowopts.py`): the names of the measurements that go through the two entries of the
  measure layer instead of the earlier measurement code. Empty by default: nothing changes, also not the record.
  `bank` (bank pre-tune → the `BANK_AC` test), `bias` (the bias replica of the PVT conditions → `BIAS_DC`) and `scan`
  (the tank scan → `measure.scan.scan`) follow it; `cm`, `gain`, `osc`, `pvt`, `chain` are accepted and reserved.
  `launch run --set cell.measure_entry=bank,bias,scan`, `launch autosize --flow-opt measure_entry=bank,bias,scan`;
  recorded in `autosize.json` `flow_options.measure_entry`. Every solver process an entry starts is charged to the cell
  ledger. With the option on the entries need VCO TB Generator 1.5.4 and Tank Scan Lab API 1.3.
- `measure_entry` names `cm` and `gain` follow the option (T5b-2a); `osc`, `pvt`, `chain` stay reserved.
  - `cm`: the CM tables of the 2f step (per-code aux selection, aux re-size, ratio design, explore variants) measure
    with the `CM2F_AC` test (every aux code and excitation in one AC process) and the `OSC_HB` test (large-signal Z2;
    the check at another aux code is one more point). The table is formed by the same code from the curves, and
    `cmtable.json` keeps its shape. The DM resonance of the ratio design is the differential excitation of `CM2F_AC`
    on the earlier sweep (0.5 … 2 f0; needs VCO TB Generator 1.5.6, an older one keeps the earlier DM scan and the log
    says so). The CMR network design (Guo) reads its passive CM curve and its Z2 from the same tests.
  - `gain`: the loop gain of a measured design is `measure.scan.scan` evaluated at its HB frequency
    (`<generated>/gain/loopgain.json`, the record `launch loopgain` wrote), one scan process per code. Every structure
    follows it, Lim included (its start-up boundary sits at the scan's gm·Z21 = 2.00; the loopgain reads 6–7 % more on
    Lim). The acceptance numbers do not change. A design point that does not oscillate (PVT H1): see the entry on
    `h1_no_osc_gain` below (T5b-2a kept the Re Z21 peak of the loopgain sweep; the tank resonance of the scan is the
    rule since T5b-2b).
  - Per-structure data of the measurement (coefficient tables): `gain_measure` (`loopgain`: the structure keeps the
    earlier loop-gain measurement while `gain` is on; no structure today) and `scan_hb_tsl` (the same-design HB / scan
    ratio of the gain model when the loop gain is the scan's; measured on one 65 nm process: 1.00 for hegazi/tail,
    du/autotracking, guo/wideband and murphy/nmos, 1.02 for lim/inverse_f, where `scan_hb` is 1.06; `scan_hb` stays the
    ratio of the earlier measurement and is what a cell without `gain` reads, unchanged). The values are site data
    (the coefficient table of the overlay), not part of the program.
  - Every gain record says how it was measured (`method`; PVT points `gain_method`, the PVT record
    `gain_h1_method`, evidence columns `loopgain.csv` `method` and `pvt_points.csv` `gain_method`).
- `measure_entry` names `osc` and `pvt` follow the option (T5b-2b); `chain` stays reserved.
  - `osc`: every HB / PN measurement of the design steps (`autosize.Executor.measure` and its `prefetch`: realize, the
    three codes, the 2f searches, recovery probes, the tail stage) is a point of the `OSC_PN` test (with noise) or the
    `OSC_HB` test (without) of `measure.tb.run_tests`, the start-up probe is the `OSC_START` test. The states of one
    sizing point (codes, aux codes, per-code bias, frequency guess) are points on one design directory, the first
    generated one of that sizing; every request still has its generated directory as the record of the state
    (`<generated>/sim/result.json` in the earlier form, `measure.compat.osc_result`; CM table, loop gain and probe
    below it as before). A request that was measured is reused as before (`measure-key.json`; the result itself is in
    the point cache of the entry, `<design directory>/measure`). `prefetch` is one `run_tests` call per design with
    its points in parallel; the sequential request finds each point in the cache and is charged then, as before.
    The policies of the earlier measurement stay in the executor and use the entry: the retry with `oscic=default`
    after a linear-IC start failure, the phase-noise plausibility recheck (one more point with the guess at the
    carrier), the probe after a wrong frequency guess. The analysis settings of the project (harmonics, tstab, oscic)
    go to the entry as fidelity and `analysis` (`measure.compat.osc_settings`).
  - What differs from the earlier child with `osc`: a solver crash is run once more by the entry (a second `hb_pn`
    process; before only the PVT verification repeated a crashed point); a request for a state that did not
    oscillate before is answered by the entry without a second solver run (it is still charged to the run budget as
    the run the earlier path made, `autosize.OSC_CHARGE_KNOWN_POINT`); the DC power of a state that did not
    oscillate is not part of the result (the tests save no DC operating point) and is measured by one tank scan where
    the flow asks for it (realize; `Executor.dc_power`, two `dc_ac` processes), so `hb.csv` has no `dc_power_mw` for
    other failed points; `power_mw` counts every register bit source of the fixture (a tail-resistor register
    included); the time limit of a run includes the wait for the lock (an hour is added for it). Not changed: a
    converged HB whose tstab ended without a detected steady state (SPCRTRF-15311) is a measured point, as before
    (the TB Generator does not qualify it; the record says so in `entry_warnings`).
  - `pvt`: the PVT design points (pvt step, recovery probes, the H1 points of the tail stage) are condition points of
    the design in `OSC_HB` (model sections of the corner as `pvt`, temperature, supplies and the mirrored bias as the
    point) instead of generated designs of their own; the three points of a design are one `run_tests` call. The
    condition project is still generated as the record of the point (its loop gain is scanned on it). With `osc` and
    without `pvt` a PVT point goes through the same test as a design of its own.
- A design point that does not oscillate (PVT H1) and `measure_entry` naming `gain`: its loop gain is the tank scan at
  its tank resonance, which is now the rule ([docs/RULES.md](../../docs/RULES.md), Startup gain); `h1_no_osc_gain:
  z21_peak` goes back to the Re Z21 peak of the loopgain sweep. A cell without `gain` is unchanged. The thresholds
  3.0 / 2.5 are unchanged; on Lim the tank scan reads 6-8 % less than the loopgain did.
- The cell ledger is settled when a process of a measure-layer entry ends: the receipt in its run directory goes from
  `reserved` to its terminal state with exit status and elapsed time, and the ledger entry with it, as for the earlier
  measurement code.
- Bias replica through the entry (`bias`): the curve of a PMOS bias device ends at the supply of the condition, the
  range of the replica sweep it replaces (the `BIAS_DC` test sweeps to the design supply).
- `measure_entry` name `chain` follows the option (T5b-2c): no name is reserved any more. The cell option of the
  design reaches every delivery step (`launch run --set cell.measure_entry=...,chain`; `chain.measure_entry`).
  - regress: one `launch flow-sweep --measure-entry` child measures every main code as points of the `OSC_PN` test on
    the candidate directory (delivery fidelity, the candidate's 21 harmonics); the child is not wrapped in the sim
    lock, each Spectre process takes it and the points run side by side. A step that was stopped asks for the missing
    codes again and the entry answers the finished ones from its point cache. calibrate: every (main, aux) state of
    the per-code search is such a point (the candidates of one bracket in one call), and with `cm` the CM table of a
    code is measured through the entry at the candidate's HB settings. converge: the checks are points of one call at
    the `converge` fidelity restated with the harmonics and tstab of the check (32 harmonics for a 21-harmonic
    result, as `flow.converge_harmonics` says; not the 31 of the profile). The model check of the maestro step takes
    its Spectre results from the same test on a directory generated with the native device models. verify already
    passed the names to `launch verify`. Not changed: the Maestro run and its SPECTRE-18 retry (the TB Generator,
    directly), `postcal` (a user netlist with its own fixture: the entry cannot take an extracted netlist yet).
  - Every state keeps its generated directory and its record directory (`<state>/simulation-<time>/result.json`,
    `receipt.json`, links to the log and netlist of the entry); the solver runs below `<candidate>/measure`.
  - What differs from the earlier path with `chain`: a converged HB whose tstab ended without a detected steady state
    (SPCRTRF-15311) is a failed code (failure class `steady_state`), the rule of the delivery measurements that the
    Maestro side already followed; the earlier Spectre result read such a point. A crashed solver run is repeated
    once by the entry. The recovery after a wrong frequency guess (`flow-measure`) probes with the `OSC_START` test
    and has no DC-current screen (the tests keep no DC operating point; a probe without oscillation ends it).
    `supply_power_mw` of a result is keyed by the sources of the fixture (VDD, VDDB, VDC, REG_main ...).
  - The audit of a stored result (`flow-freeze`, calibration reuse, `deliver`) accepts the result of an entry: the
    hashes of the entry receipt, its run file, the Spectre log and the netlist are recorded in the result
    (`evidence`), checked again, and the metrics are read again from the run file. The earlier form passes as before.
  - The solver budget of a flow task counts a `solver-process.json` whose process was started (a pid, or a terminal
    state that says it ran): the same count as before for the earlier receipts, and the processes of the entries
    count although Tank Scan Lab states no pid.
- Evidence pack: a measurement that goes through an entry keeps its rows in `<workdir>/evidence/results.csv` (the
  result long table `ic.results.v1` with `results.manifest.json`; `results.requests.jsonl` logs what the flow asked
  for), and for it the seven files of the pack are a view of that table: the numeric columns the vocabulary names
  are read from the rows of the measurement, the rest (label, step, design parameters, the status the flow read,
  texts, quantities derived by the flow) from the request (`evidence_pack.export_row`; `evidence_pack.export` forms
  the files again from the table and the log alone). A measurement of the earlier code appends its row as before.
  `hb.csv` `dc_power_mw` of a point that did not oscillate is the `power_dc` row of the scan that measured it;
  `tank_scan_devices.csv` of a scan through the entry holds the device rows of the scan (gm, gds, id, vgs, vds; no
  role, drain, gate, gmbs, vbs, region).
- Rows of a point whose steady state the solver did not confirm are flagged in the long table: `warned` for
  SPCRTRF-15310, `warned unsteady` for SPCRTRF-15311 with a converged HB (`unsteady` is a new flag word; the design
  steps keep reading such a point as measured, the delivery chain reads it as failed). For an `unsteady` point the
  power of the design rule and the figures of merit the flow read are rows of the point as well.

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
