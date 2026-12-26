"""Step interface of the design system: one registry of design steps with their contracts,
the task design state (<task>/design/state.json, one record per step call), and the two operating modes.

  unmanaged (default policy): `launch run` (executor 'program') or an agent operator calling `launch step run` without
      parameters in the policy's order (executor 'agent-operator'); no knowledge lookups, no parameter changes. Steps are
      skipped only by the flow's skip list (`launch run --skip a,b`, a task setting; flow table `skippable`).
      Run failures (simulator unreachable, locks, disk) are fixed by the operator and the step is run again.
  managed: the agent calls `launch step context` before and `launch step record` after every step, may set step options
      and design parameters (`--set`), rerun a step from its input state (`--rerun`) and hand back to `launch run --from`
      (executor 'agent-managed').

Python: steps.init(task, ...), steps.run(task, name, **params), steps.context(task, name), steps.record(task, ...),
steps.conduct(task, until=..., start=...), steps.status(task), steps.set_mode(task, mode, why).
The cell steps are implemented in vco_studio/autodesign/cellflow.py (the former autosize() body); autosize() runs them with the
default policy.
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
import time
import uuid
from pathlib import Path

from . import flowtable as T
from .cellflow import ALL_STEPS, CHAINS, EXTRA_STEPS, CellFlow, StepRefused, read_state
from ..kernel.common import ROOT, optional, read_json, write_json

MODES = ('unmanaged', 'managed')

_DOC = 'knowledge:steps/'          # step notes in the optional user knowledge directory (step_knowledge.KNOW; not shipped)
CONTRACTS = {
    'spec': {
        'does': 'validate the task spec; judge it against the measured lookup envelope (same PDK, nearest frequency/power)',
        'inputs': ['task.json spec'], 'outputs': ['task.spec_judgement (verdict, items, basis_rows)'],
        'verdicts': {'ok': 'every target within the best measured value of near cells', 'tight': 'within 3 dB / outside the grid',
                     'unrealistic': 'PN > 3 dB or TR > 1.3x beyond the best near measured value'},
        'failures': ['no measured cell for the PDK (verdict tight, unknown is not infeasible)'],
        'implementation': 'spec.validate + step_knowledge.spec_judgement', 'doc': _DOC + '01-spec-structure-selection.md',
        'skills': ['eda-vco-architecture', 'eda-vco-initial-sizing'], 'scripts': ['spec-check', 'select', 'evidence-query'],
        'options': {}},
    'select': {
        'does': 'structure: the given family/variant or the top of the lookup ranking (measured worst-code FoM near the condition)',
        'inputs': ['spec', 'run --family/--variant'], 'outputs': ['task.chosen', 'task.ranking'],
        'verdicts': {'given': 'structure given by the task', 'ranked': 'chosen from the ranking'},
        'failures': ['no ranking for the PDK and no family given'],
        'implementation': 'select.rank', 'doc': _DOC + '01-spec-structure-selection.md', 'skills': ['eda-vco-architecture'],
        'scripts': ['select', 'catalog', 'describe', 'recipe'],
        'options': {'family': 'structure family (managed)', 'variant': 'structure variant (managed)'}},
    'seed': {
        'does': 'starting design: template or nearest measured cell rescaled to f0/power; legal geometry; magnetic Q at the '
                'target; aux tracking; base candidates of the recipe; the first candidate starts',
        'inputs': ['cell (pdk, family, variant, f0, power cap, TR, bits, Q)', 'warm seed'],
        'outputs': ['project, record.q/legalized/seed_rejected, candidate list'],
        'verdicts': {'legal': 'a legal starting design', 'invalid (design_invalid)': 'no legal design: the flow ends'},
        'failures': ['illegal warm seed (falls back to the template)', 'bank units below the PDK domain (series stacks)'],
        'implementation': 'autosize._project/_legalize/_apply_q, cellflow._s_seed', 'doc': _DOC + '02-template-seed-legalization.md',
        'skills': ['eda-vco-initial-sizing'], 'scripts': ['seed', 'project', 'plan'],
        'options': {'no_seed': 'start from the template (task flows)'}},
    'bank': {
        'does': 'capacitor-array pre-tune alone (bank-ac at f0): switch width per unit C for the largest tank Rp the bank '
                'allows (rp_rel) with C ratio in [max(2, 1.25 x TR target), 3] and Q max/min <= 2; bias resistance by the '
                'common search of every PDK (bankpre.search_r: the smallest grid R from which a doubling no longer pays '
                'off, noise weighted, <= 24 kOhm)',
        'inputs': ['candidate project'], 'outputs': ['bank_switch_scale, bank_bias_r_scale; evidence/bank_tune.csv'],
        'verdicts': {'meets': 'C ratio and Q flatness met', 'short': 'C ratio or Q flatness short', 'skipped': 'disabled/cached'},
        'failures': ['bank-ac measurement failed (start values kept)', 'logic level of the PDK switch (binding bank_logic_vdd)'],
        'implementation': 'strategy component:bank (bank_binary, measure/bankpre)', 'doc': _DOC + '03-tank-scan-presize.md',
        'skills': ['eda-vco-cap-array'], 'scripts': ['bank-ac'], 'options': {'skip': 'keep the start values (managed)'}},
    'presize': {
        'does': 'tank scan at the target power (lowest/highest code): band, TR, L and bank by two-point identification, '
                'governing startup margin; returns the best scanned state',
        'inputs': ['candidate project', 'power knob'], 'outputs': ['presize steps; evidence/tank_scan*.csv'],
        'verdicts': {'margin_ok': 'governing margin >= 2 (gm*Z21 ~ 4)', 'margin_low': 'margin < 2', 'no_scan': 'scan failed',
                     'infeasible': 'template presize: predicted minimum power for the acceptance >= cell infeasible_power_ratio '
                                   '(default 2) x the cap at every supply, or the best predicted gain x 1.5 below it (TR-resolved '
                                   'plan prediction); the cell ends (status infeasible, needs in diagnosis.json)'},
        'failures': ['TR saturated by fixed C', 'bank at the PDK minimum', 'scan engine not applicable (legacy fallback)',
                     'power/startup conflict (POWER_STARTUP_CONFLICT; INFEASIBLE_POWER stops the cell, docs/RULES.md Stopping rule)'],
        'implementation': 'autosize._presize (_scan, Tank Scan Lab)', 'doc': _DOC + '03-tank-scan-presize.md',
        'skills': ['eda-vco-initial-sizing', 'eda-vco-cap-array', 'eda-vco-gm-core'], 'scripts': ['tank-scan'],
        'options': {'skip': 'no tank scan (managed)', 'max_scans': 'scan iterations (default 8)',
                    'cell.infeasible_power_ratio': 'early-stop threshold x cap (default 2; 0 = never stop; rerun presize to override a stop)',
                    'cell.infeasible_gain_ratio': 'gain early stop: best predicted acceptance gain at the power target x this < the '
                                                  'acceptance stops the cell (default 1.5; 0 = never)',
                    'cell.vdd_alternatives': 'supply levels kept as alternatives after the supply plan (VDD free; default 2)'}},
    'realize': {
        'does': 'mid-code HB: center f0 (C first after presize), band-center power with the power knob; start/no-start '
                'bracket; best centered oscillating state kept',
        'inputs': ['candidate project', 'knob'], 'outputs': ['mid result, realized project (shape state)'],
        'verdicts': {'oscillating': 'mid code oscillates', 'no_start': 'no oscillation (recovery / higher VDD follow)', 'failed': 'other failure'},
        'failures': ['no_oscillation / no_growing_mode', 'model_range', 'guess failure (probe)', 'power knob at its limit'],
        'implementation': 'autosize._shape_phase(realize) -> _realize', 'doc': _DOC + '04-realize.md',
        'skills': ['eda-vco-gm-core'], 'scripts': ['simulate', 'loopgain'],
        'options': {'split': 'L/C split of re-centering (0 = C only)', 'p_frac': 'power target fraction of the cap'}},
    'equalize': {
        'does': 'vdc structures: per-code bias table from DC scans so every code has the mid-code loop gain',
        'inputs': ['realized project, mid result'], 'outputs': ['bias_table'],
        'verdicts': {'table': 'bias table built', 'skipped': 'scan failed', 'none': 'not a vdc structure'},
        'failures': ['mid-code scan failed', 'gm(vdc) not measurable'],
        'implementation': 'autosize._shape_phase(equalize) -> _equalize', 'doc': _DOC + '05-bias-table-equalize.md',
        'skills': ['eda-vco-gm-core'], 'scripts': ['tank-scan'], 'options': {'skip': 'no bias table (managed)'}},
    'codes': {
        'does': 'three codes HB+hbnoise (lowest/mid/highest): center, TR, center-code power, four-offset PN; TR repair '
                '(re-realize) and re-centering',
        'inputs': ['realized (equalized) project'], 'outputs': ['evaluation (status, checks, rows), per-code results'],
        'verdicts': {'pass': 'center, TR, power met', 'constraint_fail': 'a constraint missed', 'failed': 'a code failed'},
        'failures': ['end code does not start (bias raised)', 'TR short (fixed C)', 'PN unavailable (HB only)'],
        'implementation': 'autosize._shape_phase(codes) -> _shape_codes', 'doc': _DOC + '06-three-code-evaluation-tr-repair.md',
        'skills': ['eda-vco-cap-array', 'eda-vco-noise-isf'], 'scripts': ['simulate', 'flow-sweep'],
        'options': {'tr_shrink': 'allow shrinking a wide TR'}},
    'multistart': {
        'does': 'multi-start review of the base design (path dependence): the presize best scanned state and '
                'two presize restarts from the start moved by +-3 % (L/bank); a distinct end state (> 3 %) gets the base '
                'design (realize, bias table, three codes HB+PN) and its loop gain; the best by the ranking continues',
        'inputs': ['evaluated main design', 'presize scan records', 'presize start'],
        'outputs': ['multistart info (starts, evaluated, chosen), possibly another base design'],
        'verdicts': {'agree': 'every start ends in the same design (no HB spent)', 'main_kept': 'an alternative was '
                     'evaluated, the main design ranks best', 'alternative_adopted': 'an alternative ranks better',
                     'skipped': 'skipped (managed)'},
        'failures': ['restart scan failed (dropped)', 'alternative does not start (ranked as failed)', 'budget stop (main kept)'],
        'implementation': 'multistart.review (autosize._presize/_shape/_gain_min/_better)',
        'doc': _DOC + '06b-multistart-review.md', 'skills': ['eda-vco-initial-sizing', 'eda-vco-gm-core'],
        'scripts': ['tank-scan', 'simulate', 'loopgain'],
        'options': {'skip': 'no review (managed)', 'restarts': 'presize restarts (0-2, default 2)',
                    'max_alternatives': 'alternatives verified by HB (default 2)'}},
    'twof': {
        'does': 'the structure 2f step (aux_per_code / ratio / cmr_z11 / none), every adoption ranked with the loop gain',
        'inputs': ['evaluated design'], 'outputs': ['two_f info, possibly a new design'],
        'verdicts': {'adopted': '2f result kept', 'not_adopted': 'design kept', 'skipped': 'budget/none', 'not_applicable': 'no 2f network'},
        'failures': ['CM test unavailable', 'budget limited', '2f result costs gain'],
        'implementation': 'autosize._design_2f (strategies harmonic_2f, component:aux_bank)', 'doc': _DOC + '07-2f-return-design.md',
        'skills': ['eda-vco-cmr'], 'scripts': ['cm-test', 'z11', 'ratio-design'], 'options': {'skip': 'no 2f step (managed)'}},
    'gain': {
        'does': 'startup gain gm*Z21 at every evaluated code, the minimum governs (>= 3 accepted, target 4; with the PVT '
                'design points the acceptance is H1 >= 2.5 (step pvt) and the TT check uses the TT equivalent 2.5/ratio)',
        'inputs': ['evaluated design'], 'outputs': ['evaluation.gain, checks.gain'],
        'verdicts': {'pass': '>= acceptance', 'short': 'below acceptance', 'unchecked': 'not measurable (fail closed)'},
        'failures': ['loopgain failed (one retry)', 'budget stop'],
        'implementation': 'autosize._gain_min/_gain_check', 'doc': _DOC + '08-startup-loop-gain.md',
        'skills': ['eda-vco-gm-core'], 'scripts': ['loopgain'], 'options': {}},
    'pvt': {
        'does': 'PVT design points of the design (docs/RULES.md PVT design points): H1 lowest code SS/80 C/VDD-5 % loop gain '
                '(acceptance >= 2.5, replaces TT >= 3), H2 highest code SS/80 C/VDD-5 % f_hi, H3 lowest code FF/-40 C/VDD+5 % '
                'f_lo (3 HB without noise + 1 loop gain; vdd_bank with VDD, vdc through the current mirror); PVT band '
                '[f_lo, f_hi] against the spec TR; TT gain targets from the H1/TT ratio; a short band raises the TT TR '
                'target by the measured shrink and redesigns the candidate from the bank step (bounded rounds)',
        'inputs': ['evaluated design with its loop gain'], 'outputs': ['evaluation.pvt, checks.gain (H1), checks.pvt_band, '
                                                                      'cell tr_min/gain_min/gain_target, evidence/pvt_points.csv'],
        'verdicts': {'pass': 'H1 gain and PVT band met', 'band_short': 'PVT band short', 'gain_short': 'H1 loop gain short',
                     'band_gain_short': 'both short', 'redesign': 'TT TR target raised, the candidate restarts at bank',
                     'round_degenerate': 'degenerate round (band edge missing or inverted, TT TR below the spec or below the '
                                         'previous round): a candidate defect, its raises end, no TR ceiling for later candidates',
                     'tr_unreachable': 'TT TR target out of reach (valid design, TT > 1 point short or PVT TR below the previous round; '
                                       'a raised target sets the cell ceiling): '
                                       'no further raise, best round by the PVT judgement kept',
                     'unchecked': 'points not measured (failed design)', 'skipped': 'skipped (managed)',
                     'budget_stopped': 'the candidate budget stopped the points: the design stays without them (fail closed), '
                                       'the step returns where it was entered from (after recover: alternatives) and the '
                                       'design is not measured again (PVT_BUDGET_STOPPED)'},
        'failures': ['H1 does not oscillate (loop gain at the estimated frequency)', 'corner section missing in the binding',
                     'replica sweep failed (fixed VDC, recorded)', 'TR target at its cap / rounds exhausted'],
        'implementation': 'pvtdesign.measure/band/tr_raise/tr_unreachable/gain_targets, cellflow._s_pvt/_pvt_tr_stop', 'doc': _DOC + '08b-pvt-design-points.md',
        'skills': ['eda-vco-cap-array', 'eda-vco-gm-core'], 'scripts': ['simulate', 'loopgain', 'verify'],
        'options': {'skip': 'no PVT points for this design (managed; the final design is then not accepted)',
                    'cell.pvt_tr_rounds': 'TT TR target raises per candidate (default 2)',
                    'cell.pvt_tr_max_above_spec': 'cap of the TT TR target above the spec TR (default 0.20)',
                    'cell.pvt_tr_short_tol': 'TT TR shortfall below the round target that makes it unreachable (default 0.01)',
                    'cell.pvt_vdd_max': 'highest supply for a short H1 gain (default 1.1 V; VDD free: the top design level)'}},
    'recover': {
        'does': 'gain recovery: every registered knob (gainmodel.REGISTRY: recipe knobs; bias = next supply level of the '
                'supply plan for a self-biased core with VDD free; width = total core width with m for bias-voltage cores; '
                'Rp = TR margin 1.03 x TR_min, bank C ratio, aux Q, L x1.4) screened by tank scans, best two verified by '
                'HB + loop gain + PVT points (ranked by the H1 gain), 2f on the chosen one; kept if it ranks better',
        'inputs': ['design below the gain target or not starting'], 'outputs': ['recovery info, possibly a new design'],
        'verdicts': {'adopted': 'probe adopted', 'not_adopted': 'design kept', 'skipped': 'target met / other failure',
                     'infeasible': 'measured gain stop (candidate stage): the best measured H1 x the plan level ratio x 1.05 '
                                   'is below the acceptance; the cell ends (status infeasible, needs in diagnosis.json)'},
        'failures': ['probe breaks center/TR/power', 'recovery budget', 'bank at the PDK minimum',
                     'INFEASIBLE_GAIN_MEASURED (docs/RULES.md Stopping rule)'],
        'implementation': 'autosize._gain_recover (strategy component:tail_r); gainmodel.measured_stop', 'doc': _DOC + '09-gain-recovery.md',
        'skills': ['eda-vco-gm-core', 'eda-vco-cap-array'], 'scripts': ['tank-scan', 'loopgain'],
        'options': {'skip': 'no recovery (managed)',
                    'cell.infeasible_measured_ratio': 'measured gain stop margin (default 1.05; 0 = never stop)'}},
    'alternatives': {
        'does': 'book the finished base candidate; next candidate (template no-start / conflict / H1 short: other supply '
                'levels when VDD is free, in supply-plan order; never when VDD is fixed; recipe '
                'base_candidates: lower VDD, winding scales), else choose the best by the ranking',
        'inputs': ['finished candidate'], 'outputs': ['candidate table, chosen design (record.redesign)'],
        'verdicts': {'next_candidate': 'another base candidate starts', 'chosen': 'the best candidate is chosen'},
        'failures': ['every candidate fails (best failed design reported)'],
        'implementation': 'cellflow._s_alternatives/_pick (the former candidate loop)', 'doc': _DOC + '10-base-redesign-candidates.md',
        'skills': ['eda-vco-architecture', 'eda-vco-gm-core'], 'scripts': [],
        'options': {'pick': 'stop the candidate loop and choose this candidate index (managed)'}},
    'explore': {
        'does': 'variants of an accepted design: excess gain (smaller core / lower power), low swing (L up); each with its '
                '2f step; kept by the ranking. Ends the cell design (autosize.json)',
        'inputs': ['chosen design'], 'outputs': ['record.variants, final evaluation and design'],
        'verdicts': {'pass': 'final design passes', 'constraint_fail': 'final design misses a constraint', 'failed': 'no design'},
        'failures': ['budget below 9 HB runs', 'core width outside the PDK',
                     'budget used up in a variant: an accepted design is kept and the flow goes on (BUDGET_STOPPED)'],
        'implementation': 'autosize._gain_variants + cellflow._s_explore', 'doc': _DOC + '11-exploration-variants.md',
        'skills': ['eda-vco-noise-isf', 'eda-isf-analysis'], 'scripts': ['isf', 'optimize'],
        'options': {'variants': 'JSON list [[name, kind(width|power|L), factor], ...] (managed)', 'skip': 'no variants (managed)'}},
    'pdk': {
        'does': 'resolve and check the PDK binding of the chosen structure: model files exist (sha256 recorded), device '
                'roles and geometry limits, bank switch model and logic level, vdd_nominal/vdd_max, resistor model, '
                'native mapping (masters, workspace cds.lib, Virtuoso/Ocean) needed by the schematic export',
        'inputs': ['spec pdk', 'chosen structure'], 'outputs': ['task.pdk_check (models with hashes, roles, native, missing)'],
        'verdicts': {'ok': 'everything the design needs is bound and readable', 'missing': 'a binding item is missing: '
                     'blocked (fix the binding/model path, then run again)'},
        'failures': ['model file moved', 'role without model', 'no native master (export blocked later, not here)'],
        'implementation': 'chain.pdk_check (generator.resolve_project/make_graph, pdk.load_profile)',
        'doc': 'docs/SCHEMATIC.md', 'skills': ['eda-vco-design', 'eda-vco-cap-array'], 'scripts': ['bindings', 'project'],
        'options': {}},
    'regress': {
        'does': 'the chosen design (design/chosen_project.json) becomes a flow candidate (flow-add) and every main code '
                'is measured (HB+PN, flow-sweep one code per locked call); aux structures use the per-code aux of the '
                "design's 2f map (linear between its measured codes) as the code-table candidate",
        'inputs': ['design/chosen_project.json', 'cell record (status, aux_map)', 'task spec'],
        'outputs': ['flow candidate, per-code result.json list, band summary (chain_state.regress)'],
        'verdicts': {'covers': 'every code measured and the band/center/TR met', 'gaps': 'measured, a band or point '
                     'constraint missed', 'incomplete': 'a code failed to measure', 'blocked': 'no chosen design / the '
                     'candidate cannot be added (spec supply given and different, strict evidence)'},
        'failures': ['the cell design failed (nothing to regress)', 'a given spec VDD differs from the design VDD',
                     'simulator unreachable (resume)'],
        'implementation': 'chain.regress (flow.add_candidate, launch flow-sweep)',
        'doc': _DOC + '12-all-code-regression-calibration.md', 'skills': ['eda-vco-calibration'],
        'scripts': ['flow-add', 'flow-sweep', 'flow-status'],
        'options': {'codes': 'list of main codes (managed; default every main code)',
                    'evidence': 'evidence ids for flow-add (strict enforcement)', 'timeout_s': 'per HB+PN run'}},
    'calibrate': {
        'does': 'code table (LUT): aux_per_code structures with an independent or split-tank aux run the existing '
                'calibration per main code (flow-calibrate: CM test bracket, measured aux candidates) and choose jointly '
                '(calibration.select_lut: coverage, gaps, power, PN; worst-code FoM); other structures adopt their '
                'measured main codes. Step and monotonicity recorded',
        'inputs': ['regress results'], 'outputs': ['task adopted.json, LUT (main, aux, f, step), constraints'],
        'verdicts': {'lut_ok': 'a spec-feasible LUT', 'lut_infeasible': 'no spec-feasible combination: best per code '
                     'adopted (provisional)', 'missing_codes': 'a main code has no measured point'},
        'failures': ['CM test without HB view (PN fallback)', 'joint search limit', 'budget'],
        'implementation': 'chain.calibrate (launch flow-calibrate per main code, calibration.select_lut/constraints)',
        'doc': _DOC + '12-all-code-regression-calibration.md', 'skills': ['eda-vco-calibration', 'eda-vco-cmr'],
        'scripts': ['flow-calibrate', 'cm-test'],
        'options': {'timeout_s': 'per HB+PN run', 'max_joint_states': 'bounded joint LUT search'}},
    'converge': {
        'does': 'independent convergence (more HB harmonics: max(31, 1.5 x the measured), tstab 120 ns) of the worst-PN code of every '
                'spec offset (all four without PN targets), the band-center (power) code and the highest-power code',
        'inputs': ['adopted LUT'], 'outputs': ['convergence pairs with deltas'],
        'verdicts': {'within_tolerance': 'f 0.1 %, P 1 %, PN 0.5 dB (spec convergence_tolerances)',
                     'outside_tolerance': 'a delta beyond the tolerance', 'failed': 'a re-check did not measure'},
        'failures': ['STEADY_WARN at the worst code', 'solver failure at the tighter settings'],
        'implementation': 'chain.converge (launch flow-converge one result per locked call)',
        'doc': _DOC + '13-convergence-freeze-delivery.md', 'skills': ['eda-vco-calibration'], 'scripts': ['flow-converge'],
        'options': {'harmonics': 'HB harmonics of the re-check (default flow.converge_harmonics, more than the original)', 'tstab_ns': 'tstab of the re-check',
                    'picks': 'JSON list of main codes to re-check (managed)', 'timeout_s': 'per run'}},
    'freeze': {
        'does': 'flow-freeze of the adopted LUT with the convergence evidence (coverage, constraints, magnetic Q at f0, '
                'every main code); a refusal is recorded and the chain continues with a provisional delivery',
        'inputs': ['adopted LUT', 'convergence results'], 'outputs': ['task freeze.json (or the refusal)'],
        'verdicts': {'frozen': 'qualified_tt_nominal', 'provisional': 'partial freeze (missing main codes)',
                     'not_frozen': 'freeze refused (reason recorded; delivery provisional)'},
        'failures': ['a point fails PN/power', 'band not covered', 'convergence tolerance'],
        'implementation': 'chain.freeze (flow.freeze)', 'doc': _DOC + '13-convergence-freeze-delivery.md',
        'skills': ['eda-vco-calibration'], 'scripts': ['flow-freeze'],
        'options': {'partial': 'allow a partial freeze (provisional) when main codes are missing'}},
    'schematic': {
        'does': 'native DUT schematic and symbol of the candidate in a private OA library (packaged hierarchy, '
                'Virtuoso batch under the sim lock), read back and netlisted; the native netlist is checked against the '
                'graph. Program-built models without a PDK master are listed in MODEL_OVERRIDES.txt',
        'inputs': ['flow candidate (generated directory)', 'PDK native mapping'], 'outputs': ['native receipt, library, open command'],
        'verdicts': {'verified': 'export read back, native netlist matches', 'blocked': 'native Virtuoso/mapping not available '
                     '(reason recorded, nothing faked)', 'failed': 'native export failed (log)', 'skipped': 'managed skip'},
        'failures': ['no PDK native mapping', 'Virtuoso license/launch', 'connectivity check'],
        'implementation': 'chain.schematic (python -m vco_studio.kernel.native export --execute)', 'doc': 'docs/SCHEMATIC.md',
        'skills': ['eda-schematic', 'cadence-eda-protection'], 'scripts': ['schematic'],
        'options': {'skip': 'no native export (managed; delivery lists it missing)', 'timeout_s': 'native export limit'}},
    'tb': {
        'does': 'delivery testbench with VCO TB Generator (site tool tbgen) on the exported DUT: L-c fixture plus a '
                'Maestro HB/HBNOISE test (f0, PN at the four offsets, supply power), one Maestro corner per compared code; '
                'HB/HBNOISE numerics and start-up kick of the CLI netlists (chain.match_delivery_hb: candidate harmonics, '
                'one-tier, tstab, reltol, CLI frequency guess; MAESTRO_LOW_HARMONICS below flow.MEASURE_HARMONICS)',
        'inputs': ['schematic receipt', 'adopted LUT'], 'outputs': ['tbgen spec, materialized receipt (library/cell/test)'],
        'verdicts': {'prepared': 'Maestro test materialized', 'blocked': 'no exported DUT / no tbgen / native failure',
                     'skipped': 'managed skip'},
        'failures': ['tbgen spec validation', 'native materialization', 'level not supported by tbgen'],
        'implementation': 'chain.tb (tbgen from_design_lab + install_oscillator + materialize)',
        'doc': 'README.md', 'skills': ['eda-maestro', 'eda-schematic'], 'scripts': ['isf'],
        'options': {'tb_level': 'TB completeness level (L-c now; the delivery level of tbgen when available)',
                    'codes': "compared codes: 'ends' (lowest, band-center, highest adopted main code), 'all', or a list "
                             'of main codes', 'offsets': 'PN offsets (default the four spec offsets)',
                    'skip': 'no testbench (managed)'}},
    'maestro': {
        'does': 'run the delivery testbench (tbgen run, Maestro history and RDB) and compare every run code with the '
                'Spectre netlist result of the same code: frequency, power, PN at each offset (spectre_vs_maestro.csv)',
        'inputs': ['tb receipt', 'adopted results'], 'outputs': ['run.json, RDB path, comparison table'],
        'verdicts': {'consistent': 'every compared code within the tolerances', 'deviations': 'a quantity beyond its '
                     'tolerance (listed)', 'blocked': 'run failed (issues recorded)', 'skipped': 'managed skip'},
        'failures': ['HB not converging at an end code (single HB guess)', 'program-built switch model not in the native '
                     'schematic (MODEL_OVERRIDES)', 'coverage', 'Spectre 18.1 hierarchy-flattening SPECTRE-18 (random '
                     'instance): the test runs again at most MAESTRO_CRASH_RETRIES times, points merged '
                     '(flattening-retry.json); left over: MAESTRO_SPECTRE_CRASH', 'Spectre 18.1 one-tier success line '
                     'not read by tbgen (requalified by chain.qualify_maestro_onetier)', 'bias of a point differs from '
                     'the CLI netlist (over_tolerance bias)', 'adopted code without exactly one comparison (missing_codes, '
                     'duplicate_codes)'],
        'implementation': 'chain.maestro (tbgen run/results)', 'doc': 'README.md',
        'skills': ['eda-maestro', 'eda-sim-data-hygiene'], 'scripts': [],
        'options': {'tol_f_rel': 'frequency tolerance (relative)', 'tol_p_rel': 'power tolerance (relative)',
                    'tol_pn_db': 'PN tolerance (dB)', 'skip': 'no Maestro run (managed)'}},
    'deliver': {
        'does': 'the delivery package task/delivery/ (vco.delivery.v1): design identity, spec '
                'and verdicts, codes.csv, lut.json, netlist package, schematic receipt, TB/RDB receipt, Spectre-Maestro '
                'comparison, evidence pack copy, decisions and step summary, report.md; missing items listed',
        'inputs': ['task (freeze or candidate)', 'chain state', 'design state and records'],
        'outputs': ['task/delivery/delivery.json + files'],
        'verdicts': {'complete': 'every package item present', 'partial': 'items listed missing (still a package)'},
        'failures': ['evidence hash changed since the freeze (refused)', 'delivery directory not empty'],
        'implementation': 'chain.deliver -> delivery.build (stages.deliver + package items)', 'doc': 'docs/RULES.md',
        'skills': ['eda-vco-design', 'eda-vco-calibration'], 'scripts': ['deliver', 'handoff'],
        'options': {'isf': 'include ISF products when present (task/isf/)', 'ui': 'open the delivery UI (site delivery_ui)'}},
    'verify': {
        'does': 'full PVT grid of the delivered design (launch verify --stage pvt): SS/TT/FF x -40/25/80 C x VDD -5/0/+5 % '
                '(VDDB with it) for the chosen codes of the adopted code table (aux and tail codes as the TT table gives '
                'them, vdc through the current mirror with the tail array), HB+PN at every point, loop gain at the H1 '
                'condition of every code; judged by the acceptance rule (H1 gain at code 0 >= 2.5, guaranteed band [FF/-40/+5 '
                'code 0, SS/80/-5 highest code] meets the spec band rule), every other quantity is data (per-point table '
                'and per-code worst summary into the delivery); MC / post-layout stay interfaces',
        'inputs': ['frozen task (else the calibrate step adopted states, provisional)'],
        'outputs': ['verification/pvt/run-*/summary.json, pvt_grid.csv, pvt_code_summary.csv'],
        'verdicts': {'pass': 'H1 gain and guaranteed band meet the acceptance rule', 'fail': 'H1 gain or the band short '
                     '(recorded, never blocks)', 'incomplete': 'the grid lacks the judged points',
                     'failed': 'the verification child failed', 'skipped': 'managed skip', 'todo': 'stage mc / postsim'},
        'failures': ['a corner the binding has no model section for (unsupported, listed)', 'H1 condition not '
                     'oscillating (loop gain at the Re Z21 peak)', 'replica DC sweep failure (fixed VDC, recorded per point)'],
        'implementation': 'chain.verify -> stages.verify (pvt)', 'doc': 'docs/METHODS.md',
        'skills': ['eda-vco-design', 'eda-sim-analysis-setup'], 'scripts': ['verify'],
        'options': {'stage': 'pvt (default) | mc | postsim (recorded only)',
                    'codes': "representative (default: lowest, quartiles, band center, highest adopted main code), "
                             "adopted (every adopted state), ends, or a list of main codes",
                    'gain': 'h1 (default: loop gain at SS/80C/-5% of every code) | all | none',
                    'timeout_s': 'HB per-run limit (lower bound; the cell rule hb_timeout applies)',
                    'max_runs': 'HB run cap of the grid', 'skip': 'no grid (managed)'}},
    'tool': {
        'does': 'managed only: run a local measurement script between steps (bank-ac, tank-scan, loopgain, cm-test, z11, '
                'isf, optimize, simulate; solver tools under the sim lock) as one step record of kind tool; its output '
                'directory and summary go to the evidence pack (evidence/tool_runs.csv)',
        'inputs': ['launch step tool <name> --task T -- <arguments>; {gen} {project} {f0_ghz} {task} {design} expand to '
                   'the current design'], 'outputs': ['tool output directory, result summary'],
        'verdicts': {'ok': 'exit code 0', 'failed': 'non-zero exit (see the stderr log)'},
        'failures': ['unmanaged mode (refused)', 'unknown tool'], 'implementation': 'chain.tool',
        'doc': 'README.md', 'skills': ['eda-vco-design'], 'scripts': sorted(['bank-ac', 'tank-scan', 'loopgain', 'cm-test', 'z11', 'isf', 'optimize', 'simulate']),
        'options': {'tool': 'script name', 'argv': 'arguments', 'timeout_s': 'limit'}},
    'learn': {
        'does': 'evidence digest of the cell, lookup/knowledge-base records (plan; KB writes only on request through '
                'the site kb lock command), lessons as a pending note for the maintainer',
        'inputs': ['autosize.json of the task cell'], 'outputs': ['design/learn/*'],
        'verdicts': {'planned': 'digest + plan written', 'applied': 'KB commands executed'},
        'failures': ['no KB configured (plan without command)'],
        'implementation': 'step_knowledge.learn (tools/evidence_digest.py, lookup_to_kb.py, knowledge_to_kb.py)',
        'doc': 'docs/METHODS.md', 'skills': ['eda-vco-knowledge'], 'scripts': ['kb'],
        'options': {'lesson': 'lesson text (pending review)', 'apply': 'run the KB commands (managed)'}},
}

# Flow options (vco_studio/autodesign/flowopts.py; all on by default): cell settings, listed with the steps they act on. Set them
# with `launch run --set cell.<name>=false` (any mode) or `launch step run --set cell.<name>=false` (managed).
for _steps, _name, _text in (
        (('seed', 'pvt'), 'pvt_prior', 'first TT TR target and TT gain targets from the PDK x structure priors pvt_shrink / '
                                         'pvt_gain_ratio (default on; off: spec + 5 points and the TT defaults until a round is measured)'),
        (('codes', 'gain', 'pvt', 'multistart', 'twof'), 'checks_first',
         'gain and pvt before multistart and twof; only a candidate that passes gets those, a design they change is adopted '
         'with its own PVT points (default on; off: codes -> multistart -> twof -> gain -> pvt)'),
        (('recover',), 'recover_prune', 'knob tiers (width, bias:vdd, L, aux_q only when the first tier does not reach the '
                                        'acceptance), model predictions drop hopeless values before the tank scan, the first HB '
                                        'of the two verified probes starts together (default on; off: every knob screened)'),
        (('bank', 'presize', 'pvt', 'twof'), 'redesign_warm',
         'a PVT TR redesign round starts from the current design, reuses BANK_AC measurements and the earlier aux codes '
         '(default on; off: restart from the candidate\'s starting project)'),
        (('realize', 'codes'), 'hb_dedupe', 'the realize HB that can be the last one runs with noise, so codes does not repeat '
                                            'the mid code (width-knob structures; default on)'),
        (('twof', 'recover', 'explore'), 'cmr_device_caps',
         'the CMR network design (2f strategy cmr_z11) reads a design variable that is a PDK fixed capacitor from the '
         "device's modelled value (default on; off: as before 2026-12-24, the design fails with KeyError 'c')"),
        (('explore',), 'variant_power_keep', 'the lower-power variant keeps its power target through its 2f step (default on; '
                                             'off: the 2f re-shape goes back to full power)'),
        (('explore',), 'variant_2f_quick', 'a variant of a design whose 2f strategy reports it aligned keeps the inherited 2f '
                                           'factors while its own detune stays within the bound (ratio: no grid search; default on)')):
    for _s in _steps:
        CONTRACTS[_s]['options']['cell.' + _name] = _text
DELIVERY = ['launch flow-add <task> --project <task>/design/chosen_project.json --reason "design flow (launch run)" --evidence <id>',
            '<site sim_lock_command> launch flow-sweep / flow-calibrate <task> <cand> --codes all ... (regress)',
            'launch flow-converge / flow-freeze / verify / deliver (see the flow table)']
# a task on the full chain continues with the delivery steps (the commands above are for 'design' chain tasks)
DELIVERY_STEPS_NOTE = 'delivery chain steps: regress -> calibrate -> converge -> freeze -> schematic -> tb -> maestro -> verify -> deliver -> learn'


def _table_row(n, structure=None):
    """A step as the flow table has it (stage, label, skippable, strategy slots) with its contract summary; with a
    structure (family, variant[, overrides]) also the strategy the structure uses in each slot."""
    d = T.describe(n)
    row = {'step': n, 'stage': d['stage'], 'label': d['label'], 'order': d['order'], 'skippable': d['skippable'],
           'slots': d['slots'], 'does': CONTRACTS[n]['does'], 'options': sorted(CONTRACTS[n]['options'])}
    if d['skippable']:
        row['skip_effect'] = d['skip_effect']
    if structure and d['slots']:
        row['strategies'] = _strategies_of(structure, d['slots'])
    return row


def _strategies_of(structure, slots):
    """{slot: the strategy a structure uses in it} (vco_studio/autodesign/strategies.py); a part the structure does not
    have is left out."""
    from . import strategies
    use = structure[2] if len(structure) > 2 else None
    found = {slot: strategies.chosen(structure[0], structure[1], slot, use) for slot in slots}
    return {slot: s for slot, s in found.items() if s}


def list_steps(structure=None):
    return [_table_row(n, structure) for n in ALL_STEPS]


def list_extra_steps():
    return [_table_row(n) for n in EXTRA_STEPS]


def list_stages(chain='full', structure=None):
    """`launch step list`: the steps grouped by stage (flow table), each stage in execution order."""
    return [dict({k: s[k] for k in ('id', 'zh', 'en', 'does')}, steps=[_table_row(n, structure) for n in s['steps']])
            for s in T.stages(chain)]


def structure_of(task=None, family=None, variant=None):
    """(family, variant, strategy overrides) for the strategy columns of `step list` / `step show`: of a task's design
    state, else the given structure; None when neither is given."""
    if task:
        st = _state(design_root(task))
        cell, tk = st.get('cell') or {}, st.get('task') or {}
        ch = tk.get('chosen') or {}
        fam = cell.get('family') or ch.get('family') or tk.get('family')
        if fam:
            return (fam, cell.get('variant') or ch.get('variant') or tk.get('variant'),
                    {k: v.get('name') for k, v in (st.get('use') or {}).items()})
    if family:
        from ..kernel.catalog import get_variant
        return (family, get_variant(family, variant)['id'], None)
    return None


def contract(name, structure=None):
    if name not in CONTRACTS:
        raise StepRefused('unknown step %r (steps: %s; side steps: %s)' % (name, ', '.join(ALL_STEPS), ', '.join(EXTRA_STEPS)))
    c = dict(CONTRACTS[name], step=name)
    c['flow'] = T.describe(name)           # stage, skippable, strategy slots, decision -> next step
    if structure and c['flow']['slots']:
        c['strategies'] = _strategies_of(structure, c['flow']['slots'])
    c['order'] = list(ALL_STEPS)
    c['side_steps'] = list(EXTRA_STEPS)
    if name in EXTRA_STEPS:
        c['policy'] = 'outside the default order: run with `launch step tool <name> --task T ...` (managed)'
    c['skill_paths'] = [str(ROOT / 'skills' / s / 'SKILL.md') for s in c['skills'] if (ROOT / 'skills' / s / 'SKILL.md').is_file()]
    c['external_skills'] = [{'name': s, 'path': _shared_skill(s)} for s in c['skills'] if not (ROOT / 'skills' / s / 'SKILL.md').is_file()]
    c['modes'] = {'unmanaged': 'run with the default policy, no options', 'managed': 'options and param.<name>=v / cell.<key>=v allowed'}
    return c


def _shared_skill(name):
    """A skill outside this repository (EDA skills: eda-schematic, eda-maestro, ...) in the site's shared skills directory."""
    from ..kernel import site
    d = site.load().get('shared_skills')
    if not d:
        return None
    f = site.resolve(d) / name / 'SKILL.md'
    return str(f) if f.is_file() else None


