"""Strategy slots of the design flow: where a structure's own way of tuning plugs into the common steps.

The flow table (vco_studio/autodesign/flowtable.py) names, per step, the slots it calls. A slot is filled by a strategy: an
object registered by name with the slot's fixed method table (METHODS). The steps call the methods and never ask
which structure they are working on, nor what kind of array it has.

    slot          steps                                             built-in strategies
    bias          seed, presize, realize, equalize, codes, pvt,     current_source (the bias voltage VDC is the power knob;
                  recover, explore                                  per-code bias table; current-mirror replica)
                                                                    self_biased (the core width is the power knob; supply
                                                                    plan and oscillating-power model)
    harmonic_2f   seed, twof, recover, explore, calibrate           none, aux_per_code, ratio, cmr_z11
    gain_knobs    recover                                           registry (gainmodel.REGISTRY in order, recipe knobs
                                                                    first, two tiers)
    candidates    seed, alternatives                                recipe_list (the pack's ordered base candidates), none

The replaceable parts of the design are slots too, `component:<role>` (COMPONENTS). Their strategy is not chosen by the
recipe but by the design: the part's implementation in `slots[]` (vco_studio/autodesign/components.py) is the name of
the strategy, so another kind of array needs a registered strategy and no change of the flow.

    slot                 does                                                     built-in strategies
    component:bank       pre-tune, resize, representative codes of the main bank  bank.binary
    component:aux_bank   per-code selection and size of the 2f bank               aux_bank.binary, none
    component:tail_r     stage of the gain recovery: measure, select the code     tail_r.binary, none;
                         table, correct                                           tail_r.thermometer (known, not measurable)

A part that is switched off (`impl` null) is skipped. A part whose implementation has no strategy is refused by the
step that needs it (components.Unsupported, exit code 2); the other parts and steps are not affected.

A structure pack chooses in one line of its topology file:

    "design_recipe": {"strategies": {"bias": "current_source", "harmonic_2f": "cmr_z11",
                                     "gain_knobs": "registry", "candidates": "recipe_list"}, ...}

An entry is a name or {"name": ..., <parameters>}. The parameters of the built-in strategies live in the recipe fields
they always had (`power_knob`, `two_f`, `gain_knobs`, `base_candidates`); a pack without `strategies` is read from
those fields (LEGACY: power_knob.param vdc -> current_source, else self_biased; two_f.step -> the strategy of that
name). catalog.recipe() returns both forms, consistent (normalize()).

Replacing a strategy: register a new one (`register(slot, obj)`, e.g. from a pack's hooks module, packs.py
`provides.hooks`, installed with --trust-code) and change the pack's line; or for one run `launch run --use
harmonic_2f=none` (`--use bias=...` before the seed step), which is kept in the design state (`use`) and written to
the cell record (`strategies`, `flow_settings`). The steps and the flow table do not change.

The built-in structure strategies keep their algorithms in vco_studio/autodesign/autosize.py (_ratio_design, _cmr, the bias
table of _equalize ...); those of the parts are in modules of their own (bank_binary, aux_bank_binary, tail_r_binary).
"""
from __future__ import annotations

import copy

from . import components as C

SLOTS = ('bias', 'harmonic_2f', 'gain_knobs', 'candidates')
PART = 'component:'
COMPONENTS = tuple(PART + role for role in (C.BANK, C.AUX, C.TAIL))
NONE = 'none'                                       # `--use component:<role>=none`: leave the part as it is
# the strategy that may fit a part into an open slot (impl null, attach point present): the tail array the gain
# recovery adds to a structure that offers the place for one
OPEN = {C.TAIL: 'tail_r.binary'}

# the fixed method table of each slot: what a step may call (attributes are constants of the strategy)
METHODS = {
    'bias': ('knob', 'check', 'start_candidate', 'knob_init', 'step_failed', 'step_flat', 'step_point', 'clamp',
             'min_move', 'equalize', 'end_code_bias', 'supply_plan', 'excess_gain_variant', 'rescale_seed',
             # attributes
             'param', 'equalized', 'widen_for_gain', 'osc_power', 'rescan_after_power_step', 'mirror', 'width_knob',
             'supply_knob'),
    'harmonic_2f': ('seed', 'design', 'search_record', 'warm_start', 'adopted', 'decisions', 'aligned',
                    'kind', 'applies', 'min_budget', 'per_code'),
    'gain_knobs': ('probes', 'tiers'),
    'candidates': ('overrides',),
    'component:bank': ('pretune', 'resize', 'coarsen', 'codes', 'unsupported'),
    'component:aux_bank': ('track', 'follow_pretune', 'calibrate', 'bracket', 'size', 'resize', 'other_codes', 'loads_tank', 'unsupported'),
    'component:tail_r': ('applicable', 'install', 'stage', 'select', 'correct', 'unsupported'),
}

_REG = {slot: {} for slot in SLOTS + COMPONENTS}
# process-level overrides of the pack's choice: (family, variant) -> {slot: {'name': ..., <parameters>}} (launch run
# --use; set by the flow that owns the cell, cellflow / steps.apply_use)
_USE = {}


class Strategy:
    slot = None
    name = None
    doc = ''

    def describe(self):
        return {'slot': self.slot, 'name': self.name, 'doc': self.doc, 'class': type(self).__name__}


def register(slot, strategy, name=None):
    """Register a strategy object in a slot (replacing one of the same name). Its method table is checked."""
    if slot not in _REG:
        raise ValueError('unknown strategy slot %r (slots: %s)' % (slot, ', '.join(_REG)))
    strategy.name = name or strategy.name
    if not strategy.name:
        raise ValueError('a strategy needs a name')
    missing = [m for m in METHODS[slot] if not hasattr(strategy, m)]
    if missing:
        raise ValueError('strategy %s of slot %s lacks %s' % (strategy.name, slot, ', '.join(missing)))
    strategy.slot = slot
    _REG[slot][strategy.name] = strategy
    return strategy


