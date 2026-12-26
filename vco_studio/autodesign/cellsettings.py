"""The settings of a design cell a user may give (``launch run --set cell.<key>=<value>``): what each takes.  An unknown key or a
value it does not take is refused before the design starts, with the keys or the choices named.

What the task says is not here (PDK, structure, frequency, power, tuning range, bits, supply: the spec and ``--family``), nor
what the steps write into the cell.  The defaults and what a setting does are at the code that reads it: flowopts.py,
pvtdesign.py, multistart.py, autosize.py, gainmodel.py, tailsel.py.
"""
from __future__ import annotations

from . import flowopts, multistart, pvtdesign


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError('a number is required')
    return value


def _count(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError('a whole number >= 0 is required')
    return value


_WORDS = {'true': True, 'on': True, 'yes': True, 'false': False, 'off': False, 'no': False}


def _switch(value):
    if isinstance(value, str) and value.strip().lower() in _WORDS:
        return _WORDS[value.strip().lower()]
    if value in (0, 1):                      # the booleans too
        return bool(value)
    raise ValueError('true or false is required')


def _object(value):
    if not isinstance(value, dict):
        raise ValueError('a JSON object is required')
    return value


def _choice(*words):
    def take(value):
        if value not in words:
            raise ValueError('one of %s is required' % ' | '.join(words))
        return value
    return take


def _bank_style(value):
    from ..kernel.generator import BANK_STYLES
    styles = list(value.values()) if isinstance(value, dict) and value else [value]
    if any(style not in BANK_STYLES for style in styles):
        raise ValueError('one of %s is required, or {register: style}' % ' | '.join(BANK_STYLES))
    return value


def _capacitor(value):
    from ..kernel.fabrication import capacitor_kinds
    if value in (None, ''):
        raise ValueError('mom | mim or {array|fixed|decap: mom|mim} is required')
    capacitor_kinds({'capacitor': value})
    return value


def _like(default):
    return _switch if isinstance(default, bool) else _count if isinstance(default, int) else _number


SETTINGS = {
    # the circuit
    'bank_style': _bank_style, 'capacitor': _capacitor, 'decap': _object, 'params': _object, 'q_target': _number, 'aux_track_offset': _count,
    # targets and tolerances
    'tr_design_margin': _number, 'tr_scan_offset': _number, 'f_tol': _number, 'p_tol': _number, 'p_target_frac': _number,
    'p_floor_frac': _number, 'gain_min': _number, 'gain_target': _number, 'gain_unified': _switch, 'vdd_alternatives': _count,
    'h1_no_osc_gain': _choice('resonance', 'z21_peak'),
    # judge the band as the layout will leave it (layout_estimate.py; on for a new task, taken when the design starts)
    'layout_estimate': _switch,
    # stops and budgets
    'infeasible_power_ratio': _number, 'infeasible_gain_ratio': _number, 'infeasible_measured_ratio': _number, 'gain_budget': _count,
    'recovery_verify': _count, 'recover_prune_margin': _number, 'recover_prune_plan_margin': _number,
    # sizing search
    'tr_repair_steps': _count, 'tr_repair_margin': _number, 'realize_ladder_max': _count, 'ladder_tr_floor': _number, 'ladder_f_tol': _number,
    'ladder_measured_share': _switch, 'local_power_fit': _switch, 'osc_power_model': _switch, 'osc_power_vdd_scan': _switch,
    # tail-resistor code
    'tail_r': _switch, 'tail_r_budget': _count, 'tail_r_reserve': _number, 'tail_r_gain_margin': _number, 'tail_r_p_frac': _number,
    'tail_r_pn_max': _number,
    **{key: _like(value) for table in (flowopts.DEFAULTS, pvtdesign.DEFAULTS, multistart.DEFAULTS) for key, value in table.items()},
}


def check(key, value):
    """The value of the setting ``key`` as the cell takes it; ValueError for an unknown key or a value it does not take."""
    take = SETTINGS.get(key)
    if take is None:
        raise ValueError('cell.%s is not a cell setting (settings: %s)' % (key, ', '.join(sorted(SETTINGS))))
    try:
        return take(value)
    except ValueError as exc:
        raise ValueError('cell.%s=%s: %s' % (key, value, exc)) from exc
