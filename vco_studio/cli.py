"""Command line interface of the VCO design system.

Exit codes (tool contract v1.5, stable for agents and scripts):
  0   success
  1   failure: an operational error (JSON error on stderr), or the solver ran but the measurement failed
      (status != measured, any sweep point failed, or the solver timed out)
  2   invalid request or missing dependency (bad arguments, spec, paths, state) -> JSON error on stderr
  3   cancelled (SIGTERM to the process group, the run's control/cancel file, or Ctrl-C); children are stopped first
No other exit code is used (a timeout is named by the result's failure_class, a Ctrl-C by the error's kind).

--command-wrapper PREFIX (anywhere before a `--`; or the environment variable VCO_COMMAND_WRAPPER) runs the
external Virtuoso and Spectre commands under PREFIX, a lock command line such as "my-lock run eda --", in place of
the site sim_lock_command; an empty PREFIX runs them without a wrapper.
"""
import argparse
import json
import re
import signal
import sys
from pathlib import Path

from .kernel.cliutil import (
    COMMAND_WRAPPER_ENV, EXIT_CANCELLED, EXIT_ERROR, EXIT_INTERRUPTED, EXIT_INVALID, EXIT_MEASURE_FAILED, EXIT_OK,  # noqa: F401
    EXIT_TIMEOUT, InvalidRequest, _finite_float, _fraction, _positive_float)
from .kernel.common import read_json, write_json, ROOT
from .kernel.runner import SolverInterrupted


def _project_and_out(c):
    """``--project P --out O`` (tool contract v1.7); the positional project and ``--output`` are the former spelling."""
    c.add_argument('project', nargs='?', help='former spelling of --project')
    c.add_argument('--project', dest='project_file', metavar='P', help='project JSON')
    c.add_argument('--out', '--output', dest='output', required=True, metavar='O', help='what is written; must not exist')


