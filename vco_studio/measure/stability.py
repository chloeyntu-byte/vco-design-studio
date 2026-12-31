"""Does the oscillator start at the tank frequency, or in a parasitic mode far above it?  (``./measure stability``)

HB is given a frequency near the tank and converges there; it does not show a second mode.  Long leads between a cross-coupled
pair and its tank make one: the lead inductance resonates with the pair at several times the tank frequency, where the pair
still has gain.  Three steps for every code, on the schematic or on the post-layout netlist:

1. OSC_START of the TB Generator (tb.run_tests): the start-up transient; it fails when it settles in another mode (tb.start_verdict).
2. Small signal at the balanced operating point, on the netlist of step 1: a differential current into every cross-coupled pair,
   Y = I / V up to ``f_max``.  A mode is a frequency where Im Y rises through zero with Re Y < 0.  The one nearest to the
   tank frequency is the oscillation; those above MODE_RATIO times it are high modes.
3. Only with a high mode and a passed step 1: the start-up transient again with a step of 1/20 of its period and the trapezoidal
   rule (no numerical damping), and what it settles at.

Verdict of a code: ``fail`` (step 1 or 3 does not end at the tank frequency), ``review`` (a high mode exists, the transients
end at the tank frequency; the mode can still win with another initial state; or the sweep has no data) or ``pass``.  Of the design: the worst code."""
import fcntl
import math
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..kernel.common import read_json, write_json
from ..kernel.simulator import psf_values

SCHEMA = 'vco.measure.stability.v1'
MODE_RATIO = 1.5            # a mode above this times the tank frequency is not the tank
F_MAX_HZ = 90e9
F_STEP_HZ = 0.05e9
ORDER = ('pass', 'review', 'fail')


class StabilityError(ValueError):
    """The check cannot be made on this design (invalid input)."""


def core_pairs(circuit, graph, orders):
    """[(p net, n net)] of the core of the top subcircuit: the drains of every cross-coupled pair (gate of the one on the drain
    of the other); without one (complementary pair across a transformer) its drains and its gates.  ``orders``: terminal
    order of a graph instance."""
    top = re.search(r'(?ms)^subckt %s\b.*?^ends' % re.escape(graph['name']), circuit)
    core = {i['name']: i for i in graph['instances'] if i['role'] in ('nmos', 'pmos') and not i['name'].startswith('MB')}
    terms = {}
    for name, nets in re.findall(r'(?m)^[ \t]*(\S+) \(([^)]*)\)', top.group(0) if top else ''):
        if name in core:
            terms[name] = dict(zip(orders(core[name]), nets.split()))
    pairs, names = [], sorted(terms)
    for k, a in enumerate(names):
        for b in names[k + 1:]:
            x, y = terms[a], terms[b]
            pair = tuple(sorted((x['d'], y['d']), key=lambda net: (not re.match(r'.*P(__|$)', net), net)))
            if x['g'] == y['d'] and y['g'] == x['d'] and pair not in pairs:
                pairs.append(pair)
    if not pairs and len(terms) == 2:
        x, y = (terms[n] for n in names)
        pairs = [(x['d'], y['d']), (x['g'], y['g'])]
    if not pairs:
        raise StabilityError('no cross-coupled pair found in %s' % graph['name'])
    return pairs


def _bare(text):
    """The netlist without its analyses and saves."""
    out, skip = [], False
    for line in text.splitlines():
        words = line.split()
        if skip:
            skip = line.rstrip().endswith('\\')
            continue
        kind = re.match(r'\S+[ \t]+(?:\([^)]*\)[ \t]*)?(tran|hb|hbnoise|ac|dc|info)\b', line)
        if words and (words[0] == 'save' or kind):
            skip = line.rstrip().endswith('\\')
            continue
        out.append(line)
    return '\n'.join(out) + '\n'


def _names(text, top, nets):
    """Name of every net of the top subcircuit seen from the testbench."""
    ports = re.search(r'(?m)^subckt[ \t]+%s((?:\\\n|[^\n])*)' % re.escape(top), text)
    inst = re.search(r'(?m)^(\S+)[ \t]+\(([^)]*)\)[ \t]+%s\b' % re.escape(top), text)
    if ports is None or inst is None:
        raise StabilityError('the testbench netlist has no instance of %s' % top)
    seen = dict(zip(ports.group(1).replace('\\\n', ' ').split(), inst.group(2).split()))
    return inst.group(1), {n: seen.get(n, '%s.%s' % (inst.group(1), n)) for n in nets}


