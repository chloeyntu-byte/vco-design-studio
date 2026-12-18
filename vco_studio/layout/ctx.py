"""Build context shared by the module builders: rules, naming, pcell parameter strings."""
import json
from pathlib import Path

from .geom import Cell
from . import layers as _layers
from . import pcells as _pcells
from .pcells import fmt_um, snap

ROOT = Path(__file__).resolve().parents[2]


class PdkMismatch(ValueError):
    """The design, template and layout binding must agree on the technology."""


def _layout_data(pdk, generated=None, binding=None, source=None):
    from .. import pdkreg, site
    src = Path(source) if source else Path(generated) / 'binding.json' if generated is not None else None
    if binding is None:
        binding = json.loads(src.read_text()) if src is not None and src.is_file() else {}
    config = binding.get('layout')
    if not isinstance(config, dict) and pdk:
        src = pdkreg.binding_file(pdk)
        if src is not None:
            config = json.loads(Path(src).read_text()).get('layout')
    config = config if isinstance(config, dict) else {}

    def resolve(value):
        if not isinstance(value, str):
            return value
        path = Path(value)
        if value.startswith('@'):
            path = Path(site.resolve(value))
        elif src is not None and not path.is_absolute():
            path = Path(src).parent / path
        return json.loads(path.read_text())

    return {key: resolve(config[key]) for key in ('rules', 'roles', 'overrides', 'flux_technology') if key in config}


def load_rules_file(pdk='demo_a', *, generated=None, binding=None, source=None):
    from . import pdkdata
    data = _layout_data(pdk, generated, binding, source)
    rules = data.get('rules')
    roles = data.get('roles')
    if rules and rules.get('schema') == 'vco.layout_roles.v1':
        roles, rules = rules, None
    if rules is None and roles is not None:
        rules = pdkdata.legacy_view(roles)
    if not isinstance(rules, dict):
        raise PdkMismatch('No layout rules for %s. Set layout.rules or layout.roles in the binding.' % pdk)
    if rules.get('pdk') != pdk or (roles and roles.get('pdk') != pdk):
        raise PdkMismatch('The layout rules or roles belong to a different technology than %s' % pdk)
    if roles:
        rules['_roles'] = roles
    if data.get('flux_technology'):
        rules['_flux_technology'] = data['flux_technology']
    if (binding or {}).get('layout', {}).get('offline_example') or (roles or {}).get('offline_example'):
        rules['offline_example'] = True
    return rules


def load_rules(pdk='demo_a', *, generated=None):
    return _effective(pdk, generated)[0]


def drc_overrides(pdk='demo_a', *, generated=None):
    return _effective(pdk, generated)[1]


def _effective(pdk, generated):
    from . import pdkdata
    rules = load_rules_file(pdk, generated=generated)
    overrides = _layout_data(pdk, generated).get('overrides') or {}
    if not overrides.get('overrides'):
        return rules, []
    rules, applied = pdkdata.apply_overrides(rules, overrides, rules.get('_roles'))
    rules['_applied_overrides'] = applied
    return rules, applied


def design_pdk(generated):
    from ..pdkreg import binding_pdk_id
    if generated is None:
        return None
    gen = Path(generated)
    path = gen / 'binding.json'
    if path.is_file():
        binding = json.loads(path.read_text())
        pdk = (binding.get('fabrication') or {}).get('pdk') or binding_pdk_id(binding)[0]
        if pdk:
            return pdk
    path = gen / 'project.json'
    return json.loads(path.read_text()).get('pdk') if path.is_file() else None


def rules_pdk(gen, template):
    dp = design_pdk(gen)
    tp = (template or {}).get('pdk')
    if dp and tp and dp != tp:
        raise PdkMismatch('The design uses %s but the layout template requires %s' % (dp, tp))
    pdk = tp or dp
    if not generator_ready(pdk, generated=gen):
        raise PdkMismatch('No enabled layout rules for %s. Configure the generated design binding.' % pdk)
    return pdk


def generator_ready(pdk, *, generated=None):
    if not pdk:
        return False
    try:
        return load_rules_file(pdk, generated=generated).get('generator_ready', True) is not False
    except (OSError, PdkMismatch):
        return False


def supported_pdks():
    from ..pdkreg import ids
    return sorted(pdk for pdk in ids() if generator_ready(pdk))


class Ctx(object):
    def __init__(self, phys, rules, template):
        self.phys, self.rules, self.t = phys, rules, template
        _layers.set_active(rules)
        self.top = phys['top']
        self.cells = {}
        self.report = {'modules': {}, 'limits': []}
        self.flat = []          # flat blocks (device groups merged into a parent): kept for footprint checks

    def layer(self, use):
        """Layer name of a functional use (coil_body, leg, coil_ring ...), stack role (metal3, top-1, via2 ...) or
        layer name in the build's PDK: layers.layer(self.rules, use)."""
        return _layers.layer(self.rules, use)

    def layers(self, use):
        return _layers.layers(self.rules, use)

    def via(self, lo, hi):
        """rules['vias'] key between two adjacent metals (uses / roles / names)."""
        return _layers.via(self.rules, lo, hi)

    def cellname(self, suffix):
        return '%s_%s' % (self.top, suffix)

    def new(self, name):
        c = Cell(name, self.rules)
        self.cells[name] = c
        return c

    def phys_cell(self, suffix):
        return self.phys['cells'][self.cellname(suffix)]

    def opt(self, *keys, default=None):
        d = self.t
        for k in keys:
            if not isinstance(d, dict) or k not in d:
                return default
            d = d[k]
        return d

    def limit(self, text):
        if text not in self.report['limits']:
            self.report['limits'].append(text)


