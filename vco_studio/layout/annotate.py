"""Post-layout back-annotation v2 (api annotate_backend='rcannot'): rcannot values + annotate-netlist.

Flow (rc-annot README "Spectre annotation", "black boxes", "options"; rc-annot 319c3c9):
  1. the xRC run of verify(rcheck) also writes a CalibreView (rcx/xref/<cell>.calview): with -xcell the DSPF names
     the RF devices by layout instance (noxref); rcannot maps them back to the LVS source names through that
     CalibreView (``--calview FILE``), ``rcannot summary`` -> annotate/rc/. The magnetic black boxes (IND_*) are
     xcells of the run (rcheck.extract), so their pins are DSPF terminals (L_TAIL.P, L_TANK.CT, ...).
  2. nets, by role:
       tank  (rules r_limits.tank_nets)   ``values --r-rule star``: shunt C (diff pair) + one R per device terminal
       dc    (rules dc_nets + every top net whose high-current terminals form two groups)
                                          ``values --r-path NET=A>B``: shunt C + the path R between terminal group A
                                          and group B (other terminals floating) in series at A
                                            port net:    A = PORT:<net>, B = high-current device terminals
                                            no port:     A = current-source side (bias drain / magnetic pin),
                                                         B = gm side (gm module terminals)
       bank  (array internals with a switch branch: rules bank_bottom_net_regex BOT_P / BOT_N, or any internal net
              holding a bank switch S / D, bank_switch_terminal_regex; replicate_mcap net1 / net2)
                                          with the tank nets (rc-annot README, ``--tank``): ``values --r-rule
                                          star --mode diff``: shunt C + one R per terminal (cap
                                          bottom plate, switch S / D, bias resistor). Star, not r-path: these nets have
                                          3 terminals (scaled: CP.MINUS, MSW.S, RBP.PLUS), for which the star fit is exact
                                          (every pairwise R reproduced); with m copies (MSW_k, CP_k) each copy keeps
                                          its own branch, which an A>B path R would lump at one end (audit I-5)
       other (every other net: bank control / gate, bias, ...)
                                          shunt C only
     high-current terminal = rules ``dc_terminal_regex`` (gm S/D, MB/MBP S/D) or a pin of a magnetic black box.
  3. the TSV names are LVS-source (packaged schematic) paths: they are rewritten to the simulation netlist
     (circuit.scs) with the packaging map of vco_studio.schematic (modules GM_N / L_TANK dissolve, CT_MAIN -> ICT,
     CN -> C3, ...); a magnetic black-box pin stays as it is and ``annotate-netlist --map`` (map.txt, from the
     packaged graph) puts it on the circuit pins of the model elements on that port.
  4. ``rcannot annotate-netlist circuit.scs --scope <graph top> --ref-net <ground>`` -> annotate/circuit_pex.scs
     (C in the scope of the net, R by moving the terminal to net__rca; hierarchical nets clone their subckt).
  5. ``rcannot verify-netlist`` (rc-annot v1.1.0): every values item is realised in circuit_pex.scs -> ``verify``
     {ok, n_items, matched, missing, extra_rca}; a failure is a warning (annotate/verify_netlist.json).
Every rcannot warning (``--warnings-json``: star fit, xref, bbox pin; annotate-netlist report) and every name that could not be mapped is returned in
``warnings``; nothing is guessed.
"""
import json
import re
import subprocess
from pathlib import Path

_PIN = {'d': 'D', 'g': 'G', 's': 'S', 'b': 'B', 'p': 'PLUS', 'n': 'MINUS'}
_PIN_BULK = {'b': 'BULK'}          # three-terminal passives (mim: p n b)


class AnnotateError(Exception):
    pass


# ------------------------------------------------------------------------------------------- circuit.scs index

