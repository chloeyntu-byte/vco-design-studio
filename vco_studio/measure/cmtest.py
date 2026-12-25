"""CM test: impedance of the second-harmonic (2f) return path, per code and per aux code.

Measured with two tests of the design's testbench (``CmSource``, measure.tb.run_tests): CM2F_AC sweeps the impedance of
the return path with the aux code swept inside the run
  passive  all core supplies at 0 V (devices off, bank switches kept at their logic state): the classic CM test / CM_Z11.
  active   supply on, small signal at the DC operating point (devices biased).
  dm       the passive differential tank resonance, used to follow the fundamental when the aux bank loads it.
and OSC_HB gives the large-signal return impedance at 2 f0 (Z2 = -V2_mode / I2_core) for the design's own aux code. The HB
point calibrates the AC curves: Y_hb(2f0) - Y_ac(2f0) = dG + j w dC is the operating-state shunt the small-signal test
misses (dC changes between VDD=0 and operation). Calibrated curves predict the operating 2f phase for every aux code
from the cheap AC sweeps.

Mode ports (harmonic-playbook):
  hegazi, class_b : drains CM (OUTP, OUTN) against the source node S       -- tail / source 2f filter
  murphy          : drains CM (OUTP, OUTN) against ground                  -- implicit CM resonance
  guo             : drains CM (DP, DN) against ground                      -- wideband head network
  lim             : drains DM (DP, DN) (2f is anti-phase on the drains) and outputs CM (OUTP, OUTN)
  du              : two-core CM difference (OUTP, OUTN) vs (N1, N2)        -- auto-tracking 2f mode
The first mode of a family is the design mode (alignment, Z2).
"""
from __future__ import annotations

import cmath
import copy
import math
from pathlib import Path

from ..kernel.common import read_json, write_json
from ..kernel.runner import SolverInterrupted

DM_MODE = ('dm', {'OUTP': .5, 'OUTN': -.5}, None)


def modes_of(project):
    """CM test modes of a design: its structure's electrical.cm_modes (first = design mode, others reported)."""
    from ..kernel.catalog import electrical
    from ..kernel.naming import version
    modes = electrical(project['family'], project.get('variant'), version(project))['cm_modes']
    return [(m['name'], dict(m['nodes']), m.get('ref')) for m in modes]


def aux_tuned_per_code(project):
    """The aux register is swept per code (not tracking another register)."""
    regs = project.get('registers') or {}
    if 'aux' not in regs:
        return False
    if regs['aux'].get('track'):
        return False
    from ..kernel.catalog import get_variant
    try:
        # the structure's own rule (template registers): a fact of the circuit, read without the design recipe
        template = get_variant(project['family'], project.get('variant')).get('defaults', {}).get('registers', {})
        return not (template.get('aux') or {}).get('track')
    except (ValueError, KeyError, OSError):
        return True
ALIGN_TOL_DEG = 15.0      # |phase| at 2 f0 beyond this at the end of the aux range = range short (reported, not a law)


def _fresh(path):
    """Never overwrite a previous solver view, including failed receipts."""
    path = Path(path)
    if not path.exists(): return path
    i = 1
    while path.with_name(path.name + '-%03d' % i).exists(): i += 1
    return path.with_name(path.name + '-%03d' % i)


def at(curve, f):
    """Complex impedance at f (linear interpolation of real/imag on the sweep)."""
    for (f1, z1), (f2, z2) in zip(curve, curve[1:]):
        if f1 <= f <= f2:
            t = (f - f1) / (f2 - f1)
            return z1 + t * (z2 - z1)
    return min(curve, key=lambda q: abs(q[0] - f))[1]


def peaks(curve):
    m = [abs(z) for _, z in curve]
    return [(curve[i][0], m[i]) for i in range(1, len(m) - 1) if m[i] > m[i - 1] and m[i] >= m[i + 1]]


def calibration(z_ac, z_hb, f_hz):
    """Operating-state shunt missing from the AC test at f: Y_hb - Y_ac = dG + j w dC."""
    dy = 1 / z_hb - 1 / z_ac
    return {'dC_f': dy.imag / (2 * math.pi * f_hz), 'dG_s': dy.real}


def calibrated(curve, cal):
    return [(f, 1 / (1 / z + cal['dG_s'] + 2j * math.pi * f * cal['dC_f'])) for f, z in curve]


def _ph(z):
    return math.degrees(cmath.phase(z))


