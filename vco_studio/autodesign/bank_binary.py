"""The main capacitor bank with binary weights (`bank.binary`): the built-in strategy of the slot `component:bank`.

The pre-tune (bank step) designs the array on its own before the tank scan: vco_studio/measure/bankpre.py has the
search, this module the measurement of one setting and the record (docs/METHODS.md "Bank pre-tune")."""
from __future__ import annotations

import copy
import json
from pathlib import Path

from ..kernel.common import read_json
from ..kernel.runner import SolverInterrupted
from ..kernel.solver_budget import BudgetExhausted, executor_scope
from ..measure.flow_records import ended
from . import autosize as A
from . import components as C
from . import layout_estimate
from . import strategies

MIN_BITS = 3              # the bank is never made coarser than this


@executor_scope
def _bank_pretune(ex, project, cell, tag):
    """Bank pre-tune before the tank scan (vco_studio/measure/bankpre.py, docs/METHODS.md): the main bank alone (the
    BANK_AC test) at f0 over its end codes, searches switch width and bias resistance; sets bank_switch_scale/bank_bias_r_scale of
    project in place and records every trial in absolute device terms (evidence/bank_tune.csv). Cached per bank logic
    level and starting point; a failed measurement keeps the starting values."""
    from ..measure import bankpre
    from ..kernel.generator import generate, bank_logic_vdd, resolve_project, make_graph
    if not bankpre.enabled(cell):
        return None
    bank = C.register(project, C.BANK)
    reg, bits = bank['name'], int(bank['bits'])
    aux = strategies.component(C.AUX, project)       # its switches follow the main bank's: kept where they were
    A._entry_tools('tbgen')
    par = project['parameters']
    s0, r0 = float(par.get('bank_switch_scale', 1.0)), float(par.get('bank_bias_r_scale', 1.0))
    before = dict(par)
    try:
        vb = bank_logic_vdd(resolve_project(copy.deepcopy(project)))
    except Exception:
        vb = float(par['vdd'])
    cache = ex.__dict__.setdefault('_bank_pretune_cache', {})
    # objective: the tank Rp the bank allows at the TR the tank scan will aim at (presize target) with the
    # inductor Q of the cell (bankpre.rp_rel)
    tr_model = A.presize_tr_target(cell)
    q_l = float(cell.get('q_target', 20.0))
    key = json.dumps([round(vb, 4), s0, r0, cell['f0_hz'], round(tr_model, 6), q_l])   # the bank sees only its logic level
    if key in cache:
        par['bank_switch_scale'], par['bank_bias_r_scale'] = cache[key]['switch'], cache[key]['r']
        if aux:
            aux.follow_pretune(project, before)
        return dict(cache[key]['info'], cached=True)
    every = C.codes(bank)
    top, mid = every[-1], every[-1] // 2
    f0 = float(cell['f0_hz'])
    target = bankpre.ratio_target(cell.get('tr_min', 0.3))
    rows, trials_abs = [], []
    # flow option redesign_warm: one BANK_AC measurement per bank setting (s, r, codes) of the cell. A PVT TR redesign
    # searches the same bank against another C-ratio window; the settings it visits again are not measured again
    from . import flowopts
    mcache = ex.__dict__.setdefault('_bank_ac_cache', {}) if flowopts.on(cell, 'redesign_warm') else None

    def after_layout(summ, label, row):
        # the array as the layout will leave it (layout_estimate): a wide switch costs its own wiring in the off state
        out = layout_estimate.bank_summary(cell, ex.workdir / label / 'gen', bank, summ)
        if out is not summ:
            row.update(c_ratio_layout=round(out['c_ratio'], 4), q_top_layout=round(out['q'][top], 3) if out['q'].get(top) else None)
        return out

    def measure(s, r, codes=(0, top)):
        n = len(list(ex.workdir.glob('b[0-9][0-9][0-9]*'))) + 1
        d = ex.workdir / ('b%03d-%s-bank-s%.3g-r%.3g' % (n, tag, s, r))
        prj = copy.deepcopy(project)
        prj['parameters'].update(bank_switch_scale=round(s, 6), bank_bias_r_scale=round(r, 6))
        prj['registers'][reg]['value'] = mid
        row = {'label': d.name, 'bank': reg, 'bits': bits, 'f0_hz': f0, 'vdd': par['vdd'], 'vdd_bank': vb,
               'c_ratio_target': round(target, 3), 'c_ratio_window_max': round(bankpre.window_max(target), 3), 'tr_model': round(tr_model, 4), 'q_inductor_model': q_l,
               'p_bank_switch_scale': round(s, 6), 'p_bank_bias_r_scale': round(r, 6),
               'p_bank_cap_scale': par.get('bank_cap_scale'), 'chosen': 0}
        mkey = None
        if mcache is not None:
            import hashlib
            mkey = hashlib.sha256(json.dumps([A._scan_key(prj), list(codes), f0], sort_keys=True, default=str).encode()).hexdigest()
            hit = mcache.get(mkey)
            if hit is not None:
                summ = copy.deepcopy(hit['summ'])
                row.update(hit['row'], label=hit['label'], reused=1)
                summ = after_layout(summ, hit['label'], row)
                rel = bankpre.rp_rel(summ, tr_model, q_l)
                row['rp_rel'] = round(rel, 4) if rel is not None else None
                rows.append(row)
                ex.log('%s bank pre-tune s=%.3g r=%.3g: reused %s (C ratio %s, Q %s..%s, Rp/ideal %s at TR %.1f %%)' % (
                    tag, s, r, hit['label'], row.get('c_ratio'), row.get('q_min'), row.get('q_max'), row.get('rp_rel'), 100 * tr_model))
                return summ
        try:
            generate(prj, d / 'gen')
            graph = read_json(d / 'gen' / 'graph.json')
            row.update(bankpre.unit_summary(graph, read_json(d / 'gen' / 'binding.json')))
            ex.lg_used += 1
            # the BANK_AC test of the testbench: every code in one AC run per frequency
            from ..measure import flow_records as FR, tb as MT
            out = MT.run_tests(d / 'gen', 'BANK_AC', [{'f_hz': f} for f in (0.9 * f0, f0, 1.1 * f0)], out_dir=d / 'measure',
                               lock=ex.lock_command or False, timeout_s=180, **A._entry_hooks(ex))
            ended(out)
            A._table_keep(ex, out)
            summ = bankpre.summarize(FR.bank_rows(out, reg, codes), reg, bits, f0)
        except (KeyboardInterrupt, SystemExit, BudgetExhausted, SolverInterrupted):     # a cancel is not a failed trial
            raise
        except Exception as exc:
            row['error'] = str(exc)[:200]
            rows.append(row)
            ex.log('%s bank pre-tune s=%.3g r=%.3g failed: %s' % (tag, s, r, str(exc)[:120]))
            return None
        if summ:
            q = summ['q']
            row.update({k: (round(v, 4) if isinstance(v, float) else v) for k, v in summ.items() if k in (
                'cmax_ff', 'cmin_ff', 'c_ratio', 'dc_lsb_ff', 'q_min', 'q_max', 'q_ratio')})
            row.update(q_code0=round(q.get(0), 3) if q.get(0) else None, q_top=round(q.get(top), 3) if q.get(top) else None,
                       q_mid=round(q.get(mid), 3) if q.get(mid) else None)
            measured, summ = summ, after_layout(summ, d.name, row)
            rel = bankpre.rp_rel(summ, tr_model, q_l)
            row['rp_rel'] = round(rel, 4) if rel is not None else None
            if mkey is not None:
                # the measured part of the row (unit devices, C, Q); the target columns are those of the asking search
                keep = {k: v for k, v in row.items() if k not in ('label', 'c_ratio_target', 'c_ratio_window_max', 'tr_model',
                                                                 'q_inductor_model', 'rp_rel', 'chosen', 'vdd',
                                                                 'c_ratio_layout', 'q_top_layout')}
                mcache[mkey] = {'summ': copy.deepcopy(measured), 'row': keep, 'label': d.name}
        rows.append(row)
        ex.log('%s bank pre-tune s=%.3g r=%.3g: C ratio %s, Q %s..%s, Rp/ideal %s at TR %.1f %%' % (
            tag, s, r, row.get('c_ratio'), row.get('q_min'), row.get('q_max'), row.get('rp_rel'), 100 * tr_model))
        return summ
    # the bias resistance is searched in ohm on an absolute grid (bankpre.search_r): the unit's resistance at the
    # start parameter r0 gives the ohm per unit of bank_bias_r_scale; PDK overrides binding bank_tuning
    # bias_r_min_ohm / bias_r_max_ohm
    r_base, r_lim = None, {}
    try:
        g0, q0 = make_graph(copy.deepcopy(project))
        r_now = bankpre.unit_summary(g0, q0['binding']).get('bias_r_ohm')
        r_base = float(r_now) / r0 if r_now and r0 > 0 else None
        bt = (q0['binding'].get('bank_tuning') or {}) if isinstance(q0.get('binding'), dict) else {}
        r_lim = {k: float(bt['bias_' + k]) for k in ('r_min_ohm', 'r_max_ohm') if bt.get('bias_' + k)}
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:
        ex.log('%s bank pre-tune: bias resistance of the unit not resolved (%s); r in units of %.0f ohm' % (
            tag, str(exc)[:80], bankpre.R_GRID_OHM))
    try:
        best, trials = bankpre.search(measure, s0, r0, target, tr=tr_model, q_l=q_l, r_base_ohm=r_base, **r_lim)
    except BudgetExhausted:
        raise
    info = {'target_c_ratio': round(target, 3), 'c_ratio_window_max': round(bankpre.window_max(target), 3), 'tr_model': round(tr_model, 4), 'q_inductor_model': q_l,
            'start': {'bank_switch_scale': s0, 'bank_bias_r_scale': r0,
                      'bias_r_ohm': round(r_base * r0, 1) if r_base else None}, 'trials': len(rows)}
    if best and best[2]:
        s, r, summ = best
        # the chosen setting with the mid code too: the Q flatness over the codes is recorded on three codes
        full = measure(s, r, codes=(0, mid, top)) or summ
        par['bank_switch_scale'], par['bank_bias_r_scale'] = round(s, 6), round(r, 6)
        if aux:
            aux.follow_pretune(project, before)
        rows[-1]['chosen'] = 1
        info.update(chosen={'bank_switch_scale': par['bank_switch_scale'], 'bank_bias_r_scale': par['bank_bias_r_scale'],
                            'aux_switch_scale': par.get('aux_switch_scale'), 'bias_r_ohm': rows[-1].get('bias_r_ohm')},
                    unit={k: rows[-1].get(k) for k in ('switch_model', 'switch_l_um', 'switch_w_finger_um', 'switch_nf',
                                                         'switch_m', 'switch_w_total_um', 'bias_r_ohm', 'cap_model',
                                                         'cap_geometry', 'cap_series', 'dc_lsb_ff')},
                    c_ratio=full.get('c_ratio'), q_min=full.get('q_min'), q_max=full.get('q_max'), q_ratio=full.get('q_ratio'),
                    rp_rel=bankpre.rp_rel(full, tr_model, q_l), **({'pre_layout': full['pre_layout']} if full.get('pre_layout') else {}),
                    meets={'c_ratio': bool(full.get('c_ratio') and full['c_ratio'] >= target),
                           'q_flat': bool(full.get('q_ratio') and full['q_ratio'] <= bankpre.Q_RATIO_MAX)})
    else:
        info['error'] = 'no bank measurement; starting values kept'
    try:
        bankpre.write_rows(Path(ex.workdir) / 'evidence' / 'bank_tune.csv', rows)
    except OSError:
        pass
    cache[key] = {'switch': par.get('bank_switch_scale', s0), 'r': par.get('bank_bias_r_scale', r0), 'info': info}
    return info


class BinaryBank(strategies.Bank):
    name = 'bank.binary'
    doc = ('binary-weighted capacitor bank: switch width and bias resistance searched on the array alone (bank-ac), the '
           'capacitance scaled with the aux bank in step, one bit fewer at the PDK minimum unit')

    def pretune(self, ex, project, cell, tag):
        return _bank_pretune(ex, project, cell, tag)

    def coarsen(self, project):
        conf = C.conf(project, C.BANK)
        if conf['bits'] <= MIN_BITS:
            return None
        conf['bits'] -= 1
        conf['value'] = self.codes(project)[1]
        return conf['bits']


strategies.register('component:bank', BinaryBank())
