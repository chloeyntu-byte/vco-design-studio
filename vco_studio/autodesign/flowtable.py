"""The flow table of the design system: one data table of every design step.

Each row says what the engine (vco_studio/autodesign/cellflow.py, vco_studio/autodesign/steps.py) needs to know about a step without looking
into its body:

    id          the step name (`launch step run <id>`, the step record directory NNN-<id>)
    verdicts,   what the step can say when its record is closed (JUDGEMENTS): the verdict words and the diagnosis
    diagnosis   codes; the judgement itself is the step's `_o_<step>` next to its `_s_<step>`
    stage       the stage it belongs to (STAGES: prepare / tank / core / qualify / harmonic / review / deliver / learn)
    label       display name (zh, en)
    skippable   may the step be skipped (`launch run --skip`, `launch step run <id> --skip`, a task setting)? The text is
                what the flow continues with ("the step produced nothing")
    slots       the strategy slots the step calls (vco_studio/autodesign/strategies.py: bias, harmonic_2f, gain_knobs, candidates;
                component:<role> for the replaceable parts of the design, checked before the step starts)
    budget      'candidate': the step runs under the candidate budget stop of a base design (a stop below the cell's
                total cap ends this candidate with what it measured)
    next        decision -> target. A step function returns a decision (a word of this row, optionally with data);
                the target is a step id, or
                    call:<step>   go to <step> and come back: the engine pushes a return frame (the explicit return
                                  stack `return_stack` of the state) and <step> ends with a decision whose target is
                                  @return
                    @return       pop the return frame; the step that called resumes (its `_r_<step>` handler returns
                                  one of its own decisions, looked up in its own row)
                    @next         the next step of the task chain (CHAINS)
                    @end          the cell design ends here without a design to deliver (infeasible stops)

The rows are in execution order (the order of the default policy when nothing loops): ORDER. The loops are in the table
as well: pvt -> bank (TT TR target raised: `redesign`), recover <-> pvt (`points` / @return), alternatives -> bank (the
next base candidate), any base-design step -> recover / alternatives after a candidate budget stop (BASE_END), and the
escapes of the loop guard (LOOP_ESCAPE).

`launch step list` prints the table grouped by stage with the execution order; `status.json` of a run (schema
vco.tool.status.v1) has one entry per stage with its steps (vco_studio/autodesign/flowstatus.py).
"""
from __future__ import annotations

RETURN, NEXT, END = '@return', '@next', '@end'
CALL = 'call:'

STAGES = (
    {'id': 'prepare', 'role': 'tune', 'zh': '准备', 'en': 'Prepare', 'does': 'spec check, structure, PDK binding, starting design'},
    {'id': 'tank', 'role': 'tune', 'zh': '阵列与谐振腔', 'en': 'Bank and tank', 'does': 'capacitor array pre-tune, tank scan presize'},
    {'id': 'core', 'role': 'tune', 'zh': '起振与中心', 'en': 'Start-up and centering', 'does': 'mid-code HB, per-code bias, three-code evaluation'},
    {'id': 'qualify', 'role': 'measure', 'zh': '约束达标', 'en': 'Constraints', 'does': 'startup gain, PVT design points, gain recovery'},
    {'id': 'harmonic', 'role': 'tune', 'zh': '谐波与噪声', 'en': 'Harmonics and noise', 'does': 'the structure 2f step'},
    {'id': 'review', 'role': 'tune', 'zh': '复核与选择', 'en': 'Review and choice', 'does': 'multi-start review, base candidates, variants'},
    {'id': 'deliver', 'role': 'measure', 'zh': '交付', 'en': 'Delivery', 'does': 'all-code regression, code table, convergence, freeze, '
                                                               'schematic, testbench, Maestro, PVT grid, package'},
    {'id': 'learn', 'role': 'report', 'zh': '沉淀', 'en': 'Learning', 'does': 'evidence digest, lookup / knowledge-base records'},
)
SIDE_STAGE = {'id': 'side', 'zh': '旁路', 'en': 'Side steps', 'does': 'outside the policy order (managed)'}