def scs_index(text):
    """{subckt: {'ports': [...], 'insts': {name: (nodes, master)}}} (+ '' for the top level)."""
    from .api import parse_subckts
    _, subs = parse_subckts(text)
    out = {}
    for name, s in subs.items():
        out[name] = {'ports': list(s['ports']), 'insts': {i['name']: (i['nodes'], i['master']) for i in s['insts']}}
    return out


# ------------------------------------------------------------------------------------------- name map

class NameMap(object):
    """LVS source (packaged graph, CDL / CalibreView names) -> simulation netlist (circuit.scs) names."""

    def __init__(self, packaged, spec, scs, top):
        from ..schematic import _path_normalizer
        self.pk = packaged
        self.subs = {s['name']: s for s in packaged.get('subcircuits', [])}
        self.mods = {m['name'] for m in spec.get('modules', [])}
        self.norm = _path_normalizer(packaged, spec)
        self.scs = scs
        self.top = top
        if top not in scs:
            raise AnnotateError('subckt %s not in circuit.scs (have %s)' % (top, ', '.join(sorted(scs))))

    @classmethod
    def from_generated(cls, generated):
        from ..schematic import prepare
        g = Path(generated)
        graph = json.loads((g / 'graph.json').read_text())
        binding = json.loads((g / 'binding.json').read_text())
        project = json.loads((g / 'project.json').read_text())
        prep = prepare(project['family'], project['variant'], graph=graph, binding=binding)
        if not prep['equivalence']['equivalent']:
            raise AnnotateError('packaged hierarchy is not equivalent to the graph')
        return cls(prep['packaged'], prep['spec'], scs_index((g / 'circuit.scs').read_text()), graph['name'])

    # -- packaged graph
    def pk_inst(self, parts):
        """(instance, cell graph that holds it) for a packaged path list, or (None, None)."""
        g, inst = self.pk, None
        for k, p in enumerate(parts):
            inst = next((i for i in g['instances'] if i['name'].upper() == p.upper()), None)
            if inst is None:
                return None, None
            if k < len(parts) - 1:
                if inst['role'] != 'subckt':
                    return None, None
                g = self.subs[inst['master']]
        return inst, g

    def kind(self, cdl_term):
        """'gm' | 'magnetic' | 'bias' | None: packaged module kind of the terminal's first path element."""
        if cdl_term.startswith('PORT:'):
            return None
        first = cdl_term.rsplit('.', 1)[0].split('/')[0]
        inst, _ = self.pk_inst([first])
        if inst is None or inst['role'] != 'subckt':
            return None
        k = self.subs[inst['master']].get('kind')
        return 'magnetic' if k == 'inductor' else k

    def magnetic_pins_on(self, top_net):
        """'L_TAIL.P', ... : pins of top-level magnetic black boxes on a top-level net (packaged graph)."""
        out = []
        for i in self.pk['instances']:
            if i['role'] == 'subckt' and self.subs[i['master']].get('kind') == 'inductor':
                out += ['%s.%s' % (i['name'], p) for p, n in sorted((i.get('nodes') or {}).items())
                        if str(n).upper() == top_net.upper()]
        return out

    def is_magnetic_pin(self, cdl_term):
        if cdl_term.startswith('PORT:') or '.' not in cdl_term:
            return False
        inst, _ = self.pk_inst(cdl_term.rsplit('.', 1)[0].split('/'))
        return inst is not None and inst['role'] == 'subckt' and self.subs[inst['master']].get('kind') == 'inductor'

    def dissolved_magnetic_pin(self, cdl_term):
        """A pin of a top-level magnetic black box whose module the simulation netlist dissolves into elements."""
        if not self.is_magnetic_pin(cdl_term):
            return False
        parts = cdl_term.rsplit('.', 1)[0].split('/')
        own = self._norm_parts(parts)
        scope = self.scs_scope(own[:-1]) if own else None
        return not (own and scope is not None and own[-1] in self.scs[scope]['insts'])

    def magnetic_map(self):
        """{'L_TAIL.P': ['RSLT.PLUS', ...]}: every pin of a dissolved magnetic black box -> the circuit pins of the
        model elements on that port (``rcannot annotate-netlist --map``; DSPF terminals with -xcell black boxes)."""
        out = {}
        for i in self.pk['instances']:
            if i['role'] != 'subckt' or self.subs[i['master']].get('kind') != 'inductor':
                continue
            for p in self.subs[i['master']]['ports']:
                key = '%s.%s' % (i['name'], p['name'])
                if self.dissolved_magnetic_pin(key):
                    t = self.terminal(key)
                    if t:
                        out[key] = t
        return out

    # -- circuit.scs
    def scs_scope(self, parts):
        """circuit.scs subckt reached through instance path parts (from the top), or None."""
        cur = self.top
        for p in parts:
            hit = self.scs[cur]['insts'].get(p)
            if hit is None or hit[1] not in self.scs:
                return None
            cur = hit[1]
        return cur

    def scs_nodes(self, scope):
        b = self.scs[scope]
        nodes = list(b['ports'])
        for n, _m in b['insts'].values():
            nodes += n
        return {n.upper(): n for n in nodes}

    def _norm_parts(self, parts):
        p = self.norm('.'.join(parts))
        return [x for x in p.split('.') if x]

    def net(self, sch_net):
        """'CT_MAIN/IB0/net1' -> 'ICT/IB0/net1', 'MAIN_B0' -> 'main_B0'; None when the net is not in circuit.scs."""
        parts = sch_net.split('/')
        path = self._norm_parts(parts[:-1]) if len(parts) > 1 else []
        scope = self.scs_scope(path)
        if scope is None:
            return None
        local = self.scs_nodes(scope).get(parts[-1].upper())
        if local is None:
            return None
        return '/'.join(path + [local])

    def terminal(self, term):
        """CDL terminal -> list of circuit.scs terminals ('ICT/IB0/C3.PLUS', 'MN1.D', 'PORT:OUTP'); [] if unmapped."""
        if term.startswith('PORT:'):
            n = self.scs_nodes(self.top).get(term[5:].upper())
            return ['PORT:' + n] if n else []
        if '.' not in term:
            return []
        path, pin = term.rsplit('.', 1)
        parts = path.split('/')
        inst, holder = self.pk_inst(parts)
        if inst is None:
            return []
        if inst['role'] == 'subckt':
            sub = self.subs[inst['master']]
            port_net = next((p['name'] for p in sub['ports'] if p['name'].upper() == pin.upper()), None)
            if port_net is None:
                return []
            own = self._norm_parts(parts)
            scope = self.scs_scope(own[:-1]) if own else None
            if own and scope is not None and own[-1] in self.scs[scope]['insts']:
                return ['%s.%s' % ('/'.join(own), port_net)]         # the circuit keeps the subckt: its pin
            out = []                                                  # dissolved cell (magnetic module): its elements
            for d in sub['instances']:
                for t, n in (d.get('nodes') or {}).items():
                    if n == port_net:
                        out += self.terminal('%s/%s.%s' % (path, d['name'], self._pin_name(d, t)))
            return sorted(set(out))
        own = self._norm_parts(parts)
        scope = self.scs_scope(own[:-1])
        if scope is None or own[-1] not in self.scs[scope]['insts']:
            return []
        return ['%s.%s' % ('/'.join(own), pin.upper() if inst['role'] != 'subckt' else pin)]

    def on_net(self, term, net):
        """A two-terminal resistor terminal (``ICT/IB3/R1.PLUS``) whose pin is not on ``net`` (circuit.scs name) while
        its other pin is: the same terminal with the pin that is (LVS may swap the symmetric pins of a resistor, so
        the CalibreView pin name need not match the netlist order PLUS MINUS). Every other terminal unchanged."""
        if term.startswith('PORT:') or '.' not in term:
            return term
        path, pin = term.rsplit('.', 1)
        if pin not in ('PLUS', 'MINUS'):
            return term
        parts = path.split('/')
        scope = self.scs_scope(parts[:-1])
        hit = self.scs[scope]['insts'].get(parts[-1]) if scope is not None else None
        if hit is None or len(hit[0]) < 2 or not re.search(r'(?i)res|rpo|rnpo|binding_device', hit[1]):
            return term
        local = net.split('/')[-1].upper()
        nodes = [n.upper() for n in hit[0][:2]]
        k = 0 if pin == 'PLUS' else 1
        if nodes[k] != local and nodes[1 - k] == local:
            return '%s.%s' % (path, 'MINUS' if pin == 'PLUS' else 'PLUS')
        return term

    def _pin_name(self, dev, t):
        if dev['role'] == 'subckt':
            return t
        if t == 'b' and dev['role'] in ('cap', 'res'):
            return 'BULK'
        return _PIN.get(t, t.upper())


