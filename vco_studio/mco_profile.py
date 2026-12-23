"""MCO variable profile of a native export: ``ds.mco_variables.v1`` (``mco-variables.json`` next to
native-receipt.json).

The profile lists every device instance parameter of the exported schematic that changes phase noise, oscillation
frequency, power or start-up loop gain (gm core, tail / bias devices, fixed tank capacitors, the unit capacitors,
switches and bias resistors of every bank), the plain bias design variable (VDC) when it is a constant, the code
registers with the codes of the three frequency corners (all capacitors on / center / all off) and the spec limits.
A testbench generator (tbgen) turns it into the MCO configuration of the Maestro view (docs/NATIVE.md "MCO variable
profile").

Everything is derived from the data of the export, without family branches:
  packaged-graph.json  hierarchy, roles, canonical values, bank bit cells (graph.bank_style), registers
  names.json           packaged paths, net pairs (P/N mirror detection), split <-> flat path aliases
  native-receipt.json  OA cell names (hierarchy), target library / cell, hierarchy mode
  binding              CDF names (roles.<role>.parameter_map), limits, fabrication grid, derived CDF fields
  project.json         VDC, per-code bias table, registers; the structure recipe (power knob) for the VDC range
  spec / lut.json      optional (task.json spec, delivery lut.json): band, power, PN -> FoM targets, follower codes

Passives (inductors, transformers, Flux cells), cells instantiated more than once (switch drivers, DECAP), supply
decoupling capacitors and bank driver logic are left out and listed in ``skipped`` with the reason. Missing inputs
give warnings, never an exception from ``attach`` (the export is never blocked).
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
from pathlib import Path

from .common import ROOT, read_json, sha256, write_json

SCHEMA = 'ds.mco_variables.v1'
FILE = 'mco-variables.json'
WINDOW = (0.5, 2.0)                 # default range around the current value (contract §1)
OFFSETS = ('100000', '1000000', '10000000')
RAILS = {'VDD', 'VSS', 'VDDB', 'GND', '0', 'gnd!', 'vdd!', 'vss!'}
COUNTS = {'m', 'nf', 'nv', 'nh', 'nfin', 'segments', 'parallel', 'mf', 'nx', 'ny'}
LENGTHS = {'l', 'w', 's'}
UNITS = {'w': 'm', 'l': 'm', 's': 'm', 'c': 'F', 'r': 'Ohm'}
# tuned canonical parameters per device kind (first present ones; fallback keys when none of them is present)
TUNED = {'mos': ('w', 'nfin', 'nf', 'l'), 'switch': ('w', 'nfin', 'nf'), 'mom': ('nv', 'nh'), 'mim': ('l', 'w'),
         'res': ('w',), 'ideal_cap': ('c',), 'ideal_res': ('r',)}
FALLBACK = {'mim': ('c',), 'res': ('r',), 'mom': ('c',)}
# MOS geometry fields DS computes from w / nf (stale when MCO changes w / nf without the CDF callback)
MOS_GEOMETRY = ('as', 'ad', 'ps', 'pd', 'nrs', 'nrd')
PASSIVE_ROLES = {'ind', 'mutual'}
NOT_DEVICES = {'short', 'vsource', 'isource', 'mutual', 'ind'}


# ------------------------------------------------------------------------------------------------ helpers
def _num(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    try:
        from .common import evaluate_expression
        out = float(evaluate_expression(value))
        return out if math.isfinite(out) else None
    except Exception:      # an expression of parent parameters: not a plain value
        return None


def _txt(value):
    if value is None:
        return None
    v = float(value)
    if v.is_integer() and abs(v) < 1e15:
        return str(int(v))
    return format(float(format(v, '.12g')), '.12g')


def _read(path):
    try:
        return read_json(path) if path and Path(path).is_file() else None
    except (OSError, ValueError):
        return None


def _graphs(graph):
    out = {g['name']: g for g in graph.get('subcircuits', [])}
    out[graph['name']] = graph
    return out


def _master(inst):
    return inst.get('master') or inst.get('source_model')


def _strip(net):
    return str(net).split('__', 1)[0]


class _Pairs:
    """Differential net pairs of one cell: names.json pairs (also on '<net>__<suffix>' split nets) plus port pairs
    propagated from the parent instance connections."""

    def __init__(self, base):
        self.map, self.first = {}, set()
        for a, b in base:
            self.add(a, b)

    def add(self, a, b):
        if a != b and a not in self.map and b not in self.map:
            self.map[a], self.map[b] = b, a
            self.first.add(a)

    def p_side(self, nodes):
        """Does a device touch the first (P) net of a pair?"""
        return any(n in self.first or _strip(n) in self.first for n in nodes.values())

    def partner(self, net):
        if net in self.map:
            return self.map[net]
        base, sep, suffix = str(net).partition('__')
        if sep and base in self.map:
            return self.map[base] + '__' + suffix
        return None

    def paired(self, a, b):
        return a != b and self.partner(a) == b


def _version():
    try:
        version = (ROOT / 'VERSION').read_text().strip()
    except OSError:
        version = None
    try:
        commit = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=str(ROOT), stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=10, text=True).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        commit = None
    return {'tool': 'vco-design-studio', 'version': version, 'commit': commit}


# ------------------------------------------------------------------------------------------------ inputs
def find_design(export_dir, receipt=None):
    """Design directory (graph.json / project.json / binding.json) of an export: the receipt's record, the resolved
    design of the CDF preflight, else the parent directory."""
    export_dir = Path(export_dir)
    receipt = receipt or {}
    for raw in ((receipt.get('mco_variables') or {}).get('design_dir'), receipt.get('resolved_design'),
                export_dir.parent):
        if raw and (Path(raw) / 'project.json').is_file():
            return Path(raw)
    return None


def _search_up(start, names, accept, levels=4):
    here = Path(start).resolve()
    for _ in range(levels + 1):
        for name in names:
            path = here / name
            data = _read(path)
            if data is not None and accept(data):
                return path, data
        if here.parent == here:
            break
        here = here.parent
    return None, None


def _load_spec(spec, export_dir):
    """(spec dict, source text). spec: a dict, a spec JSON path, a task.json path, or None (search upward from the
    export for task.json / spec.json)."""
    if isinstance(spec, dict):
        return spec, 'given'
    if spec:
        data = _read(spec)
        if data is None:
            raise ValueError('cannot read spec ' + str(spec))
        return (data.get('spec') if isinstance(data.get('spec'), dict) else data), str(spec)
    path, data = _search_up(export_dir, ('task.json', 'spec.json'),
                            lambda d: isinstance(d.get('spec'), dict) or 'power_max_mw' in d)
    if data is None:
        return None, None
    return (data.get('spec') if isinstance(data.get('spec'), dict) else data), str(path)


def _load_lut(lut, export_dir, registers):
    bits = {r['name']: r['bits'] for r in registers}

    def ok(d):
        return d.get('schema') == 'vco.lut.v1' and all(bits.get(k) == v for k, v in (d.get('registers') or {}).items()
                                                      if k in bits)
    if isinstance(lut, dict):
        return lut, 'given'
    if lut:
        path = Path(lut)
        data = _read(path / 'lut.json' if path.is_dir() else path)
        if data is None:
            raise ValueError('cannot read code table ' + str(lut))
        return data, str(path)
    path, data = _search_up(export_dir, ('lut.json', 'delivery/lut.json'), ok)
    return (data, str(path)) if data else (None, None)


# ------------------------------------------------------------------------------------------------ builder
def _read_receipt(path):
    from . import receiptio
    try:
        return receiptio.load(path)
    except (OSError, ValueError):
        return None


class _Builder:
    def __init__(self, export_dir, design_dir, receipt, spec, lut, binding=None):
        self.export_dir = Path(export_dir)
        self.warnings, self.skipped, self.errors = [], [], []
        self.unbounded = set()
        self.receipt = receipt if receipt is not None else (
            _read_receipt(self.export_dir / 'native-receipt.json') or _read(self.export_dir / 'native-request.json') or {})
        self.design_dir = Path(design_dir) if design_dir else find_design(self.export_dir, self.receipt)
        d = self.design_dir
        self.project = _read(d / 'project.json') if d else None
        self.graph = _read(self.export_dir / 'packaged-graph.json')
        self.packaged = self.graph is not None
        if self.graph is None:
            self.graph = _read(d / 'graph.json') if d else None
            if self.graph is not None:
                self.warnings.append('no packaged-graph.json in the export: instance paths are graph paths')
        if self.graph is None:
            raise ValueError('no packaged-graph.json in %s and no design graph.json' % self.export_dir)
        self.binding = binding or _read(self.export_dir / 'resolved-binding.json') or (
            _read(d / 'binding.json') if d else None) or (self.project or {}).get('binding') or {}
        if d is None:
            self.errors.append('generated design directory not found (no project.json in the receipt record, the '
                               'resolved design or the parent of %s): pass --design <design dir>' % self.export_dir)
        if not self.binding.get('roles'):
            self.errors.append('no PDK binding (resolved-binding.json in the export or binding.json of the design): '
                               'CDF names, masters, limits and grid are unknown; pass --design <design dir>')
        self.names = _read(self.export_dir / 'names.json') or {}
        if not self.names:
            self.warnings.append('no names.json: no net pairs, P/N mirror devices are not linked')
        self.inputs = {'export_dir': str(self.export_dir), 'design_dir': str(d) if d else None,
                       'packaged_graph': self.packaged}
        self.spec_in, self.lut_in = spec, lut

    # -- hierarchy ------------------------------------------------------------------------------------
    def _walk(self):
        graphs = _graphs(self.graph)
        top = self.graph['name']
        self.graphs = graphs
        self.count = {}
        self.parents = {}
        self.leaves = []
        base = [tuple(p) for p in self.names.get('pairs', []) if len(p) == 2]
        self.pairs = {}

        def visit(name, prefix, mult, pairs, chain):
            g = graphs[name]
            here = self.pairs.setdefault(name, _Pairs(base))
            for a in pairs.first:
                here.add(a, pairs.map[a])
            for inst in g.get('instances', []):
                path = (prefix + '/' if prefix else '') + inst['name']
                if inst['role'] == 'subckt':
                    child = _master(inst)
                    if child not in graphs:
                        self.warnings.append('subcircuit %s of %s not in the graph' % (child, path))
                        continue
                    self.count[child] = self.count.get(child, 0) + mult
                    self.parents.setdefault(child, set()).add(name)
                    sub = _Pairs(base)
                    nodes = list((inst.get('nodes') or {}).items())
                    for i, (pa, na) in enumerate(nodes):
                        for pb, nb in nodes[i + 1:]:
                            if here.paired(na, nb):
                                first = na in here.first or _strip(na) in here.first
                                sub.add(pa, pb) if first else sub.add(pb, pa)
                    visit(child, path, mult, sub, chain + [child])
                else:
                    self.leaves.append({'path': path, 'cell': name, 'inst': inst, 'chain': chain})

        self.count[top] = 1
        visit(top, '', 1, _Pairs(base), [top])
        # a second pass would only add pairs of cells reached twice; record the union seen
        self.cell_names = dict(self.receipt.get('hierarchy') or {})
        self.top_cell = (self.receipt.get('target') or {}).get('cell') or (self.project or {}).get('target_cell')

    def _oa_cell(self, sub):
        if sub == self.graph['name']:
            return self.top_cell or self.cell_names.get(sub) or sub
        return self.cell_names.get(sub, sub)

    def _banks(self):
        """packaged subcircuit name -> (register, bit) of every bank bit cell; bit None for the unit cell of a
        replicated bank (every bit instantiates the same cell)."""
        suffix_of = {c.get('graph'): c.get('suffix') for c in self.names.get('cells', []) if c.get('graph')}
        out = {}
        for reg, rec in (self.graph.get('bank_style') or {}).items():
            cells = rec.get('cells') or []
            unit = not cells
            for i, cell in enumerate(cells or ['CT_R3U_' + reg]):
                m = re.search(r'B(\d+)_', cell)
                bit = None if unit else int(m.group(1)) if m else i
                for name in {cell, suffix_of.get(cell)} - {None}:
                    if name in self.graphs:
                        out[name] = (reg, bit)
        return out

    # -- devices ---------------------------------------------------------------------------------------
    def _device(self, inst):
        from .native import role_binding
        try:
            return role_binding(inst, self.binding)
        except (ValueError, KeyError):
            role = inst.get('binding_role') or inst['role']
            return (self.binding.get('roles') or {}).get(role) or {}

    def _kind(self, inst, device, in_bank):
        role = inst['role']
        if inst.get('ideal'):
            return {'cap': 'ideal_cap', 'res': 'ideal_res'}.get(role)
        from . import pdkparams
        try:
            kind = pdkparams.role_kind(inst.get('binding_role') or role, device)
        except (ValueError, KeyError, OSError):
            kind = None
        kind = kind or ({'nmos': 'mos', 'pmos': 'mos', 'cap': 'mim', 'res': 'res'}.get(role))
        if kind == 'mos' and in_bank:
            return 'switch'
        return kind

    def _limits(self, inst, key, actual):
        from . import array_scaling
        role = inst.get('binding_role') or inst['role']
        try:
            lo, hi = array_scaling.bounds(inst, self.binding, key, actual)
        except (ValueError, KeyError, TypeError) as exc:
            self.warnings.append('%s: limits of %s unreadable (%s)' % (role, actual, exc))
            lo, hi = None, None
        rule = (((self.binding.get('fabrication') or {}).get('grid') or {}).get(role) or {}).get(key)
        if isinstance(rule, dict) and isinstance(rule.get('range'), (list, tuple)) and len(rule['range']) == 2:
            a, b = rule['range']
            lo = a if lo is None else (lo if a is None else max(lo, a))
            hi = b if hi is None else (hi if b is None else min(hi, b))
        if lo is None and hi is None and not inst.get('ideal') and (role, key) not in self.unbounded:
            self.unbounded.add((role, key))
            self.warnings.append('binding role %s declares no limits for %s (%s): its range is the default window '
                                 'only, check it against the PDK' % (role, key, actual))
        order = (((self.binding.get('fabrication') or {}).get('grid') or {}).get(role) or {}).get('_order')
        if order and (role, '_order') not in self.unbounded:
            self.unbounded.add((role, '_order'))
            self.warnings.append('binding role %s has the geometry rule %s, which independent ranges of its '
                                 'parameters do not enforce' % (role, order))
        return lo, hi

    def _step(self, inst, key, actual, kind):
        from . import array_scaling
        if kind in ('ideal_cap', 'ideal_res'):
            return None
        rule = (((self.binding.get('fabrication') or {}).get('grid') or {}).get(
            inst.get('binding_role') or inst['role']) or {}).get(key) or {}
        if key in COUNTS:
            if isinstance(rule, dict) and rule.get('integer') == 'even':
                return 2
            try:
                return array_scaling.count_step(inst, self.binding, key, actual)
            except (ValueError, KeyError, TypeError):
                return 1
        if key in LENGTHS:
            try:
                return array_scaling.length_grid(inst, self.binding, key, actual)
            except (ValueError, KeyError, TypeError):
                return None
        return None

    def _derived(self, device, inst, key):
        from .cdfprobe import actual_name
        out = []
        for field, rule in (device.get('native_derived') or {}).items():
            if rule.get('copy') == key or rule.get('from') == key or key in (rule.get('product') or ()) or (
                    rule.get('resistance') and key in ('l', 'w')):
                out.append(field)
        for total, rule in (device.get('derived_parameters') or {}).items():
            if key in (rule.get('product') or ()):
                out.append(actual_name(device, total) or total)
        if key in ('w', 'nf', 'nfin'):
            out += [actual_name(device, k) or k for k in MOS_GEOMETRY if k in (inst.get('parameters') or {})]
        return sorted(set(out))

    def _rails(self):
        rails = set(RAILS) | set((self.binding.get('fabrication') or {}).get('rails') or [])
        rails |= {n['name'] for n in self.names.get('nets', []) if n.get('class') == 'dc' and not n.get('path')}
        return rails

    def _category(self, leaf, kind, mirrored, bank):
        inst, pairs = leaf['inst'], self.pairs[leaf['cell']]
        nodes = inst.get('nodes') or {}
        if bank:
            reg, _ = bank
            regrole = str(self.reg_role.get(reg, reg))
            slot = {'switch': 'switch', 'mos': 'switch', 'res': 'bias_res', 'ideal_res': 'bias_res'}.get(kind, 'cap')
            if 'tail' in regrole or 'tail' in reg:
                effects = ['power', 'pn', 'loop_gain']
            elif 'main' in regrole or reg == 'main':
                effects = {'cap': ['f0', 'pn'], 'switch': ['pn', 'f0'], 'bias_res': ['pn']}[slot]
            else:
                effects = {'cap': ['pn', 'f0'], 'switch': ['pn'], 'bias_res': ['pn']}[slot]
            return 'bank.%s.%s' % (reg, slot), effects
        if kind in ('mos', 'switch'):
            if mirrored:
                return 'gm.mos', ['pn', 'power', 'loop_gain', 'f0']
            return 'bias.mos', ['power', 'pn', 'loop_gain']
        terms = [n for t, n in nodes.items() if t not in ('b', 'B', 'bulk', 'BULK')]
        across = len(terms) >= 2 and pairs.paired(terms[0], terms[1])
        if kind in ('mom', 'mim', 'ideal_cap'):
            return ('tank.cap', ['f0', 'pn']) if across else ('bias.cap', ['pn'])
        if kind in ('res', 'ideal_res'):
            return ('core.res', ['pn', 'loop_gain', 'f0']) if mirrored or across else (
                'bias.res', ['power', 'pn', 'loop_gain'])
        return 'other', ['pn']

    def _mirrors(self):
        """{path: partner path} of P/N mirror devices: same cell, same device and values, nodes swapped by the net
        pairs of the cell."""
        by_cell = {}
        for leaf in self.leaves:
            by_cell.setdefault((leaf['cell'], leaf['path'].rsplit('/', 1)[0]), []).append(leaf)
        out = {}
        for (cell, _), leaves in by_cell.items():
            pairs = self.pairs[cell]
            for a in leaves:
                ia = a['inst']
                swapped = {t: pairs.partner(n) or n for t, n in (ia.get('nodes') or {}).items()}
                if swapped == ia.get('nodes'):
                    continue
                for b in leaves:
                    ib = b['inst']
                    if b is a or ib.get('nodes') != swapped:
                        continue
                    same = all(ia.get(k) == ib.get(k) for k in ('role', 'binding_role', 'source_model', 'target_model',
                                                                 'ideal'))
                    if same and _same_values(ia.get('parameters'), ib.get('parameters')):
                        out[a['path']] = b['path']
        return out

    # -- main ------------------------------------------------------------------------------------------
    def build(self):
        from .cdfprobe import actual_name
        from . import pdkparams
        self._walk()
        self.registers = self._registers_raw()
        self.reg_role = {r['name']: r.get('role', r['name']) for r in self.registers}
        banks = self._banks()
        rails = self._rails()
        mirrors = self._mirrors()
        passive_cells = {name for name, g in self.graphs.items()
                         if g.get('flux_inductor') or any(i['role'] in PASSIVE_ROLES for i in g.get('instances', []))}
        seen_skip = set()

        def skip(what, reason):
            if (what, reason) not in seen_skip:
                seen_skip.add((what, reason))
                self.skipped.append({'what': what, 'reason': reason})

        # unit cell of a replicated bank: instantiated only by its register's bank cell -> master-scope variables
        units = {c for c, (_, bit) in banks.items() if bit is None and len(self.parents.get(c, ())) == 1}
        seen_master, seen_shared = set(), set()
        items = []          # tuned parameters before grouping
        for leaf in self.leaves:
            inst, path, chain = leaf['inst'], leaf['path'], leaf['chain']
            passive = next((c for c in chain if c in passive_cells), None)
            if passive:
                skip(self._cell_path(path, chain, passive), 'passive cell %s (inductor / transformer / Flux): not '
                     'tuned in this profile' % self._oa_cell(passive))
                continue
            if inst['role'] in NOT_DEVICES:
                continue
            shared = next((c for c in chain if self.count.get(c, 1) > 1 and c not in units), None)
            if shared:
                if shared in seen_shared:
                    continue
                seen_shared.add(shared)
                skip(self._cell_path(path, chain, shared) + ' (%s, every copy)' % self._oa_cell(shared),
                     'cell instantiated %d times: an instance parameter would change every copy' % self.count[shared])
                continue
            bank_idx = next((i for i, c in enumerate(chain) if c in banks), None)
            bank = banks[chain[bank_idx]] if bank_idx is not None else None
            if bank and bank_idx != len(chain) - 1:
                skip(self._cell_path(path, chain, chain[bank_idx + 1]), 'bank driver logic (switch driver)')
                continue
            if bank and chain[bank_idx] in units:
                key = (chain[bank_idx], inst['name'])
                if key in seen_master:
                    continue            # one master-scope variable for every copy of the unit cell
                seen_master.add(key)
                leaf['master'] = self.count[chain[bank_idx]]
            nodes = inst.get('nodes') or {}
            terms = [n for t, n in nodes.items() if t not in ('b', 'B', 'bulk', 'BULK')]
            if inst['role'] == 'cap' and terms and all(n in rails for n in terms):
                skip('/' + path, 'supply decoupling capacitor')
                continue
            device = self._device(inst)
            kind = self._kind(inst, device, bank is not None)
            if kind not in TUNED:
                skip('/' + path, 'role %s is not a tuned device kind' % inst['role'])
                continue
            values = dict(inst.get('parameters') or {})
            if not inst.get('ideal'):
                try:
                    values = pdkparams.netlist_values(device, values)
                except (ValueError, TypeError):
                    pass
            keys = [k for k in TUNED[kind] if k in values]
            if not keys:
                keys = [k for k in FALLBACK.get(kind, ()) if k in values]
            if not keys:
                skip('/' + path, 'no sizing parameter of kind %s in %s' % (kind, sorted(values)))
                continue
            if kind == 'switch' and 'l' in values:
                skip('/' + path + ':l', 'bank switch length kept (minimum length for Ron / Coff)')
            category, effects = self._category(leaf, kind, path in mirrors, bank)
            for key in keys:
                value = _num(values[key])
                if value is None or value <= 0:
                    skip('/' + path + ':' + key, 'not a plain positive value: %r' % (values[key],))
                    continue
                actual = actual_name(device, key) if not inst.get('ideal') else key
                if actual is None:
                    self.warnings.append('%s: no CDF name for %s in role %s' % (path, key,
                                                                                inst.get('binding_role') or inst['role']))
                    continue
                items.append({'leaf': leaf, 'device': device, 'kind': kind, 'key': key, 'actual': actual,
                              'value': value, 'bank': bank, 'category': category, 'effects': effects,
                              'limits': self._limits(inst, key, actual), 'step': self._step(inst, key, actual, kind)})
        variables = self._group(items, mirrors)
        self._selection(variables)
        variables += self._design_variables()
        return {
            'schema': SCHEMA,
            'status': 'incomplete' if self.errors else 'complete',
            'errors': self.errors,
            'generator': _version(),
            'design': self._design(),
            'registers': self._registers(),
            'spec': self._spec(),
            'variables': variables,
            'skipped': self.skipped,
            'warnings': self.warnings,
            'inputs': self.inputs,
            'rules': {'window': list(WINDOW), 'range': 'current value x window, clipped to the binding limits of '
                      'every link member (divided by its ratio), anchored on the current value with the PDK grid step',
                      'link': 'P/N mirrors (names.json pairs net swap) and the same device of every bit of a bank '
                      'register; member min/max/step = base x link_ratio (equal step counts)'},
        }

    def _selection(self, variables):
        """default_selected: a switch sized by both w and a finger count has one redundant degree of freedom (total
        width): the w group stays selected, the count group is offered unselected. Every entry with derived CDF
        fields gets the callback note."""
        widths = {v['path'] for v in variables if v.get('role', '').endswith('.switch') and v['canonical'] == 'w'}
        for v in variables:
            v['default_selected'] = True
            if v.get('role', '').endswith('.switch') and v['canonical'] in ('nf', 'nfin') and v['path'] in widths:
                v['default_selected'] = False
                geometry = '/'.join(d for d in v['derived'] if d in MOS_GEOMETRY) or 'none'
                v['reason'] = ('not selected by default: redundant with the w group in the total switch width, and '
                               'the derived fields (%s) are not recomputed' % geometry)
            if v.get('derived'):
                v['note'] = ('MCO writes the instance parameter without the PDK CDF callback: %s are not recomputed'
                             % ', '.join(v['derived']))
        if any(v.get('derived') for v in variables):
            self.warnings.append('MCO changes instance parameters directly, without the PDK CDF callbacks: the '
                                 'fields listed in each variable\'s "derived" are not recomputed (tbgen / MCO decide '
                                 'how to handle them: callback-driven writes or updating the derived fields)')

    def _cell_path(self, path, chain, cell):
        """Packaged path of the instance of subcircuit ``cell`` on the way to ``path``."""
        parts = path.split('/')
        idx = chain.index(cell)
        return '/' + '/'.join(parts[:idx])

    # -- grouping and ranges ------------------------------------------------------------------------------
    def _group(self, items, mirrors):
        parent = list(range(len(items)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def union(i, j):
            a, b = find(i), find(j)
            if a != b:
                parent[max(a, b)] = min(a, b)
        index = {(it['leaf']['path'], it['key']): i for i, it in enumerate(items)}
        for a, b in mirrors.items():
            for key in {it['key'] for it in items}:
                if (a, key) in index and (b, key) in index:
                    union(index[(a, key)], index[(b, key)])
        slots = {}
        for i, it in enumerate(items):
            if it['bank']:
                slots.setdefault((it['bank'][0], it['leaf']['inst']['name'], it['key']), []).append(i)
        for members in slots.values():
            for j in members[1:]:
                union(members[0], j)
        # a mirror partner's slot: CP of each bit joins CN of each bit through the mirror of bit 0 already
        groups = {}
        for i in range(len(items)):
            groups.setdefault(find(i), []).append(i)
        out = []
        for members in sorted(groups.values(), key=lambda m: min(m)):
            rows = [items[i] for i in members]
            rows.sort(key=lambda it: ((it['bank'] or ('', -1))[1] if (it['bank'] or ('', -1))[1] is not None else -1,
                                      not self.pairs[it['leaf']['cell']].p_side(it['leaf']['inst'].get('nodes') or {}),
                                      it['leaf']['path']))
            out += self._ranges(rows)
        return out

    def _ranges(self, rows):
        base = rows[0]
        v0 = base['value']
        lo, hi = v0 * WINDOW[0], v0 * WINDOW[1]
        step = base['step']
        continuous = False
        notes = []
        for it in rows:
            r = it['value'] / v0
            it['ratio'] = r
            blo, bhi = it['limits']
            if blo is not None:
                lo = max(lo, blo / r)
            if bhi is not None:
                hi = min(hi, bhi / r)
            if (blo is not None and it['value'] < blo * (1 - 1e-9)) or (bhi is not None and it['value'] > bhi * (1 + 1e-9)):
                notes.append('%s %s=%s outside its limits [%s, %s]' % (it['leaf']['path'], it['actual'], _txt(it['value']),
                                                                       _txt(blo), _txt(bhi)))
            if it['step'] != step and it['step'] is not None and step is not None:
                step = max(step, it['step'])
            if step is not None and abs(r - round(r)) > 1e-9:
                continuous = True
        lo, hi = min(lo, v0), max(hi, v0)
        if step:
            lo = v0 - math.floor((v0 - lo) / step + 1e-9) * step
            hi = v0 + math.floor((hi - v0) / step + 1e-9) * step
        group = None
        if len(rows) > 1:
            bank = base['bank']
            scope = bank[0] if bank else self._scope(base['leaf'])
            group = '%s.%s.%s' % (scope, base['leaf']['inst']['name'], base['actual'])
        if continuous:
            self.warnings.append('link group %s: member ratios %s are not integer multiples of the %s grid; the group '
                                 'is continuous (no step), members leave the grid' % (
                                     group, [round(it['ratio'], 6) for it in rows], base['actual']))
        for note in notes:
            self.warnings.append('link group %s: %s (range widened to keep the current value)' % (group or base['actual'], note))
        if hi <= lo:
            self.skipped.append({'what': '/' + base['leaf']['path'] + ':' + base['actual'] + (
                ' (+%d linked)' % (len(rows) - 1) if len(rows) > 1 else ''),
                'reason': 'no range inside the limits around the current value'})
            return []
        out = []
        for it in rows:
            r = it['ratio']
            leaf, inst = it['leaf'], it['leaf']['inst']
            st = None if continuous or not step else step * r
            integer = it['key'] in COUNTS and st is not None and abs(st - round(st)) < 1e-9
            master = it['device'] or {}
            if leaf.get('master'):
                out.append(self._master_entry(it, leaf, inst, master, lo * r, hi * r, st, integer, group, r))
                continue
            out.append({
                'id': '/' + leaf['path'] + ':' + it['actual'],
                'kind': 'instance',
                'path': '/' + leaf['path'],
                'cell_library': (self.receipt.get('target') or {}).get('library'),
                'cell': self._oa_cell(leaf['cell']),
                'instance': inst['name'],
                'master_library': master.get('library'),
                'master_cell': master.get('cell'),
                'param': it['actual'],
                'canonical': it['key'],
                'value': _txt(it['value']),
                'unit': UNITS.get(it['key'], ''),
                'value_type': 'int' if integer else 'real',
                'min': _txt(lo * r), 'max': _txt(hi * r), 'step': _txt(st),
                'link_group': group,
                'link_ratio': round(r, 12) if group else 1.0,
                'effects': it['effects'],
                'role': it['category'],
                'device_role': inst.get('binding_role') or inst['role'],
                **({'bank': {'register': it['bank'][0], 'bit': it['bank'][1], 'factor': 2 ** it['bank'][1]}}
                   if it['bank'] else {}),
                'limits': [_txt(x) for x in it['limits']],
                'reason': _REASON.get(it['category'].split('.')[-1] if it['category'].startswith('bank') else it['category'],
                                      ''),
                'derived': self._derived(master, inst, it['key']),
            })
        return out

    def _master_entry(self, it, leaf, inst, master, lo, hi, st, integer, group, r):
        """A parameter of a device in the unit cell of a replicated bank: one master-scope row for all its copies
        (MCO master scope: parameter_id m_<sha1 of ["master", lib, cell, view, instance, name]>)."""
        lib = (self.receipt.get('target') or {}).get('library')
        cell = self._oa_cell(leaf['cell'])
        pid = master_parameter_id(lib, cell, 'schematic', inst['name'], it['actual']) if lib and cell else None
        reg = it['bank'][0]
        return {
            'id': pid or 'master:%s/%s:%s' % (cell, inst['name'], it['actual']),
            'parameter_id': pid,
            'kind': 'master',
            'implementation_library': lib, 'implementation_cell': cell, 'implementation_view': 'schematic',
            'implementation_instance': inst['name'], 'name': it['actual'],
            'path': '/' + leaf['path'], 'path_note': 'first of %d copies; the value applies to every copy' % leaf['master'],
            'occurrences': leaf['master'],
            'cell_library': lib, 'cell': cell, 'instance': inst['name'],
            'master_library': master.get('library'), 'master_cell': master.get('cell'),
            'param': it['actual'], 'canonical': it['key'], 'value': _txt(it['value']),
            'unit': UNITS.get(it['key'], ''), 'value_type': 'int' if integer else 'real',
            'min': _txt(lo), 'max': _txt(hi), 'step': _txt(st),
            'link_group': group, 'link_ratio': round(r, 12) if group else 1.0,
            'effects': it['effects'], 'role': it['category'],
            'device_role': inst.get('binding_role') or inst['role'],
            'bank': {'register': reg, 'bit': None, 'factor': None, 'unit_cell': True},
            'limits': [_txt(x) for x in it['limits']],
            'reason': _REASON.get(it['category'].split('.')[-1], '') + ' (unit cell of every bit: one value for all copies)',
            'derived': self._derived(master, inst, it['key']),
        }

    def _scope(self, leaf):
        return leaf['cell'] if leaf['cell'] != self.graph['name'] else 'TOP'

    # -- design variables ---------------------------------------------------------------------------------
    def _design_variables(self):
        params = dict(self.graph.get('parameters') or {})
        params.update((self.project or {}).get('parameters') or {})
        ports = {p['name'] for p in self.graph.get('ports', [])}
        out = []
        self.skipped.append({'what': 'VDD, register codes', 'reason': 'not tuned: supply fixed, codes are set per '
                             'frequency corner'})
        if 'VDC' not in ports and 'vdc' not in params:
            return out
        table = (self.project or {}).get('bias_table')
        if table and str(table.get('param', '')).lower() == 'vdc':
            self.skipped.append({'what': 'VDC', 'reason': 'per-code bias table: VDC is an expression of %s_CODE in the '
                                 'testbench, not a plain design variable' % str(table.get('register', 'main')).upper()})
            return out
        vdc = _num(params.get('vdc'))
        if vdc is None:
            self.skipped.append({'what': 'VDC', 'reason': 'not a plain value: %r' % (params.get('vdc'),)})
            return out
        vdd = _num(params.get('vdd')) or 1.0
        top = 0.0
        source = 'VDD'
        try:
            from .catalog import recipe
            from .naming import version
            knob = recipe(self.project['family'], self.project.get('variant'), version(self.project))['power_knob']
            if knob.get('param') == 'vdc':
                top = float(knob.get('max_v') or 0)
                source = 'recipe power_knob (vdc): [0.2, max(VDD, max_v)] as autosize.PowerKnob'
        except Exception as exc:          # no pack / project: the VDD bound only
            self.warnings.append('VDC range without the structure recipe: %s' % exc)
        lo, hi = min(0.2, vdc), max(vdd, top, vdc)
        out.append({'id': 'VDC', 'kind': 'design_variable', 'default_selected': True, 'name': 'VDC', 'value': _txt(vdc), 'unit': 'V',
                    'value_type': 'real', 'min': _txt(lo), 'max': _txt(hi), 'step': '0.005', 'link_group': None,
                    'link_ratio': 1.0, 'effects': ['power', 'pn', 'loop_gain'], 'role': 'bias',
                    'reason': 'tail / bias gate voltage (testbench source VDC); range: ' + source})
        return out

    # -- registers ------------------------------------------------------------------------------------------
    def _registers_raw(self):
        regs = self.graph.get('registers')
        if not regs and self.design_dir:
            regs = _read(self.design_dir / 'registers.json')
        return [r for r in (regs or []) if isinstance(r, dict) and r.get('name') and r.get('bits')]

    def _circuit_level(self, reg):
        """Active level of a register from its bank bit cells: the switch MOS type and the inverters between the
        bit pin and its gate. None when not resolvable."""
        levels = set()
        for name, (r, _) in self._banks().items():
            if r != reg:
                continue
            g = self.graphs[name]
            ports = {p['name'] for p in g.get('ports', [])}
            for sw in g.get('instances', []):
                if sw['role'] not in ('nmos', 'pmos'):
                    continue
                net, inversions = (sw.get('nodes') or {}).get('g'), 0
                for _ in range(6):
                    if net in ports:
                        break
                    drv = self._inverter_input(g, net)
                    if drv is None:
                        net = None
                        break
                    net, inversions = drv, inversions + 1
                if net is None:
                    continue
                on_high = (sw['role'] == 'nmos') == (inversions % 2 == 0)
                levels.add('high' if on_high else 'low')
        return levels.pop() if len(levels) == 1 else None

    def _inverter_input(self, g, net):
        for inst in g.get('instances', []):
            if inst['role'] != 'subckt' or net not in (inst.get('nodes') or {}).values():
                continue
            sub = self.graphs.get(_master(inst))
            if not sub:
                continue
            mos = [i for i in sub.get('instances', []) if i['role'] in ('nmos', 'pmos')]
            roles = {i['role'] for i in mos}
            if len(mos) != 2 or roles != {'nmos', 'pmos'}:
                continue
            gate, drain = {i['nodes'].get('g') for i in mos}, {i['nodes'].get('d') for i in mos}
            if len(gate) != 1 or len(drain) != 1:
                continue
            port_of = {v: k for k, v in inst['nodes'].items()}
            out_port, in_port = drain.pop(), gate.pop()
            if port_of.get(net) == out_port and in_port in inst['nodes']:
                return inst['nodes'][in_port]
        return None

    def _registers(self):
        project_regs = (self.project or {}).get('registers') or {}
        out = []
        lut = self._lut()
        main = next((r['name'] for r in self.registers if r['name'] == 'main' or 'main' in str(r.get('role'))),
                    self.registers[0]['name'] if self.registers else None)
        for r in self.registers:
            bits = int(r['bits'])
            declared = r.get('active_level', 'low')
            circuit = self._circuit_level(r['name'])
            level = circuit or declared
            if circuit and circuit != declared:
                self.warnings.append('register %s: circuit active level %s differs from the declared %s; the '
                                     'circuit is used' % (r['name'], circuit, declared))
            invert = bool(r.get('invert'))
            full = 2 ** bits - 1
            caps_on_when_one = (level == 'high') != invert
            row = {'name': r['name'], 'bits': bits, 'variable': r['name'].upper() + '_CODE',
                   'role': r.get('role'), 'active_level': level,
                   'active_level_basis': ('circuit (switch type and inverters between the bit pin and the gate)'
                                          + (', equal to the declared level' if circuit == declared else '')
                                          if circuit else 'declared registers.active_level'),
                   'tb_invert': int(invert),
                   'all_caps_on_code': full if caps_on_when_one else 0,
                   'all_caps_off_code': 0 if caps_on_when_one else full,
                   'center_code': 2 ** (bits - 1),
                   'default': (project_regs.get(r['name']) or {}).get('value', r.get('default')),
                   'pins_msb_first': r.get('pins_msb_first')}
            if r['name'] == main:
                if lut:
                    row['lut'] = lut
            else:
                row['follows'] = main
            out.append(row)
        return out

    def _lut(self):
        try:
            data, source = _load_lut(self.lut_in, self.export_dir, self.registers)
        except ValueError as exc:
            self.warnings.append(str(exc))
            return None
        if not data:
            self.inputs['lut'] = None
            return None
        self.inputs['lut'] = source
        names = [r['name'] for r in self.registers]
        main = names[0] if 'main' not in names else 'main'
        out = {}
        for row in data.get('rows') or data.get('entries') or []:
            code = row.get('main') if 'main' in row else (row.get('code') or {}).get(main)
            if code is None:
                continue
            others = {k.upper() + '_CODE': int(row[k]) for k in names if k != main and row.get(k) is not None}
            if others:
                out[str(int(code))] = others
        return out or None

    # -- spec ---------------------------------------------------------------------------------------------------
    def _spec(self):
        try:
            spec, source = _load_spec(self.spec_in, self.export_dir)
        except ValueError as exc:
            self.warnings.append(str(exc))
            spec, source = None, None
        self.inputs['spec'] = source
        out = {'f_lo_hz': None, 'f_hi_hz': None, 'p_max_w': None, 'swing_min_v': None, 'vdd_v': None,
               'pn_targets_dbc_hz': {k: None for k in OFFSETS}, 'fom_targets_db': {k: None for k in OFFSETS},
               'source': None}
        params = (self.project or {}).get('parameters') or self.graph.get('parameters') or {}
        out['vdd_v'] = _num(params.get('vdd'))
        if not spec:
            out['source'] = 'no spec found (task.json / spec.json above the export, or --spec): limits are null'
            self.warnings.append('no spec: frequency band, power and PN / FoM targets are null')
            return out
        used = []
        band = spec.get('frequency_band_hz')
        if isinstance(band, (list, tuple)) and len(band) == 2:
            out['f_lo_hz'], out['f_hi_hz'] = float(band[0]), float(band[1])
            used.append('frequency_band_hz')
        elif spec.get('center_hz') and spec.get('tr_min_pct'):
            c, tr = float(spec['center_hz']), float(spec['tr_min_pct'])
            out['f_lo_hz'], out['f_hi_hz'] = c * (1 - tr / 200), c * (1 + tr / 200)
            used.append('center_hz, tr_min_pct')
        if spec.get('power_max_mw') is not None:
            out['p_max_w'] = float(spec['power_max_mw']) / 1000
            used.append('power_max_mw')
        for key in ('swing_min_v', 'amplitude_min_v', 'vpp_diff_min_v'):
            if spec.get(key) is not None:
                out['swing_min_v'] = float(spec[key])
                used.append(key)
                break
        if spec.get('vdd_v') is not None or spec.get('vdd') is not None:
            out['vdd_v'] = float(spec.get('vdd_v', spec.get('vdd')))
            used.append('vdd_v')
        pn = {}
        for k, v in (spec.get('pn_targets_dbc_hz') or {}).items():
            try:
                pn[str(int(float(k)))] = float(v)
            except (TypeError, ValueError):
                continue
        if pn:
            used.append('pn_targets_dbc_hz')
        center = spec.get('center_hz') or ((out['f_lo_hz'] + out['f_hi_hz']) / 2 if out['f_lo_hz'] else None)
        for k in OFFSETS:
            out['pn_targets_dbc_hz'][k] = pn.get(k)
            if pn.get(k) is not None and center and out['p_max_w']:
                out['fom_targets_db'][k] = round(-pn[k] + 20 * math.log10(float(center) / float(k))
                                                 - 10 * math.log10(out['p_max_w'] * 1000), 3)
        out['source'] = '%s: %s' % (source, ', '.join(used) or 'no usable fields')
        if any(v is not None for v in out['fom_targets_db'].values()):
            out['fom_formula'] = 'FoM = -PN + 20 log10(f_c / df) - 10 log10(P_max / 1 mW), f_c = %s Hz' % _txt(center)
        if out['swing_min_v'] is None:
            out['swing_note'] = 'the DS spec has no swing limit: swing_min_v is null'
        return out

    def _design(self):
        rc, proj = self.receipt, self.project or {}
        mode = rc.get('hierarchy_mode') or self.names.get('hierarchy') or proj.get('hierarchy') or 'flat'
        aliases = {a['split']: a['flat'] for a in self.names.get('path_aliases') or [] if 'split' in a}
        pdk = (self.binding.get('pdk') or {}).get('id') or proj.get('pdk')
        return {'family': self.graph.get('family') or proj.get('family'),
                'variant': self.graph.get('variant') or proj.get('variant'),
                'pdk': pdk, 'dut_library': (rc.get('target') or {}).get('library') or proj.get('target_library'),
                'dut_cell': self.top_cell, 'layout': 'split' if mode == 'split' else 'flat',
                'receipt_status': rc.get('status'), 'path_root': 'DUT instance (tbgen prefixes /<DUT>)',
                'path_aliases': aliases}


_REASON = {
    'gm.mos': 'cross-coupled core device: negative resistance (start-up loop gain), flicker / thermal PN, parasitic C',
    'bias.mos': 'tail / bias device: core current (power), tail noise, loop gain',
    'tank.cap': 'fixed tank capacitor: f0',
    'bias.cap': 'tail / bias node capacitor: filters tail noise (PN)',
    'core.res': 'core resistor: loop gain, PN',
    'bias.res': 'bias resistor: current, noise',
    'cap': 'bank unit capacitor: f0 step, tuning range, Q',
    'switch': 'bank switch: Ron (on-state Q, PN) and Coff (tuning range)',
    'bias_res': 'switch bias resistor: off-state Q (PN)',
}


def master_parameter_id(library, cell, view, instance, name):
    """MCO master-scope parameter id: 'm_' + sha1 of the compact JSON ["master", lib, cell, view, instance, name]."""
    data = json.dumps(['master', library, cell, view, instance, name], ensure_ascii=False, separators=(',', ':'))
    return 'm_' + hashlib.sha1(data.encode('utf-8')).hexdigest()


def _same_values(a, b):
    a, b = a or {}, b or {}
    if set(a) != set(b):
        return False
    for k in a:
        x, y = _num(a[k]), _num(b[k])
        if x is None or y is None:
            if a[k] != b[k]:
                return False
        elif abs(x - y) > 1e-12 * max(abs(x), abs(y), 1e-30):
            return False
    return True


# ------------------------------------------------------------------------------------------------ API
def build(export_dir, design_dir=None, *, receipt=None, spec=None, lut=None, binding=None):
    """The ds.mco_variables.v1 document of a native export directory (no files written)."""
    return _Builder(export_dir, design_dir, receipt, spec, lut, binding).build()


def write(export_dir, design_dir=None, *, output=None, receipt=None, spec=None, lut=None, binding=None,
          update_receipt=True):
    """Write mco-variables.json (default: in the export directory) and record it in native-receipt.json."""
    export_dir = Path(export_dir)
    doc = build(export_dir, design_dir, receipt=receipt, spec=spec, lut=lut, binding=binding)
    path = Path(output) if output else export_dir / FILE
    write_json(path, doc)
    entry = {'path': str(path), 'sha256': sha256(path), 'schema': SCHEMA, 'status': doc['status'],
             'design_dir': doc['inputs']['design_dir'],
             'variables': len(doc['variables']), 'warnings': len(doc['warnings'])}
    receipt_path = export_dir / 'native-receipt.json'
    if update_receipt and receipt is None and receipt_path.is_file():
        data = _read_receipt(receipt_path)
        if isinstance(data, dict):
            from . import receiptio
            data['mco_variables'] = entry
            receiptio.dump(receipt_path, data)
    return path, doc, entry


def attach(receipt, output_dir, generated=None, binding=None):
    """Export hook: write mco-variables.json for the export in ``output_dir`` and record it in the in-memory
    ``receipt`` (the caller writes the receipt). Never raises: a failure becomes a receipt warning."""
    try:
        _, doc, entry = write(output_dir, generated, receipt=receipt, binding=binding, update_receipt=False)
        receipt['mco_variables'] = entry
        if doc['status'] != 'complete':
            receipt.setdefault('warnings', []).append('mco-variables.json is incomplete: ' + '; '.join(doc['errors']))
        if doc['warnings']:
            entry['warning_text'] = doc['warnings'][:20]
    except Exception as exc:                 # the export itself is never blocked by the profile
        receipt.setdefault('warnings', []).append('mco-variables.json not written: %s: %s' % (type(exc).__name__, exc))
    return receipt


# ------------------------------------------------------------------------------------------------ CLI
def cli_register(sub):
    text = ('write the MCO variable profile (ds.mco_variables.v1, mco-variables.json) of a native export directory: '
            'tuned device parameters with ranges and link groups, VDC, registers and codes, spec limits')
    c = sub.add_parser('mco-variables', help=text, description=text)
    c.add_argument('export_dir', help='native export directory (native-receipt.json, names.json, packaged-graph.json)')
    c.add_argument('--design', help='generated design directory (default: receipt record, resolved design, parent)')
    c.add_argument('--spec', help='spec JSON or task.json (default: searched above the export)')
    c.add_argument('--lut', help='lut.json (vco.lut.v1) or a delivery directory (default: searched above the export)')
    c.add_argument('--output', help='output file (default: <export_dir>/mco-variables.json, recorded in the receipt)')
    c.add_argument('--no-receipt', action='store_true', help='do not record the file in native-receipt.json')


def cli_dispatch(args):
    if args.command != 'mco-variables':
        return None
    from .cli import EXIT_ERROR, EXIT_OK
    path, doc, entry = write(args.export_dir, args.design, output=args.output, spec=args.spec, lut=args.lut,
                             update_receipt=not args.no_receipt)
    groups = {v['link_group'] for v in doc['variables'] if v.get('link_group')}
    out = {'status': 'ok' if doc['status'] == 'complete' else 'incomplete', 'path': str(path),
           'variables': len(doc['variables']), 'link_groups': len(groups), 'skipped': len(doc['skipped']),
           'errors': doc['errors'], 'warnings': doc['warnings']}
    return out, (EXIT_OK if doc['status'] == 'complete' else EXIT_ERROR)
