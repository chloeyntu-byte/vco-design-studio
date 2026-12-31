"""Device modules: which part of the circuit a device belongs to, and the per-module device choice of a binding.

A binding's global ``roles`` (nmos, pmos, cap, res, ind) are the devices of every module. ``module_roles`` overrides
them per module, by slot::

    "module_roles": {"array": {"switch": {<role entry>}}, "aux_array": {"cap": {<role entry>}}}

A slot realizes one graph role (``array.switch`` -> nmos). A module without an entry for a slot falls back along its
chain (``aux_array`` -> ``array`` -> the global role). An entry with the same library / cell / view as the role it
falls back to inherits that role's fields (a partial entry); an entry of another master stands alone and must be
resolved (terminals and CDF read by ``pdk.resolve_binding``).

Generation (``assign``) gives each realized instance of an overridden module the derived binding role
``<graph role>@<module>`` and adds that expanded entry to ``binding['roles']``; every consumer that looks a device up
by ``binding_role`` (Spectre netlist, native OA export, CDL, limits, parameter maps) then uses the module's master. A
binding without ``module_roles`` (or whose entries equal the roles they fall back to) is untouched: same graph, same
netlist, same hashes.

The module of a device comes from the graph structure only (``module_of``): top-level MOS = gm core (``MB*`` = bias /
tail), the switched-capacitor cells of a register = main array (register ``main``) or aux array (any other register),
the bank driver inverters, the tail resistor array cells. New modules (a resistor array, ...) are one entry in
``MODULES`` and one rule in ``module_of``.

Ideal elements are fixed: an ideal inductor, capacitor or resistor is always ``analogLib`` ``ind`` / ``cap`` / ``res``
(``IDEAL``); a binding's ``roles.ind`` other than analogLib/ind is refused by validation.

Extra terminals (``tie_terminals``): a 3-terminal capacitor or resistor (``bulk_terminal``, the substrate pin read from
the CDF) gets its substrate on the ground net of the cell it is in; a MOS master with more than four terminals
(``extra_terminals``) is used only after the user confirmed where each extra terminal goes.
"""

import copy
import re

DEVICE_ROLES = ('nmos', 'pmos', 'cap', 'res')

# id, label, slots (slot -> graph role, in display order), fallback module, shown in the Studio device rows,
# global: the slots whose choice is the binding's global role (the default of every other module)
MODULES = (
    {'id': 'gm', 'label': 'gm core', 'slots': (('nmos', 'nmos', 'nmos'), ('pmos', 'pmos', 'pmos')),
     'ui': True, 'global': ('nmos', 'pmos')},
    {'id': 'array', 'label': 'Main capacitor array',
     'slots': (('switch', 'nmos', 'switch'), ('cap', 'cap', 'capacitor'), ('res', 'res', 'bias resistor'),
               ('switch_p', 'pmos', 'PMOS switch')),
     'ui': True, 'global': ('cap', 'res'), 'ui_slots': ('switch', 'cap', 'res')},
    {'id': 'aux_array', 'label': 'Aux capacitor array', 'fallback': 'array',
     'slots': (('switch', 'nmos', 'switch'), ('cap', 'cap', 'capacitor'), ('res', 'res', 'bias resistor'),
               ('switch_p', 'pmos', 'PMOS switch')),
     'ui': True, 'ui_slots': ('switch', 'cap', 'res')},
    {'id': 'bias', 'label': 'Bias / tail device', 'slots': (('nmos', 'nmos', 'nmos'), ('pmos', 'pmos', 'pmos'))},
    {'id': 'driver', 'label': 'Bank switch drivers', 'slots': (('nmos', 'nmos', 'nmos'), ('pmos', 'pmos', 'pmos')),
     'fallback': 'logic'},
    {'id': 'tail_array', 'label': 'Tail resistor array',
     'slots': (('switch', 'nmos', 'NMOS switch'), ('switch_p', 'pmos', 'PMOS switch'), ('res', 'res', 'resistor')),
     'fallback': 'array', 'ui': True},
    # one NMOS / PMOS pair for every logic circuit of a design (here the inverters of the switched arrays; other design
    # systems read the same entry: effective(binding, 'logic', slot)). Without an entry: the global nmos / pmos
    {'id': 'logic', 'label': 'Logic circuits', 'slots': (('nmos', 'nmos', 'nmos'), ('pmos', 'pmos', 'pmos')), 'ui': True},
    {'id': 'fixed', 'label': 'Fixed capacitors', 'slots': (('cap', 'cap', 'capacitor'), ('res', 'res', 'resistor'))},
)
BY_ID = {m['id']: m for m in MODULES}