def at_contacts(pairs, present, contacts):
    """The pairs in the names of a split (post-layout) top: a net that the split divided into contacts is probed at its contact of
    the pair (``split.contacts`` of packaged.json, {contact: [net, 'CELL.port']}), both nets at the same cell when they can be."""
    def options(net):
        if present(net):
            return {None: net}
        found = {}
        for name, (own, port) in contacts.items():
            if own == net and port.startswith('GM') and present(name):
                found.setdefault(port.split('.')[0], name)
        if not found:
            raise StabilityError('net %s is not in the netlist and has no contact of the cross-coupled pair there' % net)
        return found
    out = []
    for p, n in pairs:
        a, b = options(p), options(n)
        same = next((cell for cell in a if cell in b), None)
        out.append((a[same], b[same]) if same in a and same in b else (next(iter(a.values())), next(iter(b.values()))))
    return out


def ac_deck(text, top, pairs, f_max=F_MAX_HZ, step=F_STEP_HZ, contacts=None):
    """The testbench netlist with one AC analysis per pair, ``hfac<k>``: 1 A differential into pair k, the others off.
    ``contacts``: see at_contacts."""
    body = _bare(text)
    whole = re.search(r'(?ms)^subckt[ \t]+%s\b.*?^ends' % re.escape(top), body)
    found = whole.group(0) if whole else ''
    present = lambda net: re.search(r'(?<![\w.\\])%s(?![\w\\])' % re.escape(net), found) is not None
    if contacts:
        pairs = at_contacts(pairs, present, contacts)
    inst, names = _names(body, top, {n for p in pairs for n in p})
    for net in names:
        if not present(net):
            raise StabilityError('net %s is not in the netlist of %s' % (net, top))
    probes = ''.join('HFPROBE%d (%s %s) isource dc=0 type=dc mag=0\n' % (k, n, p) for k, (p, n) in enumerate(pairs))
    body = re.sub(r'(?m)^ends[ \t]+%s[ \t]*$' % re.escape(top), lambda m: probes + m.group(0), body, count=1)
    f0, count = 1e9, int(round((f_max - 1e9) / step))
    for k in range(len(pairs)):
        body += 'hfon%d alter dev=%s.HFPROBE%d param=mag value=1\n' % (k, inst, k)
        body += 'hfac%d ac start=%g stop=%g lin=%d annotate=status\n' % (k, f0, f_max, count)
        body += 'hfoff%d alter dev=%s.HFPROBE%d param=mag value=0\n' % (k, inst, k)
    return body + 'save %s\n' % ' '.join(sorted(set(names.values()))), [(names[p], names[n]) for p, n in pairs]


def tran_deck(text, f_mode, f_tank):
    """The testbench netlist with a transient that resolves ``f_mode``, long enough to start at ``f_tank``."""
    return _bare(text) + ('tran tran stop=%.6g errpreset=moderate maxstep=%.6g method=traponly annotate=status\nsave OUTP OUTN\n'
                          % (max(10e-9, 80 / f_tank), min(1e-12, 1 / (20 * f_mode))))


def modes(freqs, admittance):
    """[{'f_hz', 'g_S'}]: the frequencies where Im Y rises through zero with Re Y < 0."""
    out = []
    for k in range(len(freqs) - 1):
        a, b = admittance[k], admittance[k + 1]
        if a.imag < 0 <= b.imag:
            w = -a.imag / (b.imag - a.imag)
            g = a.real + w * (b.real - a.real)
            if g < 0:
                out.append({'f_hz': freqs[k] + w * (freqs[k + 1] - freqs[k]), 'g_S': g})
    return out


def settled(times, values, share=0.2):
    """What a transient does at its end: {'f_hz', 'amplitude_v'} of the last ``share`` from its rising crossings of the mean."""
    first = times[-1] * (1 - share)
    late = [(t, v) for t, v in zip(times, values) if t >= first]
    mean = (max(v for _, v in late) + min(v for _, v in late)) / 2
    amp = (max(v for _, v in late) - min(v for _, v in late)) / 2
    ups = [t0 + (t1 - t0) * (mean - v0) / (v1 - v0) for (t0, v0), (t1, v1) in zip(late, late[1:]) if v0 < mean <= v1]
    return {'f_hz': (len(ups) - 1) / (ups[-1] - ups[0]) if len(ups) > 2 else None, 'amplitude_v': amp}