# ------------------------------------------------------------------------------------------- net roles / r-paths

def high_current(term, regex, nm):
    if term.startswith('PORT:'):
        return False
    return bool(regex and re.match(regex, term)) or nm.is_magnetic_pin(term)


def dc_path(row, regex, nm):
    """(A group, B group, why) of the DC path R of a net, or (None, None, why)."""
    terms = list(row.get('terminals') or [])
    ports = [t for t in terms if t.startswith('PORT:')]
    hi = [t for t in terms if high_current(t, regex, nm)]
    if ports and hi:
        return ports, hi, 'port %s -> %s' % (','.join(ports), ','.join(hi))
    if ports:
        return None, None, 'port but no high-current terminal'
    gm = [t for t in hi if nm.kind(t) == 'gm']
    src = [t for t in hi if t not in gm]
    if gm and src:
        return src, gm, 'current source %s -> gm %s' % (','.join(src), ','.join(gm))
    mag = [t for t in hi if nm.is_magnetic_pin(t)]
    rest = [t for t in hi if t not in mag]
    if mag and rest:
        return mag, rest, 'magnetic %s -> %s' % (','.join(mag), ','.join(rest))
    return None, None, 'one high-current group only'


BANK_SWITCH_TERMINAL_REGEX = r'(^|/)MSW(_\d+)?\.(S|D)$'
BANK_BOTTOM_NET_REGEX = r'/BOT_[PN]$'