# ------------------------------------------------------------------------------------------ task / design location
def design_root(task):
    """<task>/design for a task directory (flow-init), or a design directory itself (an autosize cell: <cell>/design)."""
    p = Path(task).resolve()
    if (p / 'state.json').is_file() and not (p / 'task.json').is_file():
        return p
    if (p / 'task.json').is_file():
        return p / 'design'
    if (p / 'design' / 'state.json').is_file():
        return p / 'design'          # an autosize cell directory
    raise FileNotFoundError('not a task (no task.json, see launch flow-init) or design directory: %s' % p)


def skip_setting(names, by='user', source='launch run --skip', reason=None):
    """A skip list for the flow: names (a list or 'a,b'; '' / 'none' = nothing) -> {step: {by, source, reason}}. Every
    name must be a step the flow table lets skip (flowtable.check_skip), else StepRefused."""
    if isinstance(names, str):
        names = [] if names.strip().lower() in ('', 'none') else [x.strip() for x in names.split(',')]
    try:
        names = T.check_skip(list(names or []))
    except ValueError as exc:
        raise StepRefused(str(exc))
    return {n: {'by': by, 'source': source, 'reason': reason} for n in names}


def _layout_setting(task, cell_options, path, family, variant):
    """The layout estimate of a new design (layout_estimate.setting); a file that is not for the task is refused."""
    from . import layout_estimate as L
    try:
        out = L.setting(cell_options, path, pdk=(read_json(task / 'task.json').get('spec') or {}).get('pdk'))
    except L.ContextError as exc:
        raise StepRefused(str(exc)) from exc
    made_for = ((out or {}).get('data') or {}).get('structure')
    if made_for and (family != made_for.split('/')[0] or variant not in (None, made_for.split('/')[1])):
        raise StepRefused('the layout context is for %s, the task designs %s (--family F --variant V)' % (
            made_for, '%s/%s' % (family, variant or '?') if family else 'a structure still to be chosen'))
    return out