def judge(code):
    """The verdict of a code and its reason, from the record of ``check``."""
    start, high, fine, tank = code['start'], code['high_modes'], code['fine_start'], code['f_tank_hz']
    ghz = lambda f: '%.1f GHz' % (f / 1e9)
    if start['oscillates'] is None:
        return 'fail', 'the start-up transient failed (%s)' % start['error']
    if not start['oscillates']:
        return 'fail', ('starts at %s, not at the tank frequency' % ghz(start['f_hz']) if start['other_mode'] else 'does not start')
    if not code['swept']:
        return 'review', 'starts at the tank frequency; the small-signal sweep has no data, so high modes are unknown'
    if not high:
        return 'pass', None
    worst = min(high, key=lambda m: m['g_S'])
    text = 'negative conductance %.1f mS at %s' % (worst['g_S'] * 1e3, ghz(worst['f_hz']))
    if fine['f_hz'] is None or fine['amplitude_v'] < 0.02:
        return 'fail', text + '; the fine transient does not start'
    if not 1 / MODE_RATIO < fine['f_hz'] / tank < MODE_RATIO:
        return 'fail', text + '; the fine transient settles at ' + ghz(fine['f_hz'])
    return 'review', text + '; the transients start at the tank frequency'


def _take(path, claim):
    """``claim`` the first free one of ``path``, ``<name>-2``, ``<name>-3`` ...: nothing of an earlier or a concurrent run
    in the same folder is replaced. ``claim`` raises FileExistsError on a taken name."""
    n, free = 2, path
    while True:
        try:
            claim(free)
            return free
        except FileExistsError:
            free, n = path.with_name('%s-%d%s' % (path.stem, n, path.suffix)), n + 1


def keep_record(out_dir, doc):
    """Write ``stability.json``; the record that is there stays, under the next free name."""
    record = Path(out_dir) / 'stability.json'
    with open(str(record.with_name('.stability.lock')), 'w') as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        if record.exists():
            _take(record, lambda name: os.link(str(record), str(name)))
        write_json(record, doc)


def _solve(folder, text, solver, env, lock, timeout_s):
    from ..kernel.runner import run_bounded, wrap_env
    folder = _take(folder, lambda name: name.mkdir(parents=True))
    (folder / 'input.scs').write_text(text)
    argv = [solver, '-64', 'input.scs', '+mt=1', '-format', 'psfascii', '-raw', 'psf', '+log', 'spectre.log']
    got = run_bounded(list(lock or []) + wrap_env(argv, env, 'stability'), folder, timeout_s, folder / 'stdout.log', solver_kind='dc_ac')
    shutil.rmtree(str(folder / 'input.ahdlSimDB'), ignore_errors=True)
    if got['exit_code'] or got['stop_reason']:
        raise RuntimeError('spectre failed in %s (%s)' % (folder, got['stop_reason'] or got['exit_code']))
    return folder / 'psf'


def _curve(path, p, n):
    pts = [q for q in psf_values(path) if p in q and n in q]
    return [q['freq'] for q in pts], [1 / (complex(q[p]) - complex(q[n])) for q in pts]