def with_logic_rail(gen, dest):
    """The directory the CM tests of a generated design run on. The passive curves have the core supply at 0 V and the bank
    switches at their logic state, so the bank logic needs a net of its own (VDDB). A design whose banks sit on VDD is
    generated once more below `dest` with that net at the same voltage (bank_supply_separate): the same circuit in operation."""
    gen = Path(gen)
    project = read_json(gen / 'project.json')
    if not project.get('registers') or any(p.get('name') == 'VDDB' for p in read_json(gen / 'graph.json').get('ports', [])):
        return gen
    from ..kernel.common import sha256
    from ..kernel.generator import generate
    files = read_json(gen / 'manifest.json').get('files') or {}
    if any(sha256(gen / name) != files.get(name) for name in ('circuit.scs', 'models.scs')):
        raise ValueError('the bank logic of %s has no net of its own and its netlist was edited: the common-mode test cannot '
                         'switch the core supply off' % gen)
    project['parameters']['bank_supply_separate'] = 1
    rail = _fresh(Path(dest) / 'rail')
    generate(project, rail)
    return rail


class CmSource:
    """The measurements of code_table on the design's own testbench (measure.tb.run_tests): one CM2F_AC point gives the
    passive curves of every mode, the differential tank mode and the active curve of the design mode with the aux
    register swept inside the run (0.3 .. 4 x f0, 200 points per decade); OSC_HB gives the large-signal Z2 of the design's own aux code, and of another aux
    code as one more point of the same design (``with_logic_rail``).  ``hooks``: before_run / after_run of the calls (the cell ledger);
    ``dm``: ask for the differential mode also without a swept register (``analysis.cm2f_dm``);
    ``analysis``: further fields of the CM2F_AC request (``cm2f_lo`` / ``cm2f_hi``: another sweep range)."""

    def __init__(self, gen, dest, f0_hz, lock=None, hooks=None, timeout_s=600, log=None, dm=False, analysis=None, parallel=None):
        import threading
        self.gen, self.dest, self.f0 = Path(gen).resolve(), Path(dest).resolve(), float(f0_hz)
        self.lock, self.hooks, self.timeout_s, self.log, self.dm, self.parallel = lock, dict(hooks or {}), timeout_s, log, dm, parallel
        self.outs = []                       # every result this source asked for (the rows for a long table)
        self.analysis = dict(analysis or {})         # further analysis fields of the CM2F_AC request (cm2f_lo, cm2f_hi)
        project = read_json(self.gen / 'project.json')
        self.main = int(project['registers']['main']['value'])
        # the OSC_HB runs (the Z2 of the design) take the HB settings the design states
        from .flow_records import osc_settings
        self.osc = dict(zip(('fidelity', 'analysis'), osc_settings(project)))
        self._mutex, self._design_mutex = threading.Lock(), threading.Lock()
        self._curves = self._design = None

    def _run(self, test, point, **kw):
        from . import flow_records as FR, tb as MT
        with self._design_mutex:             # the curves and the Z2 may be asked for side by side
            if self._design is None:
                self._design = with_logic_rail(self.gen, self.dest)
        out = MT.run_tests(self._design, test, [point], out_dir=self.dest / 'measure', lock=self.lock or False, parallel=self.parallel,
                           timeout_s=self.timeout_s, log=self.log, **dict(self.hooks, **kw))
        FR.ended(out)
        self.outs.append(out)
        return out

    def curves(self, auxv):
        from . import flow_records as FR
        with self._mutex:                    # the passive and the active curves are one run
            if self._curves is None:
                state = {'main': self.main}
                if auxv:
                    state['aux'] = [int(a) for a in auxv]
                analysis = dict(self.analysis, **({'cm2f_dm': True} if (self.dm and not auxv) else {}))
                extra = {'analysis': analysis} if analysis else {}
                self._curves = FR.cm_curves(self._run('CM2F_AC', {'state': state, 'f_hz': self.f0}, **extra))
            return self._curves

    def scan(self, bias, modes, auxv):
        data = self.curves(auxv)[bias]
        res = {}
        for name, _vec, _ref in modes:
            if name not in data:
                raise RuntimeError('CM2F_AC has no %s curve of the mode %s (%s)' % (bias, name, self.gen))
            res[name] = data[name]
        return res

    def z2(self):
        from . import flow_records as FR
        return FR.z2_record(self._run('OSC_HB', {'state': {'main': self.main}}, **self.osc))

    def z2_at(self, aux):
        from . import flow_records as FR
        try:
            r = FR.z2_record(self._run('OSC_HB', {'state': {'main': self.main, 'aux': int(aux)}}, **self.osc))
        except SolverInterrupted:
            raise
        except RuntimeError as exc:
            # the check at another aux code is optional; whatever keeps it from being measured (a failed
            # HB, and also a refused process: the HB budget of the cell is spent) leaves the table without the check
            return {'aux': aux, 'error': str(exc)[:200]}
        r['aux'] = aux
        return r


