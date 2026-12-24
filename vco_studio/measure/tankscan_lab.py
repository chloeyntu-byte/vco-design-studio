"""Tank scan through the Tank Scan Lab engine.

The analysis is Tank Scan Lab's own code (``caplab.tank_scan.analyze_point`` and ``caplab.loss_native``, imported
read-only from ``tools.caplab`` in config/site.json). Tank Scan Lab measures a canvas through native Maestro; a
generated design here is a Spectre netlist, so this module builds the same native data from the netlist:

* every top-level element of the VCO subckt belongs to one *module* (category): tank inductor/transformer, main bank,
  aux bank, core devices, fixed capacitors, other (bias R, ...), common-mode/tail inductors, merge wires;
* every module gets a 0 V series probe on each boundary net (a net it shares with another module, a fixture port or
  the outside world; AC-grounded nets carry no power and are skipped);
* the drain port P/N (and, for a transformer-coupled core with its gates on another winding, port 2 = P2/N2 on the
  gates) gets Tank Scan Lab's DC-blocked 50 ohm ground fixture and its independent 1 A excitations (P->N, into P,
  and with port 2 also P2->N2, into P2), each as one AC analysis;
* all requested bank codes run in ONE Spectre process (``alter`` of the code/bias parameters, a DC per code), first a
  coarse sweep (gm reference point f_ref plus a log window), then a second process with 13 points within +-0.6 % of
  every resonance found (Tank Scan Lab's "Refine sweep at each f0").

Tank Scan Lab then reconstructs the floating 1 A P-N drive, the per-module admittances (Tellegen; the module sum must
equal the port admittance), f0 (Im Z11 = 0 of the complete circuit, port 2 open, the parallel resonance with the
largest margin), Rp(LC), Rp(LC+loading), G_neg (low-frequency terminal gm cancelled), margin, gm*Rp, gm*Z21 and the
loss share of each module. The result of every code is mapped onto the vco.loopgain.v3 keys the flow uses
(f_hz, Rp_diff_ohm, margin, gm_Z21_ext, ...) and keeps the full breakdown under ``tsl``.
"""
from __future__ import annotations

import copy
import math
import os
import re
import shutil
import time
from pathlib import Path

from ..kernel.common import read_json, write_json

SCHEMA = 'vco.tankscan_lab.v1'
F_REF = 10e6                      # Tank Scan Lab default gm reference frequency
GROUND = {'0', 'gnd!'}
CATEGORIES = ('tank_inductor', 'array_main', 'array_aux', 'core', 'bias', 'fixed_cap', 'other', 'cm_inductor', 'merge')
COMMON_API = (1, 1)               # Tank Scan Lab API with common-node measurement nets (plan extra_nets)
PORT_LABELS = ('CAL_P', 'CAL_N', 'CAL_P2', 'CAL_N2')
LOCK = None                       # lock command prefix (autosize sets it, like loopgain.LOCK)


class ScanError(RuntimeError):
    pass


def caplab(name):
    """A Tank Scan Lab / Cap Array Lab module, imported read-only from the configured installation."""
    from ..kernel.exttools import module as _module
    return _module('caplab', 'caplab.' + name)


def scan_engine(ex=None):
    """Tank-scan engine of the flow: 'tank-scan-lab' (default; Tank Scan Lab analysis of native
    Spectre AC, tools.caplab) or 'legacy' (vco_studio.loopgain gm-cancelled AC). $VCO_SCAN_ENGINE or site
    'scan_engine' overrides; a missing Tank Scan Lab installation falls back to legacy."""
    choice = getattr(ex, 'scan_engine', None) or os.environ.get('VCO_SCAN_ENGINE')
    if not choice:
        from ..kernel import site
        choice = site.load().get('scan_engine') or 'tank-scan-lab'
    if choice == 'tank-scan-lab':
        try:
            caplab('tank_scan')
        except Exception:
            return 'legacy'
    return choice


def engine_identity():
    from ..kernel.exttools import source as _source
    return [_source(caplab(n)) for n in ('tank_scan', 'loss_native', 'resonance', 'twoport')]


# ----------------------------------------------------------------------------------------------------- netlist model

def parse_elements(lines, top_start, top_end):
    """Top-level elements of the VCO subckt: name, nodes, master, rest; mutual inductors carry their inductors."""
    out = []
    for i in range(top_start + 1, top_end):
        s = lines[i].strip()
        if not s or s.startswith('//') or s.startswith('*'):
            continue
        if s.endswith('\\'):
            raise ScanError('line continuation in the top subckt is not supported: %s' % s)
        m = re.match(r'^(\S+)\s+\(([^)]*)\)\s+(\S+)(.*)$', s)
        if m:
            out.append({'line': i, 'name': m.group(1), 'nodes': m.group(2).split(), 'master': m.group(3), 'rest': m.group(4)})
            continue
        m = re.match(r'^(\S+)\s+mutual_inductor\b(.*)$', s)
        if m:
            kv = dict(re.findall(r'(\w+)=(\S+)', m.group(2)))
            out.append({'line': i, 'name': m.group(1), 'nodes': [], 'master': 'mutual_inductor', 'rest': m.group(2),
                        'ind': [kv.get('ind1'), kv.get('ind2')]})
            continue
        raise ScanError('unparsed line in the top subckt: %s' % s)
    return out