# the end of a base design (cellflow._post_base): shared by every base-design step, which a candidate budget stop can end
BASE_END = {'base_done': 'alternatives',      # the candidate is finished: book it
            'base_short': 'recover',          # below the gain target (or not passing): gain recovery first
            'redo': 'bank',                   # prior start target too high (no start): the round again at the default target
            'redo_unsized': 'realize'}        # ... when the presize is off
# after the three-code evaluation (cellflow._after_shape)
SHAPED = {'evaluated': 'gain',                # checks first: gain and pvt before the review and the 2f step
          'evaluated_review': 'multistart',   # the order before R1 (flow option checks_first off)
          'evaluated_2f': 'twof'}             # ... without a multi-start review
# a candidate that passed gain and pvt (cellflow._review_next)
REVIEW = {'review': 'multistart', 'review_2f': 'twof'}
# a candidate starts / the best one is chosen (cellflow._advance, _pick)
CANDIDATE = {'candidate': 'bank', 'candidate_unsized': 'realize', 'chosen': 'explore', 'chosen_short': 'recover'}


# diagnosis code of a failed check of an evaluation (center, TR, power, gain, PVT band); another check: its name upper-cased
CHECK_CODES = {'center': 'F_CENTER', 'tr': 'TR_SHORT', 'power': 'P_HIGH', 'gain': 'GAIN_LOW', 'pvt_band': 'PVT_BAND_SHORT'}
EVALUATION = ('pass', 'constraint_fail', 'failed')                       # the status of an evaluation as a verdict
EVALUATION_CODES = ('NO_START', 'BUDGET_STOPPED') + tuple(CHECK_CODES.values())
# what each step can say when its record is closed: (verdict words, diagnosis codes; `*` ends a code family whose tail
# is data). The judgement itself is the step's `_o_<step>` (vco_studio/autodesign/cellflow.py); '*' as the only verdict: the
# verdicts of the step's own module (chain steps: vco_studio/delivery/chain.py, listed in steps.CONTRACTS).
JUDGEMENTS = {
    'spec': (('ok', 'tight', 'unrealistic'), ('SPEC_*',)),
    'select': (('given', 'ranked'), ()),
    'seed': (('legal',), ('SEED_REJECTED',)),
    'bank': (('meets', 'short', 'error', 'skipped'), ('BANK_C_RATIO_SHORT', 'BANK_Q_NOT_FLAT')),
    'presize': (('margin_ok', 'margin_low', 'no_scan', 'error', 'skipped', 'infeasible'),
                ('SCAN_FAILED', 'MARGIN_LOW', 'TR_SHORT', 'POWER_STARTUP_CONFLICT', 'INFEASIBLE_POWER')),
    'realize': (('oscillating', 'no_start') + EVALUATION, EVALUATION_CODES),
    'equalize': (('table', 'none', 'skipped'), EVALUATION_CODES),
    'codes': (EVALUATION, EVALUATION_CODES),
    'gain': (('pass', 'short', 'unchecked'), ('GAIN_LOW', 'GAIN_UNCHECKED')),
    'pvt': (('pass', 'band_short', 'gain_short', 'band_gain_short', 'redesign', 'unchecked', 'skipped', 'budget_stopped'),
            ('PVT_BAND_SHORT', 'PVT_GAIN_LOW', 'PVT_TR_RAISED', 'PVT_BUDGET_STOPPED', 'PVT_ROUND_DEGENERATE', 'PVT_TR_*')),
    'multistart': (('agree', 'main_kept', 'alternative_adopted', 'skipped'), ('PATH_DEPENDENT', 'BUDGET_STOPPED')),
    'twof': (('adopted', 'not_adopted', 'not_applicable', 'skipped'), ()),
    'recover': (('adopted', 'not_adopted', 'skipped', 'infeasible'), ('INFEASIBLE_GAIN_MEASURED',)),
    'alternatives': (('chosen', 'next_candidate'), ()),
    'explore': (EVALUATION + ('infeasible', 'design_invalid', 'infrastructure_error', 'error'), ('CELL_*', 'BUDGET_STOPPED')),
    'learn': (('planned', 'applied', 'skipped'), ()),
}