def code_table(generated_dir, output_dir, f0_hz, source, aux_values=None, hb=True, cal=None, passive_only=False):
    """CM test of one generated design (one main code): passive and active AC (aux swept), DM resonance, and the HB
    Z2 of the design's own aux. Per aux: estimated f0, raw/calibrated phase and |Z| at 2 f0 for both biases.
    Returns a dict with 'rows' (per aux), 'cal', 'hb' and the recommended aux codes.
    source: who measures (CmSource)."""
    if passive_only and hb: raise ValueError('passive_only requires hb=False')
    gen = Path(generated_dir).resolve()
    project = read_json(gen / 'project.json')
    fam = project['family']
    dest = Path(output_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    regs = project['registers']
    has_aux = aux_tuned_per_code(project)
    a0 = int(regs['aux']['value']) if 'aux' in regs else None
    auxv = (list(range(2 ** int(regs['aux']['bits']))) if aux_values in (None, 'all') else list(aux_values)) if has_aux else None
    if auxv is not None and a0 not in auxv:
        auxv = sorted(set(auxv) | {a0})
    mode = modes_of(project)[0]
    cal_in = cal
    out = {'family': fam, 'mode': mode[0], 'f0_hz': f0_hz, 'aux_current': a0}
    allm = modes_of(project)
    # the curves (one run) and the HB Z2 are independent solver runs: in parallel when the process runs solver children in
    # parallel (runner.set_parallel); results and failures are taken in this order
    jobs = [lambda: source.scan('passive', allm + ([DM_MODE] if has_aux else []), auxv)]
    if not passive_only:
        jobs.append(lambda: source.scan('active', [mode], auxv))
    if hb:
        jobs.append(lambda: source.z2())
    done = _together(jobs)
    pas = done.pop(0)
    act = None if passive_only else done.pop(0)
    keys = auxv or [None]
    k0 = a0 if has_aux else None
    # fundamental per aux from the passive DM resonance ratio (aux loading of the tank, e.g. Murphy)
    f0a = _track_f0(pas['dm'], keys, k0, f0_hz) if has_aux else {None: f0_hz}
    cal = {}
    if hb:
        z = done.pop(0)
        out['hb'] = z
        if z.get('z2'):
            zhb = complex(*z['z2'])
            f2 = 2 * z['f0_hz']
            for b, data in [('passive', pas)] + ([('active', act)] if act else []):
                cal[b] = calibration(at(data[mode[0]][k0], f2), zhb, f2)
    if not hb and cal_in:
        cal = {k: v for k, v in cal_in.items() if k in ('passive', 'active')}
        out['view'] = cal_in.get('view')
    out['cal'] = cal
    rows = []
    for a in keys:
        f2 = 2 * f0a[a]
        r = {'aux': a, 'f0_est_hz': f0a[a]}
        for b, data in [('passive', pas)] + ([('active', act)] if act else []):
            c = data[mode[0]][a]
            z = at(c, f2)
            r[b] = {'z_ohm': abs(z), 'phase_deg': _ph(z), 'peaks': [(round(f), round(m, 1)) for f, m in peaks(c)][:4]}
            if b in cal:
                zc = at(calibrated(c, cal[b]), f2)
                r[b + '_cal'] = {'z_ohm': abs(zc), 'phase_deg': _ph(zc)}
        for extra in allm[1:]:
            c = pas[extra[0]][a]
            z = at(c, f2)
            r.setdefault('other_modes', {})[extra[0]] = {'z_ohm': abs(z), 'phase_deg': _ph(z), 'peaks': [(round(f), round(m, 1)) for f, m in peaks(c)][:4]}
        rows.append(r)
    out['rows'] = rows
    if has_aux and hb and cal:
        # second HB point at another aux code: which calibrated view (passive or active AC) predicts the operating
        # Z2 is family-dependent (Guo: passive; Hegazi S node: active), so it is measured, not assumed
        rec0 = recommend(rows, keys)
        others = [r['aux'] for v, r in rec0.items() if v.endswith('_cal') and r['aux'] != k0]
        av = others[0] if others else (min(keys) if abs(k0 - min(keys)) > abs(k0 - max(keys)) else max(keys))
        out['hb_check'] = source.z2_at(av)
        zc = out['hb_check'].get('z2')
        if zc:
            zc = complex(*zc)
            row = next(r for r in rows if r['aux'] == av)
            err = {}
            for v in ('passive_cal', 'active_cal'):
                if v in row:
                    zp = row[v]['z_ohm'] * cmath.exp(1j * math.radians(row[v]['phase_deg']))
                    err[v] = abs(math.degrees(cmath.phase(zp / zc))) + 30 * abs(math.log(abs(zp) / abs(zc)))
            out['view_error'] = err
            out['view'] = min(err, key=err.get) if err else None
    if has_aux:
        out['recommend'] = recommend(rows, keys)
        if out.get('view') and out['view'] in out['recommend']:
            out['recommend']['selected'] = dict(out['recommend'][out['view']], view=out['view'])
    write_json(dest / 'cmtable.json', out)
    try:
        plot_code(pas, act, mode[0], keys, f0a, cal, dest / 'cmtest.png', k0)
    except Exception:          # plotting is a convenience
        pass
    return out


def dm_resonance(curve, f0_hz):
    """The differential tank resonance of a passive DM curve nearest to f0: the local |Z| peak nearest in log
    frequency (the largest |Z| when the curve has no interior peak)."""
    return min(peaks(curve) or [max(curve, key=lambda q: abs(q[1]))], key=lambda q: abs(math.log(q[0] / f0_hz)))[0]


def _together(jobs):
    """Run independent solver jobs; in parallel only when the process allows parallel solver children
    (runner.set_parallel). Returns the results in order; the first failure in order is raised (as in sequence)."""
    from ..kernel import runner
    if len(jobs) < 2 or runner._GATE is None:
        return [j() for j in jobs]
    from concurrent.futures import ThreadPoolExecutor
    from ..kernel.solver_budget import propagate

    def guarded(job):
        try:
            return ('ok', job())
        except BaseException as exc:
            return ('exc', exc)
    with ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix='vco-cm') as pool:
        futs = [pool.submit(propagate(guarded), j) for j in jobs]
        outs = [f.result() for f in futs]
    failed = [value for kind, value in outs if kind == 'exc']
    if failed:
        raise next((x for x in failed if isinstance(x, SolverInterrupted)), failed[0])       # a cancel before any failure
    return [value for _, value in outs]


