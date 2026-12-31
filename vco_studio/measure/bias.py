"""Bias voltage of a design at another condition: the bias follows a current mirror.

    bias = Bias(Record(OUT / 'bias.json', facts), facts, OUT / 'mirror')
    point = bias.of(point)              # a normalized point with the bias of its condition

A design with a bias voltage (``VDC``) is biased by a current mirror whose reference current does not move with the
condition.  Its bias at a process corner, temperature and supply is the gate voltage of a diode-connected replica of the
bias device at the current the designed bias sets at the nominal condition (``Mirror``; docs/RULES.md "PVT design
points").  The design steps (autodesign/pvtdesign.py), the verification grid and the measurement plan use this one method.

The record (``vco.measure.bias.v1``) keeps the values a run on the generated design was driven with; a run on its
post-layout netlist reads them, so both see the same excitation (``at``)."""
import hashlib
import json
import re
from pathlib import Path

from ..kernel.common import evaluate_expression, read_json, write_json
from . import flow_records as FR
from . import points
from .pvtcond import _INVENTORY, _resolved, derive_corner

SCHEMA = 'vco.measure.bias.v1'
METHOD = 'current mirror: gate voltage of a diode-connected replica of the bias device at the nominal reference current (BIAS_DC)'


class BiasError(ValueError):
    """A condition has no bias value to drive the design with."""


MIRROR_STEP_V = 0.002              # step of the replica sweep
RAILS = {'VDD', 'VSS', '0', 'GND', 'gnd', 'VDDB'}


def bias_device(graph, binding=None):
    """The device the vdc source biases: a MOS whose gate is DC-connected to the VDC net through inductors and resistors
    of the top-level graph (Hegazi tail/top: MB; Guo: the core pair through the gate winding). None without one."""
    nets = {'VDC'}
    passive = [i for i in graph.get('instances', []) if i.get('role') in ('ind', 'res')]
    grown = True
    while grown:
        grown = False
        for i in passive:
            ns = set((i.get('nodes') or {}).values())
            if ns & nets and not ns <= nets:
                new = {n for n in ns if n not in RAILS}
                if not new <= nets:
                    nets |= new
                    grown = True
    mos = [i for i in graph.get('instances', []) if i.get('role') in ('nmos', 'pmos') and (i.get('nodes') or {}).get('g') in nets]
    if not mos:
        return None
    # prefer a device whose source sits on a rail (a tail/top current source, or the core pair to ground)
    mos.sort(key=lambda i: ((i['nodes'].get('s') not in RAILS), i['name']))
    d = mos[0]
    return {'name': d['name'], 'role': d['role'], 'nodes': dict(d['nodes']), 'gate_nets': sorted(nets)}


def _device_line(circuit_text, subckt, name):
    block = re.search(r'^subckt %s\b.*?^ends %s\b' % (re.escape(subckt), re.escape(subckt)), circuit_text, re.M | re.S)
    text = block.group(0) if block else circuit_text
    m = re.search(r'^%s \(([^)]*)\)\s+(\S+)\s+(.*)$' % re.escape(name), text, re.M)
    if not m:
        raise ValueError('bias device %s not found in the netlist' % name)
    return m.group(1).split(), m.group(2), m.group(3)


def _interp(xy, x):
    pts = sorted(xy)
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        if x1 <= x <= x2:
            return y1 + (y2 - y1) * (x - x1) / (x2 - x1) if x2 > x1 else y1
    raise ValueError('%.4g outside the replica sweep' % x)


def _invert(curve, i_ref, near):
    """Gate voltage of the replica curve [(v, |i|)] at current i_ref; the crossing nearest `near`."""
    cands = []
    pts = sorted(curve)
    for (v1, i1), (v2, i2) in zip(pts, pts[1:]):
        if (i1 - i_ref) * (i2 - i_ref) <= 0 and i1 != i2:
            cands.append(v1 + (v2 - v1) * (i_ref - i1) / (i2 - i1))
    if not cands:
        raise ValueError('reference current %.4g A outside the replica sweep' % i_ref)
    return min(cands, key=lambda v: abs(v - near))


def clip_replica(points, role, vdd):
    """The replica curve of the BIAS_DC test up to the supply of the condition. The gate sweep of the test ends at a
    fixed voltage of the testbench; for a PMOS bias device that is the design supply, while the source of the replica
    sits on the supply of the condition. With a lowered supply the test
    curve therefore continues past VDD, where the gate is above the source rail, |I| rises again and the reference
    current can have a second crossing: those points are dropped. An NMOS curve is returned as it is."""
    if role != 'pmos':
        return points
    top = float(vdd) + 0.5 * MIRROR_STEP_V
    return [pt for pt in points if float(pt[0]) <= top]