def init(task, family=None, variant=None, mode='unmanaged', budget=64, solver_budget=None, gain_budget=48, no_seed=False,
         timeout_s=300, q_target=20, chain='full', cell_options=None, skip=None, use=None, layout_context=None):
    """Create <task>/design/state.json (next step: spec). Options are the cell settings of `launch autosize`; chain
    'full' (default) runs A-G (spec -> select -> pdk -> design -> delivery chain -> learn), 'design' stops the chain
    after the cell design (spec -> select -> seed ... explore -> learn). layout_context: a layout context file; the band
    is then judged with its elements instead of the general layout estimate (layout_estimate.py; cell option
    layout_estimate=false: neither)."""
    from ..kernel.solver_budget import DEFAULT_TOTAL
    if mode not in MODES:
        raise StepRefused('mode must be one of %s' % (MODES,))
    if chain not in CHAINS:
        raise StepRefused('chain must be one of %s' % (CHAINS,))
    t = Path(task).resolve()
    if not (t / 'task.json').is_file():
        raise FileNotFoundError('no task.json in %s (create the task with launch flow-init)' % t)
    root = t / 'design'
    if (root / 'state.json').is_file():
        raise FileExistsError('design state exists: %s (launch step status --task %s)' % (root / 'state.json', t))
    opts = {'dir': str(t), 'family': family, 'variant': variant, 'mode': mode, 'budget': int(budget),
            'solver_budget': int(solver_budget or DEFAULT_TOTAL), 'gain_budget': int(gain_budget), 'no_seed': bool(no_seed),
            'timeout_s': int(timeout_s), 'q_target': float(q_target), 'chain': chain}
    cell_options = dict(cell_options or {})
    layout = _layout_setting(t, cell_options, layout_context, family, variant)
    if layout:
        opts['layout_estimate'] = layout
        if layout.get('data'):
            opts['family'], opts['variant'] = family, variant = layout['data']['structure'].split('/')
    if cell_options:
        # cell settings of the task's design (launch run --set cell.<key>=v): applied when the seed step sets the cell up
        opts['cell_options'] = dict(cell_options)
    if skip:
        # steps the task skips (a task setting; `launch run --skip a,b` on the first call): {step: {by, source, reason}}
        opts['skip'] = skip if isinstance(skip, dict) else skip_setting(skip, source='task setting')
        bad = [n for n in opts['skip'] if n not in T.CHAINS[chain]]
        if bad:
            raise StepRefused('step(s) to skip that are not in the %s chain: %s' % (chain, ', '.join(bad)))
        if 'select' in opts['skip'] and not family:
            raise StepRefused('select cannot be skipped: the task gives no structure (--family F [--variant V])')
    if use:
        # strategy overrides of the task (`launch run --use SLOT=STRATEGY` on the first call): {slot: {name, ...}}
        from . import strategies
        use = strategies.merge_use({}, use)
        if family and use:
            strategies.validate_use(family, variant, use)
        if use:
            opts['use'] = use
    flow = CellFlow.create_task(root, opts)
    _decisions_file(root).touch()
    return flow.document()['summary']