def build_parser():
    from .kernel.site import version
    p = argparse.ArgumentParser(
        prog='launch',
        description='VCO Design Studio %s — topology catalog, spec-driven design flow, measured evidence. '
                    'Start with: launch quickstart' % version(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split('\n', 2)[2])
    p.add_argument('--version', action='version', version=version())
    sub = p.add_subparsers(dest='command', metavar='<command>')
    sub.required = True

    def cmd(name, help_text):
        return sub.add_parser(name, help=help_text, description=help_text)

    cmd('quickstart', 'print the shortest correct command sequence for a new design task')
    cmd('site', 'show the user site configuration (solver, Python, optional knowledge backend, outputs and evidence)')
    c = cmd('spec-check', 'validate a spec JSON and print the normalized form + warnings')
    c.add_argument('spec')
    cmd('spec-fields', 'list every spec field with type and meaning')
    cmd('catalog', 'list the installed topology families (structure packs) and their variants')
    c = cmd('bindings', 'list the PDK model bindings: shipped with the program and registered by the site (launch pdk list)')
    c.add_argument('--pdk')
    cmd('baselines', 'list installed reference baselines (Class-B pack)')
    c = cmd('describe', 'describe one family/variant (mechanism, controls, defaults); without a family: the tool '
            'self-description of the tool contract v1 (launch describe --json)')
    c.add_argument('family', nargs='?')
    c.add_argument('--variant')
    c.add_argument('--json', action='store_true', help='JSON output (always JSON; accepted for the tool contract)')

    c = cmd('evidence-query', 'find measured points near a condition; returns matches, peaks, and nearest excluded points with their deltas')
    c.add_argument('--architecture')
    c.add_argument('--variant')
    c.add_argument('--index', action='append', help='evidence index file (default: site evidence_indexes)')
    c.add_argument('--bands', action='append')
    c.add_argument('--pdk')
    c.add_argument('--frequency-hz', type=_positive_float)
    c.add_argument('--power-mw', type=_positive_float)
    c.add_argument('--vdd-v', type=_positive_float)
    c.add_argument('--temp-c', type=_finite_float)
    c.add_argument('--main-bits', type=int)
    c.add_argument('--offset', type=int, default=1000000, choices=[10000, 100000, 1000000, 10000000])
    c.add_argument('--frequency-tolerance', type=_fraction, default=.03)
    c.add_argument('--power-tolerance', type=_fraction, default=.10)
    c.add_argument('--full', action='store_true', help='include every matched point (default: compact summary)')
    c = cmd('evidence-point', 'convert one measured result.json into an evidence point line')
    c.add_argument('result')
    c.add_argument('--pdk', required=True)
    c.add_argument('--real-bank', action='store_true')
    c.add_argument('--output', required=True)

    c = cmd('native', 'native Virtuoso schematic export: launch native export|workspace|netlist-post ... (docs/NATIVE.md)')
    c.add_argument('argv', nargs='*', help='arguments of python -m vco_studio.kernel.native')
    c = cmd('project-edit', 'edit an existing project: parameters/registers (--set), instance overrides (--override), simulation settings (--simulation)')
    _project_and_out(c)
    c.add_argument('--set', action='append', default=[], metavar='KEY=VALUE',
                   help='same keys as `launch project --set`, e.g. --set tail_r=on --set tail_r.r_lsb_ohm=12 '
                        '--set tail_r=off')
    c.add_argument('--override', action='append', default=[], metavar='SUBCKT/INST:PARAM=VALUE',
                   help="instance override, e.g. --override CT_R3U_main/R0:l=3e-4 (absolute value, applied after scaling)")
    c.add_argument('--simulation', action='append', default=[], metavar='KEY=VALUE', help='e.g. --simulation harmonics=21 --simulation tstab_ns=90')
    c.add_argument('--passive-nport', nargs='+', metavar=('INTERFACE', 'TOUCHSTONE'),
                   help='simulate with the EM model of the whole Passive_TOP: the interface JSON and its Touchstone file (default: the one the '
                        'interface records); docs/PASSIVE.md')
    c = cmd('project', 'create a project JSON for a family/variant on a PDK binding (inherits spec conditions when --spec is given)')
    c.add_argument('family')
    c.add_argument('--variant')
    c.add_argument('--binding', help='binding JSON path, or a registered PDK id / alias (launch pdk list)')
    c.add_argument('--spec', help='spec JSON: inherit pdk/vdd/temp/center frequency/bits')
    c.add_argument('--set', action='append', default=[], metavar='KEY=VALUE',
                   help='override parameters.KEY, registers.NAME.bits/value, tail_r=on|off|{...} / tail_r.<field>, bank_style, capacitor, switch_device, naming, hierarchy=flat|split or magnetics.<M>.structure|mode|params.<p>|legs.<p>|pgs.<k>|ring.<k> (docs/PASSIVE.md), e.g. --set L_scale=1.2 --set main.bits=5 --set bank_style=scaled')
    c.add_argument('--output', required=True)
    c = cmd('generate', 'generate netlist/testbench/manifest for a project into a NEW directory')
    _project_and_out(c)
    c = cmd('simulate', 'run one bounded HB/PN simulation of a generated design (use your scheduler if needed)')
    c.add_argument('generated')
    c.add_argument('--output')
    c.add_argument('--timeout', type=_positive_float, default=300)
    c = cmd('bank-ac', 'switched-bank two-port AC matrix at given codes/frequencies (Cap Lab analysis)')
    c.add_argument('generated')
    c.add_argument('--output', required=True)
    c.add_argument('--bank', default='main')
    c.add_argument('--codes', default='0,15', help='comma list, e.g. 0,15')
    c.add_argument('--freq-ghz', default='5,10,15,20,25', help='comma list of increasing GHz values')
    c.add_argument('--vcm', type=_finite_float)
    c.add_argument('--tank-inductance-h', type=_positive_float)
    c = cmd('representative', 'evaluate one physical design at several explicit control states (worst-case FoM)')
    c.add_argument('generated')
    c.add_argument('--output', required=True)
    c.add_argument('--codes', required=True, help='JSON file: [{"main":0,"aux":3}, ...]')
    c.add_argument('--bank-ac-options')
    c = cmd('optimize', 'bounded external circuit optimizer parameter search (variables JSON uses parameter ids, see launch spec-fields / docs)')
    c.add_argument('generated')
    c.add_argument('--output', required=True)
    c.add_argument('--variables', required=True)
    c.add_argument('--budget', type=int, default=8)
    c.add_argument('--algorithm', default='bayesian_optimization')
    c.add_argument('--codes')
    c.add_argument('--bank-ac-options')

    c = cmd('flow-init', 'create a design task from a spec (validates spec, records knowledge brief)')
    c.add_argument('--spec', required=True)
    c.add_argument('--workspace', required=True)
    c = cmd('flow-status', 'task state, every result with violations, guidance and next actions')
    c.add_argument('workspace')
    c.add_argument('--brief', action='store_true', help='compact table instead of full JSON')
    c = cmd('flow-next', 'the single next required action for this task (state machine)')
    c.add_argument('workspace')
    c = cmd('flow-add', 'add a candidate project to the task (generates it)')
    c.add_argument('workspace')
    c.add_argument('--project', required=True)
    c.add_argument('--reason', required=True)
    c.add_argument('--evidence', action='append', default=[], help='knowledge/evidence id supporting this choice (repeatable)')
    c = cmd('flow-mark', 'set a candidate disposition (exploring|rejected|adopted) with a reason')
    c.add_argument('workspace')
    c.add_argument('candidate')
    c.add_argument('disposition', choices=['exploring', 'rejected', 'adopted'])
    c.add_argument('--reason', required=True)
    c = cmd('flow-measure', 'simulate the candidate at its current controls (counts against budget)')
    c.add_argument('workspace')
    c.add_argument('candidate')
    c.add_argument('--timeout', type=_positive_float, default=300)
    c = cmd('flow-sweep', 'simulate the candidate at several control states; prints a summary table')
    c.add_argument('workspace')
    c.add_argument('candidate')
    c.add_argument('--codes', required=True, help='JSON file: [{"main":0}, {"main":15}, ...]')
    c.add_argument('--timeout', type=_positive_float, default=300)
    c = cmd('flow-converge', 're-run listed results with more HB harmonics (and tstab) to create independent convergence evidence')
    c.add_argument('workspace')
    c.add_argument('candidate')
    c.add_argument('--results', required=True, help='JSON list of result.json paths to re-check')
    c.add_argument('--harmonics', type=int, default=None,
                   help='HB harmonics of the check, more than the original (default max(31, 1.5 x original), flow.converge_harmonics)')
    c.add_argument('--tstab-ns', type=_positive_float, default=120)
    c.add_argument('--timeout', type=_positive_float, default=300)
    c = cmd('flow-freeze', 'qualify the adopted control-state grid (coverage, constraints, independent convergence)')
    c.add_argument('workspace')
    c.add_argument('candidate')
    c.add_argument('--results', required=True)
    c.add_argument('--convergence', required=True)
    c.add_argument('--partial', action='store_true', help='allow a subset of main codes (provisional; delivery needs all codes)')
    c.add_argument('--design-ref', default=None, help='JSON design code-rule reference (calibration.design_reference, optional '
                   'pvt_points H2/H3): the table must keep the design band and end states')

    c = cmd('diagnose', 'environment check (python, spectre, site, families)')
    c.add_argument('--workspace', default='.')
    c = cmd('gui', 'Tk UI (needs DISPLAY)')
    c.add_argument('--workspace')
    c.add_argument('--project')
    c.add_argument('--runtime')
    c.add_argument('--profile', help='Open the generated design in a vco.run.profile.v1 hand-off')
    c.add_argument('--page', choices=['topology', 'viewer', 'devices', 'guide', 'tools', 'handoff'],
                   help='page to show first (guide: the topology page with its structure notes open; tools: the '
                   'advanced tools unfolded)')
    from .kernel import cli_ext
    cli_ext.register(sub)
    return p


QUICKSTART = """VCO Design Studio — shortest correct path (copy, then edit the spec):

  S=%(root)s/launch ; W=<your writable dir>/<task>
  1. $S spec-fields                      # what a spec may contain
     write $W/spec.json  (required: pdk, frequency_band_hz, power_max_mw; usually pn_targets_dbc_hz)
     $S spec-check $W/spec.json         # validates + shows defaults (vdd, temp 27, enforcement)
  2. $S flow-init --spec $W/spec.json --workspace $W/task
  3. $S select --spec $W/spec.json      # ranks user measurements; empty until evidence is supplied
     $S evidence-query --pdk <pdk> --frequency-hz <f> --power-mw <P> --temp-c 27
  4. $S project <family> --variant <v> --spec $W/spec.json --output $W/p1.json   # inherits pdk/vdd/temp/f0
     ($S seed --spec $W/spec.json --family <family> gives sizing from the nearest measured design)
  5. $S flow-add $W/task --project $W/p1.json --reason "<why>" --evidence <id>
  6. $S flow-measure $W/task candidate_001
     $S flow-next $W/task                # tells you exactly what to do next (diagnosis + knowledge)
  7. sweep codes -> converge -> freeze -> deliver:
     $S flow-sweep $W/task candidate_00N --codes codes.json
     $S flow-converge $W/task candidate_00N --results picked.json
     $S flow-freeze $W/task candidate_00N --results adopted.json --convergence conv.json
     $S deliver $W/task                  # delivery package + interfaces for PVT/MC/layout/post-sim
Exit codes: 0 ok, 1 failed (incl. a failed measurement or a solver timeout), 2 invalid request or missing
dependency, 3 cancelled.
"""


def _set_register(project, reg, field, value):
    """One field of a register. ``track`` names the register whose code it follows (``off``: its own code again), ``offset``
    the codes between them; ``split`` true lets a measurement set its code apart. These three are part of the design identity."""
    from .kernel.generator import RULES, code_rule
    conf = project['registers'][reg]
    if field in ('bits', 'value'):
        conf[field] = int(value)
        return
    before = code_rule(conf)
    conf.pop('rule', None)
    if field == 'track':
        if value in (None, False, 'off'):
            conf.update(track=None, offset=0, split=False)
        elif value == reg or value not in project['registers']:
            raise InvalidRequest('%s.track names another register (%s) or off, not %r' % (reg, ', '.join(r for r in project['registers'] if r != reg), value))
        else:
            conf['track'] = value
    elif field == 'split':
        if not isinstance(value, bool):
            raise InvalidRequest('%s.split is true or false, not %r' % (reg, value))
        conf['split'] = value
    else:
        conf['offset'] = int(value)
    if code_rule(conf) != before:
        project.setdefault(RULES, {})               # an older project: its identity states the rule from now on


def _set_overrides(project, items):
    from .kernel.generator import RULE_FIELDS
    for item in items:
        if '=' not in item:
            raise InvalidRequest('--set expects KEY=VALUE, got %r' % item)
        key, value = item.split('=', 1)
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = value
        if key == 'naming':
            from .kernel.naming import version
            project[key] = version({key: parsed})
            continue
        if key == 'hierarchy':
            # Active_TOP / Passive_TOP: flat (default) | split (needs naming v2)
            if parsed not in ('flat', 'split'):
                raise InvalidRequest('hierarchy must be flat or split, got %r' % (parsed,))
            project['hierarchy'] = parsed
            continue
        if key == 'bank_style':
            # bank construction (docs/SCHEMATIC.md "Bank styles"): replicate | replicate_mcap | scaled
            from .kernel.generator import BANK_STYLES
            if parsed not in BANK_STYLES:
                raise InvalidRequest('bank_style must be one of %s, got %r' % (' | '.join(BANK_STYLES), parsed))
            project['bank_style'] = parsed
            continue
        if key == 'switch_device':
            from .kernel.bank_device import PROJECT_SCHEMA, selection
            project[key] = selection({'schema': PROJECT_SCHEMA, key: parsed})
            continue
        if key == 'capacitor':
            # capacitor kind (docs/SCHEMATIC.md "Capacitor kind"): mom | mim, or {"array"|"fixed"|"decap": kind}
            from .kernel.fabrication import capacitor_kinds
            try:
                capacitor_kinds({'capacitor': parsed})
            except ValueError as exc:
                raise InvalidRequest(str(exc))
            project['capacitor'] = parsed
            continue
        if key in ('capacitor_unit', 'switch_unit'):
            # MOM bank unit (docs/SCHEMATIC.md "Capacitor unit"): {"nh": N} | {"aspect": a} [+ "tol"];
            # per-bit bank switch split (docs/SCHEMATIC.md "Switch unit"): {"nf_max": N}; null removes the key
            from .kernel.fabrication import capacitor_unit
            from .kernel.generator import switch_unit
            try:
                (capacitor_unit if key == 'capacitor_unit' else switch_unit)({key: parsed})
            except ValueError as exc:
                raise InvalidRequest(str(exc))
            if parsed is None:
                project.pop(key, None)
            else:
                project[key] = parsed
            continue
        if key == 'tail_r' or key.startswith('tail_r.'):
            # switched tail-resistor array (docs/SCHEMATIC.md "Tail resistor array"): tail_r=on|off|{json},
            # tail_r.<field>=value; off also drops array_scaling.tail_array
            from .kernel import tailres
            try:
                if key == 'tail_r':
                    tailres.set_option(project, parsed)
                else:
                    tailres.set_field(project, key[len('tail_r.'):], parsed)
            except ValueError as exc:
                raise InvalidRequest(str(exc))
            continue
        if key.startswith('modules.'):
            # a module taken out or put in (docs/SCHEMATIC.md "Optional modules"): modules.C0=off, modules.RTAIL_N=on
            from .kernel import module_switch
            try:
                module_switch.set_module(project, key[len('modules.'):], parsed)
            except ValueError as exc:
                raise InvalidRequest(str(exc))
            continue
        if key == 'magnetics' or key.startswith('magnetics.'):
            # magnetic structure selection (docs/PASSIVE.md): magnetics.<M>.structure / mode / params|legs|pgs|ring.<k>
            from .kernel.passive_select import SelectionError, set_item
            try:
                set_item(project, key, parsed)
            except SelectionError as exc:
                raise InvalidRequest(str(exc))
            continue
        if key == 'simulation.passive_model' or key.startswith('simulation.passive_model.'):
            # per-magnet pre-simulation model (docs/PASSIVE.md "Electrical model"):
            # simulation.passive_model.magnets.<M>.kind=ideal|quick|em|em_fit, .magnets.<M>=null, =null
            from .kernel.passive_model import ModelError, set_item as model_set_item
            try:
                model_set_item(project, key, parsed)
            except ModelError as exc:
                raise InvalidRequest(str(exc))
            continue
        prefix = 'simulation.initial_conditions.'
        if key.startswith(prefix) and key[len(prefix):]:
            project.setdefault('simulation', {}).setdefault('initial_conditions', {})[key[len(prefix):]] = parsed
            continue
        if key.startswith('simulation.'):
            sub = key[len('simulation.'):]
            if not sub or '.' in sub:
                raise InvalidRequest('unknown simulation key %r (one level: simulation.<k>; nested: '
                                     'simulation.passive_model.magnets.<M>.kind, simulation.initial_conditions.<node>)' % key)
            project.setdefault('simulation', {})[sub] = parsed
            continue
        if key.startswith('parameters.'):
            key = key[len('parameters.'):]          # the same as the bare parameter name
        elif key.startswith('registers.'):
            key = key[len('registers.'):]           # registers.<reg>.<field> = <reg>.<field>
        if '.' in key:
            reg, field = key.split('.', 1)
            if reg not in project['registers'] or field not in ('bits', 'value') + RULE_FIELDS:
                raise InvalidRequest('unknown register override %r (registers: %s; fields: bits, value, track, offset, split)'
                                     % (key, ', '.join(project['registers'])))
            _set_register(project, reg, field, parsed)
        else:
            if key not in project['parameters']:
                raise InvalidRequest('unknown parameter %r; known: %s' % (key, ', '.join(sorted(project['parameters']))))
            project['parameters'][key] = parsed
    from .kernel.naming import normalize_initial_conditions
    normalize_initial_conditions(project)
    if project.get('magnetics'):
        from .kernel import fluxlink, passive_select
        try:
            lib = passive_select.library_for(project)
        except (fluxlink.FluxUnavailable, OSError):
            lib = None
        try:
            project['magnetics'] = passive_select.normalize(project, lib, strict=lib is not None)
        except passive_select.SelectionError as exc:
            raise InvalidRequest(str(exc))
        if not project['magnetics']:
            project.pop('magnetics')
    return project


def dispatch(args):
    """Return (payload, exit_code)."""
    c = args.command
    if c == 'quickstart':
        return QUICKSTART % {'root': ROOT}, EXIT_OK
    if c == 'site':
        from .kernel.site import describe
        return describe(), EXIT_OK
    if c == 'spec-check':
        from .kernel.spec import validate
        spec, warnings = validate(read_json(args.spec))
        return {'status': 'valid', 'spec': spec, 'warnings': warnings}, EXIT_OK
    if c == 'spec-fields':
        from .kernel.spec import describe, EXAMPLE
        return {'fields': describe(), 'example': EXAMPLE}, EXIT_OK
    if c == 'bindings':
        from .kernel.spec import canonical_pdk
        from .kernel import pdkreg
        out = dict(read_json(ROOT / 'data/pdk_bindings/index.json'), bindings=pdkreg.catalog_rows())
        # every registered binding (site binding_dirs, $VCO_BINDINGS_PATH; docs/NEW_PDK.md), shipped ones first
        reg = pdkreg.registry()
        for pid, e in sorted(reg['pdks'].items()):
            row = next((x for x in out['bindings'] if x['pdk'] == pid), None)
            if row is None:
                out['bindings'].append({'pdk': pid, 'file': e['file'], 'source': e['source'], 'aliases': e['aliases'],
                                        'scope': 'site binding (launch pdk check for its capabilities)'})
            elif Path(row['file']).resolve() != Path(e['file']).resolve():
                row['shadowed_by'] = e['file']
        out['registry_shadowed'] = reg['shadowed']
        if args.pdk:
            key = canonical_pdk(args.pdk)
            out['bindings'] = [x for x in out['bindings'] if x['pdk'] == key]
            if not out['bindings']:
                out['status'] = 'unknown_pdk'
        return out, EXIT_OK
    if c == 'catalog':
        from .kernel.catalog import list_families
        return list_families(), EXIT_OK
    if c == 'baselines':
        from .kernel.catalog import list_reference_baselines
        return list_reference_baselines(), EXIT_OK
    if c == 'describe':
        if not args.family:
            from .studio.handoff import describe as tool_describe
            return tool_describe(), EXIT_OK
        from .kernel.catalog import get_variant
        out = get_variant(args.family, args.variant or getattr(args, 'variant_positional', None))
        out.pop('graph', None)
        return out, EXIT_OK
    if c == 'evidence-query':
        from .autodesign.evidence import query, default_indexes, compact
        out = query(args.index if args.index is not None else default_indexes(), pdk=args.pdk,
                    frequency_hz=args.frequency_hz, power_mw=args.power_mw, vdd_v=args.vdd_v, temp_c=args.temp_c,
                    main_bits=args.main_bits, offset=args.offset, frequency_tolerance=args.frequency_tolerance,
                    power_tolerance=args.power_tolerance, band_files=args.bands, architecture=args.architecture,
                    variant=args.variant)
        return (out if args.full else compact(out)), EXIT_OK
    if c == 'evidence-point':
        from .autodesign.evidence import from_result
        out = from_result(args.result, args.pdk, real_bank=True if args.real_bank else None)
        with Path(args.output).open('x') as f:
            f.write(json.dumps(out, allow_nan=False) + '\n')
        return out, EXIT_OK
    if c in ('generate', 'project-edit'):
        if (args.project is None) == (args.project_file is None):
            raise InvalidRequest('%s needs one project: --project P' % c)
        args.project = args.project or args.project_file
    if c == 'project-edit':
        if Path(args.output).exists():
            raise FileExistsError('Project already exists: %s (choose a new --output)' % args.output)
        out = _set_overrides(read_json(args.project), args.set)
        for item in args.override:
            m = re.match(r'^([^/:]+/[^/:]+):([A-Za-z_][\w]*)=(.+)$', item)
            if not m:
                raise InvalidRequest('--override expects SUBCKT/INST:PARAM=VALUE, got %r' % item)
            path, par, val = m.groups()
            try:
                val = json.loads(val)
            except ValueError:
                pass
            out.setdefault('overrides', {}).setdefault(path, {})[par] = val
        for item in args.simulation:
            if '=' not in item:
                raise InvalidRequest('--simulation expects KEY=VALUE, got %r' % item)
            k, v = item.split('=', 1)
            if '.' in k:
                # a nested key (passive_model.magnets.<M>.kind, initial_conditions.<node>) goes through --set rules,
                # never a flat key with dots
                _set_overrides(out, ['simulation.%s=%s' % (k[len('simulation.'):] if k.startswith('simulation.') else k, v)])
                continue
            try:
                v = json.loads(v)
            except ValueError:
                pass
            out.setdefault('simulation', {})[k] = v
        if args.passive_nport:
            if len(args.passive_nport) > 2:
                raise InvalidRequest('--passive-nport takes the interface and at most one Touchstone file')
            from .kernel import nport_presim
            try:
                nport_presim.select(out, *args.passive_nport)
            except (ValueError, OSError) as exc:
                raise InvalidRequest(str(exc))
        from .kernel.naming import normalize_initial_conditions
        normalize_initial_conditions(out)
        from .kernel.generator import make_graph
        make_graph(json.loads(json.dumps(out)))          # validates the overrides against the template
        write_json(args.output, out)
        return out, EXIT_OK
    if c == 'project':
        from .kernel.catalog import default_project, new_project_hierarchy
        if Path(args.output).exists():
            raise FileExistsError('Project already exists: %s (choose a new --output)' % args.output)
        spec = None
        if args.spec:
            from .kernel.spec import validate
            spec, _ = validate(read_json(args.spec))
        out = default_project(args.family, args.variant, args.binding, spec=spec)
        out = _set_overrides(out, args.set)
        if not any(key.partition('=')[0] == 'hierarchy' for key in (args.set or [])):
            out['hierarchy'] = new_project_hierarchy(out['family'], out['variant'], out['naming'], out['binding'])
        write_json(args.output, out)
        return out, EXIT_OK
    if c == 'generate':
        from .kernel.generator import generate
        return generate(read_json(args.project), args.output), EXIT_OK
    if c == 'simulate':
        from .kernel.simulator import run
        out = run(args.generated, args.output, args.timeout)
        return out, _measure_code(out)
    if c == 'bank-ac':
        from .measure.characterize import bank_ac
        try:
            codes = [int(x) for x in args.codes.split(',')]
            freqs = [float(x) * 1e9 for x in args.freq_ghz.split(',')]
        except ValueError:
            raise InvalidRequest('--codes must be integers and --freq-ghz numbers, comma separated')
        return bank_ac(args.generated, args.output, bank=args.bank, codes=codes, frequencies_hz=freqs,
                       vcm=args.vcm, tank_inductance_h=args.tank_inductance_h), EXIT_OK
    if c == 'representative':
        from .delivery.representative import run
        out = run(args.generated, args.output, read_json(args.codes), read_json(args.bank_ac_options) if args.bank_ac_options else None)
        return out, (EXIT_OK if out.get('status') == 'completed' else EXIT_MEASURE_FAILED)
    if c == 'optimize':
        from .studio.integrations import optimize
        from .kernel.simulator import evaluate_candidate
        evaluator = evaluate_candidate
        if args.codes:
            from .delivery.representative import optimizer_evaluator
            evaluator = optimizer_evaluator(read_json(args.codes), read_json(args.bank_ac_options) if args.bank_ac_options else None)
        elif args.bank_ac_options:
            raise InvalidRequest('--bank-ac-options requires --codes')
        if args.budget < 1:
            raise InvalidRequest('--budget must be >= 1')
        return optimize(args.generated, read_json(args.variables), evaluator, args.output, algorithm=args.algorithm,
                        budget=args.budget, batch_size=min(4, args.budget)), EXIT_OK
    if c.startswith('flow-'):
        from .delivery import flow
        if c == 'flow-init':
            return flow.init_task(read_json(args.spec), args.workspace), EXIT_OK
        if c == 'flow-status':
            out = flow.status(args.workspace)
            return (flow.brief_status(out) if args.brief else out), EXIT_OK
        if c == 'flow-next':
            return flow.next_action(args.workspace), EXIT_OK
        if c == 'flow-add':
            return flow.add_candidate(args.workspace, read_json(args.project), args.reason, args.evidence), EXIT_OK
        if c == 'flow-mark':
            return flow.mark(args.workspace, args.candidate, args.disposition, args.reason), EXIT_OK
        if c == 'flow-measure':
            out = flow.measure(args.workspace, args.candidate, args.timeout)
            return out, _measure_code(out)
        if c == 'flow-sweep':
            out = flow.sweep(args.workspace, args.candidate, read_json(args.codes), args.timeout)
            return out, (EXIT_OK if out.get('all_measured') else EXIT_MEASURE_FAILED)
        if c == 'flow-converge':
            out = flow.converge(args.workspace, args.candidate, read_json(args.results), args.harmonics, args.tstab_ns, args.timeout)
            return out, (EXIT_OK if out.get('all_measured') else EXIT_MEASURE_FAILED)
        if c == 'flow-freeze':
            return flow.freeze(args.workspace, args.candidate, read_json(args.results), read_json(args.convergence), partial=args.partial,
                               design_reference=read_json(args.design_ref) if args.design_ref else None), EXIT_OK
    if c == 'diagnose':
        from .kernel.site import describe
        from .kernel.catalog import list_families
        out = describe()
        out.update({'python_running': sys.version.split()[0], 'workspace': str(Path(args.workspace).resolve()),
                    'families': len(list_families())})
        return out, EXIT_OK
    if c == 'gui':
        if args.profile:
            from .studio.handoff import read_profile
            read_profile(args.profile)
        from .studio.ui import main as gui
        return {'status': 'closed', 'exit': gui(workspace=args.workspace, project=args.project, runtime=args.runtime,
                                                page=args.page, profile=args.profile)}, EXIT_OK
    from .kernel import cli_ext
    return cli_ext.dispatch(args)


def _measure_code(result):
    if result.get('status') == 'measured':
        return EXIT_OK
    if result.get('failure_class') == 'timeout' or (result.get('receipt') or {}).get('stop_reason') == 'timeout':
        return EXIT_TIMEOUT
    return EXIT_MEASURE_FAILED


def _missing(command, module):
    from .kernel.cli_ext import part
    return _error('missing_dependency', ModuleNotFoundError(
        'launch %s needs the %s part of VCO Design Studio (vco_studio/%s), which is not installed'
        % (command, part(module) or 'optional', module.replace('.', '/'))), EXIT_INVALID)


def _sigterm(signum, frame):
    raise KeyboardInterrupt('SIGTERM')


def interrupt_code(exc):
    """Exit code of an interruption: 3 (cancelled) for SIGTERM, a cancel file and Ctrl-C (contract v1.5)."""
    return EXIT_CANCELLED


def take_command_wrapper(argv):
    """Remove ``--command-wrapper PREFIX`` / ``--command-wrapper=PREFIX`` (before any ``--``) from argv and export
    it as VCO_COMMAND_WRAPPER, which replaces the site sim_lock_command for this process and its children."""
    import os
    out, wrapper, i = [], None, 0
    while i < len(argv):
        arg = argv[i]
        if arg == '--':
            out.extend(argv[i:])
            break
        if arg == '--command-wrapper':
            if i + 1 >= len(argv):
                raise InvalidRequest('--command-wrapper needs a command prefix (use "" for none)')
            wrapper, i = argv[i + 1], i + 2
            continue
        if arg.startswith('--command-wrapper='):
            wrapper, i = arg.split('=', 1)[1], i + 1
            continue
        out.append(arg)
        i += 1
    if wrapper is not None:
        os.environ[COMMAND_WRAPPER_ENV] = wrapper
        from .kernel import site
        site.reset_cache()
    return out


def _error(kind, exc, code):
    message = ('missing field or item: %s' % exc) if isinstance(exc, KeyError) else (str(exc) or repr(exc))
    payload = {'status': 'error', 'type': type(exc).__name__, 'message': message, 'exit_code': code}
    if kind:
        payload['kind'] = kind
    print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
    return code


def main(argv=None):
    if sys.version_info < (3, 11):
        print(json.dumps({'status': 'error', 'message': 'Python 3.11+ required; set VCO_STUDIO_PYTHON'}), file=sys.stderr)
        return EXIT_INVALID
    try:
        signal.signal(signal.SIGTERM, _sigterm)
    except ValueError:
        pass
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        argv = take_command_wrapper(argv)
    except InvalidRequest as exc:
        return _error('invalid_request', exc, EXIT_INVALID)
    from .kernel.site import solver_environment
    solver_environment()
    tail = None
    from .kernel import cli_ext
    absent = cli_ext.missing(argv[0]) if argv else None
    if absent:
        return _missing(argv[0], absent)
    if argv[:1] == ['postcal']:
        from .delivery import postcal
        try:
            return postcal.main(argv[1:]) or EXIT_OK
        except (KeyboardInterrupt, SolverInterrupted) as exc:
            return _error('cancelled', exc, interrupt_code(exc))
    if argv[:1] == ['native']:
        # `launch native export|workspace ...`: the native Virtuoso schematic export (docs/SCHEMATIC.md),
        # the same as `python -m vco_studio.kernel.native ...`
        from .kernel import native
        try:
            return native.main(argv[1:]) or EXIT_OK
        except (KeyboardInterrupt, SolverInterrupted) as exc:
            return _error('cancelled', exc, interrupt_code(exc))
        except (ValueError, FileExistsError, FileNotFoundError, KeyError) as exc:
            return _error('invalid_request', exc, EXIT_INVALID)
        except Exception as exc:  # noqa: BLE001 - CLI boundary
            return _error('operational', exc, EXIT_ERROR)
    if argv[:2] == ['step', 'tool'] and '--' in argv:
        # `launch step tool <name> --task T -- <tool arguments>`: the arguments after -- go to the tool unparsed
        i = argv.index('--')
        argv, tail = argv[:i], argv[i + 1:]
    args = parser.parse_args(argv)
    if tail is not None:
        args.argv = list(args.argv or []) + tail
    try:
        payload, code = dispatch(args)
    except (KeyboardInterrupt, SolverInterrupted) as exc:
        sigterm = isinstance(exc, KeyboardInterrupt) and exc.args[:1] == ('SIGTERM',)
        return _error('cancelled' if sigterm or not isinstance(exc, KeyboardInterrupt) else 'interrupted', exc,
                      interrupt_code(exc))
    except ModuleNotFoundError as exc:
        if str(exc.name or '').startswith(__package__ + '.'):
            return _missing(args.command, exc.name[len(__package__) + 1:])
        return _error('operational', exc, EXIT_ERROR)
    except StopIteration as exc:
        return _error('invalid_request', ValueError('referenced item not found (check candidate/task ids)'), EXIT_INVALID)
    except (InvalidRequest, ValueError, FileExistsError, FileNotFoundError, KeyError, IsADirectoryError,
            NotADirectoryError, json.JSONDecodeError) as exc:
        from .kernel.exttools import ToolMissing
        return _error('missing_dependency' if isinstance(exc, ToolMissing) else 'invalid_request', exc, EXIT_INVALID)
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        return _error('operational', exc, EXIT_ERROR)
    if isinstance(payload, str):
        print(payload)
    else:
        try:
            print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
        except ValueError as exc:
            return _error('invalid_output', ValueError('result contains NaN/Infinity: %s' % exc), EXIT_ERROR)
    return code