def _subckt_block(text, name):
    import re
    m = re.search(r'^subckt %s\b.*?^ends %s\b[^\n]*' % (re.escape(name), re.escape(name)), text, re.M | re.S)
    return m.group(0) if m else None


def array_cells(graph, cell):
    """Names of the switch-driver inverters an array cell uses, then the cell itself."""
    sub = next((s for s in graph.get('subcircuits', ()) if s['name'] == cell), {})
    return sorted({i['master'] for i in sub.get('instances', ()) if i.get('role') == 'subckt'}) + [cell]


def _replica_array(graph, device, circuit, res):
    """The tail-resistor array under the bias device's source, for the mirror replica: {'net', 'cell', 'style',
    'devices' (MOS of the device's role whose source is that net), 'subckts' (the array cell and the inverter it uses,
    from the generated circuit), 'vdd_bank'}; None when the design has no array or the device's source is not on it."""
    from ..kernel.generator import bank_logic_vdd
    rec = (graph or {}).get('tail_r') or {}
    side = (rec.get('sides') or {}).get('n' if device['role'] == 'nmos' else 'p')
    if not side or device['nodes'].get('s') != side.get('net'):
        return None
    if device['role'] != 'nmos':
        return None                      # a PMOS-biased vdc core with an array does not exist (recipes: Guo NMOS only)
    blocks = []
    for name in array_cells(graph, side['cell']):
        b = _subckt_block(circuit, name)
        if b is None:
            return None
        blocks.append(b)
    n = sum(1 for i in graph.get('instances', []) if i.get('role') == device['role']
            and (i.get('nodes') or {}).get('s') == side['net'])
    # the array's switch drivers sit on the bank logic net VDDB when the design has it, else on VDD
    vddb = any(p.get('name') == 'VDDB' for p in graph.get('ports', []))
    vb = float(bank_logic_vdd(res)) if vddb else float(evaluate_expression(res['parameters']['vdd']))
    return {'net': side['net'], 'cell': side['cell'], 'style': rec.get('style', 'binary'), 'devices': max(1, n),
            'subckts': blocks, 'vdd_bank': vb}