def registered(slot):
    return sorted(_REG[slot])


def get(slot, name):
    if name not in _REG[slot]:
        raise ValueError('unknown %s strategy %r (registered: %s)' % (slot, name, ', '.join(registered(slot)) or 'none'))
    return _REG[slot][name]


# ------------------------------------------------------------------------------------------------ recipe <-> strategies
def _entry(x):
    """A declaration entry (name or {'name': ..., params}) -> (name, params)."""
    if isinstance(x, str):
        return x, {}
    if isinstance(x, dict) and isinstance(x.get('name'), str):
        return x['name'], {k: v for k, v in x.items() if k != 'name'}
    raise ValueError('a strategy entry is a name or {"name": ..., parameters}, got %r' % (x,))


def _legacy(r):
    """The strategies the recipe fields of before the slots name (a pack without `strategies`)."""
    return {'bias': 'current_source' if (r.get('power_knob') or {}).get('param') == 'vdc' else 'self_biased',
            'harmonic_2f': (r.get('two_f') or {}).get('step', 'none'),
            'gain_knobs': 'registry', 'candidates': 'recipe_list'}


def _load_pack_code(family):
    """A pack that brings strategy code registers it when its hooks module is imported: the family's autodesign pack
    (when it is usable: recipes.pack), and its structure pack (a pack written before that kind)."""
    from ..kernel import packs
    from . import recipes
    for kind in (recipes.KIND, 'schematic'):
        try:
            p = None if not family else (recipes.pack(family, own_recipe=True) if kind == recipes.KIND
                                         else packs.get(packs.pack_id(family, kind)))
            if p is not None and p.provides.get('hooks'):
                p._hook_module()
        except Exception:  # noqa: BLE001 - a broken hooks module shows as an unknown strategy below
            pass


def normalize(r, family=None, variant=None):
    """Make a design recipe carry both forms, consistent: `strategies` {slot: {'name': ..., params}} and the fields
    `power_knob`, `two_f`, `gain_knobs`, `base_candidates`. Declared `strategies` win over the fields (which then keep
    their parameters); process overrides (`--use`) win over both. Raises ValueError for an unknown strategy or a
    declaration that contradicts the fields. In place; returns r."""
    decl = r.get('strategies') or {}
    unknown = [k for k in decl if k not in _REG]
    if unknown:
        raise ValueError('unknown strategy slot(s) %s for %s/%s (slots: %s)' % (', '.join(unknown), family, variant, ', '.join(_REG)))
    legacy = _legacy(r)
    use = _USE.get((family, variant)) or {}
    if decl or use:
        _load_pack_code(family)
    out = {}
    for slot in SLOTS:
        name, params = _entry(decl[slot]) if slot in decl else (legacy[slot], {})
        source = 'pack' if slot in decl else 'recipe field'
        if slot in use:
            name, params = _entry(use[slot])
            source = 'override'
        s = get(slot, name)
        out[slot] = dict(params, name=name)
        if slot == 'bias':
            pk = dict(r.get('power_knob') or {})
            if source == 'pack' and 'power_knob' in r and legacy['bias'] != name and get('bias', legacy['bias']).param != s.param:
                raise ValueError('%s/%s: strategies.bias %s contradicts power_knob.param %s' % (family, variant, name, pk.get('param')))
            if pk.get('param') != s.param:
                pk = {'param': s.param, 'sign': 1}           # another kind of knob: the old one's range does not apply
            pk.update({k: v for k, v in params.items() if k in ('sign', 'max_v')})
            r['power_knob'] = pk
        elif slot == 'harmonic_2f':
            tf = dict(r.get('two_f') or {})
            if source == 'pack' and 'two_f' in r and tf.get('step') not in (None, s.kind):
                raise ValueError('%s/%s: strategies.harmonic_2f %s (kind %s) contradicts two_f.step %s'
                                 % (family, variant, name, s.kind, tf.get('step')))
            if tf.get('step') != s.kind:
                tf = {'step': s.kind}                         # another kind of 2f design: its own parameters only
            tf.update(params)
            tf['step'] = s.kind
            r['two_f'] = tf
        elif slot == 'gain_knobs':
            if 'knobs' in params:
                r['gain_knobs'] = list(params['knobs'])
        elif slot == 'candidates':
            if 'items' in params:
                r['base_candidates'] = [dict(c) for c in params['items']]
            if source == 'override' and not params:
                r['base_candidates'] = [dict(c) for c in s.overrides(r)]
        out[slot]['source'] = source
    # a part follows the design (slots[]); only a declared or overridden choice is kept here
    for slot in COMPONENTS:
        if slot in use or slot in decl:
            name, params = _entry(use[slot] if slot in use else decl[slot])
            get(slot, name)
            out[slot] = dict(params, name=name, source='override' if slot in use else 'pack')
    r['strategies'] = out
    return r


def recipe(family, variant):
    from .recipes import recipe as _recipe
    return _recipe(family, variant)


def _name(rec, slot):
    st = (rec or {}).get('strategies') or {}
    if slot in st:
        return _entry(st[slot])[0]
    return _legacy(rec or {})[slot]


def of(slot, rec):
    """The strategy object of a slot for a resolved recipe (catalog.recipe; a hand-made recipe without `strategies` is
    read by its fields)."""
    return get(slot, _name(rec, slot))