def _state(root):
    """The design state alone, without the executor of its cell."""
    from .cellflow import _decode, _migrate
    st = _decode(read_state(root)['graph'])
    _migrate(st)
    return st


def _load(task):
    """The design flow of a task or design directory. Refused for a copied task: its state and records name the folders of the
    original, which a step would write to."""
    root = design_root(task)
    was, here = ((read_state(root).get('summary') or {}).get('task') or {}).get('dir'), root.parent
    if was and Path(was).resolve() != here:
        raise StepRefused('%s is a copy of the task %s: its design state writes there. Continue in that folder, or start a new task; '
                          '`step artifacts` works on a copy' % (here, was))
    return CellFlow.load(root)


def _executor(flow):
    return 'agent-managed' if flow.st.get('mode', 'unmanaged') == 'managed' else 'agent-operator'


def _decisions_file(root):
    return Path(root) / 'decisions.jsonl'


def _decisions(root):
    p = _decisions_file(root)
    if not p.is_file():
        return []
    return [json.loads(x) for x in p.read_text(encoding='utf-8').splitlines() if x.strip()]


def _step_dirs(root):
    d = Path(root) / 'steps'
    return sorted(d.iterdir()) if d.is_dir() else []


def _last_record(root):
    for d in reversed(_step_dirs(root)):
        if (d / 'step.json').is_file():
            return read_json(d / 'step.json')
    return None


