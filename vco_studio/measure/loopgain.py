"""Small-signal startup margin at the DC operating point (method of the reference DM testbench).

1. DC operating point of the generated design (same tb sources/codes, HB removed) -> gm, gmbs of every
   active device of the top-level core (cross-coupled devices and the bias device).
2. Differential AC with current forcing +1 A into OUTP and -1 A into OUTN (VDD and bias at nominal):
   - Z_on : devices active;
   - Z_off: the same devices with their terminal transconductance at f (Re Y21, Re Y_db, measured on a standalone copy
            biased at the in-circuit terminal voltages) cancelled by AC-only (high-passed) VCCS, so the DC point is
            unchanged; i.e. the loaded tank seen by the core (gds, device parasitics, bank, bias network kept).
   (Cancelling the intrinsic dcOpInfo gm at the terminals over-cancels by the rs/rg loss and, being DC-coupled, can
    move the DC point of a cross-coupled pair.)
3. At f (default: the measured HB f0): Rp_diff = 1/Re(Y_off), G_loss = Re(Y_off), G_neg = G_loss - Re(Y_on),
   margin = G_neg / G_loss  (the documented flow targets margin ~2, i.e. gm_single * Rp_diff ~ 4 for a
   single cross-coupled pair; for CMOS/multi-core cores only the measured margin is meaningful).
"""
from __future__ import annotations

import math
import re
import shutil
from pathlib import Path

from ..kernel.common import optional, read_json, write_json
from ..kernel.simulator import psf_values


def _strip_tb(tb):
    out = []
    for line in tb.splitlines():
        head = line.split()[0] if line.split() else ''
        if head in ('hb', 'hbnoise') or line.startswith('save '):
            continue
        out.append(line)
    return out


def _op_from_dc(path, names):
    """gm/gmbs/gds/vgs/vbs/vds/id/region of devices saved as `save DUT.X:oppoint` in the dc analysis (psfascii dcOp.dc)."""
    vals = {}
    for line in open(path):
        m = re.match(r'^"DUT\.([^":]+?)(?:\.[^":]*)?:(\w+)"\s+"[^"]*"\s+([-+\d.eE]+)', line.strip())
        if m:
            vals.setdefault(m.group(1), {}).setdefault(m.group(2), float(m.group(3)))
    out = {}
    for n in names:
        r = vals.get(n) or {}
        if 'gm' in r:
            out[n] = {k: r.get(k) for k in ('gm', 'gmbs', 'gds', 'vgs', 'vbs', 'vds', 'id', 'region')}
    return out


def _op_records(path, names):
    """gm/gmbs/vgs/vbs of devices from a psfascii dcOpInfo (instance 'DUT.X' or first 'DUT.X.*' with gm); a dcOp.dc
    with per-device oppoint saves is read by _op_from_dc."""
    if Path(path).name.startswith('dcOp.dc'):
        return _op_from_dc(path, names)
    import gzip
    text = (gzip.open(path, 'rt') if str(path).endswith('.gz') else open(path)).read()
    lines = text.splitlines()
    types, cur, depth, sec = {}, None, 0, None
    vals, inst, tname, buf = {}, None, None, None
    for raw in lines:
        s = raw.strip()
        if s in ('HEADER', 'TYPE', 'VALUE', 'END', 'SWEEP', 'TRACE'):
            sec = s
            continue
        if sec == 'TYPE':
            if depth == 0:
                m = re.match(r'^"([^"]+)"\s+STRUCT\($', s)
                cur = m.group(1) if m else None
                if cur:
                    types[cur] = []
            elif cur and depth == 1:
                fm = re.match(r'^"([^"]+)"\s+(FLOAT|INT|STRING)', s)
                if fm:
                    types[cur].append(fm.group(1))
            depth = max(0, depth + s.count('(') - s.count(')'))
            if depth == 0:
                cur = None
        elif sec == 'VALUE':
            if buf is not None:
                if s == ')':
                    vals[inst] = dict(zip(types.get(tname, []), buf))
                    buf = None
                    continue
                try:
                    buf.append(float(s))
                except ValueError:
                    buf.append(s)
                continue
            m = re.match(r'^"([^"]+)"\s+"([^"]+)"\s+\($', s)
            if m:
                inst, tname, buf = m.group(1), m.group(2), []
    out = {}
    for n in names:
        cands = [k for k in vals if (k == 'DUT.' + n or k.startswith('DUT.' + n + '.')) and 'gm' in vals[k]]
        if cands:
            r = vals[sorted(cands, key=len)[0]]
            out[n] = {k: r.get(k) for k in ('gm', 'gmbs', 'gds', 'vgs', 'vbs', 'vds', 'id', 'region')}
    return out