def bias(family_or_project, variant=None):
    """The bias strategy of a structure: bias(project) or bias(family, variant)."""
    if isinstance(family_or_project, dict):
        family_or_project, variant = family_or_project['family'], family_or_project.get('variant')
    return of('bias', recipe(family_or_project, variant))


def bias_of_knob(knob):
    """The bias strategy of a power knob: the one it is bound to (autosize.PowerKnob.bias), else by its parameter (a
    knob of a state written before the strategies; a stand-in that only names its parameter)."""
    name = getattr(knob, '__dict__', {}).get('strategy')
    if name:
        return get('bias', name)
    kind = getattr(knob, 'kind', None)
    for n in registered('bias'):
        if _REG['bias'][n].param == kind:
            return _REG['bias'][n]
    raise ValueError('no bias strategy drives the parameter %r' % (kind,))


def harmonic(rec):
    return of('harmonic_2f', rec)


def gain_knobs(rec):
    return of('gain_knobs', rec)


def candidates(rec):
    return of('candidates', rec)


# ------------------------------------------------------------------------------------------------ parts of the design
def _declared(project, slot):
    """The entry of a part's strategy the pack or `--use` states for this structure, None without one."""
    try:
        return (recipe(project['family'], project.get('variant')).get('strategies') or {}).get(slot)
    except (KeyError, ValueError, OSError):       # a project of no known structure
        return None


def _part(role, project, open_slot=False):
    """(slot of slots[], strategy name, source, parameters) of a part; the name None: no such part or switched off."""
    entry = C.find(project, role)
    if entry is None:
        return None, None, None, {}
    e = _declared(project, PART + role)
    if e is not None and (entry['impl'] or open_slot):
        name, params = _entry({k: v for k, v in e.items() if k != 'source'})
        return entry, name, e.get('source'), params
    if entry['impl'] is None and open_slot:
        return entry, OPEN.get(role), 'open slot', {}
    return entry, entry['impl'], 'slots[]', {}


def component(role, project, open_slot=False):
    """The strategy of a part of the design: the one registered for its implementation in slots[], or the one the pack or
    `--use` names. None: the structure has no such part, it is switched off, or `none` was chosen; the caller skips it.
    open_slot: also the strategy that may fit the part into an empty slot (OPEN). Raises components.Unsupported for an
    implementation without a strategy."""
    entry, name, _, _ = _part(role, project, open_slot)
    if name in (None, NONE):
        return None
    why = _missing(role, name, project)
    if why:
        raise C.Unsupported('%s %s of %s/%s: %s' % (role, entry['slot'], project.get('family'), project.get('variant'), why))
    return _REG[PART + role][name]


def _missing(role, name, project):
    """Why no strategy handles the implementation `name` of a role; None when one does."""
    if name not in _REG[PART + role]:
        _load_pack_code(project.get('family'))        # a pack may bring the strategy of its own array
    s = _REG[PART + role].get(name)
    if s is None:
        return 'unsupported %s, no %s%s strategy is registered for it (registered: %s)' % (name, PART, role,
                                                                                          ', '.join(registered(PART + role)))
    return 'unsupported %s: %s' % (name, s.unsupported) if s.unsupported else None


def bank(project):
    """The strategy of the main bank; every design has one."""
    s = component(C.BANK, project)
    if s is None:
        raise C.Unsupported('%s/%s has no main bank to tune' % (project.get('family'), project.get('variant')))
    return s


def check_parts(project, slots):
    """Raise components.Unsupported when a part one of these step slots needs has no usable strategy."""
    for slot in slots:
        if slot.startswith(PART):
            component(slot[len(PART):], project, open_slot=True)


def describe_parts(slot):
    """The row of a part slot in `./autodesign describe`: its methods and the implementations with a strategy."""
    known = [_REG[slot][n] for n in registered(slot) if n != NONE]
    return {'role': slot[len(PART):], 'methods': [m for m in METHODS[slot] if m != 'unsupported'],
            'none': NONE in _REG[slot], 'implementations': [{'impl': s.name, 'doc': s.doc, 'unsupported': s.unsupported} for s in known]}


def parts(project):
    """{slot: strategy name or None} of the parts of a design (cell record `components`)."""
    out = {}
    for role in (C.BANK, C.AUX, C.TAIL):
        entry, name, _, _ = _part(role, project, open_slot=True)
        if entry is not None:
            out[entry['slot']] = None if name == NONE else name
    return out


def _chosen_part(family, variant, slot):
    from ..kernel.catalog import default_project
    role, project = slot[len(PART):], default_project(family, variant)
    entry, name, source, params = _part(role, project, open_slot=True)
    if entry is None:
        return None
    out = {'name': name, 'source': source, 'parameters': params, 'doc': _REG[slot][name].doc if name in _REG[slot] else '',
           'registered': registered(slot), 'slot': entry['slot'], 'impl': entry['impl']}
    why = _missing(role, name, project) if name else None
    return dict(out, unsupported=why) if why else out


def chosen(family, variant, slot, use=None):
    """For `launch step list / show`: the strategy a structure uses in a slot, with where the choice comes from (None:
    the structure has no such part)."""
    from ..kernel.catalog import get_variant
    vid = get_variant(family, variant)['id']
    old = _USE.get((family, vid))
    try:
        if use is not None:
            _USE[(family, vid)] = {k: ({'name': v} if isinstance(v, str) else v) for k, v in use.items()}
        if slot in COMPONENTS:
            return _chosen_part(family, vid, slot)
        e = recipe(family, vid)['strategies'][slot]
    finally:
        if use is not None:
            if old is None:
                _USE.pop((family, vid), None)
            else:
                _USE[(family, vid)] = old
    s = get(slot, e['name'])
    return {'name': e['name'], 'source': e.get('source'), 'parameters': {k: v for k, v in e.items() if k not in ('name', 'source')},
            'doc': s.doc, 'registered': registered(slot)}