PRUNED_MARK = 'state_in.pruned'


def prune_snapshots(task, dry_run=False):
    """Remove the input-state snapshots (state_in.json.gz) a rollback can no longer need: `_rollback` (--from, --rerun) uses
    only the latest call of a step name, so the first step, the last step and the latest call of each step name keep theirs.
    A removed snapshot leaves a small state_in.pruned marker (the rollback error names it). Returns {'kept', 'removed',
    'bytes_freed'}."""
    root = design_root(task)
    dirs = [d for d in _step_dirs(root) if (d / 'state_in.json.gz').is_file()]
    keep = set()
    if dirs:
        keep.update((dirs[0].name, dirs[-1].name))
        latest = {}
        for d in dirs:
            latest[d.name.split('-', 1)[1]] = d.name
        keep.update(latest.values())
    removed, freed = [], 0
    for d in dirs:
        if d.name in keep:
            continue
        f = d / 'state_in.json.gz'
        freed += f.stat().st_size
        removed.append(d.name)
        if not dry_run:
            f.unlink()
            (d / PRUNED_MARK).write_text('input state removed by launch step prune at %s\n' % time.strftime('%Y-%m-%dT%H:%M:%S'))
    return {'design_root': str(root), 'dry_run': bool(dry_run), 'kept': sorted(keep), 'removed': removed, 'bytes_freed': freed}


def _rollback(flow, name):
    """Restore the state from before the latest call of `name` (its state_in snapshot); later records stay, marked
    superseded. Returns the new flow."""
    root = flow.root
    dirs = [d for d in _step_dirs(root) if d.name.split('-', 1)[1] == name and (d / 'state_in.json.gz').is_file()]
    if not dirs:
        gone = [d.name for d in _step_dirs(root) if d.name.split('-', 1)[1] == name and (d / PRUNED_MARK).is_file()]
        if gone:
            raise StepRefused('the input state of step %r was removed by snapshot pruning (%s; after delivery only the first and '
                              'last step and the latest call of each step name keep theirs): it cannot be restarted with --from '
                              'or --rerun' % (name, ', '.join(gone)))
        raise StepRefused('step %r has no recorded input state in %s' % (name, root))
    src = dirs[-1]
    n0 = int(src.name.split('-', 1)[0])
    with gzip.open(src / 'state_in.json.gz', 'rt', encoding='utf-8') as f:
        doc = json.loads(f.read())
    for d in _step_dirs(root):
        n = int(d.name.split('-', 1)[0])
        if n >= n0 and (d / 'step.json').is_file():
            rec = read_json(d / 'step.json')
            if not rec.get('superseded'):
                rec['superseded'] = {'by_rollback_to': src.name, 'at': time.time()}
                write_json(d / 'step.json', rec)
    nmax = max(int(d.name.split('-', 1)[0]) for d in _step_dirs(root))
    new = CellFlow.load(root, state=doc)
    new.st['n'] = nmax
    new.st.setdefault('history', []).append({'rollback_to': src.name, 'at': time.time()})
    new.st['mode'] = flow.st.get('mode', new.st.get('mode', 'unmanaged'))
    new.st['done'] = False
    new.st.pop('last_failure', None)
    new.save()
    return new


# ------------------------------------------------------------------------------------------ the interface
def status(task):
    root = design_root(task)
    doc = read_state(root)
    out = {k: v for k, v in doc.items() if k != 'graph'}
    out['design_root'] = str(root)
    out['last_step'] = _brief_record(_last_record(root))
    out['decisions'] = len(_decisions(root))
    if doc.get('done') and doc.get('status'):
        out['delivery'] = _delivery_hint(doc)
    return out


def _brief_record(r):
    if not r:
        return None
    return {k: r.get(k) for k in ('n', 'step', 'executor', 'status', 'verdict', 'diagnosis', 'next', 'error', 'solver_processes',
                                  'hb_runs', 'elapsed_s', 'decisions')}


def artifacts(task, measure=False):
    """`step artifacts`: <task>/accept and <task>/artifacts.json of a frozen, delivered task, formed again from its records
    (delivery/accept.py); the design, its freeze and its package stay as they are, and the task may be a copy. measure:
    simulate what is missing."""
    accept = optional('delivery.accept')
    if accept is None:
        raise StepRefused('the acceptance files need the delivery chain (vco_studio/delivery), which is not installed')
    from ..kernel import artifacts as files
    from .describe import version
    root, st = Path(task).resolve(), _state(design_root(task))
    try:
        measured = accept.measure_missing(root, log=lambda text: print(text, file=sys.stderr, flush=True)) if measure else []
        out = dict(accept.write(root), measured=measured)
    except accept.AcceptError as exc:
        raise StepRefused(str(exc))
    about, rows = _finished(st, root)
    result = conclusion(st, _started(root))
    files.write(root / files.NAME, 'step artifacts', uuid.uuid4().hex[:12], 'done', rows, about=about, result=result,
                tool=('autodesign', version()))
    return dict(out, artifacts=str(root / files.NAME), result=result)


def set_mode(task, mode, why):
    """Switch the task between unmanaged and managed (recorded in the decisions and the state history)."""
    if mode not in MODES:
        raise StepRefused('mode must be one of %s' % (MODES,))
    if not why:
        raise StepRefused('give the reason (--why)')
    if not (design_root(task) / 'state.json').is_file() and (Path(task) / 'task.json').is_file():
        # right after flow-init: the design state starts here (same defaults as the first step run)
        init(task)
    flow = _load(task)
    old = flow.st.get('mode', 'unmanaged')
    flow.st['mode'] = mode
    flow.st.setdefault('history', []).append({'mode': mode, 'from': old, 'why': why, 'at': time.time()})
    flow.save()
    _append_decision(flow.root, {'kind': 'mode', 'from': old, 'to': mode, 'why': why, 'executor': 'agent-managed' if mode == 'managed' else 'agent-operator'})
    return {'mode': mode, 'previous': old, 'next': flow.st.get('next')}


def run(task, name=None, rerun=False, managed=False, executor=None, require_decision=True, **params):
    """Run one step (default: the policy's next step). Unmanaged: no params, only the next step (agent operator).
    Managed: options/parameters (param.<name>=v, cell.<key>=v), rerun of an earlier step from its input state; the
    previous managed step must carry a recorded decision (step record)."""
    why = params.pop('why', None)
    status_dir = params.pop('status_dir', None)
    flow = _load(task)
    if managed and flow.st.get('mode', 'unmanaged') != 'managed':
        set_mode(task, 'managed', why or 'switched by step run --managed')
        flow = _load(task)
    mode = flow.st.get('mode', 'unmanaged')
    executor = executor or _executor(flow)
    if name in EXTRA_STEPS:
        return _side(flow, name, params, mode, executor, require_decision)
    name = name or flow.st.get('next')
    if name is None:
        raise StepRefused('the design flow is finished (status %s); delivery: %s' % (flow.st.get('status'),
                          json.dumps(_delivery_hint(flow.document()), ensure_ascii=False)))
    if mode == 'unmanaged' and params:
        raise StepRefused('unmanaged mode: the default policy takes no step parameters (%s). Switch to managed mode '
                          '(launch step mode --task T managed --why ..., or step run --managed) to change a step'
                          % ', '.join(sorted(params)))
    if name != flow.st.get('next'):
        if mode != 'managed' or not rerun:
            raise StepRefused('step %r is not the next step (next: %r)%s' % (name, flow.st.get('next'),
                              '' if mode == 'managed' else '; unmanaged mode runs the steps in the policy order without skips'))
        flow = _rollback(flow, name)
    if mode == 'managed' and require_decision:
        last = _last_record(flow.root)
        if last and last.get('executor') == 'agent-managed' and not last.get('superseded') and not last.get('decisions'):
            raise StepRefused('managed mode: record the decision on step %d (%s) first: launch step record --task T '
                              '--decision "..." --why "..."' % (last['n'], last['step']))
    flow.composite = False             # an agent runs the shape phases as separate steps
    rec = _tracked(flow, status_dir, 'step run', lambda: flow.run_step(name, params, executor=executor))
    doc = read_state(flow.root)        # after a retryable failure the state on disk is the start of the failed step
    out = {'record': rec, 'state': doc['summary'], 'next': doc['next'], 'done': bool(doc['done']), 'last_failure': doc.get('last_failure')}
    if status_dir:
        out['status_file'] = str(Path(status_dir).resolve() / 'status.json')
    return out


