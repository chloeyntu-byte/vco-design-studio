"""The design flow of every structure in the library, generated from the structure recipes (`launch recipe`).

One common ordered flow (the same for every structure, implemented by `launch autosize` and documented in
docs/METHODS.md); the structure-specific parts come only from the structure packs' topologies (packs/schematic/<family>/topologies/<variant>.json) `design_recipe`
(power knob, CM test modes, 2f design step, start-up kick, output DC level). `launch recipe --markdown` prints the
whole library as markdown (not shipped as a file: it depends on the installed packs).
"""
from __future__ import annotations

from ..kernel.catalog import list_families, list_reference_baselines, recipe

# (key, what, command, rules, executor, when)
COMMON = [
    ('spec', 'Spec and hand plan: power -> gm -> gain (gm*Z21 ~ 4) -> Rp -> Q -> L/C -> bank (TR); an optional starting point',
     'launch plan --spec spec.json', 'METHODS', 'plan (manual)', 'optional; autosize starts from the template or a measured seed'),
    ('template', 'Template or measured seed (parameters/registers; the structure 2f design is redone); magnetic Q set to the cell option q_target (a setting of the task; a lookup study declares its own); core channel length at the PDK minimum',
     'launch seed / autosize', 'METHODS', 'autosize', 'always'),
    ('bank-pretune', 'The main capacitor array alone (bank-ac at f0, complete PDK bank at the bank logic level): switch width per unit capacitance and bias resistance for the highest minimum Q over the codes with C(code 0)/C(code max) >= max(2, 1.25 x the TR target ratio) and Q max/min <= 2; every trial in absolute devices (LSB switch W/L/fingers, bias R in ohm, dC per LSB, Cmax/Cmin, Q) to <cell>/evidence/bank_tune.csv; the switch then follows its capacitor',
     'launch bank-ac <gen> --output D --codes 0,15 --freq-ghz F', 'METHODS', 'autosize (_bank_pretune)', 'every base candidate; off: cell bank_pretune false'),
    ('tank-scan', 'DC tank scan at the lowest/highest code at the target power (power knob steered on the scan DC power; self-biased CMOS with a recipe osc_power and a binding calibration.osc_power: on the predicted oscillating power instead, never below the acceptance margin, with the minimum power to start/accept and a power/startup conflict recorded, oscpower.py; without the calibration the DC power steers, no conflict is predicted and HB decides): band, TR, L and bank by two-point identification, governing startup margin (vdc structures: mean of the end codes, wider core at the same power if low); multi-core structures merged by their oscillating mode (recipe ic_rule); a split-tank aux tracks the main code; returns the best scanned state and stops when TR is out of reach; engine Tank Scan Lab (all scanned codes of a design in one Spectre process; a tail/common source node is an extra measurement net, Tank Scan Lab API 1.1), every code to the evidence pack <cell>/evidence/tank_scan*.csv',
     'launch tank-scan --project P --output D', 'METHODS', 'autosize (_presize)', 'always'),
    ('realize', 'Mid code HB: center f0 (C first after presize), power at the band center with the structure power knob; the best centered oscillating state is kept. A template that does not start (any structure), or whose presize records a power/startup conflict, is redesigned at the higher supplies first (free VDD: the binding design levels up to vdd_max, in the order of the supply plan; else the PDK core supplies vdd_nominal, vdd_max). With a calibrated oscillating-power model the presize estimate of their minimum power only orders them, none is dropped; without it they are tried in ascending order (on a no-start). A supply-limited core keeps its presize width window in the power steering. Structures whose pack declares base_candidates: a design that does not pass after its gain recovery is redesigned with the next candidate (e.g. a lower VDD or another winding)',
     'autosize _realize', 'METHODS', 'autosize', 'always'),
    ('equalize', 'vdc structures: per-code bias table (vdc at the end codes) from DC scans so every code has the mid-code loop gain; the power spec holds at the band center only',
     'autosize _equalize', 'METHODS, RULES Power', 'autosize', 'power knob vdc; part of every candidate (bias_table travels with the design to delivery)'),
    ('codes', 'Three codes (lowest/middle/highest main code) HB+hbnoise: center, TR, center-code power, four-offset PN; TR repair re-centers',
     'launch simulate', 'RULES', 'autosize (_shape)', 'always'),
    ('2f', 'Second-harmonic return design (structure step, below); every adoption is ranked with the loop gain measured, re-centering moves the bank (L kept)', 'see the structure table', 'METHODS', 'autosize (_design_2f)',
     'base design and the adopted gain-recovery or variant candidate'),
    ('gain', 'Startup gain at every evaluated code, the minimum governs: acceptance gm*Z21 >= 3 (fail closed); design target 4 pursued by the gain recovery',
     'launch loopgain <gen> --output D --f-ghz F', 'METHODS, RULES', 'autosize (_gain_min)', 'every candidate'),
    ('gain-recover', 'Probes (every structure):  the tank scan re-solved for TR = 1.03 x TR_min (largest L; target corrected by the measured scan-to-HB TR offset) and L up x1.4 at the same f0; each screened by the tank scan (no HB), the best two verified with three-code HB+PN and loop gain (TR repair, a second step if short); a probe may not worsen center/TR/power; ranked by status, failed constraints, gain shortfall; only the chosen probe runs the 2f step and replaces the design if it ranks better',
     'autosize _gain_recover', 'METHODS', 'autosize', 'minimum gm*Z21 below target or a code that does not oscillate; own HB pool (--gain-budget) on top of the cell budget'),
    ('variants', 'Exploration of a design that meets the startup acceptance: excess gain (smaller core / lower power), low swing (L up, any structure); each with its 2f step; kept by the ranking',
     'autosize _gain_variants', 'METHODS', 'autosize', 'when budget remains'),
    ('regress', 'All main codes measured on the final design (bias table interpolated per code): aux_per_code uses CM-test brackets and measured PN at every main, jointly selected under the spec; other recipes sweep all codes',
     'launch flow-calibrate <task> <cand> --codes all (aux_per_code); launch flow-sweep <task> <cand> --codes all.json (others)', 'RULES', 'steps regress + calibrate (launch run, A-G chain); flow (flow-next: regress_all_codes)', 'delivery'),
    ('freeze', 'Independent convergence at the worst points, then freeze: every main code adopted (or --partial = provisional)',
     'launch flow-converge / flow-freeze', 'RULES', 'steps converge + freeze; flow', 'delivery'),
    ('deliver', 'Native DUT schematic export, delivery testbench (VCO TB Generator) run in Maestro and compared code by code with the Spectre netlist results, full PVT grid judged by the acceptance rule (verify), delivery package (vco.delivery.v1, missing items listed); MC/post-layout still to do',
     'launch run --task <task> (steps schematic, tb, maestro, verify, deliver)', 'RULES Delivery testbench', 'steps (vco_studio/delivery/chain.py, delivery.py)', 'delivery'),
]