def record(rec):
    """{slot: name} of a resolved recipe (cell record `strategies`), with the parts whose choice is stated."""
    stated = [slot for slot in COMPONENTS if slot in (rec.get('strategies') or {})]
    return {slot: _name(rec, slot) for slot in list(SLOTS) + stated}


# ------------------------------------------------------------------------------------------------ overrides (--use)
def parse_use(items, by='user', source='launch run --use'):
    """['harmonic_2f=none', 'bias=self_biased', 'harmonic_2f={"name": "ratio", "knobs": [...]}'] -> {slot: {'name': ...,
    params, 'by', 'source'}}; refuses an unknown slot. The strategy name is checked when the structure is known
    (a pack may bring its own)."""
    import json
    out = {}
    for item in items or []:
        slot, sep, val = str(item).partition('=')
        slot, val = slot.strip(), val.strip()
        if slot not in _REG or not sep or not val:
            raise ValueError('--use expects SLOT=STRATEGY with SLOT one of %s, got %r' % (', '.join(_REG), item))
        name, params = _entry(json.loads(val)) if val.startswith('{') else (val, {})
        out[slot] = dict(params, name=name, by=by, source=source)
    return out


DEFAULT = 'default'      # `--use SLOT=default`: back to the pack's choice


def merge_use(old, new):
    """The overrides of a flow after a `--use`: per slot the new entry replaces the old one; `default` removes it."""
    out = dict(old or {})
    for slot, e in (new or {}).items():
        if e.get('name') == DEFAULT:
            out.pop(slot, None)
        else:
            out[slot] = e
    return out


def _plain(use):
    return {slot: {k: v for k, v in e.items() if k not in ('by', 'source')} for slot, e in (use or {}).items()}


def activate(family, variant, use):
    """Make the overrides of a flow the process's choice for its structure (cleared when the flow has none)."""
    if not family:
        return
    try:
        from ..kernel.catalog import get_variant
        variant = get_variant(family, variant)['id']
    except Exception:  # noqa: BLE001
        pass
    if use:
        _USE[(family, variant)] = _plain(use)
    else:
        _USE.pop((family, variant), None)


def validate_use(family, variant, use, project=None):
    """Every overridden slot names a registered strategy that can drive the structure. Raises ValueError."""
    from ..kernel.catalog import get_variant
    vid = get_variant(family, variant)['id']
    old = _USE.get((family, vid))
    try:
        _USE[(family, vid)] = _plain(use)
        rec = recipe(family, vid)             # unknown names are refused here (normalize)
        from ..kernel.catalog import default_project
        check_parts(project or default_project(family, vid), [s for s in use if s in COMPONENTS])
        if project is not None and 'bias' in use:
            why = of('bias', rec).check(project)
            if why:
                raise ValueError('bias strategy %s does not fit %s/%s: %s' % (use['bias']['name'], family, vid, why))
    finally:
        if old is None:
            _USE.pop((family, vid), None)
        else:
            _USE[(family, vid)] = old
    return rec


def apply_use(flow, use, change=None):
    """`launch run --use`: write the overrides into the flow state (`use`; {} clears), validate them against the
    structure when it is known, activate them, and refresh what the state derived from the recipe."""
    st = flow.st
    cell, task = st.get('cell') or {}, st.get('task') or {}
    ch = task.get('chosen') or {}
    family = cell.get('family') or ch.get('family') or task.get('family')
    variant = cell.get('variant') or ch.get('variant') or task.get('variant')
    seeded = 'rec' in st
    before = _plain(st.get('use'))
    use = merge_use(st.get('use'), use)
    if seeded:
        fixed = [s for s in ('bias', 'candidates') if _plain(use).get(s) != before.get(s)]
        if fixed:
            raise ValueError('the %s strategy is chosen before the seed step (the starting design and the candidate list '
                             'follow it); start the task with --use, or restart it with --from seed' % ' / '.join(fixed))
    if family:
        validate_use(family, variant, use, st.get('project') if any(s == 'bias' or s in COMPONENTS for s in use) else None)
    if _plain(use) != before and change is not None:
        change['use'] = {k: v.get('name') for k, v in use.items()}
    st['use'] = dict(use)
    activate(family, variant, use)
    if seeded:
        rec = recipe(family, variant)
        st['rec'] = rec
        st['step2f'] = rec['two_f']['step']
        if isinstance(st.get('record'), dict):
            st['record']['strategies'] = record(rec)
            st['record']['components'] = parts(st['project'])


# ================================================================================================ bias
class Bias(Strategy):
    """How the core is biased and which parameter sets the power."""
    slot = 'bias'
    param = None                     # the design parameter that is the power knob
    equalized = False                # a per-code bias table equalizes the loop gain over the codes (equalize step)
    widen_for_gain = False           # a wider core at the same bias power raises gm/Id (presize: margin low; realize:
    #                                  the knob cannot move and the design does not start)
    osc_power = False                # presize: the oscillating-power model sizes the core (when the pack has one)
    rescan_after_power_step = False  # presize: a power step changes the device capacitance: identify again
    mirror = False                   # pvt: the bias voltage follows a current mirror over the PVT condition (replica)
    width_knob = False               # recover: the total core width at the same bias is a gain knob
    supply_knob = False              # recover: the next supply level of the supply plan is a gain knob

    def knob(self, cell, project):
        from . import autosize as A
        return A.PowerKnob(cell, project)

    def check(self, project):
        """None, or why this strategy cannot drive the design."""
        if self.param not in (project.get('parameters') or {}):
            return 'the design has no parameter %s' % self.param
        return None

    def start_candidate(self, project, pk):
        """Bring the bias of a starting candidate into its range (seed / alternatives)."""

    def knob_init(self, knob, cell, pk):
        knob.vmax = knob.vdd

    def equalize(self, ex, project, cell, knob, mid):
        return project, None

    def end_code_bias(self, project, code, pk):
        """codes: the bias values to try for an end code that does not start, [] when the bias is not per code."""
        return []

    def supply_plan(self, project):
        """Can the supply levels be planned for this design (presize: a model of the oscillating power)?"""
        return False

    def rescale_seed(self, params, power_ratio):
        """A warm seed from another power cap: rescale the knob where it is proportional to the power."""