# ideal elements: always analogLib (not a user choice)
IDEAL = {'ind': ('analogLib', 'ind'), 'cap': ('analogLib', 'cap'), 'res': ('analogLib', 'res')}
# the inductor role of every binding written by the Studio: the ideal analogLib inductor (magnetic structures are
# chosen in "Passive structures...", never as a device row)
IDEAL_IND = {'library': 'analogLib', 'cell': 'ind', 'view': 'symbol', 'model': 'inductor',
             'terminals': {'p': 'PLUS', 'n': 'MINUS'}, 'parameter_map': {'l': 'l'},
             'netlist_terminal_order': ['p', 'n'], 'netlist_parameter_map': {'l': 'l'}}

_BANK = re.compile(r'CT_R3(?:U|B\d+)?_(\w+)')
_DRIVER = re.compile(r'inv(?:_aux|_tail)?(?:_x\d+)?')
_TAIL = re.compile(r'TR_[NP]')
GROUND_NETS = ('VSS', 'GND', 'VSSA', 'AVSS', 'gnd')
SUPPLY_NETS = ('VDD', 'VDDA', 'AVDD', 'VCC')


# ------------------------------------------------------------------------------------------------ keys and entries
def split_key(key):
    """'switch@array' -> ('array', 'switch'); 'nmos' -> (None, 'nmos')."""
    slot, _, module = str(key).partition('@')
    return (module or None), slot


def slot_role(module, slot):
    """Graph role a slot of a module realizes ('array', 'switch' -> 'nmos'); a graph role name is its own slot."""
    for s, role, _label in (BY_ID.get(module) or {}).get('slots', ()):
        if s == slot:
            return role
    return slot if slot in DEVICE_ROLES + ('ind',) else None


def base_role(key):
    """Graph role of a role key: 'nmos', 'nmos@array' (derived) or 'switch@array' (module slot) -> 'nmos'."""
    module, slot = split_key(key)
    if module is None:
        return slot
    return slot_role(module, slot) or slot


def slot_for(module, role):
    """Slot of a module that realizes a graph role (first match), or None."""
    for s, r, _label in (BY_ID.get(module) or {}).get('slots', ()):
        if r == role:
            return s
    return None


def label(key):
    """Human-readable name of a role key: 'switch@array' -> 'Main capacitor array: switch'."""
    module, slot = split_key(key)
    if module is None:
        return slot
    m = BY_ID.get(module) or {'label': module, 'slots': ()}
    text = next((lab for s, _r, lab in m['slots'] if s == slot), slot)
    return '%s: %s' % (m['label'], text)


def entries(binding):
    """[(key, entry)] of every device entry of a binding: global roles, then module slots ('slot@module')."""
    out = [(r, b) for r, b in ((binding or {}).get('roles') or {}).items() if isinstance(b, dict)]
    for module, slots in ((binding or {}).get('module_roles') or {}).items():
        for slot, b in (slots or {}).items():
            if isinstance(b, dict):
                out.append(('%s@%s' % (slot, module), b))
    return out


def entry(binding, key, create=False):
    """The (mutable) entry of a role key in a binding: roles[key] or module_roles[module][slot]."""
    module, slot = split_key(key)
    if module is None or '@' in str(key) and key in ((binding or {}).get('roles') or {}):
        roles = binding.setdefault('roles', {}) if create else (binding.get('roles') or {})
        return roles.setdefault(key, {}) if create else roles.get(key)
    mr = binding.setdefault('module_roles', {}) if create else (binding.get('module_roles') or {})
    slots = mr.setdefault(module, {}) if create else (mr.get(module) or {})
    return slots.setdefault(slot, {}) if create else slots.get(slot)