LOCK = None   # set by callers that must take the shared simulation lock in-process (autosize presizing)


def _run(dest, tb_lines, circuit_text, models, solver, env, timeout_s):
    from ..kernel.runner import run_bounded, wrap_env
    dest.mkdir(parents=True)
    (dest / 'circuit.scs').write_text(circuit_text)
    shutil.copy2(models, dest / 'models.scs')
    (dest / 'tb.scs').write_text('\n'.join(tb_lines) + '\n')
    argv = [solver, '-64', 'tb.scs', '+mt=1', '-format', 'psfascii', '-raw', 'psf', '+log', 'spectre.log']
    cmd = wrap_env(argv, env, 'loopgain')
    if LOCK:
        cmd = list(LOCK) + list(cmd)
    out = run_bounded(cmd, dest, timeout_s, dest / 'stdout.log',
                      solver_kind='hb_phase' if any(l.split() and l.split()[0] == 'hb' for l in tb_lines) else 'dc_ac')
    shutil.rmtree(dest / 'tb.ahdlSimDB', ignore_errors=True)
    if out['exit_code'] or out['stop_reason']:
        raise RuntimeError('spectre failed in %s (%s)' % (dest, out['stop_reason'] or out['exit_code']))
    return out


def _vd(path):
    pts = psf_values(path, 'freq')
    return [(p['freq'], complex(p['OUTP']) - complex(p['OUTN'])) for p in pts if 'OUTP' in p and 'OUTN' in p]


def _at(curve, f):
    best = min(curve, key=lambda t: abs(t[0] - f))
    return best[1]


def z21_peak(freqs, z21, f_est):
    """Re Z21 peak of a sweep (at_z21_peak): the interior local maximum with the largest positive Re Z21; the record
    names the estimate, its Re Z21 and every peak. Without an interior peak f_peak_hz is absent (the caller keeps f)."""
    n = len(freqs)
    peaks = [k for k in range(1, n - 1) if z21[k] >= z21[k - 1] and z21[k] > z21[k + 1] and z21[k] > 0]
    k0 = min(range(n), key=lambda k: abs(freqs[k] - f_est))
    out = {'f_estimate_hz': f_est, 'z21_at_estimate_ohm': z21[k0], 'window_hz': [freqs[0], freqs[-1]],
           'peaks': [{'f_hz': freqs[k], 'z21_ohm': z21[k]} for k in peaks]}
    if peaks:
        kb = max(peaks, key=lambda k: z21[k])
        out.update(f_peak_hz=freqs[kb], z21_peak_ohm=z21[kb])
    else:
        out['note'] = 'no interior Re Z21 peak in the window: evaluated at the given frequency'
    return out


def _dc_nodes(path):
    out = {}
    # node voltages only (one line each); device operating points (`X:oppoint` saves) carry PROP blocks and a ':'
    for m in re.finditer(r'^"([^":]+)"[ \t]+"V"[ \t]+([-+\d.eE]+)[ \t]*$', Path(path).read_text(), re.M):
        out[m.group(1)] = float(m.group(2))
    return out


def _dut_map(tb_lines, circuit, top):
    """top-subckt port name -> testbench net name (for node-voltage lookup)."""
    ports = re.search(r'^subckt\s+%s\s+(.*)$' % re.escape(top), circuit, re.M).group(1).split()
    dut = next(l for l in tb_lines if re.match(r'^\S+\s+\([^)]*\)\s+%s\b' % re.escape(top), l))
    inst = dut.split()[0]
    nets = re.match(r'^\S+\s+\(([^)]*)\)', dut).group(1).split()
    return inst, dict(zip(ports, nets))