def is_bank_net(row, lim):
    """An array-internal net (hierarchical name) that carries the switched-capacitor branch current: a bit's bottom
    plate net (rules ``bank_bottom_net_regex``, BOT_P / BOT_N) or any internal net holding a bank switch S / D
    (rules ``bank_switch_terminal_regex``, MSW / MSW_k; replicate_mcap net1 / net2). Audit I-5: C only on these
    nets misses the switch-branch R (Hegazi: amplitude +68 %, PN 5.8 dB optimistic against the full DSPF)."""
    name = row['sch_net']
    if '/' not in name or row.get('is_ground'):
        return False
    if re.search(lim.get('bank_bottom_net_regex') or BANK_BOTTOM_NET_REGEX, name):
        return True
    rx = lim.get('bank_switch_terminal_regex') or BANK_SWITCH_TERMINAL_REGEX
    return any(re.search(rx, t) for t in row.get('terminals') or [])


def plan_nets(summary, rules, nm):
    """{'tank': [rows], 'bank': [rows], 'dc': {net: (A, B, why)}, 'c_only': [rows], 'notes': {net: why}}"""
    lim = rules['r_limits']
    regex = lim.get('dc_terminal_regex')
    tank_names = {x.upper() for x in lim['tank_nets']}
    dc_names = {x.upper() for x in lim['dc_nets']}
    out = {'tank': [], 'bank': [], 'dc': {}, 'c_only': [], 'notes': {}}
    for row in summary['nets']:
        name = row['sch_net']
        top = '/' not in name
        if top and name.upper() in tank_names:
            out['tank'].append(row)
            continue
        if is_bank_net(row, lim):
            out['bank'].append(row)
            continue
        a, b, why = (None, None, '')
        if top:
            a, b, why = dc_path(row, regex, nm)
            if a is None and name.upper() in dc_names:
                bb = nm.magnetic_pins_on(name)
                out['notes'][name] = 'dc net %s: no R path (%s)%s' % (name, why, (
                    '; the DC current enters through %s, a magnetic black-box pin, which is not a DSPF terminal'
                    % ', '.join(bb)) if bb else '')
        if a is not None:
            out['dc'][name] = (a, b, why)
        if not row.get('is_ground'):
            out['c_only'].append(row)
    return out


