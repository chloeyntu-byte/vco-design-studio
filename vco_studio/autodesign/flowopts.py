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

One more cell option is not a switch but a set of names, empty by default (T5b 2026-12-25):

  measure_entry  which measurements of the flow go through the two entries of the measure layer (measure.tb.run_tests,
                 measure.scan.scan) instead of the earlier measurement code. Names: bank (bank pre-tune -> BANK_AC),
                 bias (the PVT bias replica -> BIAS_DC), scan (the tank scan -> measure.scan), cm (the CM tables of
                 the 2f step: the AC curves -> CM2F_AC, the large-signal Z2 -> OSC_HB; T5b-2a 2026-12-25), gain (the
                 loop gain -> measure.scan evaluated at the HB frequency, at the tank resonance for a design point
                 that does not oscillate; a structure whose coefficient `gain_measure` says `loopgain` keeps the
                 earlier loopgain; the same-design HB / scan ratio is then the coefficient `scan_hb_tsl`), osc (every
                 HB / PN measurement of the design steps, autosize.Executor.measure and its prefetch -> OSC_PN with
                 noise, OSC_HB without, the states of one sizing point as points on one design directory; the
                 start-up probe -> OSC_START; T5b-2b 2026-12-25), pvt (the PVT design points and the points of the
                 verification grid -> condition points of the design in OSC_HB / OSC_PN, the model sections of the
                 corner as `pvt`; without it they are generated and measured as designs of their own), chain (the
                 HB / PN measurements of the delivery chain: the main codes of regress, the (main, aux) grid of
                 calibrate, the convergence checks, flow-measure and the Spectre side of the model check -> points of
                 OSC_PN on the candidate directory, at the delivery fidelity (21 harmonics) and the converge fidelity
                 restated with the harmonics of the check (32); a state the test does not qualify for SPCRTRF-15311
                 is a failed point there; T5b-2c 2026-12-25). `all` = every name. Empty: every measurement as before,
                 the record and the step fingerprints unchanged.

A measurement that goes through an entry keeps its rows in the result long table of the cell
(`<workdir>/evidence/results.csv`, ic.results.v1), and the files of the evidence pack are formed from them
(evidence_pack.py).

Set with `launch run --set cell.measure_entry=bank,bias,scan,cm,gain,osc,pvt,chain` or
`launch autosize --flow-opt measure_entry=bank,bias,scan,cm,gain,osc,pvt` (the delivery commands take the names as
`--measure-entry`: `launch flow-measure | flow-sweep | flow-converge | flow-calibrate ... --measure-entry chain`).
"""
from __future__ import annotations

DEFAULTS = {'pvt_prior': True, 'checks_first': True, 'recover_prune': True, 'redesign_warm': True, 'hb_dedupe': True,
            'cmr_device_caps': True, 'variant_power_keep': True, 'variant_2f_quick': True}
NAMES = tuple(DEFAULTS)
_OFF = ('0', 'false', 'no', 'off', '')
MEASURE_ENTRY = 'measure_entry'
MEASURE_NAMES = ('bank', 'bias', 'scan', 'cm', 'gain', 'osc', 'pvt', 'chain')
MEASURE_WIRED = ('bank', 'bias', 'scan', 'cm', 'gain', 'osc', 'pvt', 'chain')    # the measurements that follow the option today


def truth(v, default=True):
    if v is None:
        return bool(default)
    if isinstance(v, str):
        return v.strip().lower() not in _OFF
    return bool(v)


def on(cell, name):
    """Is the flow option on for this cell (default: on)?"""
    return truth((cell or {}).get(name), DEFAULTS[name])


def measure_names(value):
    """The names of a measure_entry value in the order of MEASURE_NAMES: a comma / space / plus separated string, a list
    or a set; `all` is every name; nothing, false or `none` is the empty set. An unknown name is refused."""
    if value is None or value is False:
        return ()
    if value is True:
        value = 'all'
    if isinstance(value, str):
        words = [w for w in value.replace(',', ' ').replace('+', ' ').split() if w]
    else:
        try:
            words = [str(w).strip() for w in value]
        except TypeError:
            raise ValueError('measure_entry takes names (%s), got %r' % (', '.join(MEASURE_NAMES), value))
    words = [w.lower() for w in words]
    if any(w in ('none', 'false', 'off', '0', 'no') for w in words):
        if len(words) > 1:
            raise ValueError('measure_entry: none stands alone')
        return ()
    if 'all' in words:
        words = list(MEASURE_NAMES)
    unknown = sorted(set(words) - set(MEASURE_NAMES))
    if unknown:
        raise ValueError('unknown measure_entry name(s) %s (names: %s)' % (', '.join(unknown), ', '.join(MEASURE_NAMES)))
    return tuple(n for n in MEASURE_NAMES if n in words)


def measure_entry(cell):
    """The measurements of this cell that go through the measure-layer entries (default: none)."""
    return measure_names((cell or {}).get(MEASURE_ENTRY))


def measure_on(cell, name):
    """Does the measurement `name` (one of MEASURE_WIRED) of this cell go through the measure-layer entry?"""
    if name not in MEASURE_NAMES:
        raise KeyError(name)
    return name in MEASURE_WIRED and name in measure_entry(cell)


def record(cell):
    """{option: bool} as the cell runs them (autosize.json `flow_options`); with a non-empty measure_entry also
    `measure_entry`: the names in effect (and `measure_entry_reserved`: names given that change nothing yet; none
    today)."""
    out = {k: on(cell, k) for k in NAMES}
    names = measure_entry(cell)
    if names:
        out[MEASURE_ENTRY] = [n for n in names if n in MEASURE_WIRED]
        reserved = [n for n in names if n not in MEASURE_WIRED]
        if reserved:
            out['measure_entry_reserved'] = reserved
    return out


def parse(items):
    """['name=value', ...] -> {name: bool} (measure_entry: the list of its names); unknown names are refused."""
    out = {}
    for item in items or []:
        k, sep, v = str(item).partition('=')
        k = k.strip()
        if k == MEASURE_ENTRY:
            out[k] = list(measure_names(v if sep else 'all'))
            continue
        if k not in DEFAULTS:
            raise ValueError('unknown flow option %r (options: %s, %s)' % (k, ', '.join(NAMES), MEASURE_ENTRY))
        out[k] = truth(v if sep else 'true')
    return out
