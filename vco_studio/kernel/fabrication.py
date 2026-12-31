"""Manufacturable devices from the shared graph (single schematic for simulation, native schematic and LVS).

Three steps run at the end of `generator.make_graph` when the PDK binding declares a `fabrication` section
(other bindings: explicitly skipped, recorded in the receipt):

1. `convert_fixed_caps` - every ideal fixed capacitor (role cap, ideal) becomes PDK MIM device(s) whose
   geometry is solved from the target capacitance with the PDK model formula and snapped to the grid.
   Inductor cells (ideal L / winding loss R / mutual K) stay ideal: they are LVS black boxes.
2. `add_decap` - optional VDD-VSS decoupling module (`project.layout.decap`), a graph subcircuit `DECAP` of
   `count` equal MIM units, instantiated at the top as `DECAP` (schematic cell <TOP>_DECAP).
3. `snap_graph` - every PDK device geometry (MOS w/l/nf/m, MIM l/w, poly resistor l/w) is rounded to the
   PDK grid and clamped to its declared range, so the Spectre netlist, the native schematic (and its
   auCdl/CDL) and the layout pcells carry the same numbers (LVS compares wr/lr/nr, lt/wt, l/w with
   tolerance 0).

Every change is recorded in graph['fabrication'] (written as fabrication.json in the generated directory).
Rules and their sources: docs/SCHEMATIC.md "Manufacturable graph"; decision record docs/RULES.md.
"""
from __future__ import annotations

import copy
import math

from . import module_switch
from .common import ROOT

RAILS_DEFAULT = ('VDD', 'VSS', 'VDDB', '0')
DECAP_DEFAULT = {'lt_um': 20.0, 'wt_um': 20.0, 'count': 8, 'mimflag': 3}
# project option `capacitor` (docs/SCHEMATIC.md "Capacitor kind"): one kind for every capacitor or per group
CAP_KINDS = ('mom', 'mim')
CAP_GROUPS = ('array', 'fixed', 'decap')
DEFAULT_CAPACITOR = 'mom'        # catalog.default_project (new projects, default)
LEGACY_CAPACITOR = 'mim'         # a project / frozen design / lookup record without the key (graph_hash unchanged)
# a NEW design-flow cell (cellflow._setup: launch autosize / run / step run / campaign; default): every
# capacitor array (main and aux) MOM, fixed capacitors and DECAP as before (MIM); a stored cell without the key (a
# resumed design, a lookup record) keeps its MIM banks
DESIGN_CAPACITOR = {'array': 'mom', 'fixed': 'mom', 'decap': 'mom'}   # every capacitor MOM (was fixed / decap MIM)
# the VDD-VSS DECAP of a NEW design-flow cell: 10 pF in total, 8 units of 1.25 pF (project
# layout.decap.c_unit_f; MOM by DESIGN_CAPACITOR); without it the binding default (8 x MIM 20 x 20 um mimflag 3 =
# 8 x 0.82 pF, or its MOM equivalent) stays, so a stored project keeps its graph_hash
DESIGN_DECAP = {'count': 8, 'c_unit_f': 1.25e-12}


def rules(binding):
    """The binding's fabrication section, or None (no verified grid: nothing is changed)."""
    return (binding or {}).get('fabrication') if isinstance(binding, dict) else None


def refresh_binding(binding):
    """Bindings are used as stored, except a model name that is only the netlister's placeholder ``subcircuit``."""
    from .pdkparams import heal_models
    return heal_models(binding) if isinstance(binding, dict) else binding


def effective_kinds(project, binding):
    """capacitor_kinds(project) as built on this binding: a PDK without a MOM device whose binding declares
    fabrication.mom_fallback = 'mim' (a PDK with one MIM and no MOM) builds every MOM request with its MIM."""
    kinds = capacitor_kinds(project)
    fab = rules(binding) or {}
    if not fab.get('mom') and fab.get('mom_fallback') == 'mim':
        return {g: ('mim' if k == 'mom' else k) for g, k in kinds.items()}
    return kinds


def options(project):
    """project['fabrication'] = {'snap_grid': bool, 'fixed_caps': 'pdk'|'ideal'}; defaults on."""
    conf = dict(project.get('fabrication') or {})
    fc = conf.get('fixed_caps', 'pdk')
    if fc not in ('pdk', 'ideal'):
        raise ValueError("fabrication.fixed_caps must be 'pdk' or 'ideal'")
    return {'snap_grid': bool(conf.get('snap_grid', True)), 'fixed_caps': fc}


def capacitor_kinds(project):
    """{'array', 'fixed', 'decap'} -> 'mom' | 'mim' from project['capacitor'] (a string for every group or a dict
    {group: kind}; a missing group or a missing key = LEGACY_CAPACITOR). generator.resolve_project writes the legacy
    value for a project without the key, catalog.default_project writes DEFAULT_CAPACITOR."""
    raw = project.get('capacitor', LEGACY_CAPACITOR) if isinstance(project, dict) else LEGACY_CAPACITOR
    if raw in (None, ''):
        raw = LEGACY_CAPACITOR
    if isinstance(raw, str):
        out = {g: raw for g in CAP_GROUPS}
    elif isinstance(raw, dict):
        unknown = set(raw) - set(CAP_GROUPS)
        if unknown:
            raise ValueError('capacitor names unknown groups %s; groups: %s' % (sorted(unknown), ' | '.join(CAP_GROUPS)))
        out = {g: raw.get(g, LEGACY_CAPACITOR) for g in CAP_GROUPS}
    else:
        raise ValueError('capacitor must be mom | mim or {array|fixed|decap: mom|mim}')
    for g, k in out.items():
        if k not in CAP_KINDS:
            raise ValueError('capacitor of %s must be one of %s, got %r' % (g, ' | '.join(CAP_KINDS), k))
    return out


# ---------------------------------------------------------------- grid

def _even(v):
    """Nearest even integer (MOM finger counts nv / nh: the PDK model and pcell take even values only)."""
    return int(2 * math.floor(v / 2.0 + 0.5 + 1e-9))


def snap_value(value, rule):
    """Round value to rule['grid'] (or to an integer), then clamp into rule['range']."""
    v = float(value)
    if rule.get('integer') == 'even':
        v = _even(v)          # int: CDF strings '8', not '8.0'
    elif rule.get('integer'):
        v = float(math.floor(v + 1e-9) if rule['integer'] == 'floor' else round(v))
    elif rule.get('grid'):
        g = float(rule['grid'])
        # exact decimal on the grid: 2.12e-06, not 2.1200000000000002e-06
        n = math.floor(v / g + 0.5 + 1e-9)
        digits = max(0, -int(math.floor(math.log10(g)))) + 3
        v = round(n * g, digits)
    lo, hi = (rule.get('range') or [None, None])
    if lo is not None and v < lo:
        v = type(v)(lo)
    if hi is not None and v > hi:
        v = type(v)(hi)
    return v