STEP_TEXT = {
    'aux_per_code': ('Per-code CM-test brackets and HB+hbnoise joint selection under band constraints '
                     '(`_aux_calibrate`) first; with sufficient HB budget remaining, range check (`_aux_size`), '
                     'then recalibrate resized candidates and compare by constraints first, then worst-code four-offset '
                     'mean FoM (CM test, per-code selection)', 'launch cm-test --project P --output D --codes 0,8,15 --f-ghz ...'),
    'ratio': ('Not tuned per code: joint {knobs} passive AC search minimizes worst relative 2f resonance detune '
              'over evaluated codes; reshape and adopt by constraint status first, then worst-code four-offset mean FoM '
              '(`_ratio_design`)', 'launch ratio-design <gen0> <gen8> <gen15> --output D'),
    'cmr_z11': ('Fixed head network fitted to CM test, {vars} optimized for equal 2f peaks and phase flatness '
                '(recipe targets; incomplete reported); reshape and adopt by constraint status first, then worst-code '
                'four-offset mean FoM (`_cmr`)', 'launch cmr-design <gen> --band-ghz 2f_lo,2f_hi --output D --project-output P'),
    'none': ('No 2f network (reference baseline)', '-'),
}


def structures():
    out = []
    for f in list_families():
        for v in f['variants']:
            out.append((f['id'], v['id']))
    for b in list_reference_baselines():
        for v in b['variants']:
            out.append((b['id'], v['id']))
    return out


def flow(family, variant):
    r = recipe(family, variant)
    t = r['two_f']
    text, cmd = STEP_TEXT[t['step']]
    text = text.format(knobs=', '.join(t.get('knobs', [])), vars=', '.join(t.get('vars', {})))
    if t.get('note'):
        text += ' -- ' + t['note']
    steps = []
    for key, desc, command, ref, executor, when in COMMON:
        if key == '2f':
            steps.append({'step': key, 'what': text, 'command': cmd, 'ref': 'METHODS', 'executor': executor, 'when': when})
        elif key == 'realize':
            pk = r['power_knob']
            steps.append({'step': key, 'what': desc + ' (%s, sign %+d)' % (pk['param'], pk.get('sign', 1)), 'command': command, 'ref': ref, 'executor': executor, 'when': when})
        else:
            steps.append({'step': key, 'what': desc, 'command': command, 'ref': ref, 'executor': executor, 'when': when})
    return {'family': family, 'variant': variant, 'recipe': r, 'steps': steps}