def _row(id, stage, zh, en, next, skippable=None, slots=(), budget=None, ends_cell=False, scope=None):
    verdicts, codes = JUDGEMENTS.get(id, (('*',), ('*',)))
    return {'id': id, 'stage': stage, 'label': {'zh': zh, 'en': en}, 'skippable': skippable, 'slots': tuple(slots),
            'budget': budget, 'next': dict(next), 'ends_cell': ends_cell, 'scope': scope,
            'verdicts': tuple(verdicts), 'diagnosis': tuple(codes)}


def declared(step, verdict=None, codes=()):
    """Does the row of `step` declare this verdict and these diagnosis codes? Returns the undeclared ones (tests)."""
    r = row(step)
    bad = []
    if verdict is not None and '*' not in r['verdicts'] and verdict not in r['verdicts']:
        bad.append('verdict ' + str(verdict))
    for c in codes or ():
        if not any(c == d or (d.endswith('*') and str(c).startswith(d[:-1])) for d in r['diagnosis']):
            bad.append('code ' + str(c))
    return bad


BANK, AUX, TAIL = COMPONENTS = ('component:bank', 'component:aux_bank', 'component:tail_r')
ARRAYS = (BANK, AUX, TAIL)       # a step that measures the design needs every array of it to be a supported one

TABLE = (
    # ---- prepare
    _row('spec', 'prepare', '规格检查', 'Spec check', {'*': NEXT}),
    _row('select', 'prepare', '结构选择', 'Structure', {'*': NEXT},
         skippable='the structure given with the task is taken without the lookup ranking (refused when none is given)'),
    _row('pdk', 'prepare', 'PDK 绑定检查', 'PDK binding', {'*': NEXT},
         skippable='no binding check: a missing model or native mapping shows up in the step that needs it'),
    _row('seed', 'prepare', '起始设计', 'Starting design', CANDIDATE, slots=('bias', 'harmonic_2f', 'candidates', AUX)),
    # ---- tank
    _row('bank', 'tank', '阵列预调', 'Bank pre-tune', {'tuned': 'presize', 'skipped': 'presize'},
         skippable='the start values of the bank switch and bias resistance are kept', slots=(BANK, AUX)),
    _row('presize', 'tank', '谐振腔预估', 'Tank presize', {'sized': 'realize', 'skipped': 'realize', 'infeasible': END},
         skippable='no tank scan: the design goes to HB as it is', slots=('bias',) + ARRAYS),
    # ---- core
    _row('realize', 'core', '中心码实现', 'Realize', dict(SHAPED, phase='equalize', **BASE_END), slots=('bias',) + ARRAYS,
         budget='candidate'),
    _row('equalize', 'core', '逐码偏置', 'Per-code bias', dict(SHAPED, phase='codes', skipped='codes', **BASE_END),
         skippable='no per-code bias table', slots=('bias', BANK), budget='candidate'),
    _row('codes', 'core', '三码评估', 'Three codes', dict(SHAPED, **BASE_END), slots=('bias', BANK, AUX), budget='candidate'),
    # ---- qualify
    _row('gain', 'qualify', '起振增益', 'Startup gain', dict(REVIEW, points=CALL + 'pvt', **BASE_END), budget='candidate'),
    _row('pvt', 'qualify', 'PVT 设计点', 'PVT points',
         dict(BASE_END, **{'return': RETURN, 'skipped': RETURN, 'redesign': 'bank', 'redesign_unsized': 'realize'}),
         skippable='no PVT points for this design (with the points on, the final design is then not accepted)',
         slots=('bias', BANK, AUX), budget='candidate'),
    # ---- review / harmonic (executed after gain and pvt: flow option checks_first)
    _row('multistart', 'review', '多起点复核', 'Multi-start review', dict(BASE_END, reviewed='twof', skipped='twof'),
         skippable='no review: the main design continues', slots=(BANK, AUX), budget='candidate'),
    _row('twof', 'harmonic', '2f 设计', '2f step', dict(BASE_END, designed='gain', skipped='gain'),
         skippable='no 2f design: the design before the step continues (two_f.skipped)', slots=('harmonic_2f', BANK, AUX),
         budget='candidate'),
    _row('recover', 'qualify', '增益恢复', 'Gain recovery',
         {'recovered': 'alternatives', 'skipped': 'alternatives', 'points': CALL + 'pvt', 'infeasible': END,
          'final': 'explore', 'final_skipped': 'explore'},
         skippable='no recovery: the design is booked (or explored) as it is', slots=('gain_knobs', 'harmonic_2f', 'bias') + ARRAYS),
    _row('alternatives', 'review', '候选登记与选择', 'Candidates', CANDIDATE, slots=('candidates',)),
    _row('explore', 'review', '变体探索', 'Variants', {'finished': NEXT, 'skipped': NEXT},
         skippable='no variants: the chosen design is the cell result', slots=('bias', 'harmonic_2f', BANK, AUX), ends_cell=True),
    # ---- deliver
    _row('regress', 'deliver', '全码回归', 'All-code regression', {'*': NEXT}),
    _row('calibrate', 'deliver', '码表校准', 'Code table', {'*': NEXT}, slots=('harmonic_2f', AUX)),
    _row('converge', 'deliver', '收敛复测', 'Convergence', {'*': NEXT}),
    _row('freeze', 'deliver', '冻结', 'Freeze', {'*': NEXT}),
    _row('schematic', 'deliver', '原生原理图', 'Native schematic', {'*': NEXT},
         skippable='no native export (the delivery lists it missing)'),
    _row('tb', 'deliver', '交付测试台', 'Testbench', {'*': NEXT}, skippable='no testbench'),
    _row('maestro', 'deliver', 'Maestro 对账', 'Maestro run', {'*': NEXT}, skippable='no Maestro run'),
    _row('verify', 'deliver', 'PVT 网格验证', 'PVT grid', {'*': NEXT}, skippable='no PVT grid'),
    _row('deliver', 'deliver', '交付包', 'Package', {'*': NEXT}),
    # ---- learn
    _row('learn', 'learn', '沉淀', 'Learn', {'*': NEXT}, skippable='no digest, no lookup / knowledge-base plan'),
)
SIDE = (_row('tool', 'side', '工具脚本', 'Tool script', {'*': NEXT}),)