# ------------------------------------------------------------------------------------------- TSV

def read_tsv(path):
    items = []
    for line in Path(path).read_text().splitlines():
        if not line.strip() or line.startswith('#'):
            continue
        f = (line.split('\t') + ['', '', '', ''])[:5]
        items.append({'kind': f[0], 'net': f[1], 'other': f[2], 'value': float(f[3]), 'note': f[4]})
    return items


def translate(items, nm):
    """CDL-named items -> circuit.scs-named items (+ warnings). R items keep their source terminals in
    ``terminals_source``; a terminal of a dissolved magnetic cell may become several circuit pins."""
    out, warn = [], []
    for it in items:
        net = nm.net(it['net'])
        if net is None:
            warn.append('%s %s: net not in the simulation netlist (skipped)' % (it['kind'], it['net']))
            continue
        x = dict(it, net=net, net_source=it['net'])
        if it['kind'] == 'CC':
            o = nm.net(it['other'])
            if o is None:
                warn.append('CC %s-%s: partner not in the simulation netlist (skipped)' % (it['net'], it['other']))
                continue
            x['other'] = o
        elif it['kind'] == 'R':
            src = [t for t in it['other'].split(',') if t]
            terms, bad = [], []
            for t in src:
                if nm.dissolved_magnetic_pin(t):
                    terms.append(t)           # annotate-netlist --map expands it to the model elements
                    continue
                m = [nm.on_net(x, net) for x in nm.terminal(t)]
                (terms.extend(m) if m else bad.append(t))
            if bad:
                warn.append('R %s: terminal(s) %s not in the simulation netlist' % (it['net'], ', '.join(bad)))
            if not terms:
                warn.append('R %s: no terminal left (R %.4g ohm skipped)' % (it['net'], it['value']))
                continue
            x['other'] = ','.join(sorted(set(terms), key=terms.index))
            x['terminals'] = x['other'].split(',')
            x['terminals_source'] = src
        out.append(x)
    return out, warn


def write_tsv(items, path, note=''):
    with open(str(path), 'w') as fh:
        fh.write('# kind\tnet\tother\tvalue\tnote\n# %s\n' % note)
        for it in items:
            fh.write('%s\t%s\t%s\t%.6e\t%s\n' % (it['kind'], it['net'], it['other'] or '-', it['value'],
                                                (it.get('note') or '').replace('\t', ' ')))


# ------------------------------------------------------------------------------------------- run

def _run(argv, log, timeout=1800):
    p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    text = p.stdout.decode(errors='replace')
    Path(log).write_text(' '.join(argv) + '\n' + text)
    if p.returncode != 0:
        raise AnnotateError('%s failed (rc %s): %s' % (' '.join(argv[1:3]), p.returncode, text[-800:]))
    return text


def _warn_json(path):
    """rcannot --warnings-json [{kind, item, msg}] -> 'kind item: msg' lines."""
    try:
        rows = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return []
    out = []
    for w in rows:
        if isinstance(w, dict):
            out.append('%s %s: %s' % (w.get('kind'), w.get('item'), w.get('msg')))
        else:
            out.append(str(w))
    return out