def _terminal_gm(dest, devices, tb_lines, f_hz, solver, env, timeout_s, models):
    """Terminal-level transconductances Re(dId/dVg), Re(dId/dVb) at f of each device biased at its in-circuit DC
    terminal voltages (standalone copy; includes rg/rs/substrate of the PDK RF model)."""
    opts = [l for l in tb_lines if re.match(r'^\S+\s+options\b', l)]
    net = ['simulator lang=spectre', 'global 0', 'include "models.scs"'] + opts
    saves = []
    for name, d in devices.items():
        for drv in ('g', 'b'):
            tag = '%s_%s' % (name, drv)
            for t in ('d', 'g', 's', 'b'):
                net.append('V%s_%s (n%s_%s 0) vsource dc=%.12g%s' % (tag, t, tag, t, d['v'][t], ' mag=1' if t == drv else ''))
            net.append('X%s (%s) %s' % (tag, ' '.join('n%s_%s' % (tag, t) for t in d['order']), d['model_tail']))
            saves.append('V%s_d:p' % tag)
    net += ['tg ac values=[%.12g]' % f_hz, 'save ' + ' '.join(saves)]
    dest.mkdir(parents=True)
    shutil.copy2(models, dest / 'models.scs')
    (dest / 'tb.scs').write_text('\n'.join(net) + '\n')
    from ..kernel.runner import run_bounded, wrap_env
    argv = [solver, '-64', 'tb.scs', '-format', 'psfascii', '-raw', 'psf', '+log', 'spectre.log']
    cmd = wrap_env(argv, env, 'loopgain')
    if LOCK:
        cmd = list(LOCK) + list(cmd)
    out = run_bounded(cmd, dest, timeout_s, dest / 'stdout.log', solver_kind='dc_ac')
    if out['exit_code'] or out['stop_reason']:
        raise RuntimeError('spectre failed in %s' % dest)
    pt = psf_values(dest / 'psf' / 'tg.ac')[0]
    return {n: {'gm_ext': -complex(pt['V%s_g_d:p' % n]).real, 'gmb_ext': -complex(pt['V%s_b_d:p' % n]).real} for n in devices}


def _dc_power(run_dir, project):
    try:
        from ..kernel.simulator import dc_power_mw
        return dc_power_mw(run_dir, project)
    except Exception:
        return None


def _inject(lines, top_end, extra):
    return lines[:top_end] + extra + lines[top_end:]


