"""Flow options of the cell design: switches of the design steps (seed ... explore) that do not change the acceptance.
Each is a cell option, on by default; off gives the earlier flow call for call (the pre-R1 step fingerprints,
tests/steps_harness.py, run with every option off). R1 2026-12-22: five that cut solver calls; T6 2026-12-24: three
that repair two defects of the 2f step and the explore variants.

  pvt_prior      the first TT TR target and the TT gain acceptance / target come from the per PDK x structure priors
                 `pvt_shrink` and `pvt_gain_ratio` (coefficients.table); the measured values correct them
  checks_first   gain and pvt run before multistart and twof; a candidate that does not pass gets neither
  recover_prune  gain recovery: knob tiers by hit rate, model predictions drop hopeless values before the tank scan,
                 the first HB of the verified probes starts together
  redesign_warm  a PVT TR redesign round starts from the current design (bank pre-tune measurements reused, the
                 previous aux codes as the 2f start)
  hb_dedupe      the realize HB that is expected to converge runs with noise, so the three-code step does not repeat it
  cmr_device_caps    the CMR network design (2f strategy cmr_z11) reads a design variable that is a PDK fixed capacitor
                     from the device's modelled value; before, every such design failed with KeyError 'c' (the
                     generated graph has no parameter c for a MOM / MIM device) and the 2f design never ran
  variant_power_keep the lower-power variant of the explore step (power_low) keeps its power target through its 2f
                     step; before, the 2f re-shape went back to full power and the variant was another full-power design
  variant_2f_quick   an explore variant of a design whose 2f step reports it aligned keeps the inherited 2f factors when
                     its own detune is still within the alignment bound (ratio strategy: no grid search)

Set with `launch run --set cell.<name>=false`, `launch step run --set cell.<name>=false` (managed) or
`launch autosize --flow-opt <name>=false`.
"""
from __future__ import annotations

DEFAULTS = {'pvt_prior': True, 'checks_first': True, 'recover_prune': True, 'redesign_warm': True, 'hb_dedupe': True,
            'cmr_device_caps': True, 'variant_power_keep': True, 'variant_2f_quick': True}
NAMES = tuple(DEFAULTS)
_OFF = ('0', 'false', 'no', 'off', '')
# options that are gone: setting one is refused with the reason
REMOVED = {'measure_entry': 'the option was removed: every measurement of the design steps and the delivery chain goes through '
                            'the measure layer (vco_studio/measure, docs/METHODS.md)'}


def truth(v, default=True):
    if v is None:
        return bool(default)
    if isinstance(v, str):
        return v.strip().lower() not in _OFF
    return bool(v)


def on(cell, name):
    """Is the flow option on for this cell (default: on)?"""
    return truth((cell or {}).get(name), DEFAULTS[name])


def record(cell):
    """{option: bool} as the cell runs them (autosize.json `flow_options`)."""
    return {k: on(cell, k) for k in NAMES}


def parse(items):
    """['name=value', ...] -> {name: bool}; unknown names are refused."""
    out = {}
    for item in items or []:
        k, sep, v = str(item).partition('=')
        k = k.strip()
        if k in REMOVED:
            raise ValueError('%s: %s' % (k, REMOVED[k]))
        if k not in DEFAULTS:
            raise ValueError('unknown flow option %r (options: %s)' % (k, ', '.join(NAMES)))
        out[k] = truth(v if sep else 'true')
    return out