class CurrentSource(Bias):
    name = 'current_source'
    doc = ('the bias voltage VDC (tail or gate bias) is the power knob; a per-code bias table equalizes the loop gain '
           '(equalize step); over PVT the bias follows the current-mirror replica; the core width is a separate gain knob')
    param = 'vdc'
    equalized = True
    widen_for_gain = True
    mirror = True
    width_knob = True

    def start_candidate(self, project, pk):
        p = project['parameters']
        vmax = max(float(p['vdd']), float(pk.get('max_v', 0) or 0))
        p['vdc'] = round(min(float(p.get('vdc', 0.5)), vmax), 6)

    def knob_init(self, knob, cell, pk):
        # upper bound: VDD unless the recipe allows a gate bias above the supply (Guo: gate winding to VDC, max_v =
        # device nominal)
        knob.vmax = max(knob.vdd, float(pk.get('max_v', 0) or 0))

    def step_failed(self, knob, x):
        return x + 0.08 * knob.direction

    def step_flat(self, knob, x, power, target):
        return x + 0.05 * knob.direction * (1 if target > power else -1)

    def step_point(self, knob, x, power, target):
        return x + knob.direction * max(min(0.25 * (target / power - 1), 0.12), -0.12)

    def clamp(self, knob, x, new, failed):
        return min(max(new, x - 0.15, 0.2), x + 0.15, knob.vmax)

    def min_move(self, x):
        return 2e-3

    def equalize(self, ex, project, cell, knob, mid):
        from . import autosize as A
        if not cell.get('equalize', True) or not A._ok(mid):
            return project, None
        return A._bias_table(ex, project, cell, knob, mid)

    def end_code_bias(self, project, code, pk):
        tab = project.get('bias_table')
        if not tab or tab.get('param') != self.param:
            return []
        vmax = max(float(project['parameters']['vdd']), float(pk.get('max_v', 0) or 0))
        v0 = float(tab['points'].get(str(code), project['parameters'].get(self.param, 0.5)))
        out = []
        for dv in (0.05, 0.10, 0.15):
            v = round(min(vmax, v0 + dv * int(pk.get('sign', 1))), 6)
            if abs(v - v0) < 1e-6:
                break
            out.append(v)
        return out

    def excess_gain_variant(self):
        return ('gain_nominal_width', 'width', 0.65)       # a smaller core at the same current


class SelfBiased(Bias):
    name = 'self_biased'
    doc = ('the core width is the power knob (the supply sets gm/Id); with a design-variable VDD the supply plan chooses '
           'the level from the oscillating-power model; no per-code bias; the supply level is a gain knob')
    param = 'core_width_scale'
    osc_power = True
    rescan_after_power_step = True
    supply_knob = True

    def knob_init(self, knob, cell, pk):
        knob.vmax = knob.vdd
        # core-width window from the presize oscillating-power model (vco_studio/autodesign/oscpower.py, cell 'width_window' of the
        # same supply): a supply-limited core keeps the acceptance startup margin (narrowing it does not lower the
        # oscillating power) and is not widened past the useful margin (widening adds device C, not power)
        w = cell.get('width_window') or {}
        if w and abs(float(w.get('vdd', -1)) - knob.vdd) < 1e-9:
            knob.window = (w.get('min'), w.get('max'))

    def step_failed(self, knob, x):
        return x * 1.4

    def step_flat(self, knob, x, power, target):
        return x * (target / power)

    def step_point(self, knob, x, power, target):
        return x * (target / power) ** 0.9

    def clamp(self, knob, x, new, failed):
        new = min(max(new, x * 0.4, 0.05), x * 2.5)
        lo, hi = getattr(knob, 'window', None) or (None, None)
        if lo is not None and new < lo:
            new = max(lo, min(x, lo)) if x >= lo else x       # never narrowed below the acceptance margin
        if hi is not None and not failed and new > hi:
            new = max(hi, x) if x <= hi else x                # a core that did not start may still widen
        return new

    def min_move(self, x):
        return 0.01 * abs(x)

    def supply_plan(self, project):
        from . import autosize as A
        return bool(A._osc_model(project)[0])

    def excess_gain_variant(self):
        return ('power_low', 'power', 0.55)                 # lower power

    def rescale_seed(self, params, power_ratio):
        if isinstance(params.get(self.param), (int, float)):
            params[self.param] = round(params[self.param] * power_ratio, 6)