def same_master(a, b):
    a, b = a or {}, b or {}
    return bool(b.get('cell')) and (b.get('library') or a.get('library'), b.get('cell'), b.get('view') or 'symbol') == \
        (a.get('library'), a.get('cell'), a.get('view') or 'symbol')


def module_entry(binding, module, slot):
    """(source module, entry) of a slot along the module's fallback chain, or (None, None) = the global role."""
    mr = (binding or {}).get('module_roles') or {}
    role = slot_role(module, slot)
    m, seen = module, set()
    while m and m not in seen:
        seen.add(m)
        slots = mr.get(m) or {}
        e = slots.get(slot) or (slots.get(role) if role and role != slot else None)
        if isinstance(e, dict) and e:
            return m, e
        m = (BY_ID.get(m) or {}).get('fallback')
    return None, None


def effective(binding, module, slot):
    """(role key, entry) a device of ``module`` / ``slot`` is realized with: the global role (key = graph role) unless
    the module overrides it with another device (key '<graph role>@<source module>')."""
    role = slot_role(module, slot)
    base = ((binding or {}).get('roles') or {}).get(role) or {}
    src, e = module_entry(binding, module, slot)
    if e is None:
        return role, base
    if module == 'tail_array' and src == module:
        parent_key, parent = effective(binding, 'array', slot)
        if same_master(parent, e):
            merged = dict(parent, **e)
            if merged == parent:
                return parent_key, parent
            return '%s@%s' % (role, src), merged
    merged = dict(base, **e) if same_master(base, e) else dict(e)
    merged.setdefault('library', base.get('library'))
    merged.setdefault('view', 'symbol')
    if merged == base:
        return role, base
    return '%s@%s' % (role, src), merged


def choices(binding):
    """{module: {slot: entry}} of the Studio device rows: every shown module slot with its effective entry."""
    out = {}
    for m in MODULES:
        if not m.get('ui'):
            continue
        out[m['id']] = {s: effective(binding, m['id'], s)[1] for s in m.get('ui_slots') or [x[0] for x in m['slots']]}
    return out


# ------------------------------------------------------------------------------------------------ graph structure
def module_of(sub_name, inst, is_top):
    """Module of a device instance from the graph structure, or None (global roles)."""
    role = inst.get('role')
    if is_top:
        if role in ('nmos', 'pmos'):
            return 'bias' if str(inst.get('name', '')).startswith('MB') else 'gm'
        if role in ('cap', 'res'):
            return 'fixed'
        return None
    name = str(sub_name)
    m = _BANK.fullmatch(name)
    if m:
        return 'array' if m.group(1) == 'main' else 'aux_array'
    if _DRIVER.fullmatch(name):
        return 'driver'
    if _TAIL.fullmatch(name):
        return 'tail_array'
    return None


def assign(graph, binding):
    """Derived binding roles for the realized devices of overridden modules (see the module docstring). Returns the
    binding to use: the same object when it has no module_roles, else a copy with the derived entries added. An
    instance that already has a binding role (a bank switch model, a MOM, a tail resistor) keeps it."""
    if not isinstance(binding, dict) or not binding.get('module_roles'):
        return binding
    out = None
    for sub in (graph.get('subcircuits') or []) + [graph]:
        top = sub is graph
        for inst in sub.get('instances', []):
            role = inst.get('role')
            if inst.get('ideal') or role not in DEVICE_ROLES or inst.get('binding_role'):
                continue
            module = module_of(sub['name'], inst, top)
            slot = slot_for(module, role) if module else None
            if slot is None:
                continue
            key, e = effective(binding, module, slot)
            if key == role:
                continue
            if not e.get('model'):
                raise ValueError('%s (%s/%s) is not resolved: click "Resolve terminals and CDF" (or remove the module '
                                 'device to use the global %s)' % (label('%s@%s' % (slot, key.split('@')[1])),
                                                                     e.get('library'), e.get('cell'), role))
            if out is None:
                out = copy.deepcopy(binding)
            out['roles'][key] = e
            inst['binding_role'] = key
    return out if out is not None else binding