ROWS = {r['id']: r for r in TABLE + SIDE}
ORDER = tuple(r['id'] for r in TABLE)                                   # execution order of the default policy
CELL = ORDER[ORDER.index('seed'):ORDER.index('explore') + 1]            # the cell design (autosize)
DELIVERY = ORDER[ORDER.index('regress'):ORDER.index('deliver') + 1]
SIDE_STEPS = tuple(r['id'] for r in SIDE)
SLOTS = ('bias', 'harmonic_2f', 'gain_knobs', 'candidates') + COMPONENTS
# task chains: 'full' (A-G), 'design' (stops after the cell design, then learn), 'cell' (launch autosize: the cell only)
CHAINS = {'full': ORDER,
          'design': ('spec', 'select') + CELL + ('learn',),
          'cell': CELL}
# where the flow continues when the cell design ends without a design (@end): a task learns from it
EARLY_END = {'full': 'learn', 'design': 'learn', 'cell': None}
# the loop guard leaves a loop without progress the way the policy leaves the scope (cellflow._loop_break)
LOOP_ESCAPE = {'candidate': 'alternatives', 'final': 'explore'}


class FlowTableError(LookupError):
    """A step returned a decision its row does not have (a defect of the step or the table, never a design outcome)."""


def row(step):
    if step not in ROWS:
        raise FlowTableError('unknown step %r' % (step,))
    return ROWS[step]


def target(step, decision):
    """The table lookup: the target of `decision` in the row of `step` ('*' = any decision)."""
    nxt = row(step)['next']
    if decision in nxt:
        return nxt[decision]
    if '*' in nxt:
        return nxt['*']
    raise FlowTableError('step %s returned the decision %r; its row has %s' % (step, decision, ', '.join(sorted(nxt))))