# ================================================================================================ harmonic_2f
class Harmonic2f(Strategy):
    """The structure's 2f (common-mode return) design."""
    slot = 'harmonic_2f'
    kind = None            # the recipe's two_f.step this strategy is a form of (none / aux_per_code / ratio / cmr_z11)
    applies = True         # False: the structure has no 2f network (the step is not applicable)
    min_budget = 12        # HB runs the candidate must have left, else the step is skipped ('budget')
    per_code = False       # delivery: the code table is calibrated per main code (calibrate step)
    keys = ()              # the sub-records of a 2f record that carry an adoption decision, in the order taken

    def seed(self, project, cell, record):
        """seed step: set up the 2f registers of the starting design."""

    def design(self, ex, project, cell, knob, ev, codes, rec, label, info, judge, prev=None, p_frac=1.0, inherited=False):
        """The 2f design of an evaluated design: returns (evaluation, project, codes), fills the record `info`.
        judge(e, codes, label) measures the loop gain of a compared design when it is missing. p_frac: the power
        target fraction a changed design is re-shaped at; inherited: the design starts from one whose 2f step
        reported it aligned (an explore variant)."""
        return ev, project, codes

    def aligned(self, info):
        """Does a 2f record say the design it ended with is aligned (True / False), None when the strategy cannot say."""
        return None

    @staticmethod
    def _shape_kw(p_frac):
        return {} if p_frac == 1.0 else {'p_frac': p_frac}

    def search_record(self, info):
        """The per-code search record of a 2f result (cell record `aux_search`), None when there is none."""
        return None

    def warm_start(self, ev):
        """What a later 2f design of the same candidate may start from (an evaluation of an earlier round)."""
        return None

    def adopted(self, info):
        for k in self.keys:
            v = info.get(k)
            if isinstance(v, dict) and (v.get('adopted') or v.get('applied')):
                return True
        return bool(info.get('final_design') == '2f result')

    def decisions(self, info):
        out = []
        for k in self.keys:
            v = info.get(k)
            if isinstance(v, dict) and v.get('decision'):
                out.append('%s: %s' % (k, v['decision']))
        return out


class No2f(Harmonic2f):
    name = kind = 'none'
    doc = 'no 2f network: nothing is designed (reference baselines; `--use harmonic_2f=none` leaves a design as it is)'
    applies = False
    min_budget = 0


class AuxPerCode(Harmonic2f):
    name = kind = 'aux_per_code'
    doc = ('an aux bank tuned per main code: per-code selection by the CM test and measured PN, then a range-driven '
           're-size of the aux bank compared after its own selection')
    min_budget = 0
    per_code = True
    keys = ('aux', 'aux_size')

    def seed(self, project, cell, record):
        part = component(C.AUX, project)
        split = part.track(project, cell) if part else None
        if split:
            record['aux_split'] = split

    def design(self, ex, project, cell, knob, ev, codes, rec, label, info, judge, prev=None, p_frac=1.0, inherited=False):
        from . import autosize as A
        part = component(C.AUX, project)
        if part is None:
            info['skipped'] = 'no aux bank to design (component:aux_bank)'
            return ev, project, codes
        ev1, p1, c1, cal = part.calibrate(ex, project, cell, ev, codes, quick=label != 'base', prev_aux=prev,
                                          judge=lambda e, cds: judge(e, cds, label + '-aux'))
        info['aux'] = cal
        info['budget_limited'] = cal.get('budget_limited', False)
        if cal.get('skipped'):
            info['skipped'] = cal['skipped']
        if ex.budget - ex.used >= 12:
            size = part.size(ex, p1, cell, c1)
            info['aux_size'] = size
            f = (size or {}).get('chosen_factor', 1.0)
            if abs(f - 1) > 0.02:
                trial = copy.deepcopy(p1)
                part.resize(trial, f)
                knob.points = []
                try:
                    ev2, p2, c2 = A._shape(ex, trial, cell, knob, 0.0, label + '-auxsize', **self._shape_kw(p_frac))
                    if ev2['status'] != 'failed':
                        ev2, p2, c2, cal2 = part.calibrate(ex, p2, cell, ev2, c2, judge=lambda e, cds: judge(e, cds, label + '-auxsize-aux'))
                        size['calibration'] = cal2
                        judge(ev2, c2, label + '-auxsize')
                        judge(ev1, c1, label + '-aux')
                except A.DesignInvalid as exc:
                    ev2 = {'status': 'failed', 'reason': str(exc)[:200], 'rows': []}
                size['resized'] = {'status': ev2['status'], 'fom_score_worst': ev2.get('fom_score_worst'),
                                   'original_fom_score_worst': ev1.get('fom_score_worst'),
                                   'gain_min': A._valid_loop(ev2.get('gain')), 'original_gain_min': A._valid_loop(ev1.get('gain'))}
                ok, why = A._better_floor_decide(ev2, ev1, A._tr_floor(ev)) if ev2['status'] != 'failed' else (False, 'the re-sized design failed')
                size['adopted'] = bool(ok)
                size['decision'] = A._decision(ok, why, 're-sized aux bank', 'design after the per-code aux selection')
                if size['adopted']:
                    info['budget_limited'] = cal2.get('budget_limited', False)
                    return ev2, p2, c2
        return ev1, p1, c1

    def search_record(self, info):
        return info.get('aux') or None

    def warm_start(self, ev):
        return (ev or {}).get('aux_map')