def is_driver(cell):
    """True for a switch-driver inverter cell of the graph (logic.py names the modules' own ones)."""
    return bool(_DRIVER.fullmatch(str(cell)))


def module_net(sub, kind):
    """Ground ('ground') or supply ('supply') net of a cell: its port of that kind, else the global ground '0'."""
    ports = [p['name'] for p in sub.get('ports', [])]
    for name in GROUND_NETS if kind == 'ground' else SUPPLY_NETS:
        if name in ports:
            return name
    if kind == 'ground':
        return '0'
    raise ValueError('%s has no supply port (%s) for a tied terminal' % (sub.get('name'), '/'.join(SUPPLY_NETS)))


def ties(e):
    """{canonical terminal: 'ground' | 'supply'} the generator wires for a device entry: the substrate pin of a
    3-terminal passive (bulk_terminal, or a 'b' in its netlist order) on ground, confirmed extra MOS terminals as
    the user confirmed them."""
    e = e or {}
    out = {}
    if e.get('bulk_terminal') or 'b' in (e.get('netlist_terminal_order') or ()):
        out['b'] = 'ground'
    extra = e.get('extra_terminals') or {}
    if extra and e.get('extra_confirmed'):
        out.update({k: v.get('net', 'ground') for k, v in extra.items()})
    return out


def tie_terminals(graph, binding):
    """Wire the terminals a device master has and the graph template does not (``ties``), on the cell's ground /
    supply net. Returns [{path, terminal, pin, net}] (recorded in graph['tied_terminals'] when not empty)."""
    roles = (binding or {}).get('roles') or {}
    done = []
    for sub in (graph.get('subcircuits') or []) + [graph]:
        for inst in sub.get('instances', []):
            if inst.get('ideal') or inst.get('role') not in DEVICE_ROLES:
                continue
            key = inst.get('binding_role') or inst['role']
            e = roles.get(key) or {}
            extra = e.get('extra_terminals') or {}
            if extra and not e.get('extra_confirmed'):
                raise ValueError('%s/%s: %s/%s has terminals the Studio does not map (%s); confirm where they go on the '
                                 'Device binding page or choose a 4-terminal device'
                                 % (sub['name'], inst['name'], e.get('library'), e.get('cell'),
                                    ', '.join(v.get('pin', k) for k, v in sorted(extra.items()))))
            for term, kind in sorted(ties(e).items()):
                if term in inst['nodes']:
                    continue
                net = module_net(sub, kind)
                inst['nodes'][term] = net
                done.append({'path': sub['name'] + '/' + inst['name'], 'terminal': term,
                             'pin': (e.get('terminals') or {}).get(term), 'net': net})
    if done:
        graph['tied_terminals'] = done
    return done


# ------------------------------------------------------------------------------------------------ cell-name rules
# generic device-name rules for a new PDK (no vendor names): polarity n/p, a MOS word or a threshold-voltage tier,
# terminal-count suffixes (2t / 3t / 6t), RF variants
VT_TIERS = ('ulvt', 'elvt', 'slvt', 'uhvt', 'lvt', 'svt', 'rvt', 'mvt', 'hvt')
_VT = re.compile('|'.join(VT_TIERS))
_MOS = re.compile(r'^([np])_?(?:mos|ch|fet|' + '|'.join(VT_TIERS) + r'|\d)')
_IO = re.compile(r'^[np][a-z_]*?(?:25|33|50)(?!\d)')          # thick-oxide I/O devices (2.5 / 3.3 / 5 V)
_NT = re.compile(r'(?:^|[_\W])(\d+)t(?=$|[_\W])')
_NOT_MOS = ('cap', 'var', 'res', 'diode', 'bjt', 'npn', 'pnp', 'ind')
_SKIP = ('dummy', 'dnw', 'esd', 'pad', 'bjt', 'diode', 'var', 'mvar', 'na', 'iso', '25', '33', 'hv', 'nw', 'pw')


