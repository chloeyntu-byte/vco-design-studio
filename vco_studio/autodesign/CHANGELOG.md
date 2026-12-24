# Automatic design: changelog

Versions of the automatic design (`./autodesign --version`). Design Studio keeps its own `VERSION` and `CHANGELOG.md` at
the repository root.

## Unreleased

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
    Lim). The acceptance numbers do not change. A design point that does not oscillate (PVT H1) keeps the rule in
    force, the Re Z21 peak of the loopgain sweep ([docs/RULES.md](../../docs/RULES.md), Startup gain): the scan at its
    tank resonance is within 0.3 % of it on four structures but not on Lim; a cell can ask for it with
    `h1_no_osc_gain: resonance`.
  - Per-structure data of the measurement (coefficient tables): `gain_measure` (`loopgain`: the structure keeps the
    earlier loop-gain measurement while `gain` is on; no structure today) and `scan_hb_tsl` (the same-design HB / scan
    ratio of the gain model when the loop gain is the scan's; measured on one 65 nm process: 1.00 for hegazi/tail,
    du/autotracking, guo/wideband and murphy/nmos, 1.02 for lim/inverse_f, where `scan_hb` is 1.06; `scan_hb` stays the
    ratio of the earlier measurement and is what a cell without `gain` reads, unchanged). The values are site data
    (the coefficient table of the overlay), not part of the program.
  - Every gain record says how it was measured (`method`; PVT points `gain_method`, the PVT record
    `gain_h1_method`, evidence columns `loopgain.csv` `method` and `pvt_points.csv` `gain_method`).
- The cell ledger is settled when a process of a measure-layer entry ends: the receipt in its run directory goes from
  `reserved` to its terminal state with exit status and elapsed time, and the ledger entry with it, as for the earlier
  measurement code.
- Bias replica through the entry (`bias`): the curve of a PMOS bias device ends at the supply of the condition, the
  range of the replica sweep it replaces (the `BIAS_DC` test sweeps to the design supply).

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