def snap_graph(graph, binding, receipt):
    fab = rules(binding)
    grid = (fab or {}).get('grid') or {}
    changes = []
    for sub in graph.get('subcircuits', []) + [graph]:
        for inst in sub['instances']:
            key = inst.get('binding_role') or inst['role']
            if inst.get('ideal') or key not in grid:
                continue
            rr = grid[key]
            p = inst['parameters']
            for key, rule in rr.items():
                if key.startswith('_') or key not in p or not isinstance(p[key], (int, float)):
                    continue
                # grid only: a value outside the declared range stays outside and validate_graph / the autosize
                # legality screen reject it (clamping would silently turn an illegal candidate into another design)
                new = snap_value(p[key], {k: v for k, v in rule.items() if k != 'range'})
                if new != p[key]:
                    changes.append({'path': sub['name'] + '/' + inst['name'], 'param': key, 'before': p[key], 'after': new})
                    p[key] = new
            order = rr.get('_order')          # e.g. MIM: lt >= wt (PDK CDF and model)
            if order == 'l>=w' and 'l' in p and 'w' in p and p['l'] < p['w']:
                changes.append({'path': sub['name'] + '/' + inst['name'], 'param': 'l<->w', 'before': [p['l'], p['w']], 'after': [p['w'], p['l']]})
                p['l'], p['w'] = p['w'], p['l']
    mom_role = ((fab or {}).get('mom') or {}).get('role')
    if mom_role and not uses_mom(graph):
        # a MIM-only design records the grid it was snapped with before MOM existed (graph_hash unchanged)
        grid = {k: v for k, v in grid.items() if k != mom_role}
    if TAIL_ROLE in grid and not graph.get('tail_r'):
        # the same for the tail-resistor role (tailres.py): recorded only with a tail array
        grid = {k: v for k, v in grid.items() if k != TAIL_ROLE}
    receipt['grid'] = {'status': 'applied', 'source': (fab or {}).get('source'), 'rules': grid, 'changes': changes,
                       'changed': len(changes)}


# ---------------------------------------------------------------- MIM geometry

def mim_c(l, w, coef):
    """Capacitance (F) of one MIM from the PDK model formula (27 C temperature terms omitted, < 1e-4)."""
    a, b, c, d = coef['a'], coef['b'], coef['c'], coef['d']
    return (((w + a) * (l + a) * 1e12 * b) + 2 * ((w + a) + (l + a)) * 1e6 * c + d) * 1e-15


def mim_for(c_target, mim, prefer=None):
    """Geometry {l, w, mimflag, m, c_eff} of one MIM (or m equal parallel MIMs) for c_target.
    w is the largest grid value <= the square side, l (>= w) is solved and rounded to the grid."""
    lo, hi = mim['range']
    grid = mim['grid']
    flag = mim.get('unified_mimflag', prefer)
    flags = [str(flag)] if flag is not None else list(mim['mimflag_preference'])
    for flag in flags:
        coef = mim['models'][flag]
        cmin, cmax = mim_c(lo, lo, coef), mim_c(hi, hi, coef)
        if c_target < cmin * (1 - 1e-9):
            continue
        m = max(1, int(math.ceil(c_target / (cmax * 0.98))))
        cu = c_target / m

        def side(target):
            x0, x1 = lo, hi
            for _ in range(80):
                xm = (x0 + x1) / 2
                (x0, x1) = (xm, x1) if mim_c(xm, xm, coef) < target else (x0, xm)
            return (x0 + x1) / 2
        w = snap_value(math.floor(side(cu) / grid + 1e-9) * grid, {'grid': grid, 'range': [lo, hi]})
        # solve l for the snapped w, l >= w
        x0, x1 = w, hi
        for _ in range(80):
            xm = (x0 + x1) / 2
            (x0, x1) = (xm, x1) if mim_c(xm, w, coef) < cu else (x0, xm)
        l = snap_value((x0 + x1) / 2, {'grid': grid, 'range': [w, hi]})
        return {'l': l, 'w': w, 'mimflag': float(flag), 'm': float(m), 'c_eff': m * mim_c(l, w, coef)}
    return None


def unify_mim_devices(graph, mim, subcircuits=None):
    """Resize existing MIMs at the common density while preserving their CDF capacitance."""
    flag = mim.get('unified_mimflag')
    if flag is None:
        return
    for sub in subcircuits if subcircuits is not None else [graph, *graph.get('subcircuits', ())]:
        for inst in sub['instances']:
            p = inst['parameters']
            if inst['role'] != 'cap' or inst.get('ideal') or 'mimflag' not in p:
                continue
            old = int(p['mimflag'])
            if old == flag:
                continue
            count = p.get('m', 1)
            target = mim_c(p['l'], p['w'], mim['models'][str(old)])
            geo = None
            if subcircuits is not None:
                # Keep the column pitch of a bank unit. The bit sizing that
                # follows grows the strip along this same length direction.
                lo, hi = mim['range']
                grid = {'grid': mim['grid']}
                w = snap_value(p['w'], grid)
                coef = mim['models'][str(flag)]
                if lo <= w < hi and mim_c(w, w, coef) <= target <= mim_c(hi, w, coef):
                    cap_at_w = mim_c(w, w, coef)
                    slope = (mim_c(hi, w, coef) - cap_at_w) / (hi - w)
                    l = snap_value(w + (target - cap_at_w) / slope, dict(grid, range=[w, hi]))
                    geo = {'l': l, 'w': w, 'm': 1, 'mimflag': flag}
            if geo is None:
                geo = mim_for(target, mim)
            if geo is None:
                raise ValueError('%s/%s: %.6g F per MIM cannot be realized at mimflag %s' %
                                 (sub['name'], inst['name'], target, flag))
            p.update(l=geo['l'], w=geo['w'], m=count * geo['m'], mimflag=geo['mimflag'])


# ---------------------------------------------------------------- MOM geometry (finger MOM)
# Generic textbook estimate of an interdigitated finger capacitor, used only to size the geometry (the netlist and the
# native schematic use the PDK device and its own model). Odd layers of the stack carry vertical fingers, even layers
# horizontal ones; each adjacent finger pair contributes a parallel-plate sidewall term plus a fringe term per unit
# length. The constants are illustrative, not data of any process: re-size with your PDK model before adoption.
MOM_EPS_R = 3.9               # inter-metal dielectric (generic oxide)
MOM_T_METAL_M = 0.25e-6       # finger metal thickness (illustrative)
MOM_FRINGE_F_PER_M = 2.0e-11  # fringe capacitance per unit finger length per gap (illustrative)
MOM_SHIELD_H_M = 1.0e-6       # plate-to-shield distance (illustrative)
MOM_BODY_MARGIN_UM = 0.5      # bars / enclosure around the finger field (illustrative)
_EPS0 = 8.854187817e-12


def _site_model(fn):
    """A site may replace the finger-MOM model with its own module (site key ``mom_model``: a Python file, repository
    or overlay relative, defining any of mom_c / mom_c_shield / mom_body_um with the same signatures)."""
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        impl = _site_mom_model().get(fn.__name__)
        return (impl or fn)(*args, **kwargs)
    return wrapper


_SITE_MOM = {}