def _track_f0(dm, keys, k0, f0_hz):
    """f0 per aux code: the passive DM resonance followed by continuity from the design's own aux (local |Z| peak
    nearest to the measured f0, then nearest to the neighbour's), scaled by the measured f0 / passive ratio."""
    def near(curve, f):
        pk = peaks(curve) or [max(curve, key=lambda q: abs(q[1]))]
        return min(pk, key=lambda q: abs(math.log(q[0] / f)))[0]
    fdm = {k0: near(dm[k0], f0_hz)}
    order = sorted(keys)
    i0 = order.index(k0)
    for seq in (order[i0 + 1:], order[:i0][::-1]):
        prev = fdm[k0]
        for a in seq:
            fdm[a] = near(dm[a], prev)
            prev = fdm[a]
    return {a: f0_hz * fdm[a] / fdm[k0] for a in keys}


def recommend(rows, keys):
    """Aux codes whose 2f phase is closest to 0 for each view (raw passive = the classic CM test; calibrated = the
    operating prediction), and whether the aux range reaches alignment at all (range_short)."""
    rec = {}
    for view in ('passive', 'active', 'passive_cal', 'active_cal'):
        vals = [(r['aux'], r[view]['phase_deg']) for r in rows if view in r]
        if not vals:
            continue
        a, ph = min(vals, key=lambda t: abs(t[1]))
        short = (a in (min(keys), max(keys))) and abs(ph) > ALIGN_TOL_DEG
        rec[view] = {'aux': a, 'phase_deg': ph, 'range_short': short}
    return rec


def plot_code(pas, act, mname, keys, f0a, cal, path, k0):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(2, 2, figsize=(12, 7), sharex=True)
    try:
        _plot_code_axes(plt, ax, pas, act, mname, keys, f0a, cal, k0)
        plt.tight_layout()
        plt.savefig(path, dpi=110)
    finally:
        plt.close(fig)       # an exception left every figure open (Matplotlib's 20-figure warning)