class Ratio(Harmonic2f):
    name = kind = 'ratio'
    doc = ('structures not tuned per code: a two-knob grid (drift knob x level knob, recipe two_f.knobs) searched by AC '
           'for the 2f alignment over the band, the chosen factors re-shaped and compared by the ranking')
    keys = ('ratio',)
    GRID = None            # the factor grid (drift knob factors, level knob factors); None: autosize.RATIO_GRID

    def grid(self, rec):
        """The grid of this structure: the strategy parameter `grid`, else the strategy's own, else the default."""
        e = ((rec or {}).get('strategies') or {}).get('harmonic_2f') or {}
        g = (e.get('grid') if isinstance(e, dict) else None) or self.GRID
        return tuple(tuple(float(x) for x in row) for row in g) if g else None

    def search(self, ex, project, cell, codes, rec, keep_aligned=None):
        from . import autosize as A
        kw = {}
        g = self.grid(rec)
        if g:
            kw['grid'] = g
        if keep_aligned is not None:
            kw['keep_aligned'] = keep_aligned
        return A._ratio_design(ex, project, cell, codes, tuple(rec['two_f']['knobs']), **kw)

    def aligned(self, info):
        from . import autosize as A
        r = info.get('ratio') or {}
        moved = any(abs(x - 1) > 0.02 for x in r.get('chosen_factors') or [])
        w = r.get('worst_after') if (r.get('adopted') or not moved) else r.get('worst_base')
        return (w <= A.RATIO_ALIGNED) if isinstance(w, (int, float)) else None

    def design(self, ex, project, cell, knob, ev, codes, rec, label, info, judge, prev=None, p_frac=1.0, inherited=False):
        from . import autosize as A
        # a variant of an aligned design (flow option variant_2f_quick): its inherited factors are kept while its own
        # detune stays within the alignment bound
        r = self.search(ex, project, cell, codes, rec, **({'keep_aligned': A.RATIO_ALIGNED} if inherited else {}))
        info['ratio'] = r
        if r.get('skipped'):
            info['skipped'] = r['skipped']
        facs, params = r.get('chosen_factors'), r.get('knobs')
        if facs and any(abs(x - 1) > 0.02 for x in facs):
            trial = copy.deepcopy(project)
            for k, x in zip(params, facs):
                trial['parameters'][k] = round(float(trial['parameters'].get(k, 1.0)) * x, 6)
            knob.points = []
            try:
                ev2, p2, c2 = A._shape(ex, trial, cell, knob, 0.0, label + '-ratio', **self._shape_kw(p_frac))
            except A.DesignInvalid as exc:
                ev2, p2, c2 = {'status': 'failed', 'reason': str(exc)[:200], 'rows': []}, trial, {}
            judge(ev2, c2, label + '-ratio')
            judge(ev, codes, label)
            r['reshaped'] = {'status': ev2['status'], 'fom_score_worst': ev2.get('fom_score_worst'), 'base_fom_score_worst': ev.get('fom_score_worst'),
                             'gain_min': A._valid_loop(ev2.get('gain')), 'base_gain_min': A._valid_loop(ev.get('gain'))}
            ok, why = A._better_floor_decide(ev2, ev, A._tr_floor(ev))
            r['adopted'] = bool(ok)
            r['decision'] = A._decision(ok, why, 'ratio design', 'design before the 2f step')
            if r['adopted']:
                return ev2, p2, c2
        return ev, project, codes


class CmrZ11(Harmonic2f):
    name = kind = 'cmr_z11'
    doc = ('a fixed wideband common-mode return network: its elements are designed on the mid code for the measured band '
           '(static network calculation, vco_studio/measure/cmr_z11.py), applied as overrides, re-shaped and compared')
    keys = ('cmr',)

    def aligned(self, info):
        c = info.get('cmr') or {}
        t = c.get('targets') or {}
        return bool(t.get('phase_ok') and t.get('peaks_ok')) if (c.get('adopted') and t) else None

    def design(self, ex, project, cell, knob, ev, codes, rec, label, info, judge, prev=None, p_frac=1.0, inherited=False):
        from . import autosize as A
        c = A._cmr(ex, project, cell, knob, ev, codes, judge=lambda e, cds, lab: judge(e, cds, label + '-' + lab),
                   **self._shape_kw(p_frac))
        adopted = c.pop('_adopted', None)
        info['cmr'] = c
        if c.get('error'):
            info['error'] = c['error']
        if c.get('skipped'):
            info['skipped'] = c['skipped']
        if c.get('adopted') and adopted:
            return adopted[0], adopted[1], adopted[2]
        return ev, project, codes


# ================================================================================================ gain_knobs
class GainKnobs(Strategy):
    """The knobs of the gain recovery, in the order they are screened, and their tiers."""
    slot = 'gain_knobs'
    name = 'registry'
    doc = ('every knob of gainmodel.REGISTRY in its order, the recipe knobs (parameter `knobs`, field gain_knobs) first; '
           'two tiers (flow option recover_prune): the second (parameter `tier2`, default width, bias:vdd, L, aux_q) is '
           'screened only when the first does not reach the acceptance')

    def probes(self, rec, ctx=None):
        from . import autosize as A
        from . import gainmodel as G
        G.ensure_builtin()
        ctx = dict(ctx or {})
        ctx.setdefault('rec', rec)
        out = []
        if 'project' not in ctx:
            # descriptive call (no design): every knob with its declared values
            for g in rec.get('gain_knobs', []):
                out.append(dict(g, kind='param', name='recipe:' + g['param']))
            for k in G.REGISTRY:
                out.append({'param': k.param, 'kind': A._LEGACY_KIND.get(k.name, k.kind), 'name': k.name, 'knob_kind': k.kind,
                            'factors': [] if callable(k._values) else list(k._values), 'note': k.note, 'mode': k.mode})
            return out
        for knob, values, why in G.knobs(ctx):
            out.append({'param': knob.param, 'kind': 'param' if knob.name.startswith('recipe:') else A._LEGACY_KIND.get(knob.name, knob.kind),
                        'name': knob.name, 'knob_kind': knob.kind, 'factors': values, 'note': knob.note, 'knob': knob,
                        'skipped': why, 'mode': getattr(knob, 'mode', 'screen')})
        return out

    def tier2(self, rec):
        from . import autosize as A
        e = ((rec or {}).get('strategies') or {}).get('gain_knobs') or {}
        return tuple(e['tier2']) if isinstance(e, dict) and e.get('tier2') is not None else A.RECOVER_TIER2

    def tiers(self, probes, rec=None):
        """Flow option recover_prune: the recovery knobs in two tiers. First: the recipe knobs, tr_margin, bank_ratio, any
        knob registered from outside, and the stage knob (tail_r.table); second: tier2 in that order."""
        t2 = self.tier2(rec)
        first = [q for q in probes if q['name'] not in t2]
        second = sorted([q for q in probes if q['name'] in t2], key=lambda q: t2.index(q['name']))
        return [first, second] if second else [first]