class Mirror:
    """Current-mirror view of a vdc bias: diode-connected replica of the bias device (same model line), reference
    current from the TT / design-temperature curve at the designed VDC, the VDC of another condition is the replica's
    gate voltage at that current. The replica curve is the BIAS_DC test of the design's testbench (measure.tb.run_tests),
    one point per (corner, temperature[, supply for a PMOS replica]), cached in <base>/<hash>/curve.json.

    entry(gen, point, out_dir, pvt, timeout_s): runs the test and returns the result of ``run_tests`` (a caller with a
    solver ledger adds its hooks there); runner(condition, dest) -> [(v, |i|)] replaces the measurement (tests)."""

    def __init__(self, project, generated_dir, base, *, entry=None, timeout_s=600, runner=None):
        self.project = project
        res = _resolved(project)
        self.binding = res['binding']
        self.vdd0 = float(evaluate_expression(res['parameters']['vdd']))
        self.temp0 = float(res['parameters'].get('temp_c', 27))
        gen = Path(generated_dir)
        self.gen = gen
        graph = read_json(gen / 'graph.json')
        self.tail_register = next((r['name'] for r in graph.get('registers', []) if r.get('role') == 'tail_resistor'), None)
        self.device = bias_device(graph, self.binding)
        if self.device is None:
            raise ValueError('no MOS biased from VDC in %s' % graph.get('name'))
        circuit = (gen / 'circuit.scs').read_text(errors='replace')
        nodes, self.model, params = _device_line(circuit, graph['name'], self.device['name'])
        self.replica = [nodes, self.model, params]
        # tail-resistor array under the bias device's source (Guo: core sources on SN, the array SN -> VSS): the replica
        # carries the same array at the point's tail code, with as many replica devices in parallel as sources share it,
        # so the replica current and the array drop are the core's
        self.array = _replica_array(graph, self.device, circuit, res)
        self.base = Path(base)
        self.entry = entry or run_replica
        self.timeout_s = timeout_s
        self.runner = runner
        self.curves = {}
        self.log = []
        vals = [float(evaluate_expression(res['parameters'].get('vdc', 0.5)))]
        tab = project.get('bias_table') or {}
        if tab.get('param') == 'vdc':
            vals += [float(v) for v in tab['points'].values()]
        self.stop = round(max(1.4, 1.3 * max(vals + [self.vdd0])), 3)       # the sweep range of the test (studio/tb_launch.py bias_replica)

    def curve(self, corner, temp_c, vdd, tail=None):
        pmos = self.device['role'] == 'pmos'
        arr = self.array if (self.array and tail is not None) else None
        # with the array the replica's drop scales with the bank logic level (bits) and the VDD: keyed by the supply
        key = (corner, float(temp_c), round(float(vdd), 6) if (pmos or arr) else None, int(tail) if arr else None)
        if key in self.curves:
            return self.curves[key]
        cond = {'corner': corner, 'temp_c': float(temp_c), 'vdd': key[2], 'tail': key[3], 'stop': self.stop}
        # the curve belongs to the replica: the same bias device (and array) of another design state has the same one
        h = hashlib.sha256(json.dumps([self.replica, self.array, cond], sort_keys=True).encode()).hexdigest()[:16]
        dest = self.base / h
        cache = dest / 'curve.json'
        if cache.is_file():
            pts = [tuple(x) for x in read_json(cache)['curve']]
        else:
            if dest.exists():
                import shutil
                shutil.rmtree(dest, ignore_errors=True)
            dest.mkdir(parents=True)
            pts = self.runner(cond, dest) if self.runner else self._measure(dest, corner, temp_c, vdd, tail if arr else None)
            write_json(cache, {'corner': corner, 'temp_c': temp_c, 'vdd': vdd, 'device': self.device, 'curve': pts})
        self.curves[key] = pts
        return pts

    def _measure(self, dest, corner, temp_c, vdd, tail=None):
        """The replica curve: the BIAS_DC test of the generated design at the condition (model sections of the corner,
        temperature, supply; with the array its code and the bank logic level scaled with the supply)."""
        facts = points.design_facts(self.gen)
        state, supplies = {}, {}
        if tail is not None and self.tail_register:
            state[self.tail_register] = int(tail)
        if 'VDD' in facts['supplies']:
            supplies['VDD'] = float(vdd)
        if tail is not None and self.array and 'VDDB' in facts['supplies']:
            supplies['VDDB'] = self.array['vdd_bank'] * float(vdd) / self.vdd0
        pvt = None
        if corner != 'tt':
            pvt = {'process': {corner: derive_corner(self.binding, corner, _INVENTORY)['model_includes']}}
        point = {'state': state, 'condition': {'process': corner, 'temp_c': float(temp_c), 'supplies': supplies}}
        out = self.entry(self.gen, point, dest / 'measure', pvt, self.timeout_s)
        try:
            pts = FR.bias_curve(out)
        except FR.RecordError as exc:
            raise RuntimeError('replica DC sweep failed in %s (%s)' % (dest, exc))
        return clip_replica(pts, self.device['role'], vdd)

    def map(self, vdc_tt, corner, temp_c, vdd, tail=None):
        """VDC at the condition for the reference current the designed TT VDC sets (with a tail array: the replica with
        the array at the same tail code at TT and at the condition)."""
        if corner == 'tt' and abs(float(temp_c) - self.temp0) < 1e-9 and abs(float(vdd) - self.vdd0) < 1e-9:
            return round(float(vdc_tt), 6)
        tt = self.curve('tt', self.temp0, self.vdd0, tail)
        i_ref = _interp(tt, float(vdc_tt))
        v = _invert(self.curve(corner, temp_c, vdd, tail), i_ref, float(vdc_tt))
        row = {'corner': corner, 'temp_c': temp_c, 'vdd': vdd, 'vdc_tt': round(float(vdc_tt), 6), 'i_ref_a': i_ref,
               'vdc': round(v, 6)}
        if self.array and tail is not None:
            row.update(tail=int(tail), replica_devices=self.array['devices'])
        self.log.append(row)
        return round(v, 6)


def run_replica(gen, point, out_dir, pvt, timeout_s, **control):
    """The BIAS_DC test of a design at one point (``Mirror.entry``); an ended call raises (flow_records.ended)."""
    from . import tb
    out = tb.run_tests(gen, 'BIAS_DC', [point], out_dir=out_dir, pvt=pvt, timeout_s=timeout_s, **control)
    FR.ended(out)
    return out


# ------------------------------------------------------------------------------------------------- bias record

def _key(state, condition):
    """What a bias value belongs to: the register codes and the condition (not its name)."""
    codes = {k: v for k, v in state.items() if k != 'bias'}
    return json.dumps([codes, condition['process'], float(condition['temp_c']), condition['supplies']], sort_keys=True)