def check(design_dir, out_dir, *, codes=None, post=None, f_max=F_MAX_HZ, timeout_s=10800, parallel=None, log=None, solve=None, run_tests=None):
    """The record of the design (module docstring), also written to ``<out_dir>/stability.json``."""
    from . import points as P
    from . import tb
    from ..kernel import site
    out_dir = Path(out_dir).resolve()
    facts = P.design_facts(design_dir)
    gen = Path(facts['design_dir'])
    graph, project = read_json(gen / 'graph.json'), read_json(gen / 'project.json')
    binding = project['binding'] if isinstance(project['binding'], dict) else read_json(gen / 'binding.json')
    roles = binding.get('roles') or {}
    pairs = core_pairs((gen / 'circuit.scs').read_text(), graph, lambda i: (roles.get(i.get('binding_role') or '') or {}).get('netlist_terminal_order')
                       or (roles.get(i['role']) or {}).get('netlist_terminal_order') or ['d', 'g', 's', 'b'])
    packaged = gen / 'packaged.json'
    contacts = ((read_json(packaged).get('split') or {}).get('contacts') or {}) if post and packaged.is_file() else {}
    top_code = 2 ** facts['registers']['main']['bits'] - 1
    codes = sorted(set(codes if codes is not None else (0, (top_code + 1) // 2, top_code)))
    if not codes or not 0 <= codes[0] <= codes[-1] <= top_code:
        raise StabilityError('codes are 0 to %d' % top_code)
    view = 'extracted' if post else 'schematic'
    say = log or (lambda _text: None)
    workers = max(1, int(parallel or tb.site_parallel()))
    out = (run_tests or tb.run_tests)(design_dir, 'OSC_START', [{'state': {'main': c}} for c in codes], out_dir=out_dir / 'points' / view,
                                      fidelity='delivery', view=view, post=post, timeout_s=timeout_s, parallel=workers, log=log)
    solver, env, lock = site.spectre(), site.cadence_env(), tb.site_lock()
    solve = solve or (lambda folder, text: _solve(folder, text, solver, env, lock, timeout_s))

    def one(job):
        code, record = job
        rows = {r['metric']: r for r in out['rows'] if (r.get('state') or {}).get('main') == code}
        value = lambda name: (rows.get(name) or {}).get('value')
        osc = value('start_osc') if record['status'] == 'measured' else None
        item = {'main': code, 'f_tank_hz': None, 'start': {
            'oscillates': None if osc is None else bool(osc), 'f_hz': value('start_f0'), 'amplitude_v': value('start_amp'),
            'other_mode': 'other_mode' in str((rows.get('start_osc') or {}).get('flags') or '').split(), 'error': record['failure_class']},
            'swept': False, 'modes': [], 'high_modes': [], 'negative_g_hz': None, 'fine_start': None}
        decks = sorted(Path(record['run_dir']).glob('**/input.scs')) if record.get('run_dir') else []
        folder = out_dir / 'modes' / view / ('main%d' % code)
        if osc is not None and decks:
            text = decks[-1].read_text()
            deck, nets = ac_deck(text, graph['name'], pairs, f_max, contacts=contacts)
            psf = solve(folder / 'ac', deck)
            bands = []
            for k, (p, n) in enumerate(nets):
                freqs, y = _curve(psf / ('hfac%d.ac' % k), p, n)
                item['modes'] += [dict(m, pair=[p, n]) for m in modes(freqs, y)]
                bands.append((freqs, y))
            given = re.search(r'VCO_F_GUESS=(\S+)', text)
            item['swept'] = all(len(freqs) > 1 for freqs, _y in bands)
            near = item['start']['f_hz'] if osc else float(given.group(1)) if given else facts.get('f_guess_hz')
            if near:
                tank = min((m['f_hz'] for m in item['modes']), key=lambda f: abs(math.log(f / near)), default=near)
                item['f_tank_hz'] = item['start']['f_hz'] if osc else tank
                item['high_modes'] = [m for m in item['modes'] if m['f_hz'] > MODE_RATIO * item['f_tank_hz']]
                low = [f for freqs, y in bands for f, v in zip(freqs, y) if v.real < 0 and f > MODE_RATIO * item['f_tank_hz']]
                item['negative_g_hz'] = [min(low), max(low)] if low else None
            if osc and item['high_modes']:
                psf = solve(folder / 'start', tran_deck(text, max(m['f_hz'] for m in item['high_modes']), item['f_tank_hz']))
                pts = [q for q in psf_values(next(psf.glob('tran*.tran')), 'time') if 'OUTP' in q and 'OUTN' in q]
                item['fine_start'] = settled([q['time'] for q in pts], [q['OUTP'] - q['OUTN'] for q in pts])
        item['verdict'], item['reason'] = judge(item)
        say('main %d: %s%s' % (code, item['verdict'], ' (%s)' % item['reason'] if item['reason'] else ''))
        return item
    with ThreadPoolExecutor(workers) as pool:
        items = list(pool.map(one, zip(codes, out['points'])))
    doc = {'schema': SCHEMA, 'design_id': facts['design_id'], 'design': str(gen), 'post': str(Path(post).resolve()) if post else None, 'view': view,
           'condition': 'nominal', 'f_max_hz': f_max, 'pairs': [list(p) for p in pairs],
           'verdict': max((i['verdict'] for i in items), key=ORDER.index), 'codes': items}
    keep_record(out_dir, doc)
    return doc