def _tokens(low):
    return re.split(r'[_\W]+', low)


def terminal_count(cell):
    """The terminal count a cell name states ('mom_3t' -> 3), else None."""
    m = _NT.search(str(cell).lower())
    return int(m.group(1)) if m else None


def vt_tier(cell):
    """(tier, start, end) of the threshold-voltage tier in a cell name, or None."""
    m = _VT.search(str(cell).lower())
    return (m.group(0), m.start(), m.end()) if m else None


def vt_variants(cell, cells):
    """{tier: cell} of the cells that differ from ``cell`` only in the threshold-voltage tier (``cell`` included)."""
    t = vt_tier(cell)
    if not t:
        return {}
    have = {c.lower(): c for c in cells}
    out = {}
    for tier in VT_TIERS:
        name = cell[:t[1]] + tier + cell[t[2]:]
        hit = have.get(name.lower())
        if hit:
            out[tier] = hit
    return out


def with_vt(cell, tier, cells):
    """The cell with its threshold-voltage tier replaced, when that cell exists, else None."""
    return vt_variants(cell, cells).get(tier)


def _rf(low):
    return 'rf' in _tokens(low) or low.startswith('rf')


def _kind(cell):
    """'nmos' | 'pmos' | 'cap' | 'res' | None of a cell name (generic rules)."""
    low = str(cell).lower()
    toks = _tokens(low)
    if any(x in toks for x in _SKIP):
        return None
    m = _MOS.match(low)
    if m and not any(x in low for x in _NOT_MOS) and not _IO.match(low):
        return 'nmos' if m.group(1) == 'n' else 'pmos'
    if any(k in low for k in ('mom', 'mim', 'cap')) and 'moscap' not in low and 'var' not in low:
        return 'cap'
    if any(k in low for k in ('res', 'poly')) or re.fullmatch(r'r[a-z]{2,6}', toks[0] or ''):
        if not any(x in low for x in ('mos', 'fet', 'cap', 'mom', 'mim', 'ind')):
            return 'res'
    return None


_TIER_RANK = {'lvt': 0, 'svt': 1, 'rvt': 1, None: 1, 'ulvt': 2, 'slvt': 2, 'elvt': 2, 'mvt': 2, 'hvt': 3, 'uhvt': 4}

_LOGIC_RANK = {'svt': 0, 'rvt': 0, None: 1, 'mvt': 2, 'hvt': 2, 'uhvt': 3, 'lvt': 3}


def _mos_ok(cell):
    n = terminal_count(cell)
    return n is None or n <= 4


def _tier_rank(cell):
    t = vt_tier(cell)
    return _TIER_RANK.get(t[0] if t else None, 5)


def guess(cells):
    """Per-module device guess from cell names ({cell: [views]}, a symbol view required): {module: {slot: cell}}.
    MOS: n/p + MOS word or Vt tier, never a >4-terminal (6t) master; gm: RF first, then lvt / standard tier, plain
    names first; array switch: lvt tier first, then RF. Capacitor: 3t first, then 2t / no suffix, RF first.
    Resistor: 3t first. The aux array is the main array's choice. Logic circuits: the plain device, i.e. not RF and the
    standard tier (else no tier in the name, else the slower tiers, a low-threshold one last)."""
    kinds = {}
    for cell, views in cells.items():
        if 'symbol' not in views:
            continue
        k = _kind(cell)
        if k:
            kinds.setdefault(k, []).append(cell)

    def best(kind, key):
        pool = kinds.get(kind) or []
        if kind in ('nmos', 'pmos'):
            pool = [c for c in pool if _mos_ok(c)]
        return min(pool, key=key) if pool else None

    def nt_rank(c):
        n = terminal_count(c)
        return 0 if n == 3 else 1 if n in (None, 2) else 2

    gm_key = lambda c: (not _rf(c.lower()), _tier_rank(c), len(c), c)            # noqa: E731
    sw_key = lambda c: (_tier_rank(c), not _rf(c.lower()), len(c), c)            # noqa: E731
    cap_key = lambda c: (nt_rank(c), not _rf(c.lower()), len(c), c)               # noqa: E731
    res_key = lambda c: (nt_rank(c), not any(k in c.lower() for k in ('res', 'poly')), len(c), c)  # noqa: E731
    logic_key = lambda c: (_rf(c.lower()), _LOGIC_RANK.get((vt_tier(c) or (None,))[0], 4), len(c), c)  # noqa: E731
    out = {'gm': {}, 'array': {}, 'logic': {}}
    for slot in ('nmos', 'pmos'):
        c = best(slot, gm_key)
        if c:
            out['gm'][slot] = c
            out['logic'][slot] = best(slot, logic_key)
    for slot, kind, key in (('switch', 'nmos', sw_key), ('cap', 'cap', cap_key), ('res', 'res', res_key)):
        c = best(kind, key)
        if c:
            out['array'][slot] = c
    return out