def chain_next(chain, step):
    """The step after `step` in the task chain, None at its end. The cell block counts as one: after any cell step the
    chain continues after the last cell step."""
    seq = CHAINS[chain]
    if step in CELL and step != CELL[-1]:
        step = CELL[-1]
    if step not in seq:
        return None
    i = seq.index(step)
    return seq[i + 1] if i + 1 < len(seq) else None


def stage_of(step):
    return row(step)['stage']


def skippable(step):
    return bool(ROWS.get(step, {}).get('skippable'))


def check_skip(names):
    """Validate a skip request: every name a step of the table that may be skipped. Returns the names in table order;
    raises ValueError with the reason."""
    names = [n for n in names if n]
    unknown = [n for n in names if n not in ROWS]
    if unknown:
        raise ValueError('unknown step(s) to skip: %s (steps: %s)' % (', '.join(unknown), ', '.join(ORDER)))
    fixed = [n for n in names if not skippable(n)]
    if fixed:
        raise ValueError('step(s) that cannot be skipped: %s (skippable: %s)'
                         % (', '.join(fixed), ', '.join(n for n in ORDER if skippable(n))))
    return [n for n in ORDER if n in names]


def stages(chain='full'):
    """[{id, role, zh, en, does, steps: [step ids of the chain in execution order]}] of a chain (stages without a step of the
    chain are left out)."""
    seq = CHAINS[chain]
    out = []
    for s in STAGES:
        ids = [n for n in seq if ROWS[n]['stage'] == s['id']]
        if ids:
            out.append(dict(s, steps=ids))
    return out


def describe(step):
    r = row(step)
    return {'step': r['id'], 'stage': r['stage'], 'label': dict(r['label']), 'skippable': bool(r['skippable']),
            'skip_effect': r['skippable'] or None, 'slots': list(r['slots']), 'budget': r['budget'],
            'next': dict(r['next']), 'verdicts': list(r['verdicts']), 'diagnosis': list(r['diagnosis']),
            'order': ORDER.index(step) + 1 if step in ORDER else None}


def listing(chain='full'):
    """The table for `launch step list`: stages with their steps, the execution order, the routes."""
    return {'stages': [dict({k: s[k] for k in ('id', 'role', 'zh', 'en', 'does')}, steps=[describe(n) for n in s['steps']])
                       for s in stages(chain)],
            'order': list(CHAINS[chain]), 'side_steps': [describe(n) for n in SIDE_STEPS],
            'targets': {RETURN: 'back to the step that called (return stack)', NEXT: 'the next step of the task chain',
                        END: 'the cell design ends without a design', CALL + '<step>': 'go to <step> and come back'}}


def check():
    """Consistency of the table (tests): every target exists, every stage is known, the rows are in stage-compatible
    execution order. Returns a list of defects."""
    bad = []
    known = {s['id'] for s in STAGES} | {SIDE_STAGE['id']}
    for r in TABLE + SIDE:
        if r['stage'] not in known:
            bad.append('%s: unknown stage %s' % (r['id'], r['stage']))
        for d, t in r['next'].items():
            name = t[len(CALL):] if t.startswith(CALL) else t
            if name not in ROWS and name not in (RETURN, NEXT, END):
                bad.append('%s: decision %s -> unknown target %s' % (r['id'], d, t))
            if t.startswith(CALL) and RETURN not in ROWS[name]['next'].values():
                bad.append('%s: %s calls %s, which never returns' % (r['id'], d, name))
        if r['skippable'] and 'skipped' not in r['next'] and '*' not in r['next']:
            bad.append('%s: skippable without a skipped decision' % r['id'])
        for s in r['slots']:
            if s not in SLOTS:
                bad.append('%s: unknown slot %s' % (r['id'], s))
    for chain, seq in CHAINS.items():
        for n in seq:
            if n not in ROWS:
                bad.append('chain %s: unknown step %s' % (chain, n))
    return bad
