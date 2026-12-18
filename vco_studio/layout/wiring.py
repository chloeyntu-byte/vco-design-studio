"""Block wiring strategies per device terminal frame (layout validation b3): one table, chosen by data.

A device role of a PDK (``data/layout_rules/<pdk>.roles.json`` devices) names its geometry model; the model gives the
terminal **frame** (pcells.MODELS / the role's ``geometry.frame``). The block wiring (gm pair, bank, fixed caps, DECAP,
bias resistor) is written per frame family and chosen here from the frames of the devices a block draws, never from
the PDK or the structure name:

* family ``fitted``: the demo_a block code (gm.pair_cell, bitbank / sca, passive.fixed_caps / decap_column,
  ctx.draw_resistor), written for the fitted frames of the demo_a pcells (mos_dgs, logic_mos, mim_tab, mom,
  res_horizontal). Unchanged: it keeps its own offsets.
* family ``channel``: the frame-generic block code of :mod:`.chan`. It reads every coordinate from the device model
  (bbox, terminal boxes, the shapes the frame declares) and the PDK rules (via sizes, metal widths / spacings,
  local wiring levels): devices are joined by vertical drops on the level above their terminals and horizontal tracks
  in a channel band, the RF straps and capacitor plates on the top levels. Any PDK whose devices have one of these
  frames reuses it.

:data:`STRATEGIES` is the one table: frame -> :class:`Strategy` (device class, family, what the channel code derives
from the model). A block asks :func:`family` for the roles it draws; a mix of families or an unknown frame stops with
pcells.DeviceFrameError (the block needs wiring for that frame).
"""
from . import pcells as _pcells


class Strategy(object):
    """Wiring strategy of one terminal frame: ``device`` (mos | cap | res), ``family`` (fitted | channel), ``derives``
    (what the channel code takes from the model), ``requires`` (terminals / shapes the frame must declare)."""

    def __init__(self, frame, device, family, derives='', requires=()):
        self.frame, self.device, self.family, self.derives, self.requires = frame, device, family, derives, tuple(requires)

    def as_dict(self):
        return {'frame': self.frame, 'device': self.device, 'family': self.family, 'derives': self.derives,
                'requires': list(self.requires)}

    def __repr__(self):
        return 'Strategy(%s, %s, %s)' % (self.frame, self.device, self.family)


FITTED, CHANNEL = 'fitted', 'channel'

STRATEGIES = {
    # demo_a fitted frames: their block code (unchanged) keeps the fitted offsets
    'mos_dgs': Strategy('mos_dgs', 'mos', FITTED, 'gm.pair_cell, bitbank / array / sca slices, passive src_row'),
    'logic_mos': Strategy('logic_mos', 'mos', FITTED, 'bitbank logic switch wrapper (pcells.draw_logic_switch)'),
    'mim_tab': Strategy('mim_tab', 'cap', FITTED, 'bitbank / sca MIM columns, passive.fixed_caps, DECAP column'),
    'mom': Strategy('mom', 'cap', FITTED, 'blocks.capunit MOM units'),
    'res_horizontal': Strategy('res_horizontal', 'res', FITTED, 'ctx.draw_resistor (horizontal rows, M1 end buses)'),
    # frame-generic channel wiring (chan.py)
    'mos_side_gate': Strategy(
        'mos_side_gate', 'mos', CHANNEL,
        'slot width / height = model bbox; G, S, D drops on the level above their terminal layer over the terminal '
        'boxes; B: the terminal strip extended past the bbox edge it touches, stacked there; device gaps from the gm / '
        'sca registry',
        requires=('G', 'S', 'D', 'B')),
    'mim_top_pair': Strategy(
        'mim_top_pair', 'cap', CHANNEL,
        'column pitch / row pitch = model bbox + gap; PLUS bar on the PLUS terminal height (top layer, clipped by the '
        'wide-metal spacing to MINUS); MINUS: top -> local_top stack where the MINUS terminal overlaps the '
        'bottom-plate shape above the MIM shape; clearance to a same-layer leg from the rules (wide spacing)',
        requires=('PLUS', 'MINUS', 'shape:mim', 'shape:bottom_plate')),
    'res_vertical': Strategy(
        'res_vertical', 'res', CHANNEL,
        'copies side by side (bbox width + gap); PLUS bar tab down to the channel, MINUS bar extended past the bbox '
        'side and dropped on the level above it',
        requires=('PLUS', 'MINUS')),
}


def _rules(rules=None):
    return _pcells._rules(rules)


def frame_of(role, rules=None):
    """Terminal frame of a device role on the rules' PDK (fallback resolved)."""
    ent = _pcells.device(role, rules)
    return _pcells.model_of(ent)[1]


def strategy(role, rules=None):
    fr = frame_of(role, rules)
    st = STRATEGIES.get(fr)
    if st is None:
        ent = _pcells.device(role, rules)
        raise _pcells.DeviceFrameError('%s: device %s (%s) has terminal frame %s; no block wiring strategy for it (wiring.STRATEGIES: %s)'
                                       % (_rules(rules).get('pdk'), role, ent.get('cell'), fr, ', '.join(sorted(STRATEGIES))))
    return st


def family(roles, rules=None, block='block'):
    """Wiring family (fitted | channel) of a block drawing the device ``roles``; DeviceFrameError on a mix."""
    sts = [(r, strategy(r, rules)) for r in roles]
    fams = sorted({s.family for _, s in sts})
    if len(fams) != 1:
        raise _pcells.DeviceFrameError('%s: %s draws devices of different wiring families (%s)' % (
            _rules(rules).get('pdk'), block, ', '.join('%s=%s/%s' % (r, s.frame, s.family) for r, s in sts)))
    return fams[0]


def channel(roles, rules=None, block='block'):
    """True when the block's devices use the frame-generic channel wiring (chan.py)."""
    return family(roles, rules, block) == CHANNEL


def mos_role(kind, rules=None):
    return _pcells.kind_role(kind if kind in ('nmos', 'pmos') else 'nmos', rules)


def cap_role(d=None, rules=None):
    """Device role of a capacitor device dict: cap_mom for a MOM (``cap`` mom; the roles' ``fallback`` resolves a PDK
    without MOM to its MIM), else the MIM role."""
    if d is not None and d.get('cap') == 'mom':
        return 'cap_mom'
    return _pcells.kind_role('cap', rules)


def resolved_role(role, rules=None):
    """The device role a role resolves to through the roles' ``fallback`` data (demo_a cap_mom -> cap_mim)."""
    from . import pdkdata
    return pdkdata.device(_pcells.roles(rules), role)[1][-1]


def bank_roles(rules=None):
    """Roles a switched-capacitor bank draws: switch, inverter pair, capacitor, bias resistor."""
    return [mos_role('nmos', rules), mos_role('pmos', rules), cap_role(None, rules), 'res_hi']


def table():
    """The strategy table as data (docs / receipts)."""
    return {k: v.as_dict() for k, v in sorted(STRATEGIES.items())}