def _plot_code_axes(plt, ax, pas, act, mname, keys, f0a, cal, k0):
    cm = plt.get_cmap('viridis')
    for j, (b, data) in enumerate((('passive (VDD=0)', pas), ('active (DC op)', act))):
        if data is None:
            # passive-only search (no DC operating point yet): the active column stays empty
            ax[0, j].set_title('%s: not measured' % b)
            continue
        for i, a in enumerate(keys):
            c = data[mname][a]
            col = cm(i / max(1, len(keys) - 1))
            lw = 2.2 if a == k0 else 0.8
            fs = [f / 1e9 for f, _ in c]
            ax[0, j].plot(fs, [abs(z) for _, z in c], color=col, lw=lw)
            ax[1, j].plot(fs, [_ph(z) for _, z in c], color=col, lw=lw, label=('aux %s' % a) if a is not None else None)
            ax[1, j].axvline(2 * f0a[a] / 1e9, color=col, lw=.4, ls=':')
        key = 'passive' if j == 0 else 'active'
        if key in cal:
            c = calibrated(data[mname][k0], cal[key])
            ax[0, j].plot([f / 1e9 for f, _ in c], [abs(z) for _, z in c], 'r--', lw=1.5, label='HB-calibrated (own aux)')
            ax[1, j].plot([f / 1e9 for f, _ in c], [_ph(z) for _, z in c], 'r--', lw=1.5)
        ax[0, j].set_title('%s, mode %s' % (b, mname))
        ax[1, j].axhline(0, color='k', lw=.5)
        ax[1, j].set_ylim(-95, 95)
        ax[1, j].set_xlabel('GHz')
    ax[0, 0].set_ylabel('|Z| (ohm)')
    ax[1, 0].set_ylabel('phase (deg)')
    if len(keys) <= 16 and keys[0] is not None:
        ax[1, 0].legend(fontsize=6, ncol=2)
    ax[0, 0].legend(fontsize=7)


def cm_test(project, output_dir, codes, f_by_code, aux_values=None, hb=True):
    """Generate the design at each main code (its own aux) and run code_table; writes cmtest.json. The caller holds the
    simulation lock (one solver process at a time)."""
    from ..kernel.generator import generate
    dest = Path(output_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    rows = []
    for code in codes:
        p = copy.deepcopy(project)
        p['registers']['main']['value'] = int(code)
        # a tracking aux register follows main in the generator (registers.aux.track)
        g = dest / ('m%d' % code)
        g = _fresh(g)
        generate(p, g)
        t = code_table(g, g / 'cm', f_by_code[code], CmSource(g, g / 'cm', f_by_code[code], parallel=1), aux_values, hb=hb)
        rows.append({'code': code, **{k: v for k, v in t.items() if k != 'family'}})
    out = {'schema': 'vco.cmtest.v2', 'family': project['family'], 'rows': rows}
    write_json(dest / 'cmtest.json', out)
    return out


def cli_register(sub):
    h = ('CM test of the 2f return path per main code: passive (VDD=0) and active (DC op) AC with the aux code swept, '
         'the DM resonance, and the HB Z2 that calibrates them (tests CM2F_AC and OSC_HB of the VCO TB Generator)')
    c = sub.add_parser('cm-test', help=h, description=h)
    c.add_argument('--project', required=True)
    c.add_argument('--output', required=True)
    c.add_argument('--codes', required=True, help='comma list of main codes')
    c.add_argument('--f-ghz', required=True, help='comma list of measured f0 per code (GHz), same order as --codes')
    c.add_argument('--aux', default='all', help="'all' (default), 'none', or a comma list of aux codes to sweep")
    c.add_argument('--no-hb', action='store_true', help='skip the HB Z2 calibration')


def cli_dispatch(args):
    from ..kernel.cliutil import EXIT_OK
    if args.command != 'cm-test':
        return None
    from . import tb as MT, tools
    project = read_json(args.project)
    tools.require_command('cm-test', tbgen=MT.version_for(project))
    codes = [int(x) for x in args.codes.split(',')]
    fs = [float(x) * 1e9 for x in args.f_ghz.split(',')]
    aux = None if args.aux == 'none' else ('all' if args.aux == 'all' else [int(x) for x in args.aux.split(',')])
    return cm_test(project, args.output, codes, dict(zip(codes, fs)), aux, hb=not args.no_hb), EXIT_OK