def verify_netlist(rcannot, netlist, values, scope, path_map, out):
    """``rcannot verify-netlist`` (rc-annot >= v1.1.0): every values item realised in the annotated netlist.
    Returns {ok (None: not run), n_items, matched, missing (count), extra_rca (count), file, argv}."""
    out = Path(out)
    f = out / 'verify_netlist.json'
    argv = [rcannot, 'verify-netlist', str(netlist), '--values', str(values), '--scope', scope, '--map', str(path_map),
            '--out', str(f)]
    try:
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=1800)
    except (OSError, subprocess.SubprocessError) as e:
        return {'ok': None, 'error': str(e), 'file': None, 'argv': argv}
    text = p.stdout.decode(errors='replace')
    (out / 'rcannot_verify.log').write_text(' '.join(argv) + '\n' + text)
    try:
        r = json.loads(f.read_text())
    except (OSError, ValueError):
        return {'ok': None, 'error': 'rc %s: %s' % (p.returncode, text[-300:].strip()), 'file': None, 'argv': argv}
    return {'ok': bool(r.get('ok')), 'n_items': r.get('n_items'), 'matched': r.get('matched'),
            'missing': len(r.get('missing') or []), 'extra_rca': len(r.get('extra_rca') or []), 'file': str(f),
            'argv': argv}