def markdown():
    lines = ['# Design flow of every structure', '',
             'Generated by `launch recipe --markdown` from the installed structure packs (`packs/schematic/*/topologies/*.json`) `design_recipe`.',
             'One common flow; only the columns below differ per structure.', '',
             '## Common flow (all structures)', '',
             'Design runs as the design steps on three main codes (`launch run` / `launch step`; `launch autosize` runs the same steps with the default policy); delivery runs on every main code as the delivery steps of the A-G chain (regress, calibrate, converge, freeze, schematic, tb, maestro, verify, deliver), which call the flow commands below.', '',
             '| # | Step | What | Command | Executor | When | Rules/method |', '|---|---|---|---|---|---|---|']
    for i, (key, desc, command, ref, executor, when) in enumerate(COMMON, 1):
        lines.append('| %d | %s | %s | `%s` | %s | %s | %s |' % (i, key, desc, command, executor, when, ref))
    lines += ['', '## Structure-specific parts', '',
              '| Structure | Power knob (bias table) | CM test design mode (+ reported) | 2f step | Knobs / variables | Gain probes (+ TR-margin tank scan, all) | Start-up kick / scan merge | Output DC |',
              '|---|---|---|---|---|---|---|---|']
    for fam, var in structures():
        r = recipe(fam, var)
        m = r['cm_modes'][0]
        mode = '%s: %s%s' % (m['name'], ' '.join('%s%+g' % (n, w) for n, w in m['nodes'].items()), (' vs ' + m['ref']) if m.get('ref') else '')
        if len(r['cm_modes']) > 1:
            mode += ' (+ ' + ', '.join(x['name'] for x in r['cm_modes'][1:]) + ')'
        t = r['two_f']
        knobs = ', '.join(t.get('knobs', []) or list(t.get('vars', {}))) or ('aux (per code)' if t['step'] == 'aux_per_code' else '-')
        if r.get('aux_tracks'):
            knobs += ' (aux tracks %s)' % r['aux_tracks']
        ic = 'mode kick ' + ', '.join('%s %s%+d' % (n, b, s) for n, (b, s) in r['ic_rule'].items()) if r.get('ic_rule') else 'differential'
        pk = r['power_knob']
        gain_knobs = ', '.join('%s x%s' % (g['param'], '/'.join(str(f) for f in g['factors'])) for g in r.get('gain_knobs', [])) or '-'
        from ..autodesign import strategies
        bias = ' (per-code vdc)' if strategies.of('bias', r).equalized else ''
        lines.append('| %s/%s | %s (%+d)%s | %s | %s | %s | %s | %s | %s |' % (fam, var, pk['param'], pk.get('sign', 1), bias, mode, t['step'], knobs, gain_knobs, ic, r.get('output_dc', 'vdd')))
    lines += ['', '## 2f steps', '']
    for k, (text, cmd) in STEP_TEXT.items():
        lines.append('- **%s** — %s. Command: `%s`.' % (k, text.format(knobs='(recipe)', vars='(recipe)'), cmd))
    return '\n'.join(lines) + '\n'


def cli_register(sub):
    h = 'design flow of a structure (common steps + its recipe), or the whole library as markdown'
    c = sub.add_parser('recipe', help=h, description=h)
    c.add_argument('--family')
    c.add_argument('--variant')
    c.add_argument('--markdown', action='store_true')
    c.add_argument('--output', help='with --markdown: write the markdown to this file instead of printing')


def cli_dispatch(args):
    from ..kernel.cliutil import EXIT_OK
    if args.command != 'recipe':
        return None
    if args.markdown:
        text = markdown()
        if args.output:
            from pathlib import Path
            Path(args.output).write_text(text, encoding='utf-8')
            return {'written': args.output}, EXIT_OK
        return {'markdown': text}, EXIT_OK
    if args.family:
        return flow(args.family, args.variant), EXIT_OK
    return {'structures': [dict(zip(('family', 'variant'), s)) for s in structures()]}, EXIT_OK