def _tracked(flow, status_dir, command, body):
    """Run `body()` with <status_dir>/status.json kept (vco_studio/autodesign/flowstatus.py); without a directory just run it.
    A task directory gets its <task>/artifacts.json last, whatever the end of the run (``_artifacts``)."""
    if not status_dir:
        return body()
    from ..kernel import artifacts
    from .flowstatus import Tracker
    with artifacts.Recorder(status_dir) as made:
        tracker = Tracker(status_dir, command, flow)
        try:
            with tracker:
                flow.tracker = tracker
                try:
                    return body()
                finally:
                    flow.tracker = None
        finally:
            if (Path(status_dir) / 'task.json').is_file():
                made.run = tracker.run
                made.result = {'done': conclusion(flow.st, _started(status_dir)), 'failed': 'failed'}.get(made.run.doc['state'])
                try:
                    made.about, made.rows = _finished(flow.st, status_dir)
                except Exception as exc:  # noqa: BLE001 - the list never replaces the outcome of the run
                    print('the artifacts of the task cannot be listed: %s: %s' % (type(exc).__name__, exc), file=sys.stderr)


def _finished(st, folder):
    """(design record, rows) of <task>/artifacts.json: the finished artifacts as the delivery chain finds them in the task."""
    task = st.get('task') or {}
    ch = task.get('chosen') or task
    about = {'family': ch.get('family'), 'variant': ch.get('variant'), 'pdk': (task.get('spec') or {}).get('pdk')}
    accept = optional('delivery.accept')
    if accept is None:
        return about, []
    found, rows = accept.artifact_rows(folder)
    return found or about, rows


CONCLUSIONS = {'pass': 'pass', 'constraint_fail': 'constraint_fail', 'infeasible': 'infeasible'}


def _started(task):
    """Does the frozen design start at H1 (delivery/accept.py)? None when that was not measured."""
    accept = optional('delivery.accept')
    return accept.started(task) if accept else None


def conclusion(st, started=None):
    """What the design came to, apart from whether the run ended: 'pass', 'constraint_fail', 'infeasible' or 'failed', None
    while the cell design is not finished. A design that passes the cell but not the freeze, or not the judgement of
    the PVT grid, or that does not start at H1 (``started``), is constraint_fail; one whose grid could not be judged is failed."""
    status = st.get('status')
    if status is None:
        return None
    word = CONCLUSIONS.get(status, 'failed')
    cs = (st.get('task') or {}).get('chain_state') or {}
    freeze, verify = (cs.get('freeze') or {}).get('verdict'), (cs.get('verify') or {}).get('verdict')
    if word == 'pass' and (freeze not in (None, 'frozen') or verify == 'fail' or started is False):
        return 'constraint_fail'
    return 'failed' if word == 'pass' and verify in ('incomplete', 'failed') else word


def _side(flow, name, params, mode, executor, require_decision=True):
    """verify / tool: outside the policy order, managed only; the flow position does not change."""
    if flow.st.get('stage') == 'task' and flow.st.get('next') in ('spec', 'select', 'pdk', 'seed') and name == 'tool':
        raise StepRefused('step tool needs a design: run the design steps first (next: %s)' % flow.st.get('next'))
    if mode != 'managed':
        raise StepRefused('unmanaged mode: %s is outside the default policy; switch to managed mode first (launch step mode '
                          '--task T managed --why ...)' % name)
    if require_decision:
        last = _last_record(flow.root)
        if last and last.get('executor') == 'agent-managed' and not last.get('superseded') and not last.get('decisions'):
            raise StepRefused('managed mode: record the decision on step %d (%s) first: launch step record --task T '
                              '--decision "..." --why "..."' % (last['n'], last['step']))
    flow.composite = False
    rec = flow.run_side(name, params, executor=executor)
    doc = read_state(flow.root)
    return {'record': rec, 'state': doc['summary'], 'next': doc['next'], 'done': bool(doc['done']), 'last_failure': doc.get('last_failure')}


def tool(task, name, argv=None, timeout_s=7200, why=None):
    """`launch step tool <name> --task T -- <arguments>`: a local script between steps (managed), one step record."""
    params = {'tool': name, 'argv': list(argv or []), 'timeout_s': int(timeout_s)}
    if why:
        params['why'] = why
    return run(task, 'tool', **params)


def cell_settings(items):
    """`launch run --set cell.<key>=<value>` -> {key: value}; only cell settings are accepted there (step options and
    design parameters belong to `launch step run` in managed mode): a key cellsettings.py lists, with a value it takes."""
    from . import cellsettings, flowopts
    out = {}
    for k, v in _parse_set(items).items():
        if not k.startswith('cell.') or not k[5:]:
            raise StepRefused('launch run --set takes cell settings only (cell.<key>=<value>), got %r' % k)
        if k[5:] in flowopts.REMOVED:
            raise StepRefused('cell.%s: %s' % (k[5:], flowopts.REMOVED[k[5:]]))
        try:
            out[k[5:]] = cellsettings.check(k[5:], v)
        except ValueError as exc:
            raise StepRefused(str(exc))
    return out


def reached(flow, until):
    """Has the flow run the step `until` and does it stand behind it? A run asked to stop there has nothing to do."""
    st = flow.st
    if until is None or until == st.get('next'):
        return False
    done = [r['step'] for r in (read_json(d / 'step.json') for d in _step_dirs(flow.root) if (d / 'step.json').is_file())
            if not r.get('superseded') and r.get('status') in ('ok', 'skipped')]
    order = T.CHAINS[flow._chain_name()]
    return until in done and bool(st.get('done') or done[-1] == until
                                  or until in order and st.get('next') in order and order.index(st['next']) > order.index(until))


def _cell_change(st, cell_set):
    """The cell settings that differ from what the design has."""
    have = st['cell'] if isinstance(st.get('cell'), dict) else (st.get('task') or {}).get('cell_options') or {}
    return {k: v for k, v in (cell_set or {}).items() if k not in have or have[k] != v}


def conduct(task=None, until=None, start=None, design=None, executor='program', cell_set=None, skip=None, use=None,
            status_dir=None, layout_context=None):
    """`launch run`: the default policy from the current state (or from the input state of `start`) until the flow ends,
    a step fails, or the step `until` has run. cell_set: cell settings (flow options, ...) written into the cell before
    the first step of this call (a task whose cell is not set up yet keeps them for its seed step). skip: the flow's
    skip list ({step: {...}} of skip_setting, {} clears it; None keeps what the state has). use: strategy overrides
    ({slot: {...}}; None keeps). status_dir: the directory whose status.json this run keeps."""
    root = Path(design).resolve() if design else design_root(task)
    flow = _load(root)
    if start:
        flow = _rollback(flow, start)
    behind = not start and reached(flow, until)
    cell_set = dict(cell_set or {})
    from . import layout_estimate as L
    try:
        if not L.unchanged((flow.st.get('task') or {}).get('layout_estimate'), cell_set, layout_context):
            raise StepRefused('the layout estimate is taken when the design starts (cell.layout_estimate, --layout-context): another '
                              'one is a new task')
    except L.ContextError as exc:
        raise StepRefused(str(exc)) from exc
    cell_set = _cell_change(flow.st, cell_set)
    if behind and (cell_set or skip is not None or use is not None):
        raise StepRefused('the design has already run %s: %s would change nothing (--from STEP starts again from a step)' % (
            until, ', '.join(['cell.%s' % k for k in cell_set] + ['--skip'] * (skip is not None) + ['--use'] * (use is not None))))
    if skip is not None or use is not None:
        _flow_settings(flow, skip, use)
    if cell_set:
        st = flow.st
        if isinstance(st.get('cell'), dict):
            st['cell'].update(cell_set)
            if isinstance(st.get('record'), dict):
                st['record'].setdefault('cell_set', []).append({'at_step': st.get('n'), 'next': st.get('next'), 'set': dict(cell_set)})
                from . import flowopts
                st['record']['flow_options'] = flowopts.record(st['cell'])
        elif isinstance(st.get('task'), dict):
            st['task'].setdefault('cell_options', {}).update(cell_set)
        else:
            raise StepRefused('this design state has no cell to set')
        flow.save()
    # the shape phases run as separate steps when the run stops at one of them or skips one
    flow.composite = until not in ('realize', 'equalize') and 'equalize' not in (flow.st.get('skip') or {})
    records = []

    def loop():
        if behind:
            if flow.tracker:
                flow.tracker.run.finish('done', message='Step %s has already run' % until)
            return
        while not flow.st.get('done') and flow.st.get('next'):
            name = flow.st['next']
            rec = flow.run_step(name, executor=executor)
            records.append(_brief_record(rec))
            if rec.get('status') not in ('failed', 'blocked') and flow.st.pop('last_failure', None):
                flow.save()                # the step that failed before has run
            if rec.get('status') in ('failed', 'blocked') or (until and until in (name, rec.get('step'))):
                break
    _tracked(flow, status_dir, 'run', loop)
    doc = read_state(root)             # after a retryable failure the state on disk is the start of the failed step
    out = {'design_root': str(root), 'steps': records, 'next': doc['next'], 'done': doc['done'], 'status': doc.get('status'),
           'last_failure': doc.get('last_failure'), 'blocked': _blocked(doc), 'summary': doc['summary']}
    if behind:
        out['reached'] = until
    if status_dir:
        out['status_file'] = str(Path(status_dir).resolve() / 'status.json')
    if flow.st.get('skip'):
        out['skip'] = sorted(flow.st['skip'])
    if flow.st.get('use'):
        out['use'] = {k: v.get('name') for k, v in flow.st['use'].items()}
    if doc['done'] and doc.get('status'):
        out['delivery'] = _delivery_hint(doc)
    if doc.get('status') not in (None, 'pass') or out['blocked']:
        diag = _diagnosis(flow)
        if diag and 'summary' in diag:
            out['diagnosis'] = {k: diag.get(k) for k in ('primary', 'classes', 'failed_step', 'summary', 'suggestions')}
            if (flow.workdir / 'diagnosis.json').is_file():
                out['diagnosis']['file'] = str(flow.workdir / 'diagnosis.json')
    return out


def _flow_settings(flow, skip=None, use=None):
    """Write the flow's skip list and strategy overrides into the state (and the cell record once there is one); a
    change is noted in the state history."""
    st = flow.st
    chain = flow._chain_name()
    change = {}
    if skip is not None:
        bad = [n for n in skip if n not in T.CHAINS[chain]]
        if bad:
            raise StepRefused('step(s) to skip that are not in the %s chain of this flow: %s' % (chain, ', '.join(bad)))
        if 'select' in skip and st.get('next') in ('spec', 'select') and not (st.get('task') or {}).get('family'):
            raise StepRefused('select cannot be skipped: the task gives no structure (--family F [--variant V])')
        if sorted(skip) != sorted(st.get('skip') or {}):
            change['skip'] = sorted(skip)
        st['skip'] = dict(skip)
    if use is not None:
        from . import strategies
        strategies.apply_use(flow, use, change)
    if change:
        st.setdefault('history', []).append(dict(change, at=time.time(), n=st.get('n')))
        if isinstance(st.get('record'), dict):
            st['record'].setdefault('flow_settings', []).append(dict(change, at_step=st.get('n'), next=st.get('next')))
    flow.save()