def run(rcannot, dspf, calview, generated, rules, out, ground='VSS', nm=None, nets=None):
    """The whole v2 flow in directory ``out``. ``nets``: annotate only these (schematic names, any case; default
    every net of the extraction). Returns the result fields (items, applied, warnings, rules, files, argv, nets,
    missing_nets). Raises AnnotateError on a tool failure."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    warnings, argvs = [], []
    d = str(Path(dspf).resolve())
    cv = ['--calview', str(Path(calview).resolve())] if calview else []
    if not calview:
        warnings.append('no CalibreView of the extraction: -xcell devices keep layout (noxref) names, their '
                        'terminals cannot be mapped (rebuild the job to extract with dspf,calview)')
    argv = [rcannot, 'summary', d, '--out', str(out / 'rc'), '--show', '0'] + cv + \
        ['--warnings-json', str(out / 'warnings_summary.json')]
    argvs.append(argv)
    _run(argv, out / 'rcannot_summary.log')
    warnings += _warn_json(out / 'warnings_summary.json')
    summary = json.loads((out / 'rc' / 'rc_summary.json').read_text())
    ground = (summary.get('meta') or {}).get('ground') or ground
    missing = []
    if nets is not None:
        want = {x.upper() for x in nets}
        have = {r['sch_net'].upper() for r in summary['nets']}
        missing = [x for x in nets if x.upper() not in have]
        summary = dict(summary, nets=[r for r in summary['nets'] if r['sch_net'].upper() in want])
    nm = nm or NameMap.from_generated(generated)
    plan = plan_nets(summary, rules, nm)
    tsvs = []
    star = plan['tank'] + plan['bank']      # rc-annot README: array internals (BOT_*, switch D/S nets) go with the tank
    if star:
        argv = [rcannot, 'values', str(out / 'rc' / 'rc_summary.json'), '--nets', ','.join(r['net'] for r in star),
                '--mode', 'diff', '--r-rule', 'star', '--pex', d, '--out', str(out / 'tank.tsv')] + cv + \
            ['--warnings-json', str(out / 'warnings_tank.json')]
        argvs.append(argv)
        _run(argv, out / 'rcannot_values_tank.log')
        warnings += _warn_json(out / 'warnings_tank.json')
        tsvs.append(out / 'tank.tsv')
    rest = [r['net'] for r in plan['c_only']] + [r['net'] for r in summary['nets']
                                                 if r.get('is_ground') and r['sch_net'] in plan['dc']]
    if rest:
        argv = [rcannot, 'values', str(out / 'rc' / 'rc_summary.json'), '--nets', ','.join(rest), '--pair', 'none',
                '--mode', 'diff', '--pex', d, '--out', str(out / 'rest.tsv')] + cv + \
            ['--warnings-json', str(out / 'warnings_rest.json')]
        rows = {r['sch_net']: r for r in summary['nets']}
        for name, (a, b, _why) in sorted(plan['dc'].items()):
            argv += ['--r-path', '%s=%s>%s' % (rows[name]['net'], ','.join(a), ','.join(b))]
        argvs.append(argv)
        _run(argv, out / 'rcannot_values_rest.log')
        warnings += _warn_json(out / 'warnings_rest.json')
        tsvs.append(out / 'rest.tsv')
    src_items = [it for f in tsvs for it in read_tsv(f)]
    # the same items with LVS-source (packaged schematic / CDL) names: for back-annotating the native schematic
    # (rc-annot rca_annot; audit I-12). Terminals as rcannot wrote them (CalibreView source names).
    write_tsv(src_items, out / 'values_lvs.tsv', 'vco_studio.layout.annotate v2: same items as values.tsv, LVS source names')
    items, w = translate(src_items, nm)
    warnings += w
    write_tsv(items, out / 'values.tsv', 'vco_studio.layout.annotate v2: tank + array-internal star + dc r-path + C, circuit.scs names')
    rep_path = out / 'annotate_report.json'
    pmap = nm.magnetic_map()
    (out / 'map.txt').write_text('# LVS black-box pin -> simulation model element pins (vco_studio.layout.annotate)\n' +
                                 ''.join('%s %s\n' % (k, ','.join(v)) for k, v in sorted(pmap.items())))
    argv = [rcannot, 'annotate-netlist', str(Path(generated) / 'circuit.scs'), '--values', str(out / 'values.tsv'),
            '--out', str(out / 'circuit_pex.scs'), '--report', str(rep_path), '--scope', nm.top, '--ref-net', ground,
            '--map', str(out / 'map.txt')]
    argvs.append(argv)
    _run(argv, out / 'rcannot_annotate.log')
    rep = json.loads(rep_path.read_text())
    warnings += ['annotate-netlist: ' + x for x in rep.get('warnings') or []]
    verify = verify_netlist(rcannot, out / 'circuit_pex.scs', out / 'values.tsv', nm.top, out / 'map.txt', out)
    argvs.append(verify.pop('argv'))
    if verify.get('ok') is False:
        warnings.append('verify-netlist: %s of %s items not realised in circuit_pex.scs (%s extra RCA elements)'
                        % (verify.get('missing'), verify.get('n_items'), verify.get('extra_rca')))
    elif verify.get('ok') is None:
        warnings.append('verify-netlist: not run (%s)' % verify.get('error'))
    warnings += [v for _k, v in sorted(plan['notes'].items())]
    rules_out = {'tank': {'nets': [r['sch_net'] for r in plan['tank']], 'r_rule': 'star', 'mode': 'diff'},
                 'bank': {'nets': [r['sch_net'] for r in plan['bank']], 'r_rule': 'star', 'mode': 'diff', 'with': 'tank'},
                 'dc': {k: {'a': v[0], 'b': v[1], 'why': v[2]} for k, v in sorted(plan['dc'].items())},
                 'c_only': len(plan['c_only']), 'notes': plan['notes'], 'ground': ground}
    res = {'items': items, 'applied': rep.get('applied') or [], 'cloned_subckts': rep.get('cloned_subckts') or [],
            'warnings': warnings, 'rules': rules_out, 'subckt': nm.top, 'argv': argvs,
            'nets': [r['sch_net'] for r in summary['nets']], 'missing_nets': missing,
            'files': {'values': str(out / 'values.tsv'), 'values_lvs': str(out / 'values_lvs.tsv'), 'netlist': str(out / 'circuit_pex.scs'),
                      'report': str(rep_path), 'summary': str(out / 'rc' / 'rc_summary.json'), 'map': str(out / 'map.txt')},
            'magnetic_map': pmap, 'verify': verify}
    if verify.get('file'):
        res['files']['verify'] = verify['file']
    return res
