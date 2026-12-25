"""CMR (2f common-mode return) network design with Z11 Studio for fixed-network families (Guo head).

Flow:
  1. The top-level passive network of a generated design (ideal L with explicit RS/RP, mutual K, C, R) is converted to a
     Z11 Studio document (network_model_v2): the mode nodes are tied to the port (common-mode drive, exact by symmetry),
     supplies/ground become the port return. Devices and banks are not in the passive model; their loading is a fitted
     shunt C_fit + R_fit at the port.
  2. C_fit/R_fit are fitted to the Spectre passive CM test of the same design (test CM2F_AC, VDD = 0 with bank logic kept),
     i.e. the classic CM test. The HB Z2 of the design is reported against the model as the operating check.
  3. The family's design variables (Guo: LH1, LH2, KH1H2, CH; the loss resistors follow L at constant Q) are optimized
     with the Z11 solver for the classic target: over the 2f band, |Z| with two peaks of about equal height and the phase
     flat near 0 deg, as high a minimum |Z| as that allows (the passive-flat head gives the widest PN
     improvement).
  4. The result is written as project overrides; Z11 documents (fitted base and optimized) are saved for the Studio.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

from ..kernel.common import optional, read_json, write_json
from ..kernel.runner import SolverInterrupted

def cmr_spec(family, variant=None, two_f=None):
    """Design variables of a structure whose 2f step is cmr_z11: mode_nodes, vars {instance: (parameter, low, high)},
    follow {inductor: (series R, parallel R)}; None for other structures. They are the `two_f` section of the
    structure's design recipe: ``two_f`` when the caller has it, else read from the automatic design (its pack
    ``<family>.autodesign``); without the automatic design the caller gives them (`cmr-design --spec`)."""
    if two_f is None:
        recipes = optional('autodesign.recipes')
        if recipes is None:
            raise ValueError('the design variables of the 2f network of %s are part of its design recipe (pack '
                             '%s.autodesign of the automatic design, which is not installed): give them with --spec FILE'
                             % (family, family))
        two_f = recipes.recipe(family, variant)['two_f']
    t = two_f
    if t.get('step', 'cmr_z11') != 'cmr_z11':
        return None
    return {'mode_nodes': tuple(t['mode_nodes']), 'vars': {k: tuple(v) for k, v in t['vars'].items()},
            'follow': {k: tuple(v) for k, v in t.get('follow', {}).items()},
            'phase_target_deg': float(t.get('phase_target_deg', PHASE_TARGET_DEG)), 'required_peaks': int(t.get('required_peaks', 2)),
            'fit_error_max': float(t.get('fit_error_max', 0.05)), 'ref_band_center_hz': t.get('ref_band_center_hz')}


GROUND = {'VSS', 'VDD', 'VDC', '0', 'gnd!'}
PHASE_TARGET_DEG = 10.0     # flatness bound used to pick among the Pareto points (a design target, not a law)


def _nm():
    from ..kernel import site
    path = site.tool_path('z11')
    if not path or not (Path(path) / 'network_model_v2.py').exists():
        raise RuntimeError('Z11 Studio not found (config/site.json tools.z11)')
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
    import network_model_v2
    return network_model_v2


def _build(elements, couplings, port):
    """Z11 document: every two-terminal part vertical between node buses (terminal 0 = the element's first node, the
    dot of an inductor), K parts bound to inductor ids, PORT1 between port[0] and port[1]."""
    inf = float('inf')
    nodes = sorted({n for e in elements for n in e[3:5]} | set(port), key=lambda n: (n != port[0], n != port[1], n))
    bus = {n: 200 * i for i, n in enumerate(nodes)}
    parts, wires = [], []
    allp = list(elements) + [('PORT1', 'P', 0.0, port[0], port[1])]
    xmax = 100 * (len(allp) + 2)
    for i, (pid, kind, val, a, b) in enumerate(allp):
        x = 100 * (i + 1)
        flipped = bus[a] > bus[b]
        if flipped:
            a, b = b, a
        yc = bus[a] + 100
        part = {'id': pid, 'kind': kind, 'x': x, 'y': yc, 'rotation': 3 if flipped else 1, 'value': float(val), 'q': inf}
        if kind == 'L':
            part['dot'] = 0
        parts.append(part)
        wires += [[[x, bus[a]], [x, yc - 40]], [[x, yc + 40], [x, bus[b]]]]
    for y in bus.values():
        wires.append([[0, y], [xmax, y]])
    for j, (kid, l1, l2, k) in enumerate(couplings):
        parts.append({'id': kid, 'kind': 'K', 'x': 100 * (j + 1), 'y': -200, 'rotation': 0, 'value': float(k), 'q': 0.0, 'l1': l1, 'l2': l2})
    return {'parts': parts, 'wires': wires, 'junctions': []}


def network(graph, mode_nodes, values=None, fit=None):
    """Z11 document of the top-level passive network of a generated graph (values: instance -> {param: value} overrides,
    SI units). fit: {'C_f', 'R_ohm'} shunt at the port."""
    values = values or {}
    port = 'PORT'

    def node(n):
        return port if n in mode_nodes else ('GND' if n in GROUND else n)
    el, ks = [], []
    for inst in graph['instances']:
        if inst['role'] not in ('ind', 'cap', 'res', 'mutual'):
            continue
        p = dict(inst['parameters'], **values.get(inst['name'], {}))
        if inst['role'] == 'mutual':
            ks.append(('K_' + inst['name'], p['ind1'], p['ind2'], float(p['coupling'])))
            continue
        a, b = node(inst['nodes']['p']), node(inst['nodes']['n'])
        if a == b:
            continue                 # both ends on the port (DM-only element) or on ground
        role = inst['role']
        if role == 'cap' and 'c' not in p:
            from ..kernel.fabrication import fixed_cap_value      # PDK MIM fixed cap: its modelled value
            cv = fixed_cap_value(inst)
            if cv is None:
                continue
            p['c'] = cv
        kind, val = ('L', float(p['l']) * 1e12) if role == 'ind' else ('C', float(p['c']) * 1e15) if role == 'cap' else ('R', float(p['r']))
        el.append((inst['name'], kind, val, a, b))
    if fit:
        if fit.get('C_f', 0) > 0:
            el.append(('C_FIT', 'C', fit['C_f'] * 1e15, port, 'GND'))
        if fit.get('R_ohm') and math.isfinite(fit['R_ohm']):
            el.append(('R_FIT', 'R', fit['R_ohm'], port, 'GND'))
    # K ids must reference L parts that exist
    names = {e[0] for e in el if e[1] == 'L'}
    ks = [k for k in ks if k[1] in names and k[2] in names]
    return _build(el, ks, (port, 'GND'))


def solve(doc, f_hz):
    import numpy as np
    nm = _nm()
    nm.validate(doc)
    z, _ = nm.solve(doc, np.asarray(f_hz, dtype=float) / 1e9)
    return z


def fit_shunt(graph, mode_nodes, curve, values=None):
    """Fit C_fit (>= 0) and R_fit to a measured CM curve [(f, Z)] (least squares on log Z over the sweep)."""
    import numpy as np
    f = np.array([q[0] for q in curve])
    zm = np.array([q[1] for q in curve])
    z0 = solve(network(graph, mode_nodes, values), f)
    best = None
    for c in np.arange(0, 120e-15, 1e-15):
        for r in (float('inf'), 20000, 10000, 5000, 3000, 2000, 1500, 1000, 700, 500):
            z = 1 / (1 / z0 + 2j * math.pi * f * c + (0 if not math.isfinite(r) else 1 / r))
            err = float(np.mean(np.abs(np.log(z / zm))))
            if best is None or err < best[0]:
                best = (err, c, r)
    return {'C_f': best[1], 'R_ohm': best[2], 'fit_error': best[0]}


def _stats(f, z, band):
    import numpy as np
    m = (f >= band[0]) & (f <= band[1])
    mag, ph = np.abs(z), np.degrees(np.angle(z))
    pk = [(float(f[i]), float(mag[i])) for i in range(1, len(f) - 1) if mag[i] > mag[i - 1] and mag[i] >= mag[i + 1]]
    near = [p for p in pk if band[0] / 1.5 <= p[0] <= band[1] * 1.5]
    return {'band_min_ohm': float(mag[m].min()), 'band_max_ohm': float(mag[m].max()), 'phase_max_abs_deg': float(np.abs(ph[m]).max()),
            'phase_min_deg': float(ph[m].min()), 'phase_max_deg': float(ph[m].max()), 'peaks': [(round(a / 1e9, 2), round(b, 1)) for a, b in near]}


def var_value(inst, par, device_caps=True):
    """The present value of a design variable of the network (SI): the instance parameter `par`. A fixed capacitor
    that the generator realized as a PDK device (MOM / MIM geometry: the generated graph has no parameter `c`, only
    `fixed_cap` with the target and the device's modelled value) has its modelled value, the one network() uses.
    device_caps False: the parameter only, as before 2026-12-24 (KeyError 'c' for such a capacitor)."""
    p = inst['parameters']
    if par in p or not device_caps or par != 'c' or inst.get('role') != 'cap':
        return float(p[par])
    from ..kernel.fabrication import fixed_cap_value
    v = fixed_cap_value(inst)
    if v is None:
        raise KeyError(par)
    return float(v)


def optimize(graph, mode_nodes, spec, band, fit, z_floors=None, seed=7, gens=100, pop=10, device_caps=True):
    """Differential evolution (numpy) on the Z11 solver. Cost = max|phase| over the band + peak imbalance penalty
    + shortfall below a |Z| floor; the floor is swept and the point with the largest minimum |Z| whose phase stays
    within PHASE_TARGET_DEG is chosen (else the flattest)."""
    import numpy as np
    by = {i['name']: i for i in graph['instances']}
    names = list(spec['vars'])
    # L/C bounds are written for the recipe's reference 2f band; at another frequency the same impedance level needs
    # L and C scaled by ref/actual centre (an absolute L bound was hit at low frequency); couplings do not scale
    ref = spec.get('ref_band_center_hz')
    fs = (float(ref) / (0.5 * (band[0] + band[1]))) if ref else 1.0
    sc = [fs if spec['vars'][n][0] in ('l', 'c') else 1.0 for n in names]
    lo = np.array([spec['vars'][n][1] * s for n, s in zip(names, sc)])
    hi = np.array([spec['vars'][n][2] * s for n, s in zip(names, sc)])
    fwide = np.linspace(band[0] / 1.6, band[1] * 1.6, 161)

    def values(x):
        v = {}
        for n, val in zip(names, x):
            par = spec['vars'][n][0]
            v[n] = {par: float(val)}
            for rname in spec.get('follow', {}).get(n, ()):
                ratio = float(val) / float(by[n]['parameters']['l'])
                v[rname] = {'r': float(by[rname]['parameters']['r']) * ratio}
        return v

    def evaluate(x):
        try:
            zw = solve(network(graph, mode_nodes, values(x), fit), fwide)
        except Exception:
            return None
        return zw

    def cost(x, floor):
        zw = evaluate(x)
        if zw is None:
            return 1e3
        st = _stats(fwide, zw, band)
        imb = 0.0
        if len(st['peaks']) >= 2:
            a, b = sorted(st['peaks'], key=lambda q: -q[1])[:2]
            imb = abs(math.log(a[1] / b[1]))
        return st['phase_max_abs_deg'] + 20 * imb + 2.0 * max(0.0, floor - st['band_min_ohm'])
    base = evaluate(np.array([var_value(by[n], spec['vars'][n][0], device_caps) for n in names]))
    base_st = _stats(fwide, base, band)
    floors = z_floors or [base_st['band_min_ohm'] * k for k in (0.8, 1.0, 1.25)]
    rng = np.random.default_rng(seed)
    results = []
    for floor in floors:
        n = len(names) * pop
        P = lo + rng.random((n, len(names))) * (hi - lo)
        F = np.array([cost(p, floor) for p in P])
        stall, bestv = 0, F.min()
        for _ in range(gens):
            for i in range(n):
                a, b, c = P[rng.choice(n, 3, replace=False)]
                t = np.where(rng.random(len(names)) < 0.9, np.clip(a + 0.7 * (b - c), lo, hi), P[i])
                ft = cost(t, floor)
                if ft <= F[i]:
                    P[i], F[i] = t, ft
            stall = stall + 1 if F.min() >= bestv - 1e-3 else 0
            bestv = min(bestv, F.min())
            if stall > 15:
                break
        x = P[int(np.argmin(F))]
        st = _stats(fwide, evaluate(x), band)
        results.append({'floor_ohm': floor, 'values': values(x), 'x': dict(zip(names, map(float, x))), 'stats': st})
    target = spec.get('phase_target_deg', PHASE_TARGET_DEG)
    ok = [r for r in results if r['stats']['phase_max_abs_deg'] <= target and len(r['stats']['peaks']) >= spec.get('required_peaks', 2)]
    pick = max(ok, key=lambda r: r['stats']['band_min_ohm']) if ok else min(results, key=lambda r: r['stats']['phase_max_abs_deg'])
    return {'base': base_st, 'pareto': results, 'chosen': pick}


def sweep_range(band_hz):
    """(low, high) frequency of the passive CM curve the fit reads for the 2f band (2 f_low, 2 f_high)."""
    return band_hz[0] / 2.5, band_hz[1] * 2


def passive_curve(project, spec, source):
    """The passive common-mode impedance curve [(f, Z)] of the network's mode nodes: the design mode of the testbench
    (cmtest.CmSource, whose CM2F_AC request states the range ``sweep_range``), which has to be the mode the network is
    designed in (the two mode nodes driven in common against ground)."""
    from . import cmtest
    own = cmtest.modes_of(project)[0]
    if own[1] != {spec['mode_nodes'][0]: .5, spec['mode_nodes'][1]: .5} or own[2]:
        raise ValueError('the network is designed on the nodes %s in common against ground, the common-mode test of the '
                         'structure drives %s' % ('/'.join(spec['mode_nodes']), own[0]))
    return source.scan('passive', [own], None)[own[0]][None]


def design(generated_dir, output_dir, band_hz, source, device_caps=True, two_f=None):
    """Full CMR design for one generated design (the mid code): fit, optimize, save Z11 documents and a plot.
    band_hz: (2 f_low, 2 f_high) of the evaluated band. Returns {'overrides', 'fit', 'base', 'chosen', ...}.
    device_caps: a design variable that is a PDK fixed capacitor starts from the device's modelled value (var_value;
    flow option cmr_device_caps). two_f: the design variables (cmr_spec); None reads the structure's design recipe.
    source: who measures the passive CM curve and the HB Z2 (cmtest.CmSource with the range ``sweep_range(band_hz)``)."""
    import numpy as np
    gen = Path(generated_dir).resolve()
    graph = read_json(gen / 'graph.json')
    project = read_json(gen / 'project.json')
    spec = cmr_spec(project['family'], project.get('variant'), two_f)
    if not spec:
        raise ValueError('no CMR design variables for family %s' % project['family'])
    dest = Path(output_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    meas = passive_curve(project, spec, source)
    fit = fit_shunt(graph, spec['mode_nodes'], meas)
    out = {'band_hz': list(band_hz), 'fit': fit}
    try:
        z2 = source.z2()
        zm = solve(network(graph, spec['mode_nodes'], None, fit), [2 * z2['f0_hz']])[0]
        out['hb_check'] = {'z2_ohm': z2['z2_ohm'], 'z2_phase_deg': z2['z2_phase_deg'], 'model_ohm': float(abs(zm)),
                           'model_phase_deg': float(np.degrees(np.angle(zm))), 'f2_hz': 2 * z2['f0_hz']}
    except SolverInterrupted:
        raise
    except Exception as exc:
        out['hb_check'] = {'error': str(exc)[:200]}
    res = optimize(graph, spec['mode_nodes'], spec, band_hz, fit, device_caps=device_caps)
    out.update(base=res['base'], chosen=res['chosen'], pareto=[{'floor_ohm': r['floor_ohm'], 'x': r['x'], 'stats': r['stats']} for r in res['pareto']])
    top = graph['name']
    out['overrides'] = {'%s/%s' % (top, n): v for n, v in res['chosen']['values'].items()}
    st = res['chosen']['stats']
    out['targets'] = {'fit_ok': fit['fit_error'] <= spec['fit_error_max'], 'phase_ok': st['phase_max_abs_deg'] <= spec['phase_target_deg'],
                      'peaks_ok': len(st['peaks']) >= spec['required_peaks'], 'fit_error': fit['fit_error'],
                      'phase_max_abs_deg': st['phase_max_abs_deg'], 'peaks': st['peaks']}
    out['complete'] = all(out['targets'][k] for k in ('fit_ok', 'phase_ok', 'peaks_ok'))
    json.dump(network(graph, spec['mode_nodes'], None, fit), open(dest / 'cmr_base.z11.json', 'w'), indent=1)
    json.dump(network(graph, spec['mode_nodes'], res['chosen']['values'], fit), open(dest / 'cmr_optimized.z11.json', 'w'), indent=1)
    write_json(dest / 'cmr_design.json', out)
    try:
        _plot(graph, spec, fit, res['chosen']['values'], meas, band_hz, dest / 'cmr_design.png')
    except Exception:
        pass
    return out


def _plot(graph, spec, fit, values, meas, band, path):
    import numpy as np
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    f = np.array([q[0] for q in meas])
    zb = solve(network(graph, spec['mode_nodes'], None, fit), f)
    zo = solve(network(graph, spec['mode_nodes'], values, fit), f)
    zm = np.array([q[1] for q in meas])
    fig, ax = plt.subplots(2, 1, figsize=(8, 7), sharex=True)
    for z, lab, st in ((zm, 'Spectre CM test (VDD=0), base', 'k.'), (zb, 'Z11 model, base (fitted)', 'k-'), (zo, 'Z11 model, optimized', 'r-')):
        ax[0].plot(f / 1e9, np.abs(z), st, ms=2, label=lab)
        ax[1].plot(f / 1e9, np.degrees(np.angle(z)), st, ms=2)
    for a in ax:
        a.axvspan(band[0] / 1e9, band[1] / 1e9, color='#eeeeee', zorder=0)
        a.grid(alpha=.3)
    ax[1].axhline(0, color='k', lw=.5)
    ax[0].set_ylabel('|Z| (ohm)')
    ax[1].set_ylabel('phase (deg)')
    ax[1].set_xlabel('GHz')
    ax[0].legend(fontsize=8)
    plt.tight_layout()
    plt.savefig(path, dpi=110)
    plt.close(fig)


def cli_register(sub):
    h = 'design the 2f CMR network (Guo head) with Z11 Studio: fit to the CM test, flatten phase near 0 with equal peaks'
    c = sub.add_parser('cmr-design', help=h, description=h)
    c.add_argument('generated')
    c.add_argument('--band-ghz', required=True, help='2f band, e.g. 17.6,26.4')
    c.add_argument('--output', required=True)
    c.add_argument('--project-output', help='write the generated project with the designed overrides merged (ready for launch simulate / flow-add)')
    c.add_argument('--spec', help='JSON file with the design variables (mode_nodes, vars {instance: [parameter, low, high]}, '
                                  'follow, phase_target_deg, required_peaks, fit_error_max, ref_band_center_hz); '
                                  'default: the two_f section of the structure\'s design recipe (automatic design)')


def cli_dispatch(args):
    from ..kernel.cliutil import EXIT_OK
    if args.command != 'cmr-design':
        return None
    from . import tb as MT, tools
    from .cmtest import CmSource
    tools.require_command('cmr-design', tbgen=MT.version_for(read_json(Path(args.generated) / 'project.json')))
    band = tuple(float(x) * 1e9 for x in args.band_ghz.split(','))
    f0 = sum(band) / 4                         # the band is the second harmonic of the measured tuning range
    lo, hi = sweep_range(band)
    source = CmSource(args.generated, args.output, f0, analysis={'cm2f_lo': lo / f0, 'cm2f_hi': hi / f0},
                      parallel=1)              # the caller holds the simulation lock: one solver process at a time
    r = design(args.generated, args.output, band, source, two_f=read_json(args.spec) if args.spec else None)
    if args.project_output:
        p = read_json(Path(args.generated) / 'project.json')
        p.setdefault('overrides', {}).update(r['overrides'])
        write_json(Path(args.project_output), p)
        r['project_output'] = args.project_output
    return {k: v for k, v in r.items() if k != 'pareto'}, EXIT_OK