def _diagnosis(flow):
    """The failure diagnosis for the agent: the cell's diagnosis.json once the cell design ended
    without a pass, else the current base candidate's evaluation when it does not pass (computed from the state)."""
    from . import diagnosis as D
    try:
        st = flow.st
        p = flow.workdir / 'diagnosis.json'
        if st.get('status') not in (None, 'pass') and p.is_file():
            return json.loads(p.read_text())
        cur = st.get('cur') or {}
        if st.get('stage') == 'candidate' and cur.get('e'):
            pre = (cur.get('out') or {}).get('presize')
            return D.candidate(cur['e'], st.get('cell') or {}, pre if isinstance(pre, list) else None, flow.workdir,
                               (cur.get('prj') or {}).get('parameters'))
    except Exception as exc:  # noqa: BLE001 - a diagnosis never blocks the context
        return {'error': str(exc)[:200]}
    return None


def _blocked(doc):
    g = doc.get('summary') or {}
    return g.get('blocked')


def _delivery_hint(doc):
    """Where the delivery is: the package of the deliver step (full chain), else the flow commands (design chain)."""
    t = (doc.get('summary') or {}).get('task') or {}
    if t.get('chain') == 'full':
        return {'package': t.get('delivery'), 'note': DELIVERY_STEPS_NOTE}
    return DELIVERY


def _append_decision(root, row):
    row = dict(row, at=time.strftime('%Y-%m-%dT%H:%M:%S'))
    with open(_decisions_file(root), 'a', encoding='utf-8') as f:
        f.write(json.dumps(row, ensure_ascii=False) + '\n')
    return row


def record(task, decision, why, evidence=None, step=None):
    """Record an agent decision on a step (default: the latest step record): decisions.jsonl, the step record's
    `decisions`, and the task's DECISIONS.md."""
    if not decision or not why:
        raise StepRefused('a decision needs --decision and --why')
    root = design_root(task)
    target = None
    for d in reversed(_step_dirs(root)):
        if not (d / 'step.json').is_file():
            continue
        r = read_json(d / 'step.json')
        if step is None or str(r.get('n')) == str(step) or r.get('step') == step:
            target = (d, r)
            break
    doc = read_state(root)
    executor = 'agent-managed' if doc.get('mode') == 'managed' else 'agent-operator'
    row = _append_decision(root, {'kind': 'decision', 'step': target[1]['step'] if target else None, 'n': target[1]['n'] if target else None,
                                  'decision': decision, 'why': why, 'evidence': list(evidence or []), 'executor': executor})
    if target:
        d, r = target
        r.setdefault('decisions', []).append({k: row[k] for k in ('decision', 'why', 'evidence', 'executor', 'at')})
        write_json(d / 'step.json', r)
    task_dir = root.parent
    if (task_dir / 'DECISIONS.md').is_file():
        with open(task_dir / 'DECISIONS.md', 'a', encoding='utf-8') as f:
            f.write('\n- %s step %s (%s): %s — why: %s%s\n' % (row['at'], row.get('n'), row.get('step'), decision, why,
                                                            (' — evidence: ' + ', '.join(row['evidence'])) if row['evidence'] else ''))
    return row


def context(task, name=None, kb=True, full=None):
    """Context pack before a step: state, last step diagnosis, contract, options with effects; in managed mode also the
    knowledge (cards, KB search, lookup rows, nearest measured designs, bank reference rows, lessons, step/structure
    docs, skills, local scripts)."""
    root = design_root(task)
    flow = _load(root)
    st = flow.st
    name = name or st.get('next')
    c = contract(name)
    last = _last_record(root)
    out = {'step': name, 'next': st.get('next'), 'mode': st.get('mode', 'unmanaged'), 'state': flow.summary(),
           'last_step': _brief_record(last), 'last_output': (last or {}).get('output'), 'last_failure': st.get('last_failure'),
           'contract': {k: c[k] for k in ('does', 'inputs', 'outputs', 'verdicts', 'failures', 'implementation', 'doc', 'skill_paths')},
           'options': {k: {'effect': v, 'set': '--set %s=<value>' % k} for k, v in c['options'].items()},
           'design_parameters': '--set param.<name>=<value> (current: %s)' % sorted(((flow._current_project() or {}).get('parameters') or {})),
           'decisions_so_far': _decisions(root)[-5:]}
    from . import gainmodel as G
    cell0 = st.get('cell') or {}
    if cell0:
        # the supply: a requirement (spec) or a design variable (docs/RULES.md Supply)
        out['vdd'] = G.vdd_record(cell0, flow._current_project() or st.get('project'), st.get('vdd_plan'))
        # the tail-resistor code knob and the current design's table (docs/RULES.md Tail resistor array)
        from . import tailsel
        out['tail_r'] = tailsel.context_record(cell0, flow._current_project() or st.get('project'))
    diag = _diagnosis(flow)
    if diag:
        out['diagnosis'] = diag
    managed = st.get('mode', 'unmanaged') == 'managed' if full is None else bool(full)
    if not managed:
        out['note'] = ('unmanaged mode: the default policy runs without knowledge lookups or reference data; switch to '
                       'managed (launch step mode --task T managed --why ...) for the full context')
        return out
    from .step_knowledge import context_pack
    cell = st.get('cell') or {}
    task_opts = st.get('task') or {}
    ch = task_opts.get('chosen') or {}
    cond = {'pdk': cell.get('pdk') or (task_opts.get('spec') or {}).get('pdk'), 'family': cell.get('family') or ch.get('family') or task_opts.get('family'),
            'variant': cell.get('variant') or ch.get('variant') or task_opts.get('variant'), 'f0_hz': cell.get('f0_hz'),
            'p_cap_mw': cell.get('p_cap_mw'), 'tr_min': cell.get('tr_min_spec', cell.get('tr_min')), 'tr_design': cell.get('tr_min')}
    if cond['f0_hz'] is None and task_opts.get('spec'):
        from .cellflow import _band
        f0, tr = _band(task_opts['spec'])
        cond.update(f0_hz=f0, tr_min=tr, p_cap_mw=task_opts['spec'].get('power_max_mw'))
    symptoms = list((last or {}).get('diagnosis') or [])
    if diag and diag.get('primary'):
        symptoms.append(diag['primary'])
    ev = ((last or {}).get('output') or {}).get('evaluation') or {}
    if ev.get('failure_class'):
        symptoms.append(ev['failure_class'])
    out['knowledge'] = context_pack(name, {k: v for k, v in cond.items() if v is not None}, symptoms=symptoms or None, kb=kb)
    out['actions'] = _actions(name, last)
    d = root / 'context'
    d.mkdir(exist_ok=True)
    write_json(d / ('%03d-%s.json' % (int(st.get('n', 0)) + 1, name)), json.loads(json.dumps(out, default=str)))
    return out


def _actions(name, last):
    """Possible actions before `name` with their expected effect (managed mode)."""
    acts = [{'action': 'launch step run %s --task T' % name, 'effect': 'the default policy for this step'}]
    for k, v in CONTRACTS[name]['options'].items():
        acts.append({'action': 'launch step run %s --task T --set %s=<value>' % (name, k), 'effect': v})
    diag = set((last or {}).get('diagnosis') or [])
    if 'NO_START' in diag or 'GAIN_LOW' in diag:
        acts.append({'action': 'skills/eda-vco-gm-core; launch loopgain <gen> --output D --f-ghz F',
                     'effect': 'locate the gain shortfall (gm, Rp, Z21) before choosing L up / wider core / higher VDD'})
    if 'TR_SHORT' in diag or 'BANK_C_RATIO_SHORT' in diag:
        acts.append({'action': 'skills/eda-vco-cap-array; launch bank-ac <gen> --output D --codes 0,15 --freq-ghz F',
                     'effect': 'C ratio and Q of the bank alone; fixed-C share that limits TR'})
    if any(x.startswith('SPEC_') for x in diag):
        acts.append({'action': 'confirm the targets with the user (spec verdict tight/unrealistic)', 'effect': 'a realistic spec before spending solver runs'})
    acts.append({'action': 'launch step run <earlier step> --task T --rerun [--set ...]', 'effect': 'redo an earlier step from its input state (later records are kept, marked superseded)'})
    acts.append({'action': 'launch run --task T [--from <step>]', 'effect': 'hand back to the default policy'})
    return acts


# ------------------------------------------------------------------------------------------ CLI
def _parse_set(items):
    out = {}
    for item in items or []:
        if '=' not in item:
            raise StepRefused('--set expects KEY=VALUE, got %r' % item)
        k, v = item.split('=', 1)
        try:
            out[k.strip()] = json.loads(v)
        except ValueError:
            out[k.strip()] = v
    return out