def run(generated_dir, output_dir, f_hz=None, timeout_s=300, span=0.4, points=401, at_peak=False, merge_rule=None,
        gm_given=None, off_only=False, at_z21_peak=False):
    """One design idea for every structure: gm x Rp_diff at the drain port of the cross-coupled pair.  Port = drains of the cross-coupled pair; multi-core cores (more than two drain nodes) are first
    merged into one core by tying in-phase drain nodes together with ideal wires (phase and amplitude from the HB
    fundamental of the design; the mismatch is reported).

    Quick scan mode (used by autosize presizing): at_peak=True evaluates at the resonance of the
    gm-cancelled tank (peak |Z_off| of the sweep) instead of a given f; merge_rule=True merges a multi-core by the
    family's known oscillating mode (electrical.ic_rule) without an HB; gm_given reuses terminal gm values (same core
    operating point at another bank code); off_only skips the gm-on run (resonance and Rp only).

    at_z21_peak=True (PVT H1 without oscillation): f is only an estimate; the loop gain is taken at
    the Re Z21 peak of the gm-cancelled sweep around it (re-measured there in <output>/z21_peak), evaluated_at 'Z21 peak'."""
    from ..kernel import site
    gen = Path(generated_dir).resolve()
    project = read_json(gen / 'project.json')
    graph = read_json(gen / 'graph.json')
    binding = project['binding'] if isinstance(project['binding'], dict) else read_json(gen / 'binding.json')
    dest = Path(output_dir).resolve()
    if dest.exists() and any(dest.iterdir()):
        raise FileExistsError('output exists and is not empty: %s' % dest)
    dest.mkdir(parents=True, exist_ok=True)
    solver, env = site.spectre(), site.cadence_env()
    f0 = float(f_hz or float(project['parameters']['frequency_guess_ghz']) * 1e9)
    core = [i for i in graph['instances'] if i['role'] in ('nmos', 'pmos')]
    names = [i['name'] for i in core]
    tb = _strip_tb((gen / 'tb.scs').read_text())
    circuit = (gen / 'circuit.scs').read_text()
    models = gen / 'models.scs'
    order = {r: binding['roles'][r].get('netlist_terminal_order', ['d', 'g', 's', 'b']) for r in ('nmos', 'pmos') if r in binding.get('roles', {})}
    inst, ports = _dut_map(tb, circuit, graph['name'])
    lines = circuit.splitlines()
    top_start = next(i for i, l in enumerate(lines) if l.startswith('subckt ' + graph['name'] + ' '))
    top_end = next(i for i in range(top_start + 1, len(lines)) if lines[i].startswith('ends'))
    devices = {}
    for i in range(top_start + 1, top_end):
        m = re.match(r'^(\S+)\s+\(([^)]*)\)\s+(.*)$', lines[i])
        if m and m.group(1) in names:
            x = next(x for x in core if x['name'] == m.group(1))
            role = x['role']
            # a gm device of its own module (binding module_roles) has its own terminal order
            o = (binding.get('roles', {}).get(x.get('binding_role') or '') or {}).get('netlist_terminal_order') \
                or order.get(role, ['d', 'g', 's', 'b'])
            devices[m.group(1)] = {'line': i, 'role': role, 'order': o, 'model_tail': m.group(3), 'term': dict(zip(o, m.group(2).split()))}
    pair = [n for n in devices if not n.startswith('MB')]
    # reference pair: two devices of one type whose gates are driven from the other side
    ref = sorted(pair, key=lambda n: (devices[n]['term']['d'] not in ('OUTP', 'OUTN'), devices[n]['role'], n))[:2]
    p_node, n_node = devices[ref[0]]['term']['d'], devices[ref[1]]['term']['d']

    def save_name(node):
        tbn = ports.get(node)
        return tbn if tbn is not None else '%s.%s' % (inst, node)

    def ac_tail(extra_nodes):
        nodes = sorted({p_node, n_node} | set(extra_nodes))
        sweep = ('acdm ac start=%g stop=%g dec=%d' % (f0 / span, f0 * span, points)) if (at_peak and span > 1) else \
            ('acdm ac start=%g stop=%g lin=%d' % (f0 * (1 - span), f0 * (1 + span), points))
        return [sweep,
                'acf0 ac values=[%.12g]' % f0,
                'save ' + ' '.join(save_name(x) for x in nodes)]
    force = ['LGFORCE_P (0 %s) isource dc=0 mag=1' % p_node, 'LGFORCE_N (0 %s) isource dc=0 mag=-1' % n_node]
    tb_ac_base = [l for l in tb if not l.startswith('dcOpInfo')]
    # 1. DC of the original circuit: device terminal voltages and the operating points of the core devices only
    tb = [l for l in tb if not l.startswith('dcOpInfo')]
    term_nodes = sorted({save_name(t) for d in devices.values() for t in d['term'].values()} - {'0', 'gnd!'})
    # the testbench's own saves (supply/bias/bit source currents for the DC power, outputs) plus the device terminals
    tb_saves = [t for l in (gen / 'tb.scs').read_text().splitlines() if l.startswith('save ') for t in l.split()[1:]]
    tb = tb + ['save ' + ' '.join(sorted(set(tb_saves + term_nodes + ['%s.%s:oppoint' % (inst, n) for n in devices])))]
    _run(dest / 'dc', tb, circuit, models, solver, env, timeout_s)
    nodes0 = _dc_nodes(dest / 'dc' / 'psf' / 'dcOp.dc')

    def vnode(nodes, n):
        tbn = ports.get(n)
        if tbn is not None:
            return 0.0 if tbn in ('0', 'gnd!') else nodes[tbn]
        return nodes['%s.%s' % (inst, n)]
    # 2. merge a multi-core into one core (ideal wires between in-phase drain nodes)
    drains = sorted({devices[n]['term']['d'] for n in pair})
    merges = []
    if merge_rule is None:
        # one merge rule for every use (tank scan and the loop gain of a measured design): the structure's oscillating
        # mode (recipe ic_rule, contract-tested for every multi-core and confirmed against HB); the HB phase merge stays for a multi-core without a rule
        from ..kernel.generator import ic_rule as _rule
        merge_rule = bool(_rule(project['family'], project.get('variant')))
    if len(drains) > 2 and merge_rule:
        from ..kernel.generator import ic_rule
        rule = ic_rule(project['family'], project.get('variant'), project.get('naming', 'v1'))
        sign = {k.replace(inst + '.', '').replace('DUT.', ''): v[1] for k, v in rule.items()}
        for d in [d for d in drains if d not in (p_node, n_node)]:
            if d not in sign or p_node not in sign:
                raise ValueError('no mode rule for node %s of family %s' % (d, project['family']))
            tgt = p_node if sign[d] == sign[p_node] else n_node
            merges.append({'node': d, 'to': tgt, 'amp_ratio': 1.0, 'phase_deg': 0.0, 'source': 'mode rule',
                           'dc_difference_v': vnode(nodes0, d) - vnode(nodes0, tgt)})
    elif len(drains) > 2:
        others = [d for d in drains if d not in (p_node, n_node)]
        # phase relation from the large-signal steady state (HB fundamental), not from a small-signal probe
        raw = (gen / 'tb.scs').read_text().splitlines()
        tb_hb = [l for l in raw if not (l.split() and l.split()[0] == 'hbnoise') and not l.startswith('save ')
                 and not l.startswith('dcOpInfo')]
        tb_hb.append('save ' + ' '.join(save_name(x) for x in sorted({p_node, n_node} | set(others))))
        _run(dest / 'phase', tb_hb, circuit, models, solver, env, max(timeout_s, 600))
        fd = psf_values(next((dest / 'phase/psf').glob('hb.fd*')))
        pt = min((q for q in fd if q['freq'] > 0), key=lambda q: q['freq'])
        vp, vn = complex(pt[save_name(p_node)]), complex(pt[save_name(n_node)])
        for d in others:
            vd = complex(pt[save_name(d)])
            tgt, vt = min(((p_node, vp), (n_node, vn)), key=lambda t: abs(vd / t[1] - 1))
            ratio = vd / vt
            dv = vnode(nodes0, d) - vnode(nodes0, tgt)
            merges.append({'node': d, 'to': tgt, 'amp_ratio': abs(ratio), 'phase_deg': math.degrees(math.atan2(ratio.imag, ratio.real)),
                           'dc_difference_v': dv})
    # signal-only ideal wire: 1 F is a short at RF and open at DC, so the operating point of each core is kept
    wires = ['LGWIRE_%d (%s %s) capacitor c=1' % (k, m_['node'], m_['to']) for k, m_ in enumerate(merges)]
    base_lines = _inject(lines, top_end, wires)
    shift = len(wires)       # wires are inserted at top_end, device line indexes are unchanged
    # 3. DC of the merged circuit, terminal gm of every core device at f
    _run(dest / 'dc_m', tb, '\n'.join(base_lines) + '\n', models, solver, env, timeout_s) if merges else None
    nodes = _dc_nodes(dest / ('dc_m' if merges else 'dc') / 'psf' / 'dcOp.dc')
    psf_dir = dest / ('dc_m' if merges else 'dc') / 'psf'
    ops = _op_records(next(psf_dir.glob('dcOpInfo.info*'), psf_dir / 'dcOp.dc'), names)
    for n, d in devices.items():
        d['v'] = {t: vnode(nodes, d['term'][t]) for t in ('d', 'g', 's', 'b')}
    tg = gm_given or _terminal_gm(dest / 'termgm', devices, tb, f0, solver, env, timeout_s, models)
    # 4. AC on / off at the drain port; the cancelling sources see an AC-only copy of vgs / vbs
    gates = [devices[n]['term']['g'] for n in ref]
    tb_ac = tb_ac_base + ac_tail(gates)
    top_end_m = top_end + shift
    if not off_only:
        _run(dest / 'ac_on', tb_ac, '\n'.join(_inject(base_lines, top_end_m, force)) + '\n', models, solver, env, timeout_s)
    off = []
    for i, l in enumerate(base_lines):
        off.append(l)
        for n, d in devices.items():
            if d['line'] != i:
                continue
            t = d['term']
            for kind, ctl, gmv in (('M', t['g'], tg[n]['gm_ext']), ('B', t['b'], tg[n]['gmb_ext'])):
                tag = '%s%s' % (kind, n)
                off += ['E_lg%s (lgx%s 0 %s %s) vcvs gain=1' % (tag, tag, ctl, t['s']),
                        'C_lg%s (lgx%s lgh%s) capacitor c=1' % (tag, tag, tag),
                        'R_lg%s (lgh%s 0) resistor r=1' % (tag, tag),
                        'G_lg%s (%s %s) bsource i=%.12g*v(lgh%s)' % (tag, t['d'], t['s'], -gmv, tag)]
    top_end_off = next(i for i in range(len(off)) if off[i].startswith('ends ' + graph['name']) or (i > top_start and off[i].strip() == 'ends ' + graph['name']))
    _run(dest / 'ac_off', tb_ac, '\n'.join(_inject(off, top_end_off, force)) + '\n', models, solver, env, timeout_s)
    off_nodes = _dc_nodes(dest / 'ac_off' / 'psf' / 'dcOp.dc')
    dc_shift = max(abs(off_nodes[k] - v) for k, v in nodes.items() if k in off_nodes)

    def curve(path):
        return [(q['freq'], q) for q in psf_values(path)]
    coff = curve(dest / 'ac_off/psf/acdm.ac')
    con = None if off_only else curve(dest / 'ac_on/psf/acdm.ac')
    vdiff = lambda q: complex(q[save_name(p_node)]) - complex(q[save_name(n_node)])
    if at_z21_peak and not at_peak:
        # evaluate at the Re Z21 peak of the gm-cancelled sweep instead of the given (estimated) frequency: Re Z21 falls
        # off resonance (the gain at the estimate can be markedly lower than at a peak a few percent away). The interior local
        # maximum with the largest Re Z21 is taken and the whole measurement (terminal gm, exact single-point AC) is
        # repeated there; the record names the estimate and every peak found.
        ga, gb = gates
        scan = z21_peak([f for f, _ in coff],
                        [(-(complex(q[save_name(ga)]) - complex(q[save_name(gb)]))).real for _, q in coff], f0)
        if scan.get('f_peak_hz'):
            sub = run(gen, dest / 'z21_peak', f_hz=scan['f_peak_hz'], timeout_s=timeout_s, span=span, points=points,
                      merge_rule=merge_rule, gm_given=gm_given, off_only=off_only)
            sub.update(evaluated_at='Z21 peak', z21_scan=scan, f_estimate_hz=f0)
            write_json(dest / 'loopgain.json', sub)
            return sub
    else:
        scan = None
    peak = max(coff, key=lambda t: abs(vdiff(t[1])))
    modes = []
    if at_peak:
        # every local resonance of the gm-cancelled tank inside the window (edges excluded); the oscillating mode is
        # the one with the largest startup margin (transformer cores have two differential resonances)
        mags = [abs(vdiff(q)) for _, q in coff]
        for k in range(1, len(coff) - 1):
            if mags[k] >= mags[k - 1] and mags[k] > mags[k + 1]:
                fk, qk = coff[k]
                gl = (1 / vdiff(qk)).real
                mg = None
                if con is not None and gl > 0:
                    mg = (gl - (1 / vdiff(_at(con, fk))).real) / gl
                modes.append({'f_hz': fk, 'abs_ohm': mags[k], 'margin': mg, 'k': k})
        if not modes:
            raise ValueError('no tank resonance inside the scan window (%.3g-%.3g GHz)' % (coff[0][0] / 1e9, coff[-1][0] / 1e9))
        best = max(modes, key=lambda m: (m['margin'] if m['margin'] is not None else -1e9, m['abs_ohm'])) if con is not None \
            else max(modes, key=lambda m: m['abs_ohm'])
        f0 = best['f_hz']
        qoff = coff[best['k']][1]
        qon = None if off_only else _at(con, f0)
    else:
        # evaluate at exactly f0 (single-point AC); the sweep is kept for the tank peak
        try:
            qoff = psf_values(dest / 'ac_off/psf/acf0.ac')[0]
            qon = None if off_only else psf_values(dest / 'ac_on/psf/acf0.ac')[0]
        except (OSError, IndexError):
            qoff, qon = _at(coff, f0), (None if off_only else _at(con, f0))
    z_off0 = vdiff(qoff)
    z_on0 = vdiff(qon) if qon is not None else None
    y_off = 1 / z_off0
    g_loss = y_off.real
    g_neg = (g_loss - (1 / z_on0).real) if z_on0 is not None else None
    # gate-to-drain ratio of the reference pair (1 when the gates sit on the opposite drains)
    ga, gb = gates
    vg = complex(qoff[save_name(ga)]) - complex(qoff[save_name(gb)])
    n_ratio = (-vg / z_off0).real
    for n in ops:
        ops[n].update({'gm_ext_at_f': tg[n]['gm_ext'], 'gmb_ext_at_f': tg[n]['gmb_ext'], 'terminal_v': devices[n]['v'],
                       'drain': devices[n]['term']['d'], 'gate': devices[n]['term']['g']})
    rp = 1 / g_loss if g_loss > 0 else None
    # every device whose drain is on the p side (after merging) contributes; gm_sum = n+p gm of a CMOS core
    p_side = {p_node} | {m_['node'] for m_ in merges if m_['to'] == p_node}
    gm_sum_ext = sum(tg[n]['gm_ext'] for n in pair if devices[n]['term']['d'] in p_side)
    gm_sum_op = sum(float(ops[n]['gm']) for n in pair if devices[n]['term']['d'] in p_side and n in ops)
    warn = [m_ for m_ in merges if not (0.67 < m_['amp_ratio'] < 1.5 and abs(m_['phase_deg']) < 30)]
    res = {'schema': 'vco.loopgain.v3', 'generated_dir': str(gen), 'f_hz': f0,
           'port': [p_node, n_node], 'reference_pair': ref, 'merged': merges,
           'valid': bool(rp) and not warn, 'warning': ('poorly matched merge: %s' % warn) if warn else None,
           'Rp_diff_ohm': rp, 'Zoff_at_f': [z_off0.real, z_off0.imag], 'Zon_at_f': [z_on0.real, z_on0.imag] if z_on0 is not None else None,
           'G_loss_S': g_loss, 'G_neg_S': g_neg, 'margin': g_neg / g_loss if (g_neg is not None and g_loss > 0) else None,
           'evaluated_at': 'tank resonance' if at_peak else 'given f', 'terminal_gm': tg,
           **({'z21_scan': scan} if scan else {}),
           'modes': [{k: v for k, v in m.items() if k != 'k'} for m in modes],
           'dc_power_mw': _dc_power(dest / 'dc', project),
           'gate_drain_ratio': n_ratio, 'gm_sum_ext_S': gm_sum_ext, 'gm_sum_op_S': gm_sum_op,
           'gm_Rp_ext': gm_sum_ext * rp if rp else None, 'gm_Rp_op': gm_sum_op * rp if rp else None,
           # loop gain through the feedback network: gm x Z21 (drain current -> gate voltage); Z21 = Z11 = Rp when the
           # gates sit on the opposite drains, so it equals gm*Rp there and includes the transformer for Guo/Lim
           'Z21_ohm': (-vg).real, 'gm_Z21_ext': gm_sum_ext * (-vg).real, 'gm_Z21_op': gm_sum_op * (-vg).real,
           'tank_peak': {'f_hz': peak[0], 'abs_ohm': abs(vdiff(peak[1]))}, 'ac_off_dc_shift_v': dc_shift, 'devices': ops,
           'note': ('Startup loop gain gm*Z21 (drain current -> gate voltage); one-port gm*Rp. '
                    'Acceptance uses the minimum over every evaluated code, per docs/RULES.md. '
                    'Terminal gm at f; DC operating point; multi-core phase merging '
                    'is checked against HB. Swing is diagnostic, with no universal hard threshold.')}
    write_json(dest / 'loopgain.json', res)
    return res