def global_roles(per_module):
    """{role: cell} of the global roles from a per-module choice (gm sets nmos/pmos, the main array cap/res)."""
    out = {}
    for m in MODULES:
        for slot in m.get('global', ()):
            c = (per_module.get(m['id']) or {}).get(slot)
            if c:
                out[slot_role(m['id'], slot)] = c
    return out


def module_overrides(per_module, aux_separate=False, tail_separate=False, inherited=None):
    """{module: {slot: value}} of the choices that differ from what the module falls back to (the global roles, the
    main array for the aux and tail arrays)."""
    glob = global_roles(per_module)
    out = {}
    separate = {'aux_array': aux_separate, 'tail_array': tail_separate}
    for m in MODULES:
        if not m.get('ui') or (m.get('fallback') and not separate[m['id']]):
            continue
        for slot in m.get('ui_slots') or [x[0] for x in m['slots']]:
            value = (per_module.get(m['id']) or {}).get(slot)
            if not value or slot in m.get('global', ()):
                continue
            fb = m.get('fallback')
            parent = (per_module.get(fb) or {}).get(slot) if fb else None
            if parent is None:
                parent = glob.get(slot_role(m['id'], slot))
            parent = ((inherited or {}).get(m['id']) or {}).get(slot, parent)
            if value != parent:
                out.setdefault(m['id'], {})[slot] = value
    return out


# ------------------------------------------------------------------------------------------------ extra terminals
def pending_extra(binding):
    """[(key, {pin: net})] of the device entries whose extra terminals still need the user's confirmation."""
    out = []
    for key, e in entries(binding):
        extra = e.get('extra_terminals') or {}
        if extra and not e.get('extra_confirmed'):
            out.append((key, {v.get('pin', k): v.get('net', 'ground') for k, v in sorted(extra.items())}))
    return out


def confirm_extra(binding, key, nets=None):
    """The user confirms the extra terminals of a device entry (``nets``: {pin: 'ground' | 'supply'}, default the
    proposal): they are wired to the cell's ground / supply net. Returns the edited binding (copy); its unresolved
    row for this confirmation is removed and the status recomputed."""
    out = copy.deepcopy(binding)
    e = entry(out, key)
    if not e or not e.get('extra_terminals'):
        raise ValueError('%s has no extra terminals to confirm' % key)
    for k, v in e['extra_terminals'].items():
        net = (nets or {}).get(v.get('pin'), v.get('net', 'ground'))
        if net not in ('ground', 'supply'):
            raise ValueError('extra terminal %s: net must be ground or supply, got %r' % (v.get('pin'), net))
        v['net'] = net
    e['extra_confirmed'] = True
    out['unresolved'] = [u for u in out.get('unresolved') or []
                         if not (isinstance(u, dict) and u.get('role') == key and u.get('kind') == 'extra_terminals')]
    if not out['unresolved'] and out.get('status') == 'unresolved':
        out['status'] = 'resolved'
    return out