# ================================================================================================ candidates
class Candidates(Strategy):
    """The base redesign candidates after the template design."""
    slot = 'candidates'
    name = 'recipe_list'
    doc = ('the pack\'s ordered base candidates (parameter `items`, field base_candidates: supply, winding scales, bank '
           'switch width); each is a whole base design with its own budget and gain recovery')

    def overrides(self, rec):
        return [dict(c) for c in (rec or {}).get('base_candidates') or []]


class NoCandidates(Candidates):
    name = 'none'
    doc = 'the template design only (the supply candidates of a design that does not start still follow)'

    def overrides(self, rec):
        return []


# ================================================================================================ parts of the design
class Component(Strategy):
    """The strategy of one kind of part; `name` is its implementation id in slots[] (bank.binary, ...)."""
    unsupported = None            # why the flow cannot use this known implementation yet (then every use is refused)


class Bank(Component):
    """The main capacitor bank: the band of the tank."""
    slot = 'component:bank'

    def pretune(self, ex, project, cell, tag):
        """bank step: design the array on its own; sets its sizing knobs in the project and returns the record (None: the
        starting values are kept)."""
        return None

    def resize(self, project, factor):
        """Scale the capacitance of the bank by `factor` as far as it stays legal, the other arrays of the tank with it;
        returns the factor applied."""
        from . import autosize as A
        return A._scale_param_legal(project, C.knob(project, C.BANK, 'capacitance'), factor,
                                    also=(C.knob(project, C.AUX, 'capacitance') or C.AUX_CAPACITANCE,))

    def coarsen(self, project):
        """At the smallest legal unit: give up one bit (half the units). Returns the new number of bits, None when the
        array cannot get coarser."""
        return None

    def codes(self, project):
        """The representative codes (lowest frequency, middle, highest frequency) of the three-code evaluation."""
        return C.codes3(project, C.BANK)


class AuxBank(Component):
    """The second bank of a structure that tunes its 2f return per main code."""
    slot = 'component:aux_bank'

    def track(self, project, cell):
        """seed step: let the aux code follow the main code where the structure needs it; returns the record or None."""
        return None

    def follow_pretune(self, project, before):
        """After the main bank's pre-tune (before: the sizing knobs it started from): keep the aux bank's own switches."""

    def calibrate(self, ex, project, cell, ev, codes, quick=False, prev_aux=None, judge=None):
        """2f step: the aux code of every evaluated main code; returns (evaluation, project, codes, record)."""
        return ev, project, codes, {'skipped': 'the strategy %s selects no codes' % self.name}

    def bracket(self, project, table):
        """The aux codes worth measuring at one main code ({'candidates': [...], ...}) from its CM table, None when the
        table does not say (the per-code search is then a coarse one). The code calibration of the delivery uses it too."""
        return None

    def size(self, ex, project, cell, codes):
        """2f step: does the range of the bank reach the alignment; returns the record with `chosen_factor`."""
        return {'chosen_factor': 1.0}

    def resize(self, project, factor):
        key = C.knob(project, C.AUX, 'capacitance')
        project['parameters'][key] = round(float(project['parameters'][key]) * factor, 6)

    def other_codes(self, project, code=None):
        """Aux codes to try when an end code does not start ([]: the aux code is not free there)."""
        return []

    def loads_tank(self, project):
        """Does the bank load the differential tank, so that its switch width is a gain knob?"""
        return False


class TailResistor(Component):
    """The switched tail resistor: trades excess loop gain for current, code by code."""
    slot = 'component:tail_r'

    def applicable(self, ctx):
        """None, or why the gain recovery does not use the array on this design (ctx: project, cell)."""
        return None

    def install(self, project, value, cfg):
        """Write the array into a trial project with the settings cfg: value is a code or a table {main code: code}.
        Returns None or why it cannot."""
        return 'not implemented'

    def stage(self, ex, project, cell, ev, codes, rec, info, ctx, src, broken, recovery_cell, failed):
        """recover step: measure, select, verify. Returns the verified (evaluation, project, codes, label, attempt) or
        None; the record goes to info['tail_r']."""
        return None

    def select(self, model, codes, cfg, **limits):
        """The code table and unit resistance from the fitted measurement."""
        raise NotImplementedError

    def correct(self, table, h1, model, cfg, need, **limits):
        """(table, changes) after the verification found a code short of gain."""
        return table, []


class NoPart(AuxBank, TailResistor):
    """The part is left as it is (`--use component:<role>=none`); component() returns None for it."""
    name = NONE
    doc = 'no step designs the part; it stays as the design has it and only scales with the main bank'


for _s in (CurrentSource(), SelfBiased()):
    register('bias', _s)
for _s in (No2f(), AuxPerCode(), Ratio(), CmrZ11()):
    register('harmonic_2f', _s)
register('gain_knobs', GainKnobs())
for _s in (Candidates(), NoCandidates()):
    register('candidates', _s)
for _slot in (PART + C.AUX, PART + C.TAIL):
    register(_slot, NoPart())

from . import bank_binary, aux_bank_binary, tail_r_binary  # noqa: E402,F401 - register the built-in parts