def tank_scan(project, output_dir, codes=None, f_hint=None, timeout_s=300, engine=None):
    """Small-signal tank scan of a project: for the given main codes (default: lowest and highest;
    'all' = every code), resonance, Rp, gm, margin and gm*Z21 at the DC operating point. No HB, no oscillation needed.

    engine 'tank-scan-lab' (default): Tank Scan Lab analysis of native Spectre AC, all codes in one process, with the
    per-module loss/Q/C split; 'legacy': this module's gm-cancelled AC per code. Both write tankscan.json (schema
    vco.tankscan.v1) and, when the automatic design system is installed, the evidence pack
    <output>/evidence/tank_scan*.csv."""
    import copy
    from ..kernel.generator import generate
    # the evidence CSV is an extra of automatic design; without it the scan writes tankscan.json only
    evidence_pack = optional('autodesign.evidence_pack')
    dest = Path(output_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    bits = project['registers']['main']['bits']
    top = 2 ** bits - 1
    codes = list(range(top + 1)) if codes == 'all' else (codes or [0, top])
    f_hint = f_hint or float(project['parameters']['frequency_guess_ghz']) * 1e9
    if engine is None:
        from .tankscan_lab import scan_engine
        engine = scan_engine()
    out = {}
    fallback = None
    if engine == 'tank-scan-lab':
        from . import tankscan_lab
        tankscan_lab.LOCK = LOCK
        try:
            r = tankscan_lab.scan(project, dest / 'tsl', codes, f_hint / 1.5, f_hint * 1.5, timeout_s=timeout_s)
        except tankscan_lab.ScanError as exc:
            if 'legacy' not in str(exc) and 'changes the circuit' not in str(exc):
                raise
            # structure outside the engine's scope (e.g. a common source node with Tank Scan Lab API 1.0)
            fallback, engine = str(exc), 'legacy'
        finally:
            tankscan_lab.LOCK = None
    if engine == 'tank-scan-lab':
        for c, v in r['codes'].items():
            out[c] = dict(v, _path=str(dest / 'tsl' / ('code%d' % c) / 'loopgain.json'))
        meta = {'engine': 'tank-scan-lab', 'processes': r['processes'], 'runtime_s': r['runtime_s'], 'detail': r['path']}
    else:
        tg = None
        for code in codes:
            p = copy.deepcopy(project)
            p['registers']['main']['value'] = int(code)
            gdir = dest / ('code%d' % code)
            generate(p, gdir)
            r = run(gdir, gdir / 'scan', f_hz=f_hint, timeout_s=timeout_s, span=4.0, points=300, at_peak=True, merge_rule=True,
                    gm_given=tg)
            tg = tg or r.get('terminal_gm')
            out[int(code)] = dict(r, engine='legacy', _path=str(gdir / 'scan' / 'loopgain.json'))
        meta = {'engine': 'legacy', **({'fallback_reason': fallback} if fallback else {})}
    if evidence_pack:
        evidence_pack.add_tank(dest / 'evidence', project, out, label='tank-scan', step='tank-scan', f_hint=f_hint)
    ok = {c: v for c, v in out.items() if v and v.get('f_hz')}
    fs = [v['f_hz'] for v in ok.values()]
    lo, hi = (min(fs), max(fs)) if fs else (None, None)
    low_code = min(ok, key=lambda c: ok[c]['f_hz']) if ok else None
    keys = ('f_hz', 'Rp_diff_ohm', 'margin', 'gm_Rp_ext', 'gm_Z21_ext', 'Z21_ohm', 'gm_sum_ext_S', 'merged', 'dc_power_mw',
            'valid', 'warning', 'breakdown')
    res = {'schema': 'vco.tankscan.v1', 'codes': {c: {k: v.get(k) for k in keys} for c, v in out.items()},
           'f_lo_hz': lo, 'f_hi_hz': hi, 'center_hz': (lo + hi) / 2 if fs else None,
           'tr_pct': 100 * (hi - lo) / ((hi + lo) / 2) if fs else None,
           'margin_lowest_code': ok[low_code]['margin'] if ok else None,
           'gm_rp_lowest_code': ok[low_code]['gm_Rp_ext'] if ok else None,
           'gm_z21_min': min((v['gm_Z21_ext'] for v in ok.values() if v.get('gm_Z21_ext') is not None), default=None),
           'evidence': str(dest / 'evidence') if evidence_pack else None, **meta,
           'note': 'small-signal at the DC point: resonance within a few % of HB for tail-biased cores, further off on self-biased '
                   'CMOS cores; accepted as the frequency estimate (band-center tolerance 15 %). The DC power '
                   'is the DC-point power, not the oscillating power.'}
    write_json(dest / 'tankscan.json', res)
    return res


def cli_register(sub):
    c = sub.add_parser('loopgain', help='startup margin at the DC OP: Rp_diff (gm-cancelled DM AC), G_neg, gm*Rp (reference DM method)',
                       description='startup margin at the DC OP: Rp_diff (gm-cancelled DM AC), G_neg, gm*Rp (reference DM method)')
    c.add_argument('generated')
    c.add_argument('--output', required=True)
    c.add_argument('--f-ghz', type=float, help='evaluation frequency (default: measured f0 if you pass it, else the HB guess)')
    c.add_argument('--timeout', type=float, default=300)
    c.add_argument('--at-z21-peak', action='store_true',
                   help='--f-ghz is an estimate: evaluate at the Re Z21 peak of the gm-cancelled sweep around it')
    h = ('small-signal tank scan of a project (Tank Scan Lab engine): per code f0, Rp, gm, margin, gm*Z21, loss split and Q; '
         'band and TR; CSV evidence pack in <output>/evidence')
    c = sub.add_parser('tank-scan', help=h, description=h)
    c.add_argument('--project', required=True)
    c.add_argument('--output', required=True)
    c.add_argument('--codes', help="comma list of main codes, or 'all' (default: lowest,highest)")
    c.add_argument('--f-ghz', type=float, help='frequency hint (default: project guess)')
    c.add_argument('--engine', choices=('tank-scan-lab', 'legacy'),
                   help='scan engine (default: tank-scan-lab when Tank Scan Lab is installed; $VCO_SCAN_ENGINE)')


def cli_dispatch(args):
    from ..kernel.cliutil import EXIT_OK
    if args.command == 'tank-scan':
        codes = 'all' if args.codes == 'all' else ([int(c) for c in args.codes.split(',')] if args.codes else None)
        return tank_scan(read_json(args.project), args.output, codes=codes, f_hint=args.f_ghz * 1e9 if args.f_ghz else None,
                         engine=args.engine), EXIT_OK
    if args.command != 'loopgain':
        return None
    return run(args.generated, args.output, f_hz=args.f_ghz * 1e9 if args.f_ghz else None, timeout_s=args.timeout,
               at_z21_peak=bool(getattr(args, 'at_z21_peak', False))), EXIT_OK