def cli_register(sub):
    h = 'design steps of the task (list/show/run/context/record/status/mode)'
    c = sub.add_parser('step', help=h, description=h)
    ss = c.add_subparsers(dest='step_cmd', metavar='<step command>')
    ss.required = True
    x = ss.add_parser('list', help='the flow table: the steps grouped by stage (skippable, strategy slots), the execution '
                                   'order and the options')
    _structure_args(x)
    x.add_argument('--chain', choices=CHAINS, default='full', help='the chain to list (default full)')
    x = ss.add_parser('show', help='contract of one step (stage, skippable, strategy slots and next steps; inputs, outputs, '
                                   'verdicts, failures, knowledge, skills, scripts)')
    x.add_argument('name')
    _structure_args(x)
    x = ss.add_parser('run', help='run one step (default: the next step of the policy)')
    x.add_argument('name', nargs='?')
    x.add_argument('--task', required=True, help='task directory (flow-init) or design directory')
    x.add_argument('--set', action='append', default=[], metavar='KEY=VALUE', help='managed mode: step option, param.<name>=v or cell.<key>=v')
    x.add_argument('--managed', action='store_true', help='switch the task to managed mode first (recorded)')
    x.add_argument('--why', help='reason of the mode switch')
    x.add_argument('--rerun', action='store_true', help='managed: run an earlier step again from its input state')
    x.add_argument('--skip', action='store_true', help='managed: skip this step (flow table: skippable steps only); the '
                                                       'record gets status skipped, the flow continues without its output')
    x = ss.add_parser('context', help='context pack before a step (state, diagnosis, contract; managed: knowledge and references)')
    x.add_argument('name', nargs='?')
    x.add_argument('--task', required=True)
    x.add_argument('--no-kb', action='store_true', help='skip the knowledge-base search')
    x.add_argument('--full', action='store_true', help='knowledge sections also in unmanaged mode (reading only)')
    x = ss.add_parser('record', help='record an agent decision on the latest (or given) step')
    x.add_argument('--task', required=True)
    x.add_argument('--decision', required=True)
    x.add_argument('--why', required=True)
    x.add_argument('--evidence', action='append', default=[])
    x.add_argument('--step', help='step number or name (default: the latest record)')
    x = ss.add_parser('status', help='design state summary, next step, last step record')
    x.add_argument('--task', required=True)
    x = ss.add_parser('mode', help='switch unmanaged/managed (recorded)')
    x.add_argument('mode', choices=MODES)
    x.add_argument('--task', required=True)
    x.add_argument('--why', required=True)
    x = ss.add_parser('prune', help='remove the step input-state snapshots a rerun cannot need (keeps the first and last step '
                                    'and the latest call of each step name; done automatically after a successful deliver)')
    x.add_argument('--task', required=True)
    x.add_argument('--dry-run', action='store_true', help='only report what would be removed')
    x = ss.add_parser('artifacts', help='write <task>/accept (result table, bias, measurement plan, acceptance checks) and '
                                        '<task>/artifacts.json of a delivered task from its records; the deliver step does it as well')
    x.add_argument('--task', required=True)
    x.add_argument('--measure-missing', action='store_true', help='also simulate what the checks need and the delivery did not '
                                                                  'measure (the start-up transient at H1)')
    x = ss.add_parser('layout', help='the layout estimate of the chosen design, beside the frequencies measured after layout')
    x.add_argument('--task', required=True)
    x.add_argument('--post', metavar='RESULTS.csv', help='result table of the post-layout run (ic.results.v1, view extracted)')
    x.add_argument('--layout-context', metavar='FILE', help='estimate with this layout context file')
    x = ss.add_parser('init', help='create the design state of a task (launch run does it on first use)')
    _init_args(x)
    x = ss.add_parser('tool', help='managed: run a local script between steps as one step record (launch step tool '
                                   '<name> --task T -- <arguments>; {gen} {project} {f0_ghz} {task} {design} expand)')
    chain = optional('delivery.chain')     # the tools are listed by the delivery chain; without it, no list
    x.add_argument('tool', choices=None if chain is None else sorted(chain.TOOLS))
    x.add_argument('--task', required=True)
    x.add_argument('--timeout', type=int, default=7200)
    x.add_argument('--why', help='reason of a mode switch (with --managed)')
    x.add_argument('--managed', action='store_true', help='switch the task to managed mode first (recorded)')
    x.add_argument('argv', nargs='*', help='arguments of the tool, after --')
    h = 'run the design steps with the default policy (the unmanaged conductor; autosize uses the same steps)'
    c = sub.add_parser('run', help=h, description=h)
    g = c.add_mutually_exclusive_group(required=True)
    g.add_argument('--task', help='task directory (flow-init); the design state is <task>/design')
    g.add_argument('--design', help='design directory of an autosize cell (<cell>/design) to continue')
    c.add_argument('--until', help='stop after this step has run')
    c.add_argument('--from', dest='start', help='restart from the input state of the latest call of this step')
    c.add_argument('--set', action='append', default=[], metavar='cell.KEY=VALUE',
                   help='cell setting of the design, e.g. a flow option: cell.pvt_prior=false, cell.checks_first=false, '
                        'cell.recover_prune=false, cell.redesign_warm=false, cell.hb_dedupe=false, cell.cmr_device_caps=false, '
                        'cell.variant_power_keep=false, cell.variant_2f_quick=false (all on by default)')
    c.add_argument('--layout-context', metavar='FILE',
                   help='what a layout of this structure adds (a layout context file): the band is judged after layout with it '
                        'instead of the general estimate; taken when the design starts, kept with the task '
                        '(--set cell.layout_estimate=false: judge the band before layout)')
    c.add_argument('--skip', metavar='STEP[,STEP...]',
                   help='steps the flow skips from now on (kept in the design state; `none` clears the list): skippable '
                        'steps only (launch step list), e.g. --skip twof,multistart. A skipped step is recorded (status '
                        'skipped) and the flow continues as if it had produced nothing')
    c.add_argument('--skip-reason', help='why (recorded with every skipped step)')
    c.add_argument('--use', action='append', default=[], metavar='SLOT=STRATEGY',
                   help="use this strategy in a slot instead of the structure pack's choice, for this design (kept in the "
                        'design state, recorded): harmonic_2f=none|aux_per_code|ratio|cmr_z11, gain_knobs=registry, and '
                        'before the seed step bias=current_source|self_biased, candidates=recipe_list|none; a part of the '
                        'design (slots[]): component:tail_r=none, component:bank=<registered implementation>; a pack may '
                        'register more (launch step list --task T shows the choice); SLOT=default returns to the pack')
    _init_args(c, task=False)


def _structure_args(x):
    x.add_argument('--task', help="show the strategies of this task's structure (with its --use overrides)")
    x.add_argument('--family', help='show the strategies of this structure')
    x.add_argument('--variant')


def _init_args(x, task=True):
    if task:
        x.add_argument('--task', required=True)
    x.add_argument('--family')
    x.add_argument('--variant')
    x.add_argument('--mode', choices=MODES, default='unmanaged')
    x.add_argument('--budget', type=int, default=64, help='HB runs per base candidate (as autosize)')
    x.add_argument('--solver-budget', type=int, default=None, help='total solver-process cap per cell (as autosize)')
    x.add_argument('--gain-budget', type=int, default=48)
    x.add_argument('--no-seed', action='store_true')
    x.add_argument('--chain', choices=CHAINS, default='full',
                   help='full: A-G (pdk check, design, delivery chain); design: stop after the cell design (then learn)')


def _init_kw(args):
    return dict(family=args.family, variant=args.variant, mode=args.mode, budget=args.budget, solver_budget=args.solver_budget,
                gain_budget=args.gain_budget, no_seed=args.no_seed, chain=args.chain)


def _code(rec):
    from ..kernel.cliutil import EXIT_OK, EXIT_MEASURE_FAILED
    return EXIT_MEASURE_FAILED if (rec or {}).get('status') in ('failed', 'blocked') else EXIT_OK


GATED = ('run', 'init', 'context', 'tool')     # `step` commands that work on the design of a structure


def require_recipe(task=None, family=None, variant=None):
    """The check of a design command before it writes a file or starts a solver process: the structure of the task's
    design state (else the one given) must have a design recipe (recipes.require: RecipeMissing, exit code 2). A task
    whose structure the select step will choose passes; that step chooses among the structures that have one."""
    from . import recipes
    structure = None
    if task:
        try:
            structure = structure_of(task)
        except (OSError, ValueError, KeyError):         # no design state yet, or not a task: the command says so
            structure = None
    if structure is None and family:
        structure = (family, variant)
    if structure is not None:
        recipes.require(structure[0], structure[1])


def _same_structure(task, family, variant):
    """A run on a design that exists goes on with its structure: another one on the command line is refused."""
    if not family and not variant:
        return
    have = structure_of(task)
    if have is None:
        raise StepRefused('the task lets the select step choose the structure: --family is taken when the design state is created')
    if (family or have[0], variant or have[1]) != have[:2]:
        raise StepRefused('the task designs %s/%s, not %s/%s: another structure is a task of its own (launch flow-init)'
                          % (have[0], have[1], family or have[0], variant or have[1]))


def cli_dispatch(args):
    from ..kernel.cliutil import EXIT_OK, EXIT_INVALID
    if args.command not in ('step', 'run'):
        return None
    if args.command == 'run' or args.step_cmd in GATED:
        require_recipe(getattr(args, 'task', None) or getattr(args, 'design', None), getattr(args, 'family', None),
                       getattr(args, 'variant', None))
    try:
        if args.command == 'run':
            cell_set = cell_settings(getattr(args, 'set', None))
            skip = None if args.skip is None else skip_setting(args.skip, reason=args.skip_reason)
            use = None
            if args.use:
                from . import strategies
                use = strategies.parse_use(args.use)
            if args.task and not (Path(args.task) / 'design' / 'state.json').is_file() and (Path(args.task) / 'task.json').is_file():
                init(args.task, cell_options=cell_set, skip=skip, use=use, layout_context=args.layout_context, **_init_kw(args))
                cell_set = use = args.layout_context = None
            else:
                _same_structure(args.task or args.design, args.family, args.variant)
            out = conduct(task=args.task, design=args.design, until=args.until, start=args.start, cell_set=cell_set,
                          skip=skip, use=use, status_dir=args.task or args.design, layout_context=args.layout_context)
            failed = not out.get('reached') and (
                bool(out.get('last_failure')) and not out['done'] or bool(out.get('blocked'))
                or any(s and s.get('status') in ('failed', 'blocked') for s in out['steps']))
            from ..kernel.cliutil import EXIT_MEASURE_FAILED
            return out, (EXIT_MEASURE_FAILED if failed else EXIT_OK)
        cmd = args.step_cmd
        if cmd == 'list':
            structure = structure_of(args.task, args.family, args.variant)
            return {'stages': list_stages(args.chain, structure), 'order': list(T.CHAINS[args.chain]),
                    'structure': None if not structure else {'family': structure[0], 'variant': structure[1], 'use': structure[2] or {}},
                    'steps': list_steps(structure), 'side_steps': list_extra_steps(),
                    'skip': 'launch run --skip a,b (kept in the state) | launch step run <step> --skip (managed) | task setting '
                            '(steps.init skip=...); skippable steps only',
                    'chains': {
                        'full': 'spec -> select -> pdk -> seed ... explore -> regress -> calibrate -> converge -> freeze -> '
                                'schematic -> tb -> maestro -> verify -> deliver -> learn (default)',
                        'design': 'spec -> select -> seed ... explore -> learn'},
                    'modes': {'unmanaged': 'default policy (launch run, or step run without parameters)',
                              'managed': 'agent: step context -> step run [--set] -> step record; side steps verify, tool'}}, EXIT_OK
        if cmd == 'show':
            return contract(args.name, structure_of(args.task, args.family, args.variant)), EXIT_OK
        if cmd == 'init':
            return init(args.task, **_init_kw(args)), EXIT_OK
        if cmd == 'prune':
            return prune_snapshots(args.task, dry_run=args.dry_run), EXIT_OK
        if cmd == 'artifacts':
            return artifacts(args.task, args.measure_missing), EXIT_OK
        if cmd == 'layout':
            from . import layout_compare, layout_estimate
            try:
                return layout_compare.compare(args.task, args.post, args.layout_context), EXIT_OK
            except (layout_estimate.ContextError, OSError, KeyError, ValueError) as exc:
                raise StepRefused('%s: %s' % (type(exc).__name__, exc))
        if cmd == 'status':
            return status(args.task), EXIT_OK
        if cmd == 'mode':
            return set_mode(args.task, args.mode, args.why), EXIT_OK
        if cmd == 'record':
            return record(args.task, args.decision, args.why, args.evidence, args.step), EXIT_OK
        if cmd == 'context':
            return context(args.task, args.name, kb=not args.no_kb, full=True if args.full else None), EXIT_OK
        if cmd == 'tool':
            argv = list(args.argv or [])
            if argv[:1] == ['--']:
                argv = argv[1:]
            if args.managed:
                set_mode(args.task, 'managed', args.why or 'switched by step tool --managed')
            out = tool(args.task, args.tool, argv, timeout_s=args.timeout)
            return out, _code(out['record'])
        if cmd == 'run':
            if not (Path(args.task) / 'design' / 'state.json').is_file() and (Path(args.task) / 'task.json').is_file():
                init(args.task)
            params = _parse_set(args.set)
            if args.why:
                params['why'] = args.why
            if args.skip:
                params['skip'] = True
                if args.why:
                    params['skip_reason'] = args.why
            out = run(args.task, args.name, rerun=args.rerun, managed=args.managed, status_dir=args.task, **params)
            return out, _code(out['record'])
    except StepRefused as exc:
        from ..kernel.cliutil import InvalidRequest
        raise InvalidRequest(str(exc))
    return None
