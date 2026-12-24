"""PVT condition definitions (measurement layer): which model section each model include takes at a process corner,
the design points, the verification grid, and the project at one condition (corner, temperature, supply in percent). Nothing here measures or
judges; pvtdesign.py (design points) and stages.py (verification grid) keep their names for these.
"""
from __future__ import annotations

import copy
import re
from pathlib import Path

from ..kernel.common import evaluate_expression

PASSIVE = re.compile(r'(?:res|mim|mom|rtmom|rfres|rfmim|rfrtmom|disres|var|rfmvar|rfind)', re.I)
POINTS = (
    ('H1', {'code': 'lowest', 'corner': 'ss', 'temp_c': 80, 'vdd_pct': -5, 'what': 'loop gain (acceptance)'}),
    ('H2', {'code': 'highest', 'corner': 'ss', 'temp_c': 80, 'vdd_pct': -5, 'what': 'f_hi (high band edge)'}),
    ('H3', {'code': 'lowest', 'corner': 'ff', 'temp_c': -40, 'vdd_pct': 5, 'what': 'f_lo (low band edge)'}),
)
GRID = {'corners': ('ss', 'tt', 'ff'), 'temps': (-40, 25, 80), 'vdd_pct': (-5, 0, 5)}     # final verification grid
_INVENTORY = {}


def model_sections(path):
    # Ignore commented-out section declarations (including C-style block comments).
    text = Path(path).read_text(errors='replace')
    text = re.sub(r'/\*.*?\*/', '', text, flags=re.S)
    return set(re.findall(r'^\s*section\s+([^\s/]+)', text, re.M | re.I))


def _section_options(section, corner):
    aliases = {'fs': ('fs', 'fnsp', 'nsp'), 'sf': ('sf', 'snfp')}.get(corner, (corner,))
    if not re.search(r'(^|_)tt(?=_|$)', section):
        return [section] if corner == 'tt' else []
    return [re.sub(r'(^|_)tt(?=_|$)', lambda m: m[1] + a, section) for a in aliases]


def derive_corner(binding, corner, inventory=None):
    """Return an explicit include map; no missing active section is silently retained."""
    if corner not in ('tt', 'ff', 'ss', 'fs', 'sf'):
        raise ValueError('Unknown corner: ' + corner)
    inventory = inventory if inventory is not None else {}
    includes, fallback, missing = [], [], []
    for item in binding.get('model_includes', []):
        row = copy.deepcopy(item)
        path, section = row['path'], row.get('section')
        if not section:
            includes.append(row)
            continue
        if path not in inventory:
            inventory[path] = model_sections(path)
        found = next((s for s in _section_options(section, corner) if s in inventory[path]), None)
        if found is None and corner in ('fs', 'sf') and PASSIVE.search(section) and section in inventory[path]:
            found = section
            fallback.append({'path': path, 'section': section, 'reason': 'passive retained at TT'})
        if found is None:
            missing.append({'path': path, 'original': section, 'attempted': _section_options(section, corner)})
        else:
            row['section'] = found
            includes.append(row)
    return {'corner': corner, 'status': 'unsupported' if missing else 'supported',
            'model_includes': includes, 'fallbacks': fallback, 'missing': missing}


def _resolved(project):
    from ..kernel.generator import resolve_project
    return resolve_project(copy.deepcopy(project))


def condition(project, corner, temp_c, vdd_pct, mirror=None):
    """The project at one PVT condition: model sections of the corner (every include, MOS and passive), temperature,
    VDD x (1 + pct) and the bank logic supply x (1 + pct), vdc (scalar and bias table) through the current mirror
    when `mirror` is given (vdc structures). TT at the design temperature and 0 % returns an equal copy."""
    from ..kernel.generator import bank_logic_vdd
    p = copy.deepcopy(project)
    res = _resolved(project)
    par = p.setdefault('parameters', {})
    if corner != 'tt':
        cm = derive_corner(res['binding'], corner, _INVENTORY)
        if cm['status'] != 'supported':
            raise ValueError('corner %s unsupported by the binding: %s' % (corner, cm['missing'][:3]))
        p['binding'] = copy.deepcopy(res['binding'])
        p['binding']['model_includes'] = cm['model_includes']
    par['temp_c'] = temp_c
    k = 1 + float(vdd_pct) / 100.0
    vdd0 = float(evaluate_expression(res['parameters']['vdd']))
    vdd = round(vdd0 * k, 6)
    if abs(k - 1) > 1e-12:
        vb0 = bank_logic_vdd(res)
        par['vdd'] = vdd
        # the bank switch drivers and register bits move with the supply (a separate VDDB included)
        par['vdd_bank'] = round(vb0 * k, 6)
    if mirror is not None:
        # with a tail-resistor array the replica carries the array at the code of the point (tail_code: the table at
        # the bias-table code, else at the project's main code)
        if p.get('bias_table') and p['bias_table'].get('param') == 'vdc':
            p['bias_table'] = copy.deepcopy(p['bias_table'])
            p['bias_table']['points'] = {c: mirror.map(float(v), corner, temp_c, vdd, tail=tail_code(p, c))
                                         for c, v in p['bias_table']['points'].items()}
        if par.get('vdc') is not None:
            par['vdc'] = mirror.map(float(evaluate_expression(res['parameters']['vdc'])), corner, temp_c, vdd, tail=tail_code(p))
    return p


def tail_code(project, main=None):
    """Tail-resistor code of a project at a main code (default: its main register value) from its table (tailres.code_at),
    None without the array."""
    from ..kernel import tailres
    try:
        cfg = tailres.config(project)
    except ValueError:
        return None
    if cfg is None:
        return None
    if main is None:
        main = ((project.get('registers') or {}).get('main') or {}).get('value', 0)
    return tailres.code_at(cfg, int(main))