def _site_mom_model():
    from .site import load, resolve
    ref = load().get('mom_model')
    if not ref:
        return {}
    if ref not in _SITE_MOM:
        import importlib.util
        path = resolve(ref)
        path = path if path.is_absolute() else ROOT / path
        spec = importlib.util.spec_from_file_location('vco_site_mom_model', str(path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SITE_MOM[ref] = {k: getattr(mod, k) for k in ('mom_c', 'mom_c_shield', 'mom_body_um') if hasattr(mod, k)}
    return _SITE_MOM[ref]


def _mom_layers(stm, spm):
    """(layers, odd layers, even layers) of a MOM from start metal stm to stop metal spm."""
    layno = max(1, int(spm) - int(stm) + 1)
    return layno, (layno + 1) // 2, layno // 2


@_site_model
def mom_c(nv, nh, w, s, stm, spm):
    """PLUS-MINUS capacitance (F) of one finger MOM (generic estimate, see the constants above). nv, nh fingers; w, s in
    m; stm/spm metal index."""
    _, odd, even = _mom_layers(stm, spm)
    per_m = _EPS0 * MOM_EPS_R * MOM_T_METAL_M / s + MOM_FRINGE_F_PER_M
    edges = odd * (nv - 1) * (nh * (w + s) - s) + even * (nh - 1) * (nv * (w + s) - s)
    return per_m * edges


@_site_model
def mom_c_shield(nv, nh, w, s, stm, spm):
    """Capacitance (F) of one plate to the shield (BULK): half the finger field over the shield (generic estimate)."""
    bw, bh = mom_body_um(nv, nh, w, s)
    return _EPS0 * MOM_EPS_R * (bw * bh * 1e-12) / 2.0 / MOM_SHIELD_H_M


@_site_model
def mom_body_um(nv, nh, w, s):
    """Body (PLUS/MINUS bars and fingers) of the device in um: the finger field plus MOM_BODY_MARGIN_UM."""
    w, s = w * 1e6, s * 1e6
    return round(nv * (w + s) - s + MOM_BODY_MARGIN_UM, 6), round(nh * (w + s) - s + MOM_BODY_MARGIN_UM, 6)


def _mom_cap(geo, mom, rail=False):
    c = mom_c(geo['nv'], geo['nh'], geo['w'], geo['s'], geo['stm'], geo['spm'])
    if rail:        # MINUS and BULK on the same rail: the PLUS plate-to-shield term is in parallel
        c += mom_c_shield(geo['nv'], geo['nh'], geo['w'], geo['s'], geo['stm'], geo['spm'])
    return c


def mom_for(c_target, mom, nv=None, nh=None, rail=False):
    """Geometry {nv, nh, w, s, stm, spm, m, c_eff} of one finger MOM (or m equal parallel ones) for c_target.
    w, s, stm, spm from the binding (densest: minimum width/space, every allowed layer); even nv/nh in their range.
    nv given: nh solved (bank bits: the unit's width kept, the length grown); nh given: nv solved; neither: the
    squarest body (aspect 1/4..4) whose error is within max(the smallest error, 0.2 %). C is linear in nv at fixed
    nh (and in nh at fixed nv), so the solution is exact before the even rounding. rail: MINUS and BULK on one
    node, the PLUS plate-to-shield capacitance counts. None when c_target is below the smallest device."""
    base = {'w': float(mom['w']), 's': float(mom['s']), 'stm': int(mom['stm']), 'spm': int(mom['spm'])}
    lo, hi = int(mom['n_range'][0]), int(mom['n_range'][1])
    cap = lambda a, b: _mom_cap(dict(base, nv=a, nh=b), mom, rail)
    if c_target < cap(nv or lo, nh or lo) * (1 - 1e-9):
        return None
    cmax = cap(nv or hi, nh or hi)
    m = max(1, int(math.ceil(c_target / (cmax * 0.98)))) if c_target > cmax else 1
    cu = c_target / m

    def solve(fixed_nv, fixed_nh):
        # one free finger count; linear in it
        if fixed_nv is not None:
            f = lambda x: cap(fixed_nv, x)
        else:
            f = lambda x: cap(x, fixed_nh)
        c0, c1 = f(lo), f(lo + 2)
        x = lo + 2 * (cu - c0) / (c1 - c0)
        best = None
        for k in (_even(x) - 2, _even(x), _even(x) + 2):
            k = min(hi, max(lo, k))
            e = abs(f(k) / cu - 1)
            if best is None or e < best[1] - 1e-12:
                best = (k, e)
        return best
    if nv is not None or nh is not None:
        k, _ = solve(nv, nh)
        geo = dict(base, nv=int(nv if nv is not None else k), nh=int(nh if nh is not None else k))
    else:
        cands = []
        for b in range(lo, hi + 1, 2):
            k, e = solve(None, b)
            bw, bh = mom_body_um(k, b, base['w'], base['s'])
            ratio = bw / bh
            if 0.25 <= ratio <= 4.0:
                cands.append((e, abs(math.log(ratio)), k, b))
        if not cands:
            k, e = solve(None, lo)
            cands = [(e, 0, k, lo)]
        # the squarest body among those within max(best error, 0.2 %) of the target
        tol = max(min(x[0] for x in cands), 0.002) + 1e-12
        _, _, k, b = min((x for x in cands if x[0] <= tol), key=lambda x: (x[1], x[0]))
        geo = dict(base, nv=int(k), nh=int(b))
    geo['m'] = float(m)
    geo['c_eff'] = m * cap(geo['nv'], geo['nh'])
    return geo


def _mom_inst(name, nodes, geo, mom):
    return {'name': name, 'role': 'cap', 'binding_role': mom['role'], 'source_model': mom['model'], 'nodes': nodes,
            'parameters': {'nv': int(geo['nv']), 'nh': int(geo['nh']), 'w': geo['w'], 's': geo['s'], 'stm': int(geo['stm']),
                           'spm': int(geo['spm']), 'm': float(geo['m']), 'mismatchflag': 0.0}}


def uses_mom(graph):
    return any(is_mom(i) for s in graph.get('subcircuits', []) + [graph] for i in s['instances'])


TAIL_ROLE = 'res_tail'


def identity_view(binding, graph):
    """The binding as it enters graph['binding_identity']: without the MOM role and rules when the design has no MOM
    device, so a MIM (legacy) design keeps the graph_hash it had before the binding learned MOM; without the native
    capacitor description unless the design records its native MOM array (capacitor.array = mom)."""
    if isinstance(binding, dict) and binding.get('native_capacitor') and not (
            ((graph.get('fabrication') or {}).get('bank_caps') or {}).get('status') == 'native'):
        binding = {k: v for k, v in binding.items() if k != 'native_capacitor'}
    if isinstance(binding, dict) and TAIL_ROLE in binding.get('roles', {}) and not graph.get('tail_r'):
        # the tail-resistor role (tailres.py) enters the identity only with a tail array: every design
        # without one keeps its graph_hash
        binding = copy.deepcopy(binding)
        binding['roles'].pop(TAIL_ROLE, None)
        (binding.get('fabrication') or {}).get('grid', {}).pop(TAIL_ROLE, None)
    fab = rules(binding)
    mom = (fab or {}).get('mom')
    if not mom or uses_mom(graph):
        return binding
    out = copy.deepcopy(binding)
    out['roles'].pop(mom['role'], None)
    out['fabrication'].pop('mom', None)
    out['fabrication'].get('grid', {}).pop(mom['role'], None)
    return out


def is_mom(inst):
    return inst.get('role') == 'cap' and 'nv' in (inst.get('parameters') or {}) and 'nh' in inst['parameters']


def mom_value(inst, rail=None):
    """Modelled capacitance (F) of a MOM instance (m included); rail None: PLUS-MINUS only."""
    p = inst['parameters']
    c = mom_c(p['nv'], p['nh'], p['w'], p['s'], p['stm'], p['spm'])
    return c * float(p.get('m', 1))


def mim_equivalent(inst, mim):
    """Capacitance (F) of a PDK MIM instance from the model formula (bank conversion to MOM)."""
    p = inst['parameters']
    coef = mim['models'].get(str(int(p.get('mimflag', 3))))
    if coef is None:
        raise ValueError('%s: mimflag %s has no model coefficients in the binding' % (inst['name'], p.get('mimflag')))
    return mim_c(p['l'], p['w'], coef) * float(p.get('m', 1))


# ---------------------------------------------------------------- native MOM array (binding native_capacitor)

def native_capacitor(binding):
    """binding['native_capacitor'] (a PDK whose only capacitor is a MOM): {'array': 'mom', 'mom': {...}} or
    None. Its bank capacitor role is already that MOM (finger length l -> lr, fingers nf -> nr), so capacitor.array =
    mom changes no device; the receipt records it (docs/SCHEMATIC.md "Capacitor kind")."""
    return (binding or {}).get('native_capacitor') if isinstance(binding, dict) else None


def native_mom_c(l, nf, mom, corner='tt'):
    """PLUS-MINUS capacitance (F) of one native finger MOM: C = c0 x lr x nr, c0 (F/m per finger, per corner) from the
    binding (native_capacitor.mom.c0_f_per_m). Temperature and voltage terms are left out."""
    return float(mom['c0_f_per_m'][corner]) * float(l) * float(nf)


def native_bank_caps(graph, nat):
    """Receipt of the native MOM array: every PDK capacitor of the graph (on such a PDK every non-ideal capacitor is a bank
    capacitor; fixed capacitors stay ideal) with its geometry and modelled C, and per capacitor its series stack
    (`X`, `X_S2`, ... below the length floor) combined."""
    import re
    mom = nat['mom']
    caps, stacks = [], {}
    for sub in graph.get('subcircuits', []) + [graph]:
        for inst in sub['instances']:
            p = inst.get('parameters') or {}
            if inst.get('role') != 'cap' or inst.get('ideal') or (inst.get('binding_role') or 'cap') != mom['role'] or 'l' not in p:
                continue
            nf = float(p.get('nf', mom['nr_min']))
            c = native_mom_c(p['l'], nf, mom) * float(p.get('m', 1))
            caps.append({'path': sub['name'] + '/' + inst['name'], 'lr': p['l'], 'nr': nf, 'm': float(p.get('m', 1)), 'c_f': c})
            stage = re.sub(r'_P\d+$', '', inst['name'])
            key = sub['name'] + '/' + re.sub(r'_S\d+$', '', stage)
            stages = stacks.setdefault(key, {})
            stages[stage] = stages.get(stage, 0.0) + c
    series = {k: {'n': len(v), 'c_f': 1.0 / sum(1.0 / x for x in v.values())} for k, v in stacks.items()}
    return {'status': 'native', 'model': mom['model'], 'caps': caps, 'series': series}


UNIT_TOL_DEFAULT = 0.01         # capacitor_unit: largest |C_unit / C_target - 1| accepted (1 %)


def capacitor_unit(project):
    """project['capacitor_unit'] (docs/SCHEMATIC.md "Capacitor unit"): None (key absent: the bank_unit_nh rule) or
    {'nh': even int} | {'aspect': float}, optional 'tol' (default UNIT_TOL_DEFAULT). Raises ValueError on a bad shape.
    Layout-support keys (docs/SCHEMATIC.md "Layout-support project keys"; absent = unchanged design):
    'scale_axis' (nv | nh: the axis a scaled bit grows along, default nh), 'main_only' (bool: the unit applies to
    the main bank only) and 'aux_nh' (positive even int: the auxiliary bank's LSB finger count)."""
    raw = project.get('capacitor_unit') if isinstance(project, dict) else None
    if raw in (None, {}, ''):
        return None
    if not isinstance(raw, dict):
        raise ValueError('capacitor_unit must be {"nh": N} or {"aspect": a} (optional "tol"), got %r' % (raw,))
    unknown = set(raw) - {'nh', 'aspect', 'tol', 'scale_axis', 'main_only', 'aux_nh'}
    if unknown:
        raise ValueError('capacitor_unit: unknown keys %s (use nh | aspect, tol; optional scale_axis, main_only, '
                         'aux_nh)' % sorted(unknown))
    if ('nh' in raw) == ('aspect' in raw):
        raise ValueError('capacitor_unit: give exactly one of nh (LSB finger count along y) or aspect (body H / W)')
    out = {'tol': float(raw.get('tol', UNIT_TOL_DEFAULT))}
    if 'aux_nh' in raw:
        if raw.get('main_only'):
            raise ValueError('capacitor_unit.aux_nh conflicts with main_only')
        v = raw['aux_nh']
        if isinstance(v, bool) or not isinstance(v, (int, float)) or float(v) != int(v) or v <= 0 or int(v) % 2:
            raise ValueError('capacitor_unit.aux_nh must be a positive even integer, got %r' % (v,))
        out['aux_nh'] = int(v)
    if 'main_only' in raw:
        if not isinstance(raw['main_only'], bool):
            raise ValueError('capacitor_unit.main_only must be boolean, got %r' % (raw['main_only'],))
        out['main_only'] = raw['main_only']
    if 'scale_axis' in raw:
        if raw['scale_axis'] not in ('nv', 'nh'):
            raise ValueError('capacitor_unit.scale_axis must be nv or nh, got %r' % (raw['scale_axis'],))
        out['scale_axis'] = raw['scale_axis']
    if not 0 < out['tol'] <= 0.2:
        raise ValueError('capacitor_unit.tol must be in (0, 0.2], got %r' % raw.get('tol'))
    if 'nh' in raw:
        v = raw['nh']
        if isinstance(v, bool) or not isinstance(v, (int, float)) or float(v) != int(v):
            raise ValueError('capacitor_unit.nh must be an even integer, got %r' % (v,))
        out['nh'] = int(v)
    else:
        a = raw['aspect']
        if isinstance(a, bool) or not isinstance(a, (int, float)) or not a > 0:
            raise ValueError('capacitor_unit.aspect must be a positive number (body H / W), got %r' % (a,))
        out['aspect'] = float(a)
    return out


def mom_unit(per, mom, unit):
    """LSB / unit MOM of capacitance ``per`` (F) for a capacitor_unit request: nh fixed (or the even nh whose body
    H / W is closest to ``aspect``), nv solved (nv x nh ~ constant for one C). Returns (geo, record); raises ValueError
    when the error exceeds unit['tol'] or nh is out of the PDK range, naming the nearest feasible values."""
    lo, hi = int(mom['n_range'][0]), int(mom['n_range'][1])
    tol = unit['tol']
    w, s = float(mom['w']), float(mom['s'])

    def at(nh):
        g = mom_for(per, mom, nh=nh)
        if g is None or g['m'] != 1.0:
            return None, None
        return g, g['c_eff'] / per - 1
    feas = []
    for nh in range(lo + (lo % 2), hi + 1, 2):
        g, e = at(nh)
        if g is not None and abs(e) <= tol + 1e-12 and lo <= g['nv'] <= hi:
            feas.append(nh)
    req = {k: v for k, v in unit.items()}
    if 'aspect' in unit:
        if not feas:
            raise ValueError('capacitor_unit: no MOM of %.4g fF within %.2g %% for any nh in %d..%d' % (per * 1e15, 100 * tol, lo, hi))

        def asp(nh):
            g, _ = at(nh)
            bw, bh = mom_body_um(g['nv'], nh, w, s)
            return abs(math.log(bh / bw / unit['aspect']))
        nh = min(feas, key=lambda x: (asp(x), x))
    else:
        nh = unit['nh']
        if nh % 2 or not lo <= nh <= hi:
            raise ValueError('capacitor_unit.nh = %d: the PDK takes even finger counts %d..%d (nearest: %d)' % (
                nh, lo, hi, min(hi, max(lo, _even(nh)))))
        g, e = at(nh)
        if g is None:       # below the narrowest device of this nh: that one, when it is within the tolerance
            low = {'w': w, 's': s, 'stm': int(mom['stm']), 'spm': int(mom['spm']), 'nv': lo, 'nh': nh, 'm': 1.0}
            low['c_eff'] = _mom_cap(low, mom)
            if 0 <= low['c_eff'] / per - 1 <= tol:
                g, e = low, low['c_eff'] / per - 1
        if nh not in feas and (g is None or abs(e) > tol + 1e-12):
            below = [x for x in feas if x < nh]
            above = [x for x in feas if x > nh]
            near = ([below[-1]] if below else []) + ([above[0]] if above else [])
            why = ('no single device' if g is None else 'C error %+.2f %% (nv %d x nh %d = %.3f fF for %.3f fF)' % (
                100 * e, g['nv'], nh, g['c_eff'] * 1e15, per * 1e15))
            raise ValueError('capacitor_unit.nh = %d: %s exceeds the tolerance %.2g %%; nearest feasible nh: %s' % (
                nh, why, 100 * tol, ', '.join(str(x) for x in near) or 'none'))
    if 'aspect' in unit:
        g, e = at(nh)
    bw, bh = mom_body_um(g['nv'], nh, w, s)
    rec = {'requested': req, 'nv': int(g['nv']), 'nh': int(nh), 'c_target_f': per, 'c_eff_f': g['c_eff'],
           'error_rel': e, 'tol': tol, 'body_um': [bw, bh], 'aspect': round(bh / bw, 4),
           'feasible_nh': [feas[0], feas[-1]] if feas else None}
    return g, rec


MOM_SERIES_MAX = 8     # longest series MOM stack for a bank capacitor below the smallest MOM


def _bank_unit(per, mom):
    """Bank unit MOM of capacitance per: finger length near bank_unit_nh (+-25 %), nv solved, the smallest error;
    None below the smallest such MOM."""
    u = int(mom['bank_unit_nh'])
    tries = [mom_for(per, mom, nh=x) for x in range(_even(0.75 * u), _even(1.25 * u) + 1, 2)]
    tries = [t for t in tries if t]
    return min(tries, key=lambda t: (abs(t['c_eff'] / per - 1), abs(t['nh'] - u))) if tries else None


def _mom_series(sub, inst, n, geo, mom):
    """Replace the bank capacitor inst of sub by n equal MOMs geo in series (instances X, X_M2 ... X_Mn, internal
    nodes X_M_S1 ... X_M_S<n-1>: the bank series-mid net form of names_table, BULK on the original b node)."""
    p, last, b = inst['nodes']['p'], inst['nodes']['n'], inst['nodes'].get('b')
    made, prev = [], p
    for j in range(1, n + 1):
        nxt = last if j == n else '%s_M_S%d' % (inst['name'], j)
        nodes = {'p': prev, 'n': nxt}
        if b is not None:
            nodes['b'] = b
        x = _mom_inst(inst['name'] if j == 1 else '%s_M%d' % (inst['name'], j), nodes, geo, mom)
        pos = inst.get('position') or [0, 0]
        x['position'] = pos if j == 1 else [pos[0], pos[1] + 2 * j]
        if j > 1 or inst.get('generated'):
            x['generated'] = True
        if j == 1 and 'orientation' in inst:
            x['orientation'] = inst['orientation']
        made.append(x)
        prev = nxt
    i = sub['instances'].index(inst)
    sub['instances'][i:i + 1] = made


def require_mom_rules(fab):
    if not fab.get('mom'):
        raise ValueError('capacitor.array = mom requires a fabrication.mom section in the PDK binding')


def mom_banks(graph, subcircuits, binding, styles, receipt, unit=None, explicit_caps=(), aux_unit=None):
    """Bank capacitors (PDK MIM in the bank unit / per-bit cells) -> finger MOMs of the same modelled capacitance.
    The LSB / unit geometry: nh within +-25 % of mom['bank_unit_nh'] (finger length), nv solved, smallest error; replicate / replicate_mcap keep the
    unit at m = 2^k (exact ratio); scaled bits keep the LSB's nv (the bit's width) and grow nh to 2^k x the LSB
    capacitance (even rounding: the nearest even finger count), m equal copies only beyond nh_max. Subcircuits:
    {name: style} of the bank cells (generator._scaled_banks record). ``unit`` (capacitor_unit(project)): the LSB
    geometry from the project's nh / aspect instead of bank_unit_nh (mom_unit; both styles follow it). A replicate /
    replicate_mcap capacitor below the smallest such MOM becomes n = 2..MOM_SERIES_MAX equal MOMs of n x C in series
    (_mom_series; receipt `series`). Layout-support options (all absent by default, then nothing changes):
    unit['main_only'] keeps the auxiliary banks on the bank_unit_nh rule, unit['aux_nh'] gives the auxiliary bank its
    own LSB finger count, ``aux_unit`` (capacitor_unit({'capacitor_unit': project['aux_capacitor_unit']})) its own
    full unit, unit['scale_axis'] = nv grows scaled bits along nv at the LSB's nh."""
    fab = rules(binding)
    require_mom_rules(fab or {})
    mom, mim = fab['mom'], fab['fixed_cap']
    out, units = [], []
    by = {s['name']: s for s in graph.get('subcircuits', [])}
    if aux_unit and ((unit or {}).get('main_only') or 'aux_nh' in (unit or {})
                     or 'main_only' in aux_unit or 'aux_nh' in aux_unit):
        raise ValueError('aux_capacitor_unit conflicts with capacitor_unit.main_only / aux_nh')
    requested_unit = unit
    for reg, cells in subcircuits.items():
        unit = None if (requested_unit or {}).get('main_only') and reg != 'main' else requested_unit
        if reg == 'aux' and aux_unit:
            unit = aux_unit
        elif reg == 'aux' and unit and 'aux_nh' in unit:
            unit = dict(nh=unit['aux_nh'], tol=unit['tol'])
        style = cells['style']
        grow_strip = style == 'scaled' and reg not in explicit_caps
        names = cells['cells']
        unit_geo = {}
        for k, cname in enumerate(names):
            sub = by[cname]
            for inst in list(sub['instances']):
                if inst['role'] != 'cap' or inst.get('ideal') or 'mimflag' not in inst['parameters']:
                    continue
                key = inst['name']
                c_mim = mim_equivalent(inst, mim)
                m0 = float(inst['parameters'].get('m', 1))
                if unit_geo.get(key) is None or not grow_strip:
                    per = mim_c(inst['parameters']['l'], inst['parameters']['w'], mim['models'][str(int(inst['parameters'].get('mimflag', 3)))])
                    if key not in unit_geo and unit is not None:
                        # project capacitor_unit: the LSB finger count (or aspect) of the user, nv solved
                        unit_geo[key], urec = mom_unit(per, mom, unit)
                        units.append(dict(urec, path=cname + '/' + key, register=reg, style=style))
                    if key not in unit_geo:
                        unit_geo[key] = _bank_unit(per, mom)
                    if unit_geo[key] is None and not grow_strip and unit is None:
                        # below the smallest MOM (the MIM itself may be the element of a series stack): n equal MOMs
                        # of n x the capacitance in series, as the generator stacks MIMs below their domain
                        # (generator._series_count); only where the single MOM does not exist, so a design that had a
                        # single MOM keeps its graph
                        stack = next(((n, g) for n in range(2, MOM_SERIES_MAX + 1) for g in [_bank_unit(n * per, mom)] if g), None)
                        if stack:
                            _mom_series(sub, inst, stack[0], dict(stack[1], m=m0), mom)
                            c_eff = m0 * mom_c(stack[1]['nv'], stack[1]['nh'], stack[1]['w'], stack[1]['s'], stack[1]['stm'], stack[1]['spm']) / stack[0]
                            out.append({'path': cname + '/' + key, 'register': reg, 'style': style, 'bit': k, 'mim_c_f': c_mim,
                                        'nv': stack[1]['nv'], 'nh': stack[1]['nh'], 'm': m0, 'series': stack[0],
                                        'c_eff_f': c_eff, 'error_rel': c_eff / c_mim - 1})
                            del unit_geo[key]
                            continue
                    if unit_geo[key] is None:
                        raise ValueError('%s/%s: %.4g F is below the smallest MOM' % (cname, key, per))
                    unit_geo[key]['c_mim'] = per
                    geo = dict(unit_geo[key], m=m0)     # replicate_mcap: the LSB device at m = 2^k
                else:
                    # the ratio to the LSB is what the bank needs: target 2^k x the LSB's MOM, not its MIM value
                    g0 = unit_geo[key]
                    fixed = 'nh' if (unit or {}).get('scale_axis') == 'nv' else 'nv'
                    geo = mom_for(c_mim * g0['c_eff'] / g0['c_mim'], mom, **{fixed: g0[fixed]})
                    if geo is None:
                        raise ValueError('%s/%s: no MOM for %.4g F' % (cname, key, c_mim))
                if geo is None:
                    raise ValueError('%s/%s: %.4g F is below the smallest MOM' % (cname, key, c_mim))
                c_eff = geo['m'] * mom_c(geo['nv'], geo['nh'], geo['w'], geo['s'], geo['stm'], geo['spm'])
                new = _mom_inst(key, dict(inst['nodes']), geo, mom)
                for f in ('position', 'orientation', 'generated'):
                    if f in inst:
                        new[f] = inst[f]
                sub['instances'][sub['instances'].index(inst)] = new
                out.append({'path': cname + '/' + key, 'register': reg, 'style': style, 'bit': k, 'mim_c_f': c_mim,
                            'nv': new['parameters']['nv'], 'nh': new['parameters']['nh'], 'm': new['parameters']['m'],
                            'c_eff_f': c_eff, 'error_rel': c_eff / c_mim - 1})
    receipt['bank_caps'] = {'status': 'applied', 'model': mom['model'], 'caps': out}
    if requested_unit is not None or aux_unit is not None:
        # recorded only with the project option: a design without it keeps its graph_hash
        receipt['bank_caps']['unit'] = units


def _mim_inst(name, nodes, geo, mim):
    # a 2-terminal MIM without density flag (fixed_cap terminals [p, n], flag_parameters false)
    # gets no BULK node and no layer / mimflag / mismatchflag parameters
    if mim.get('flag_parameters', True):
        params = {'l': geo['l'], 'w': geo['w'], 'layer': float(mim.get('layer', 7)), 'm': geo['m'],
                  'mimflag': geo['mimflag'], 'mismatchflag': 0.0}
    else:
        params = {'l': geo['l'], 'w': geo['w'], 'm': geo['m']}
    terminals = mim.get('terminals')
    if terminals:
        nodes = {k: v for k, v in nodes.items() if k in terminals}
    return {'name': name, 'role': 'cap', 'source_model': mim['model'], 'nodes': nodes, 'parameters': params}


def _rails(fab):
    return set(fab.get('rails', RAILS_DEFAULT))


def convert_fixed_caps(graph, binding, receipt, kind='mim'):
    """Ideal fixed capacitors -> PDK MIM (fab['fixed_cap']). Policy (docs/SCHEMATIC.md):
    - one terminal on a rail: one MIM (or m parallel), MINUS and BULK on the rail;
    - floating, C/2 >= the smallest MIM (any declared mimflag, preferred flag first): two antiparallel halves `X` and `X_R`
      (bottom plate on each side once: symmetric parasitics), BULK on VSS;
    - floating, C >= smallest MIM: one MIM (bottom-plate parasitic on the n side; stated in the receipt);
    - floating, C below the smallest MIM: two back-to-back MIMs of 2C each, bottom plates on the
      internal node `X_m` (symmetric), BULK on VSS.
    Not converted (ideal kept, listed): caps whose target cannot be built.
    kind 'mom' (fab['mom'], finger MOM): on a rail one MOM (MINUS and BULK on the rail, the PLUS plate-to-shield
    capacitance counted); floating one MOM with BULK on VSS (both plates see the same shield capacitance: symmetric
    without the antiparallel pair)."""
    from .naming import version
    fab = rules(binding)
    mim = fab['fixed_cap']
    mom = mom_default = fab.get('mom') if kind == 'mom' else None
    if kind == 'mom' and not mom_default:
        raise ValueError('capacitor = mom: the binding declares no fabrication.mom section')
    rails = _rails(fab)
    out = []
    for sub in graph.get('subcircuits', []) + [graph]:
        new = []
        for inst in sub['instances']:
            if not (inst['role'] == 'cap' and inst.get('ideal') and 'c' in inst['parameters']):
                new.append(inst)
                continue
            c = float(inst['parameters']['c'])
            p, n = inst['nodes']['p'], inst['nodes']['n']
            rec = {'path': sub['name'] + '/' + inst['name'], 'nodes': [p, n], 'c_target_f': c}
            # an instance may fix its own kind (the Lim tail-array link capacitor: MOM)
            own = inst.get('capacitor_kind')
            if own == 'mom' and not fab.get('mom') and fab.get('mom_fallback') == 'mim':
                own = None
            mom = (fab.get('mom') if own == 'mom' else None) if own else mom_default
            if own == 'mom' and not mom:
                raise ValueError('%s: MOM capacitor needs the binding fabrication.mom section' % rec['path'])
            ports = {x['name'] for x in sub.get('ports', [])}
            vss = 'VSS' if (sub is graph or 'VSS' in ports) else None
            made = []
            if mom is not None:
                if p in rails or n in rails:
                    rail, sig = (n, p) if n in rails else (p, n)
                    geo = mom_for(c, mom, rail=True)
                    if geo:
                        made = [_mom_inst(inst['name'], {'p': sig, 'n': rail, 'b': rail}, geo, mom)]
                        rec.update(scheme='mom_on_rail', devices=[dict(geo, name=inst['name'])])
                elif vss:
                    geo = mom_for(c, mom)
                    if geo:
                        made = [_mom_inst(inst['name'], {'p': p, 'n': n, 'b': vss}, geo, mom)]
                        rec.update(scheme='mom_floating', devices=[dict(geo, name=inst['name'])],
                                   note='shield (BULK) on %s: %.3g fF per plate' % (vss, 1e15 * mom_c_shield(
                                       geo['nv'], geo['nh'], geo['w'], geo['s'], geo['stm'], geo['spm']) * geo['m']))
            elif p in rails or n in rails:
                rail, sig = (n, p) if n in rails else (p, n)
                geo = mim_for(c, mim)
                if geo:
                    made = [_mim_inst(inst['name'], {'p': sig, 'n': rail, 'b': rail}, geo, mim)]
                    rec.update(scheme='single_on_rail', devices=[dict(geo, name=inst['name'])])
            elif vss:
                # the device marks its density option from mimflag, so a lower-density flag is as layout-safe as the default one
                half = mim_for(c / 2, mim)
                whole = mim_for(c, mim)
                if half:
                    made = [_mim_inst(inst['name'], {'p': p, 'n': n, 'b': vss}, half, mim),
                            _mim_inst(inst['name'] + '_R', {'p': n, 'n': p, 'b': vss}, half, mim)]
                    rec.update(scheme='antiparallel_halves', devices=[dict(half, name=x['name']) for x in made])
                elif whole:
                    made = [_mim_inst(inst['name'], {'p': p, 'n': n, 'b': vss}, whole, mim)]
                    rec.update(scheme='single_floating', devices=[dict(whole, name=inst['name'])],
                               note='C/2 below the smallest MIM; bottom plate (substrate parasitic) on %s only' % n)
                else:
                    dbl = mim_for(2 * c, mim)
                    if dbl:
                        mid = inst['name'] + ('_SM' if version(graph) == 'v2' else '_m')
                        if version(graph) == 'v2':
                            rec['series_mid'] = {'net': mid, 'role': 'series_mid', 'of': inst['name']}
                            prefix = '' if sub is graph else sub['name'] + '/'
                            graph['aliases'][prefix + inst['name'] + '_m'] = prefix + mid
                        made = [_mim_inst(inst['name'], {'p': p, 'n': mid, 'b': vss}, dbl, mim),
                                _mim_inst(inst['name'] + '_R', {'p': n, 'n': mid, 'b': vss}, dbl, mim)]
                        rec.update(scheme='back_to_back_series', devices=[dict(dbl, name=x['name']) for x in made],
                                   note='below the smallest MIM: two 2C MIMs in series, bottom plates on %s' % mid)
            if not made:
                rec.update(scheme='kept_ideal', reason='no legal MIM (or no VSS in scope) for this value')
                new.append(inst)
            else:
                eff = 0.0
                if rec['scheme'] == 'back_to_back_series':
                    eff = 1.0 / sum(1.0 / d['c_eff'] for d in rec['devices'])
                else:
                    eff = sum(d['c_eff'] for d in rec['devices'])
                rec['c_eff_f'] = eff
                rec['error_rel'] = eff / c - 1
                for k, x in enumerate(made):
                    x['fixed_cap'] = {'from': inst['name'], 'target_f': c, 'device_c_f': rec['devices'][k]['c_eff'],
                                      'scheme': rec['scheme']}
                    x['position'] = inst.get('position')
                    # not at the plan position: the second half, and both MIMs of a series pair (the plan's
                    # wires end on the original p/n pins, the series pair has an internal node instead)
                    if k or rec['scheme'] == 'back_to_back_series' or inst.get('generated'):
                        x['generated'] = True
                new.extend(made)
            out.append(rec)
        sub['instances'] = new
    src = mom if mom is not None else mim
    receipt['fixed_caps'] = {'status': 'applied', 'model': src['model'], 'source': src.get('source'), 'caps': out}


def fixed_cap_value(inst):
    """Capacitance of a fixed cap instance for analytic models: ideal 'c', else the PDK device's modelled value."""
    p = inst.get('parameters', {})
    if 'c' in p:
        return float(p['c'])
    fc = inst.get('fixed_cap')
    if fc:
        return float(fc['device_c_f'])
    return mom_value(inst) if is_mom(inst) else None


# ---------------------------------------------------------------- decap

def decap_config(project, binding):
    """project.layout.decap {lt_um, wt_um, count, mimflag[, nv, nh]}; defaults DECAP_DEFAULT (binding may override).
    A MOM DECAP (capacitor decap = mom) uses nv/nh when given, else the MOM of the MIM unit's capacitance."""
    fab = rules(binding) or {}
    conf = dict(fab.get('decap_default') or DECAP_DEFAULT)
    user = ((project.get('layout') or {}).get('decap'))
    if user is not None:
        if not isinstance(user, dict):
            raise ValueError('layout.decap must be an object {lt_um, wt_um, count[, mimflag]}')
        unknown = set(user) - {'lt_um', 'wt_um', 'count', 'mimflag', 'nv', 'nh', 'c_unit_f'}
        if unknown:
            raise ValueError('layout.decap: unknown keys ' + str(sorted(unknown)))
        conf.update(user)
    conf['count'] = 0 if module_switch.is_off(project, module_switch.DECAP) else int(conf['count'])
    if conf['count'] < 0:
        raise ValueError('layout.decap.count must be >= 0')
    return conf


def add_decap(graph, binding, conf, receipt, kind='mim'):
    fab = rules(binding)
    mim = fab['fixed_cap']
    if conf['count'] == 0:
        receipt['decap'] = {'status': 'disabled', 'config': conf}
        return
    if any(x['name'] == 'DECAP' for x in graph['instances']) or any(s['name'] == 'DECAP' for s in graph.get('subcircuits', [])):
        raise ValueError('graph already has a DECAP instance/subcircuit')
    if kind == 'mom':
        mom = fab.get('mom')
        if not mom:
            raise ValueError('capacitor decap = mom: the binding declares no fabrication.mom section')
        if conf.get('nv') is not None and conf.get('nh') is not None:
            geo = {'nv': _even(conf['nv']), 'nh': _even(conf['nh']), 'w': float(mom['w']), 's': float(mom['s']),
                   'stm': int(mom['stm']), 'spm': int(mom['spm']), 'm': 1.0}
            lo, hi = mom['n_range']
            if not (lo <= geo['nv'] <= hi and lo <= geo['nh'] <= hi):
                raise ValueError('layout.decap nv/nh must be even within %s' % (mom['n_range'],))
        else:
            gr = {'grid': mim['grid'], 'range': mim['range']}
            flag = str(int(conf.get('mimflag', 3)))
            c_unit = float(conf['c_unit_f']) if conf.get('c_unit_f') else \
                mim_c(snap_value(conf['lt_um'] * 1e-6, gr), snap_value(conf['wt_um'] * 1e-6, gr), mim['models'][flag])
            geo = mom_for(c_unit, mom, rail=True)
            if geo is None or geo['m'] != 1:
                raise ValueError('layout.decap: no single MOM for the %.4g F unit; give nv/nh' % c_unit)
        insts = []
        for k in range(conf['count']):
            x = _mom_inst('C%d' % k, {'p': 'VDD', 'n': 'VSS', 'b': 'VSS'}, geo, mom)
            x['position'] = [4 * k, 0]
            insts.append(x)
        unit = _mom_cap(geo, mom, rail=True)
        graph['subcircuits'].append({'name': 'DECAP', 'ports': [{'name': 'VDD', 'direction': 'inputOutput'}, {'name': 'VSS', 'direction': 'inputOutput'}],
                                     'instances': insts, 'parameters': {}})
        graph['instances'].append({'name': 'DECAP', 'role': 'subckt', 'master': 'DECAP', 'nodes': {'VDD': 'VDD', 'VSS': 'VSS'},
                                   'parameters': {}, 'generated': True})
        receipt['decap'] = {'status': 'applied', 'kind': 'mom', 'config': conf,
                            'unit': {k: geo[k] for k in ('nv', 'nh', 'w', 's', 'stm', 'spm')}, 'unit_c_f': unit,
                            'count': conf['count'], 'total_c_f': unit * conf['count'],
                            'nodes': 'VDD-VSS (MINUS and BULK on VSS); ideal supplies in simulation: no effect on the result'}
        return
    gr = {'grid': mim['grid'], 'range': mim['range']}
    if conf.get('c_unit_f'):
        # a capacitance target: the MIM of that value (common density flag), its sides replace lt / wt
        g0 = mim_for(float(conf['c_unit_f']), mim)
        if g0 is None:
            raise ValueError('layout.decap.c_unit_f %.4g F has no single legal MIM' % float(conf['c_unit_f']))
        conf = dict(conf, lt_um=g0['l'] * 1e6, wt_um=g0['w'] * 1e6, mimflag=g0['mimflag'])
    lt, wt = snap_value(conf['lt_um'] * 1e-6, gr), snap_value(conf['wt_um'] * 1e-6, gr)
    if lt < wt:
        lt, wt = wt, lt
    flag = str(int(conf.get('mimflag', 3)))
    if flag not in mim['models']:
        raise ValueError('layout.decap.mimflag %s not in the binding MIM models %s' % (flag, sorted(mim['models'])))
    geo = {'l': lt, 'w': wt, 'mimflag': float(flag), 'm': 1.0}
    unit = mim_c(lt, wt, mim['models'][flag])
    if mim.get('unified_mimflag') is not None and int(flag) != mim['unified_mimflag']:
        geo = mim_for(unit, mim)
        if geo is None:
            raise ValueError('layout.decap: %.6g F has no legal common-density MIM' % unit)
        unit = geo['c_eff']
    insts = []
    for k in range(conf['count']):
        x = _mim_inst('C%d' % k, {'p': 'VDD', 'n': 'VSS', 'b': 'VSS'}, geo, mim)
        x['position'] = [4 * k, 0]
        insts.append(x)
    graph['subcircuits'].append({'name': 'DECAP', 'ports': [{'name': 'VDD', 'direction': 'inputOutput'}, {'name': 'VSS', 'direction': 'inputOutput'}],
                                 'instances': insts, 'parameters': {}})
    graph['instances'].append({'name': 'DECAP', 'role': 'subckt', 'master': 'DECAP', 'nodes': {'VDD': 'VDD', 'VSS': 'VSS'},
                               'parameters': {}, 'generated': True})
    receipt['decap'] = {'status': 'applied', 'config': conf, 'unit': {'lt': lt, 'wt': wt, 'mimflag': float(flag), 'c_f': unit},
                        'count': conf['count'], 'total_c_f': unit * conf['count'],
                        'nodes': 'VDD-VSS (MINUS and BULK on VSS); ideal supplies in simulation: no effect on the result'}


GM_SRC_DECAP_FAMILIES = ('du', 'lim')
GM_SRC_DECAP_FOOTPRINT = (30, 288)   # (nv, nh) of `layout.gm_src_decap: true`


def gm_src_decap(graph, project, fab, receipt, decap_kind):
    """Layout-support option project['layout']['gm_src_decap'] (docs/SCHEMATIC.md "Layout-support project keys"):
    true or {"nv": N, "nh": N} adds one generated MOM CGMSRC (VDD-VSS, role GM_SRC_DECAP) that the column layout
    places beside the gm source; absent / false: nothing changes (no instance, no receipt key)."""
    source_decap = (project.get('layout') or {}).get('gm_src_decap')
    if not source_decap:
        return
    if project.get('family') not in GM_SRC_DECAP_FAMILIES or decap_kind != 'mom':
        raise ValueError('layout.gm_src_decap requires a %s design with MOM decap'
                         % ' or '.join(GM_SRC_DECAP_FAMILIES))
    mom = fab['mom']
    if isinstance(source_decap, dict):
        if set(source_decap) != {'nv', 'nh'}:
            raise ValueError('layout.gm_src_decap footprint needs exactly nv and nh, got %s' % sorted(source_decap))
        nv, nh = source_decap['nv'], source_decap['nh']
    elif source_decap is True:
        nv, nh = GM_SRC_DECAP_FOOTPRINT
    else:
        raise ValueError('layout.gm_src_decap must be true or {"nv": N, "nh": N}, got %r' % (source_decap,))
    lo, hi = mom['n_range']
    if any(type(n) is not int or not lo <= n <= hi or n % 2 for n in (nv, nh)):
        raise ValueError('layout.gm_src_decap nv/nh must be even integers within the MOM finger range')
    geo = dict(nv=nv, nh=nh, w=mom['w'], s=mom['s'], stm=mom['stm'], spm=mom['spm'], m=1)
    graph['instances'].append(_mom_inst('CGMSRC', dict(p='VDD', n='VSS', b='VSS'), geo, mom))
    graph['instances'][-1]['generated'] = True
    receipt['gm_src_decap'] = dict(name='CGMSRC', role='GM_SRC_DECAP', unit=geo, total_c_f=_mom_cap(geo, mom, rail=True))


# ---------------------------------------------------------------- entry

def apply(graph, project, binding):
    """Run the three steps in place; returns the receipt stored as graph['fabrication']."""
    fab = rules(binding)
    opts = options(project)
    receipt = {'schema': 'vco.fabrication.v1', 'options': opts}
    if not fab:
        receipt['status'] = 'skipped'
        receipt['reason'] = ('binding declares no verified fabrication rules (grid / MIM model): geometry not snapped, '
                             'fixed caps stay ideal, no DECAP; such a design is not an LVS source')
        nat = native_capacitor(binding)
        kinds = capacitor_kinds(project)
        if nat and nat.get('array') == 'mom' and kinds['array'] == 'mom':
            # recorded only with capacitor.array = mom: a legacy project (no key, read as mim) keeps its receipt and
            # graph_hash; the array device is the same native MOM either way (the PDK has no MIM)
            receipt['capacitor'] = kinds
            receipt['capacitor_effective'] = {'array': 'mom', 'fixed': 'ideal', 'decap': 'none'}
            receipt['bank_caps'] = native_bank_caps(graph, nat)
        return receipt
    receipt['status'] = 'applied'
    receipt['pdk'] = fab.get('pdk')
    kinds = capacitor_kinds(project)
    built = effective_kinds(project, binding)
    if built != kinds:
        # recorded only on a PDK without MOM (mom_fallback): the request and what was built
        receipt['capacitor'] = kinds
        receipt['capacitor_effective'] = built
        receipt['capacitor_note'] = 'the binding declares no MOM device (fabrication.mom_fallback = mim): MOM requests are built as MIM'
        kinds = built
    if kinds['array'] == 'mom' and 'bank_caps' not in graph:
        require_mom_rules(fab)
    if 'mom' in kinds.values():
        # recorded only when a group is MOM: a MIM (legacy) design keeps its receipt and graph_hash byte for byte
        receipt['capacitor'] = kinds
    if graph.get('bank_caps'):
        receipt['bank_caps'] = graph.pop('bank_caps')
    if opts['fixed_caps'] == 'pdk':
        convert_fixed_caps(graph, binding, receipt, kinds['fixed'])
    else:
        receipt['fixed_caps'] = {'status': 'kept_ideal', 'reason': 'project.fabrication.fixed_caps = ideal (legacy setting)'}
    unify_mim_devices(graph, fab['fixed_cap'])
    add_decap(graph, binding, decap_config(project, binding), receipt, kinds['decap'])
    gm_src_decap(graph, project, fab, receipt, kinds['decap'])
    if opts['snap_grid']:
        snap_graph(graph, binding, receipt)
    else:
        receipt['grid'] = {'status': 'off', 'reason': 'project.fabrication.snap_grid = false'}
    left = []
    for sub in graph.get('subcircuits', []) + [graph]:
        for inst in sub['instances']:
            if inst.get('ideal') and inst['role'] in ('cap', 'res', 'ind'):
                left.append(sub['name'] + '/' + inst['name'])
    receipt['ideal_left'] = left
    return receipt


def ideal_outside_magnetics(packaged):
    """Ideal primitives of a packaged graph that are not inside an inductor cell (kind 'inductor' / IND_*)."""
    out = []
    for sub in packaged.get('subcircuits', []) + [packaged]:
        if sub.get('kind') == 'inductor' or str(sub['name']).startswith('IND'):
            continue
        for inst in sub['instances']:
            if inst.get('ideal') and inst['role'] in ('cap', 'res', 'ind', 'mutual'):
                out.append({'cell': sub['name'], 'instance': inst['name'], 'role': inst['role'],
                            'parameters': copy.deepcopy(inst['parameters']), 'nodes': inst['nodes']})
    return out