def mos_params(d, nf=None):
    """Pcell parameters of an RF MOS (design dict, w / l um) on the active PDK (device role ``params`` / ``param_type``:
    demo_a binding_device wr / nr / lr '2u' strings, demo_a binding_device w / fingers / l SI floats)."""
    role = _pcells.kind_role(d.get('kind') if d.get('kind') in ('nmos', 'pmos') else 'nmos')
    return _pcells.pcell_params(role, {'w': d['w'], 'nf': int(nf or d['nf']), 'l': d['l']}, ('w', 'nf', 'l'))


def mim_params(d):
    """Pcell parameters of a MIM (design dict lt / wt um, mimflag) on the active PDK (role cap_mim; a PDK whose MIM has
    no mimflag parameter leaves it out)."""
    if d.get('cap') == 'mom':
        raise ValueError('%s is a PDK MOM (binding_device, capacitor = mom): this generator draws MIM only; draw it with '
                         'blocks.capunit.cap_unit(ctx, "mom", ...) or generate the design with capacitor = mim' % d.get('name'))
    return _pcells.pcell_params('cap_mim', {'l': d['lt'], 'w': d['wt'], 'mimflag': int(d['mimflag'])}, ('l', 'w', 'mimflag'))


def res_params(d):
    """Pcell parameters of the bias resistor (role res_hi; demo_a binding_device l / w + sumL / sumW, demo_a binding_device segL / segW)."""
    return _pcells.pcell_params('res_hi', {'l': d['l'], 'w': d['w']}, ('l', 'w'))


RESISTOR_ROW_GAP = 0.90  # 0.22 um RPO extension per edge, plus RPO.S.1 >= 0.43 um


def resistor_height(d):
    """Height of parallel poly rows separated by the PDK RPO spacing plus grid margin."""
    return d['w'] * d['m'] + RESISTOR_ROW_GAP * (d['m'] - 1)


def draw_resistor(cell, d, x, y, orient='R0', *, name=None, vertical_sign=1, first_copy=0):
    """Draw the graph multiplicity as separate parallel PCells and two M1 end buses (offsets of the horizontal resistor
    frame FRAME_RES). A bias resistor whose frame has the channel wiring (wiring.STRATEGIES, e.g. res_vertical) is drawn
    by chan.draw_resistor; any other frame stops with pcells.DeviceFrameError."""
    from . import wiring
    if wiring.channel(['res_hi'], block='bias resistor'):
        from . import chan
        return chan.draw_resistor(cell, d, x, y, orient, name=name, vertical_sign=vertical_sign, first_copy=first_copy)
    _pcells.framed(_pcells.FRAME_RES, 'res_hi', {'l': d['l'], 'w': d['w']})
    name = name or d['name']
    for row in range(d['m']):
        index = first_copy + row
        label = name + '_P%d' % (index + 1) if index else name
        offset = row * (d['w'] + RESISTOR_ROW_GAP) * vertical_sign
        placed = cell.pcell(label, _pcells.cell('res'), res_params(d), x, snap(y + offset - d['w'] / 2), orient)
        if index:
            placed.parallel_of = name
    if d['m'] > 1:
        mirror = -1 if orient == 'MY' else 1
        y_last = y + (resistor_height(d) - d['w']) * vertical_sign
        for left, right in ((0.02, 0.17), (d['l'] + 0.53, d['l'] + 0.68)):
            lo, hi = sorted((snap(x + mirror * left), snap(x + mirror * right)))
            cell.rect('metal1', (lo, snap(min(y, y_last) - 0.2), hi, snap(max(y, y_last) + 0.2)))


def draw_tap_resistor_rows(cell, d, x, y):
    """Fold a long opposite-tap resistor below the tap, keeping the center-column pads fixed."""
    rows = 10
    if d['m'] <= rows:
        draw_resistor(cell, d, x, y, vertical_sign=-1)
        return

    columns = []
    for index, first in enumerate(range(0, d['m'], rows)):
        # Leave the original via landings at ±3.5 µm clear of the adjacent M1 end buses.
        if index == 0:
            origin = x
        else:
            offset = 4.7 + 2.5 * ((index - 1) // 2)
            origin = snap(x + offset if index % 2 else x - offset)
        columns.append(origin)
        draw_resistor(cell, dict(d, m=min(rows, d['m'] - first)), origin, y,
                      vertical_sign=-1, first_copy=first)

    pad = 0.22  # 0.44 µm fits a DRC-compliant 2 × 2 VIA1 array.
    for terminal, bus_y in ((0.095, y + 0.82), (d['l'] + 0.605, y + 1.45)):
        taps = [snap(origin + terminal) for origin in columns]
        cell.rect('metal2', (min(taps) - pad, bus_y - pad, max(taps) + pad, bus_y + pad))
        for tap in taps:
            cell.rect('metal1', (tap - pad, y - pad, tap + pad, bus_y + pad))
            cell.stack('metal1', 'metal2', (tap - pad, bus_y - pad, tap + pad, bus_y + pad))


# role aliases of a differential bank slice whose schematic names its devices differently (Lim CTU_AUX: C3 = CN,
# R0 = RBP): the device is found by its nodes when no device carries the role name
_ROLE = {'CN': ('cap', 'p', 'N'), 'RBP': ('res', 'n', 'net2')}


def dev(cell_phys, name):
    for d in cell_phys['devices']:
        if d['name'] == name:
            return d
    if name in _ROLE:
        kind, node, net = _ROLE[name]
        hit = [d for d in cell_phys['devices'] if d.get('kind') == kind and d['nodes'].get(node) == net]
        if len(hit) == 1:
            return hit[0]
    raise KeyError(name)