def row(state, condition, bias, source):
    return {'corner': condition.get('corner') or None, 'process': condition['process'], 'temp_c': float(condition['temp_c']),
            'supplies': dict(condition['supplies']), 'state': {k: v for k, v in state.items() if k != 'bias'}, 'bias': dict(bias),
            'source': source}


def nominal(facts, condition):
    """Is a normalized condition the one the design was sized at?  Its bias is the design's own."""
    return (condition['process'] == facts['process'] and float(condition['temp_c']) == float(facts['temp_c'])
            and all(float(condition['supplies'][k]) == float(v) for k, v in facts['supplies'].items()))


class Record:
    """The bias values of one design at the conditions of a run, in ``path`` (written after every new value)."""

    def __init__(self, path, facts, rows=()):
        self.path, self.facts = Path(path), facts
        self.rows = {_key(r['state'], r): dict(r) for r in rows}

    @classmethod
    def read(cls, path, facts):
        try:
            doc = read_json(path)
            if doc['schema'] != SCHEMA:
                raise BiasError('%s is not a bias record (%s)' % (path, SCHEMA))
            if doc['design_id'] != facts['design_id']:
                raise BiasError('the bias record %s belongs to another design (%s, not %s)' % (path, doc['design_id'], facts['design_id']))
            return cls(path, facts, doc['rows'])
        except (OSError, KeyError, TypeError) as exc:
            raise BiasError('the bias record %s cannot be read (%s: %s)' % (path, type(exc).__name__, exc)) from exc

    def write(self):
        write_json(self.path, {'schema': SCHEMA, 'design_id': self.facts['design_id'], 'method': METHOD,
                               'variables': sorted(self.facts['bias']), 'rows': list(self.rows.values())})

    def get(self, point):
        """The bias of a normalized point ({} for a design without a bias voltage); None when the record has none."""
        if not self.facts['bias']:
            return {}
        if nominal(self.facts, point['condition']):
            return dict(point['state']['bias'])
        found = self.rows.get(_key(point['state'], point['condition']))
        return None if found is None else dict(found['bias'])

    def add(self, point, bias, source):
        """Keep a value (the name of the condition with it) and write the record."""
        self.rows[_key(point['state'], point['condition'])] = row(point['state'], point['condition'], bias, source)
        self.write()


class Bias:
    """The bias of the points of a run on a design: from its record, else through the mirror, which is then recorded.
    ``entry``: as for ``Mirror``; without ``measure`` nothing is measured and a missing value is a ``BiasError``."""

    def __init__(self, record, facts, base=None, *, entry=None, measure=True, runner=None):
        self.record, self.facts, self.base = record, facts, base
        self.entry, self.measure, self.runner, self._mirror = entry, measure, runner, None

    def of(self, point):
        """The point with the bias of its condition."""
        have = self.record.get(point)
        source = 'design'
        if have is None:
            condition = point['condition']
            where = '%s (%s, %g C, %s) at main code %s' % (condition['corner'] or 'the condition', condition['process'], condition['temp_c'],
                                                           ', '.join('%s %g V' % kv for kv in sorted(condition['supplies'].items())),
                                                           point['state'].get('main'))
            if not self.measure:
                raise BiasError('no bias value for %s in %s: the post-layout netlist is driven with the values of the run on the '
                                'design (run the plan on the design first, or name its bias.json with --bias)' % (where, self.record.path))
            have, source = self._map(point, where)
        if self.facts['bias'] and self.record.rows.get(_key(point['state'], point['condition'])) is None:
            self.record.add(point, have, source)
        return dict(point, state=dict(point['state'], bias=have)) if have else point

    def _map(self, point, where):
        """(bias, source) of a point the record has no value for."""
        if bias_device(read_json(Path(self.facts['design_dir']) / 'graph.json')) is None:
            return dict(point['state']['bias']), 'design (no device is biased by it)'
        others = sorted(set(self.facts['bias']) - {'VDC'})
        if others:
            raise BiasError('no method for the bias %s at %s' % (', '.join(others), where))
        if self._mirror is None:
            self._mirror = Mirror(self.facts['project'], self.facts['design_dir'], self.base, entry=self.entry, runner=self.runner)
        register = self._mirror.tail_register
        condition = point['condition']
        value = self._mirror.map(point['state']['bias']['VDC'], condition['process'], condition['temp_c'], condition['supplies']['VDD'],
                                 tail=point['state'].get(register) if register else None)
        return {'VDC': value}, 'mirror'