def classify(elements, roles, core_names, port_nets):
    """element name -> category (CATEGORIES). Inductors, their series/parallel loss resistors (RSL<x>/RPL<x> of L<x>)
    and mutual couplings form clusters; a cluster touching a port net is the tank inductor/transformer, any other
    cluster (tail / 2f / common-mode inductors) is cm_inductor."""
    byname = {e['name']: e for e in elements}
    parent = {}

    def root(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        parent[root(a)] = root(b)
    inductors = {e['name'] for e in elements if e['master'] == 'inductor' or roles.get(e['name']) == 'ind'}
    members = set(inductors)
    for e in elements:
        if e['master'] == 'mutual_inductor':
            members.add(e['name'])
            for ind in e['ind']:
                if ind in byname:
                    union(e['name'], ind)
        m = re.match(r'^RP?S?L(\w+)$', e['name'])
        if m and ('L' + m.group(1)) in inductors and (e['master'] == 'resistor' or roles.get(e['name']) == 'res'):
            members.add(e['name'])
            union(e['name'], 'L' + m.group(1))
    clusters = {}
    for n in members:
        clusters.setdefault(root(n), []).append(n)
    cat = {}
    for names in clusters.values():
        touch = {x for n in names for x in byname[n]['nodes']} & set(port_nets)
        for n in names:
            cat[n] = 'tank_inductor' if touch else 'cm_inductor'
    for e in elements:
        n = e['name']
        if n in cat:
            continue
        if n in core_names and n.startswith('MB'):
            cat[n] = 'bias'                   # bias/tail current device: a load of the tank, not part of the gm core
        elif n in core_names:
            cat[n] = 'core'
        elif re.match(r'^CT_R3_main\b', e['master']):
            cat[n] = 'array_main'
        elif re.match(r'^CT_R3_\w+$', e['master']):
            cat[n] = 'array_aux'
        elif n.startswith('TSLWIRE_'):
            cat[n] = 'merge'
        elif e['master'] == 'capacitor' or roles.get(n) == 'cap':
            cat[n] = 'fixed_cap'
        else:
            cat[n] = 'other'
    return cat


def tsl_role(category, touches_port):
    if category == 'core':
        return 'gm'
    if category == 'tank_inductor':
        return 'inductor'
    if category in ('array_main', 'array_aux') and touches_port:
        return 'array'
    return 'load'


def _ac_ground_nets(tb_lines):
    """Testbench nets held by an ideal source to ground (no AC voltage: no power, no probe needed)."""
    out = set(GROUND)
    for line in tb_lines:
        m = re.match(r'^\S+\s+\((\S+)\s+(\S+)\)\s+vsource\b', line)
        if m and m.group(2) in GROUND and 'mag=' not in line:
            out.add(m.group(1))
    return out


def design_model(gen, merge_rule=True):
    """Ports, merges, modules and probes of a generated design (no simulation)."""
    from . import loopgain as lg
    gen = Path(gen)
    project = read_json(gen / 'project.json')
    graph = read_json(gen / 'graph.json')
    binding = project['binding'] if isinstance(project['binding'], dict) else read_json(gen / 'binding.json')
    tb_raw = (gen / 'tb.scs').read_text().splitlines()
    circuit = (gen / 'circuit.scs').read_text()
    top = graph['name']
    lines = circuit.splitlines()
    top_start = next(i for i, l in enumerate(lines) if l.startswith('subckt ' + top + ' '))
    top_end = next(i for i in range(top_start + 1, len(lines)) if lines[i].startswith('ends'))
    sub_ports = lines[top_start].split()[2:]
    tb = lg._strip_tb('\n'.join(tb_raw))
    inst, portmap = lg._dut_map(tb, circuit, top)
    roles = {i['name']: i['role'] for i in graph['instances']}
    core = [i for i in graph['instances'] if i['role'] in ('nmos', 'pmos')]
    core_names = {i['name'] for i in core}
    order = {r: binding['roles'][r].get('netlist_terminal_order', ['d', 'g', 's', 'b'])
             for r in ('nmos', 'pmos') if r in binding.get('roles', {})}
    elements = parse_elements(lines, top_start, top_end)
    devices = {}
    for e in elements:
        if e['name'] in core_names:
            x = next(i for i in core if i['name'] == e['name'])
            o = (binding.get('roles', {}).get(x.get('binding_role') or '') or {}).get('netlist_terminal_order') \
                or order.get(roles[e['name']], ['d', 'g', 's', 'b'])
            devices[e['name']] = {'role': roles[e['name']], 'term': dict(zip(o, e['nodes']))}
    pair = [n for n in devices if not n.startswith('MB')]
    ref = sorted(pair, key=lambda n: (devices[n]['term']['d'] not in ('OUTP', 'OUTN'), devices[n]['role'], n))[:2]
    if len(ref) < 2:
        raise ScanError('no cross-coupled pair found')
    p_node, n_node = devices[ref[0]]['term']['d'], devices[ref[1]]['term']['d']
    acg0 = _ac_ground_nets(tb)
    quiet0 = {p for p in sub_ports if portmap.get(p) in acg0} | GROUND
    common = sorted({devices[n]['term']['s'] for n in pair if devices[n]['term'].get('s') not in quiet0})
    if common and api_version() < COMMON_API:
        # the gm split uses the cross terms of the core admittance on the measurement nets; a pair whose sources sit on
        # a common node that is not AC ground (Hegazi tail/top/voltage) needs that node as a measurement net (Tank Scan
        # Lab API 1.1 'extra_nets'); without it the node's common-mode degeneration folds into the cross terms (gm
        # read ~1/2, no valid margin): legacy scan
        raise ScanError('core sources on a non-AC-ground node (%s) need Tank Scan Lab API >= 1.1 (common nodes); use '
                        'the legacy scan' % ','.join(common))
    drains = sorted({devices[n]['term']['d'] for n in pair})
    merges = []
    if len(drains) > 2:
        from ..kernel.generator import ic_rule
        rule = ic_rule(project['family'], project.get('variant'), project.get('naming', 'v1')) if merge_rule else {}
        if not rule:
            raise ScanError('multi-core without a mode rule (recipe ic_rule): use the legacy scan with an HB phase merge')
        sign = {k.replace(inst + '.', '').replace('DUT.', ''): v[1] for k, v in rule.items()}
        for d in [d for d in drains if d not in (p_node, n_node)]:
            if d not in sign or p_node not in sign:
                raise ScanError('no mode rule for node %s of family %s' % (d, project['family']))
            merges.append({'node': d, 'to': p_node if sign[d] == sign[p_node] else n_node, 'source': 'mode rule'})
    label = {p_node: 'CAL_P', n_node: 'CAL_N'}
    for m_ in merges:
        label[m_['node']] = label[m_['to']]
    ga, gb = devices[ref[0]]['term']['g'], devices[ref[1]]['term']['g']
    # gates on the opposite drains (directly or through a merged node): one port; otherwise port 2 on the gates.
    # P2 = gate of the N-drain device (in phase with P for positive feedback), N2 = gate of the P-drain device.
    port2 = not (label.get(ga) == 'CAL_N' and label.get(gb) == 'CAL_P')
    if port2:
        if ga in label or gb in label or ga == gb:
            raise ScanError('gates %s/%s are neither on the opposite drains nor on a separate port' % (ga, gb))
        label[gb], label[ga] = 'CAL_P2', 'CAL_N2'
    port_nodes = {'CAL_P': p_node, 'CAL_N': n_node}
    if port2:
        port_nodes.update(CAL_P2=gb, CAL_N2=ga)
    extra = []
    for k, x in enumerate(common):
        # common source node(s) of the core: an extra measurement net with its own excitation (API 1.1); the fixture
        # current is removed in the reconstruction, so the node stays open as in the circuit
        if x in label:
            raise ScanError('common node %s is already a port net' % x)
        lab = 'CAL_X%d' % (k + 1)
        label[x] = lab
        port_nodes[lab] = x
        extra.append(lab)
    for k, m_ in enumerate(merges):
        elements.append({'line': None, 'name': 'TSLWIRE_%d' % k, 'nodes': [m_['node'], m_['to']], 'master': 'dcblock',
                         'rest': ''})
    cat = classify(elements, roles, core_names, set(label))
    groups = {}
    for e in elements:
        groups.setdefault(cat[e['name']], []).append(e)
    acg = _ac_ground_nets(tb)
    quiet = {p for p in sub_ports if portmap.get(p) in acg} | GROUND
    touched = {}
    for g, els in groups.items():
        for e in els:
            for x in e['nodes']:
                touched.setdefault(x, set()).add(g)
    probes = []
    for g in [c for c in CATEGORIES if c in groups]:
        nets = sorted({x for e in groups[g] for x in e['nodes']})
        for x in nets:
            if x in quiet:
                continue
            if x in label or x in sub_ports or len(touched[x]) > 1:
                k = len(probes)
                probes.append({'instance': g, 'net': label.get(x, x), 'node': x, 'name': 'TSLP%d' % k,
                               'iso': 'tslx%d' % k})
    module_role = {g: tsl_role(g, any(x in label for e in els for x in e['nodes'])) for g, els in groups.items()}
    return {'gen': str(gen), 'project': project, 'graph_name': top, 'lines': lines, 'top_start': top_start,
            'top_end': top_end, 'sub_ports': sub_ports, 'inst': inst, 'portmap': portmap, 'tb': tb, 'tb_raw': tb_raw,
            'devices': devices, 'reference_pair': ref, 'port': [p_node, n_node], 'port2': port2, 'extra_nets': extra,
            'port_nodes': port_nodes, 'merges': merges, 'elements': elements, 'category': cat,
            'groups': {g: [e['name'] for e in els] for g, els in groups.items()}, 'probes': probes,
            'module_role': module_role}


def save_name(model, node):
    tbn = model['portmap'].get(node)
    return tbn if tbn is not None else '%s.%s' % (model['inst'], node)


def build_circuit(model):
    """The VCO subckt with the module probes, merge wires and the port fixture (the analysis drive)."""
    lines = list(model['lines'])
    iso = {}
    for p in model['probes']:
        iso[(p['instance'], p['node'])] = p['iso']
    cat = model['category']
    for e in model['elements']:
        if e['line'] is None or not e['nodes']:
            continue
        g = cat[e['name']]
        nodes = [iso.get((g, x), x) for x in e['nodes']]
        lines[e['line']] = '%s (%s) %s%s' % (e['name'], ' '.join(nodes), e['master'], e['rest'])
    extra = []
    for e in model['elements']:
        if e['line'] is None:
            g = cat[e['name']]
            # ideal AC short, DC open (Spectre dcblock): the cores keep their own DC points; a huge capacitor instead
            # loses the module-sum precision (Tellegen check) at GHz
            extra.append('%s (%s) dcblock' % (e['name'], ' '.join(iso.get((g, x), x) for x in e['nodes'])))
    for p in model['probes']:
        extra.append('%s (%s %s) vsource dc=0' % (p['name'], p['node'], p['iso']))
    nodes = model['port_nodes']
    for j, lab in enumerate(port_labels(model)):
        extra += ['TSLR%d (%s tslf%d) resistor r=50' % (j, nodes[lab], j), 'TSLC%d (tslf%d 0) dcblock' % (j, j)]
    extra += ['TSLI0 (%s %s) isource dc=0 mag=TSL_M0' % (nodes['CAL_N'], nodes['CAL_P']),
              'TSLI1 (0 %s) isource dc=0 mag=TSL_M1' % nodes['CAL_P']]
    if model['port2']:
        extra += ['TSLI2 (%s %s) isource dc=0 mag=TSL_M2' % (nodes['CAL_N2'], nodes['CAL_P2']),
                  'TSLI3 (0 %s) isource dc=0 mag=TSL_M3' % nodes['CAL_P2']]
    base = 4 if model['port2'] else 2
    for k, lab in enumerate(model.get('extra_nets') or []):
        extra.append('TSLI%d (0 %s) isource dc=0 mag=TSL_M%d' % (base + k, nodes[lab], base + k))
    end = model['top_end']
    return '\n'.join(lines[:end] + extra + lines[end:]) + '\n'


def port_labels(model):
    """Measurement nets in matrix order: P, N, [P2, N2], X1..Xk (Tank Scan Lab loss_native.net_labels)."""
    return ['CAL_P', 'CAL_N'] + (['CAL_P2', 'CAL_N2'] if model['port2'] else []) + list(model.get('extra_nets') or [])


def api_version():
    try:
        v = str(getattr(caplab('tank_scan'), 'API_VERSION', '0') or '0')
        return tuple(int(x) for x in v.split('.')[:2])
    except Exception:
        return (0, 0)


def _fmt(v):
    return '%.12g' % v


def build_tb(model, blocks, saves):
    """Testbench: one DC + 2 (4 with port 2) AC analyses per block; a block = (tag, {param: value}, [freqs])."""
    nmodes = len(port_labels(model))
    out = [l for l in model['tb'] if not re.match(r'^\S+\s+(dc|dcOpInfo)\b', l) and not l.startswith('dcOpInfo')]
    out.append('parameters ' + ' '.join('TSL_M%d=%d' % (k, 1 if k == 0 else 0) for k in range(nmodes)))
    state = {k: (1 if k == 0 else 0) for k in range(nmodes)}
    n_alter = 0

    def alter(param, value):
        nonlocal n_alter
        n_alter += 1
        return 'tslalt%d alter param=%s value=%s' % (n_alter, param, _fmt(value) if isinstance(value, float) else value)
    for tag, params, freqs in blocks:
        for k, v in sorted(params.items()):
            out.append(alter(k, v))
        out.append('tsldc%s dc' % tag)
        vals = ' '.join(_fmt(f) for f in freqs)
        for mode in range(nmodes):
            want = {k: (1 if k == mode else 0) for k in range(nmodes)}
            for k in range(nmodes):
                if state[k] != want[k]:
                    out.append(alter('TSL_M%d' % k, want[k]))
                    state[k] = want[k]
            out.append('tsl%sm%d ac values=[%s]' % (tag, mode, vals))
    out.append('save ' + ' '.join(saves))
    return '\n'.join(out) + '\n'


def saves(model):
    tb_saves = [t for l in model['tb_raw'] if l.startswith('save ') for t in l.split()[1:] if not t.endswith(':oppoint')]
    nets = {p['node'] for p in model['probes']} | set(model['port_nodes'].values())
    out = list(dict.fromkeys(tb_saves + sorted(save_name(model, x) for x in nets)
                             + ['%s.%s:p' % (model['inst'], p['name']) for p in model['probes']]))
    return out


# ------------------------------------------------------------------------------------------------- run and parse

def _spectre(dest, circuit_text, tb_text, models, timeout_s):
    from ..kernel import site
    from ..kernel.runner import run_bounded, wrap_env
    dest.mkdir(parents=True)
    (dest / 'circuit.scs').write_text(circuit_text)
    shutil.copy2(models, dest / 'models.scs')
    (dest / 'tb.scs').write_text(tb_text)
    argv = [site.spectre(), '-64', 'tb.scs', '+mt=1', '-format', 'nutascii', '-raw', 'tsl.raw', '+log', 'spectre.log']
    cmd = wrap_env(argv, site.cadence_env(), 'tankscan-lab')
    if LOCK:
        cmd = list(LOCK) + list(cmd)
        timeout_s = timeout_s + 3600          # queueing for a shared slot is not solver time
    out = run_bounded(cmd, dest, timeout_s, dest / 'stdout.log', solver_kind='dc_ac')
    shutil.rmtree(dest / 'tb.ahdlSimDB', ignore_errors=True)
    if out['exit_code'] or out['stop_reason']:
        raise ScanError('spectre failed in %s (%s)' % (dest, out['stop_reason'] or out['exit_code']))
    return out


def read_nutascii(path):
    """Spectre nutascii raw file (full double precision; psfascii prints 6 digits) -> {analysis name: [point dict]}.
    Complex values 're,im' become complex, real values float; the sweep variable keeps its own name."""
    plots, name, nvars, npts, names, flags = {}, None, 0, 0, [], ''
    lines = Path(path).read_text(errors='replace').splitlines()
    i = 0
    while i < len(lines):
        l = lines[i]
        if l.startswith('Plotname:'):
            m = re.search(r"`([^']+)'", l)
            name = m.group(1) if m else l[9:].strip()
        elif l.startswith('Flags:'):
            flags = l.split(':', 1)[1].strip()
        elif l.startswith('No. Variables:'):
            nvars = int(l.split(':')[1])
        elif l.startswith('No. Points:'):
            npts = int(l.split(':')[1])
        elif l.startswith('Variables:'):
            names = []
            first = l.split(':', 1)[1].split()
            names.append(first[1])
            for k in range(1, nvars):
                names.append(lines[i + k].split()[1])
            i += nvars - 1
        elif l.startswith('Values:'):
            toks = []
            i += 1
            need = npts * (nvars + 1)
            while len(toks) < need and i < len(lines):
                toks += lines[i].split()
                i += 1
            pts = []
            for k in range(npts):
                row = toks[k * (nvars + 1) + 1:(k + 1) * (nvars + 1)]
                pt = {}
                for n, t in zip(names, row):
                    if ',' in t:
                        a, b = t.split(',')
                        pt[n] = complex(float(a), float(b))
                    else:
                        pt[n] = float(t)
                pts.append(pt)
            plots[name] = pts
            continue
        i += 1
    return plots


def _states(model, raw_file, tag, plots=None):
    """Per frequency: Tank Scan Lab loss sample (raw excitation states) and spectrum sample (DUT Y at the ports)."""
    labels = port_labels(model)
    nmodes = len(labels)
    base = 4 if model['port2'] else 2
    n_extra = nmodes - base
    plots = plots if plots is not None else read_nutascii(raw_file)
    raw = [[dict(pt, freq=pt['freq'].real if isinstance(pt['freq'], complex) else pt['freq'])
            for pt in plots.get('tsl%sm%d' % (tag, m), [])] for m in range(nmodes)]
    if any(len(r) != len(raw[0]) for r in raw) or not raw[0]:
        raise ScanError('incomplete AC data for block %s' % tag)
    if n_extra:
        # API 1.1 layout: (input, input2, pins) keys, input3 key (extra-net voltages) and injection of each excitation
        layout = caplab('loss_native').state_layout(bool(model['port2']), n_extra)
    else:
        keys = (('input', 'input2', 'pins'), ('cm_input', 'cm_input2', 'cm_pins'),
                ('p2_input', 'p2_input2', 'p2_pins'), ('p2cm_input', 'p2cm_input2', 'p2cm_pins'))
        sources = {0: (1, -1, 0, 0), 1: (1, 0, 0, 0), 2: (0, 0, 1, -1), 3: (0, 0, 1, 0)}
        layout = [(keys[m], None, sources[m][:nmodes]) for m in range(nmodes)]
    twoport = caplab('twoport')
    linalg = caplab('linalg')
    loss, spec = [], []
    for i in range(len(raw[0])):
        f = raw[0][i]['freq']
        item = {'frequency_Hz': f}
        vmat, jmat = [], []
        for m in range(nmodes):
            pt = raw[m][i]
            if abs(pt['freq'] - f) > 1e-9 * f:
                raise ScanError('excitation frequency grids differ')

            def v(node):
                return complex(pt[save_name(model, node)])
            vs = [v(model['port_nodes'][l]) for l in labels]
            km, k3, src = layout[m]
            item[km[0]] = [vs[0].real, vs[0].imag, vs[1].real, vs[1].imag]
            if model['port2']:
                item[km[1]] = [vs[2].real, vs[2].imag, vs[3].real, vs[3].imag]
            if n_extra:
                item[k3] = [x for z in vs[base:] for x in (z.real, z.imag)]
            pins = {}
            for k, p in enumerate(model['probes']):
                vv, ii = v(p['node']), complex(pt['%s.%s:p' % (model['inst'], p['name'])])
                pins[str(k)] = [vv.real, vv.imag, ii.real, ii.imag]
            item[km[2]] = pins
            vmat.append(vs)
            jmat.append([src[n] - vs[n] / 50.0 for n in range(len(labels))])
        # DUT admittance at the ports: Y V_k = J_k for every excitation k  ->  V^T Y^T = J^T
        yt = linalg.solve(vmat, jmat)
        if yt is None:
            raise ScanError('port admittance not identified at %.6g Hz' % f)
        y = [[yt[c][r] for c in range(len(labels))] for r in range(len(labels))]
        # one-port / port-2 keys with the common nodes open (Kron reduction); the full matrix as Y_full (API 1.1)
        y4 = linalg.kron_reduce(y, list(range(base))) if n_extra else y
        if y4 is None:
            raise ScanError('common nodes have no admittance to the circuit at %.6g Hz' % f)
        if model['port2']:
            row = twoport.row_fields(y4)
        else:
            row = {}
            for (r, c), ij in zip(((0, 0), (0, 1), (1, 0), (1, 1)), ('11', '12', '21', '22')):
                row['Y%s_G_S' % ij], row['Y%s_B_S' % ij] = y4[r][c].real, y4[r][c].imag
        if n_extra:
            row['Y_full'] = [[y[a][b].real, y[a][b].imag] for a in range(nmodes) for b in range(nmodes)]
            row['Y_full_nets'] = labels
        row['frequency_Hz'] = f
        loss.append(item)
        spec.append(row)
    return loss, spec


API_MAJOR = '1'


def analyze(spectrum, loss, plan_, roles, sweep_start, identity=None):
    """Tank Scan Lab analysis of one point: the versioned public entry analyze_samples (API_VERSION 1.x: adds the module
    records with the single-port Q of each side) when present, else analyze_point (pre-1.0 installations). Returns
    (analyze_point result, {module: module record} or {}, api version or None)."""
    tank = caplab('tank_scan')
    ver = str(getattr(tank, 'API_VERSION', '') or '')
    if ver.split('.')[0] == API_MAJOR and hasattr(tank, 'analyze_samples'):
        out = tank.analyze_samples(spectrum, loss, plan_, roles, 'active', sweep_start=sweep_start, identity=identity)
        return out['result'], {m.get('module'): m for m in out.get('modules') or []}, ver
    return tank.analyze_point(spectrum, loss, plan_, roles, 'active', sweep_start), {}, None


def plan(model):
    return {'probes': [{k: p[k] for k in ('instance', 'net', 'name', 'node')} for p in model['probes']],
            'instances': [{'id': g, 'kind': 'module'} for g in model['groups']],
            'port_fixture': 'ground_50ohm_each', 'port2': bool(model['port2']),
            **({'extra_nets': list(model['extra_nets'])} if model.get('extra_nets') else {})}


def _merge(a, b):
    out = {s['frequency_Hz']: s for s in a}
    for s in b:
        out.setdefault(s['frequency_Hz'], s)
    return [out[f] for f in sorted(out)]


def code_params(project, codes):
    """tb parameter values per main code (the code, a tracking aux, a bias table) and the circuit of each code; a code
    whose circuit differs from the first one cannot share the Spectre process."""
    from ..kernel.generator import make_graph, emit_tb, emit_circuit
    out = {}
    for code in codes:
        p = copy.deepcopy(project)
        p['registers']['main']['value'] = int(code)
        graph, resolved = make_graph(p)
        params = {}
        for line in emit_tb(graph, resolved).splitlines():
            if line.startswith('parameters '):
                for k, v in re.findall(r'(\w+)=(\S+)', line):
                    params[k] = v
        out[code] = {'params': params, 'circuit': emit_circuit(graph, resolved['binding']), 'project': resolved}
    return out


def _dc_power(vals, project):
    """Supply power (mW) of the DC point (same sources and sign as simulator.dc_power_mw)."""
    vals = {k: (v.real if isinstance(v, complex) else v) for k, v in (vals or {}).items()}
    p = project['parameters']
    sources = {'VDD_SRC:p': float(p['vdd']), 'VBIAS_SRC:p': float(p['vdc'])}
    for reg, c in project['registers'].items():
        for b in range(c['bits']):
            sources['V_' + reg + '_' + str(b) + ':p'] = float(p['vdd']) * ((c['value'] >> b) & 1)
    if 'VDD_SRC:p' not in vals:
        return None
    return sum(-v * vals.get(k, 0.0) * 1000 for k, v in sources.items())


def _breakdown(res, model, mrec=None):
    """Per category at f0: G, B, share of G_loss, C (B>0) or L (B<0), in-circuit Q = |B|/G (differential, drive of the
    complete circuit); the core's G includes its G_neg (gm cancelled, i.e. its loading)."""
    f0 = res.get('f0_Hz')
    w = 2 * math.pi * f0 if f0 else None
    out = {}
    for c in res.get('contributions') or []:
        g, b = c.get('G_S'), c.get('B_S')
        item = {'role': c.get('role'), 'G_S': g, 'B_S': b, 'share_pct': c.get('share_pct'),
                # lossless parts (ideal capacitors, G ~ 0 at numerical precision) have no meaningful Q
                'Q': (abs(b) / g) if (g and b is not None and g > 1e-9 * abs(b)) else None,
                'C_F': (b / w) if (w and b and b > 0) else None,
                'L_H': (-1 / (w * b)) if (w and b and b < 0) else None}
        rec = (mrec or {}).get(c['module']) or {}
        item.update(Q_single_port1=rec.get('Q_single_port1'), Q_single_port2=rec.get('Q_single_port2'))
        if c.get('role') == 'gm':
            item.update(G_neg_S=c.get('G_neg_S'), gm_S=c.get('gm_S'), gload_S=c.get('gload_S'))
        out[c['module']] = item
    return out


def compat(res, model, dc_power, ops, mrec=None):
    """Map a Tank Scan Lab point onto the vco.loopgain.v3 keys used by the flow (autosize/_presize/_equalize)."""
    ok = bool(res.get('available'))
    rp = res.get('Rp_loaded_ohm') if ok else None
    gm = res.get('gm_ref_S')
    if model['port2']:
        z21 = (res.get('Z21_off_ohm') or [None])[0]
        n_ratio = res.get('gate_ratio')
    else:
        z21, n_ratio = rp, 1.0
    gain = res.get('gain')
    modes = [{'f_hz': m.get('f0_Hz'), 'margin': m.get('margin')} for m in (res.get('modes') or [])]
    warn = res.get('warning')
    return {'schema': 'vco.loopgain.v3', 'engine': 'tank-scan-lab', 'generated_dir': model['gen'],
            'f_hz': res.get('f0_Hz'), 'port': model['port'], 'reference_pair': model['reference_pair'],
            'merged': [dict(m_, amp_ratio=1.0, phase_deg=0.0) for m_ in model['merges']],
            'valid': ok and bool(rp), 'warning': warn if ok else (res.get('reason') or 'tank scan unavailable'),
            'Rp_diff_ohm': rp, 'Zoff_at_f': [rp, 0.0] if rp else None, 'Zon_at_f': None,
            'G_loss_S': res.get('G_loss_S'), 'G_neg_S': res.get('G_neg_S'), 'margin': res.get('margin'),
            'evaluated_at': 'tank resonance (Im Z11 = 0, Tank Scan Lab)', 'modes': modes,
            'terminal_gm': {'core': {'gm_ext': gm, 'gmb_ext': 0.0}} if gm is not None else {},
            'dc_power_mw': dc_power, 'gate_drain_ratio': n_ratio,
            'gm_sum_ext_S': gm, 'gm_sum_op_S': sum(float(o.get('gm') or 0) for n, o in ops.items()
                                                    if model['devices'][n]['term']['d'] in
                                                    {model['port'][0]} | {m_['node'] for m_ in model['merges'] if m_['to'] == model['port'][0]}),
            'gm_Rp_ext': (gm * rp) if (gm is not None and rp) else None,
            'Z21_ohm': z21, 'gm_Z21_ext': gain, 'gm_Z21_op': None,
            'devices': ops, 'tsl': {k: v for k, v in res.items() if k not in ('gain_curve', 'contributions')},
            'breakdown': _breakdown(res, model, mrec),
            'note': 'Tank Scan Lab engine (caplab.tank_scan) on native Spectre AC of the netlist; definitions in '
                    'the Tank Scan Lab documentation.'}


def scan(project, output_dir, codes, f_hint, f_hint_hi=None, timeout_s=300, dec=60, refine=True, merge_rule=True,
         keep_raw=False):
    """Tank scan of the given main codes of a project in at most two Spectre processes. Returns
    {'codes': {code: loopgain-compatible dict}, 'model': {...}, 'runtime_s', 'processes'}; writes
    <output_dir>/tankscan_lab.json and <output_dir>/code<c>/loopgain.json."""
    from ..kernel.generator import generate
    from . import loopgain as lg
    t0 = time.time()
    dest = Path(output_dir).resolve()
    if dest.exists() and any(dest.iterdir()):
        raise FileExistsError('output exists and is not empty: %s' % dest)
    dest.mkdir(parents=True, exist_ok=True)
    codes = [int(c) for c in codes]
    p0 = copy.deepcopy(project)
    p0['registers']['main']['value'] = codes[0]
    generate(p0, dest / 'design')
    model = design_model(dest / 'design', merge_rule=merge_rule)
    per = code_params(project, codes)
    base = per[codes[0]]
    for c in codes[1:]:
        if per[c]['circuit'] != base['circuit']:
            raise ScanError('code %d changes the circuit (not only tb parameters); scan it separately' % c)
    circuit = build_circuit(model)
    hi = f_hint_hi or f_hint
    lo_f, hi_f = min(f_hint, hi) / 4.0, max(f_hint, hi) * 4.0
    n = max(8, int(math.ceil(dec * math.log10(hi_f / lo_f))))
    grid = [F_REF] + [lo_f * (hi_f / lo_f) ** (k / (n - 1)) for k in range(n)]

    def blocks(code_list, freqs_of):
        out, cur = [], dict(base['params'])
        for c in code_list:
            changed = {k: v for k, v in per[c]['params'].items() if cur.get(k) != v}
            cur.update(per[c]['params'])
            out.append(('c%d' % c, {k: float(v) if re.match(r'^[-+\d.eE]+$', v) else v for k, v in changed.items()},
                        freqs_of(c)))
        return out
    sv = saves(model)
    models = dest / 'design' / 'models.scs'
    _spectre(dest / 'pass1', circuit, build_tb(model, blocks(codes, lambda c: grid), sv), models, timeout_s)
    plots1 = read_nutascii(dest / 'pass1' / 'tsl.raw')
    pl = plan(model)
    data, results, procs = {}, {}, 1
    for c in codes:
        loss, spec = _states(model, None, 'c%d' % c, plots1)
        data[c] = (loss, spec)
        results[c] = analyze(spec, loss, pl, model['module_role'], grid[1], {'code': c})
    if refine:
        centers = {}
        for c in codes:
            r = results[c][0]
            fs = [m['f0_Hz'] for m in (r.get('modes') or []) if m.get('f0_Hz')] or ([r['f0_Hz']] if r.get('f0_Hz') else [])
            if not fs:
                # no resonance resolved on the coarse grid: refine every parallel-like crossing found
                fs = [x['frequency_Hz'] for x in caplab('resonance').find_resonances(data[c][1][1:]) if x.get('available')]
            pts = sorted({f * (1 + 0.006 * (k - 6) / 6) for f in fs for k in range(13)})
            centers[c] = [f for f in pts if not any(abs(f - g) <= 1e-9 * f for g in grid)]
        if any(centers.values()):
            todo = [c for c in codes if centers[c]]
            b2 = blocks(todo, lambda c: centers[c])
            _spectre(dest / 'pass2', circuit, build_tb(model, b2, sv), models, timeout_s)
            plots2 = read_nutascii(dest / 'pass2' / 'tsl.raw')
            procs = 2
            for c in todo:
                loss2, spec2 = _states(model, None, 'c%d' % c, plots2)
                loss, spec = _merge(data[c][0], loss2), _merge(data[c][1], spec2)
                data[c] = (loss, spec)
                results[c] = analyze(spec, loss, pl, model['module_role'], grid[1], {'code': c})
    out = {}
    names = list(model['devices'])
    for c in codes:
        r, mrec, api = results[c]
        dc = (plots1.get('tsldcc%d' % c) or [{}])[0]
        ops = {}           # device operating points: not in the nutascii raw file
        res = compat(r, model, _dc_power(dc, per[c]['project']), ops, mrec)
        res['dc_nodes'] = {k: v for k, v in dc.items() if not k.endswith(':p') and k != 'dummy'}
        res['tsl_api_version'] = api
        res['code'] = c
        res['codes'] = {k: v['value'] for k, v in per[c]['project']['registers'].items()}
        res['bias'] = {k: per[c]['project']['parameters'].get(k) for k in ('vdc', 'vdd')}
        res['samples'] = len(data[c][0])
        write_json(dest / ('code%d' % c) / 'loopgain.json', res)
        out[c] = res
    summary = {'schema': SCHEMA, 'engine': engine_identity(), 'codes': {str(c): {k: v for k, v in out[c].items() if k != 'devices'} for c in codes},
               'model': {k: model.get(k) for k in ('port', 'port2', 'extra_nets', 'port_nodes', 'reference_pair', 'merges', 'groups', 'module_role')},
               'probes': len(model['probes']), 'grid': {'f_ref_hz': F_REF, 'start_hz': lo_f, 'stop_hz': hi_f, 'points': n,
                                                         'refine': refine},
               'processes': procs, 'runtime_s': time.time() - t0}
    write_json(dest / 'tankscan_lab.json', summary)
    for d in (() if keep_raw else ('pass1', 'pass2')):
        # the raw file is large and fully summarized above (evidence CSV); keep logs and netlists
        (dest / d / 'tsl.raw').unlink(missing_ok=True)
        shutil.rmtree(dest / d / 'psf', ignore_errors=True)
    return {'codes': out, 'model': summary['model'], 'runtime_s': summary['runtime_s'], 'processes': procs,
            'path': str(dest / 'tankscan_lab.json')}
