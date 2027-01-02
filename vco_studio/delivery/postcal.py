"""Measure aux-code candidates on an exported split Spectre netlist."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import math
from pathlib import Path
import re
import shutil
import threading

from . import calibration
from ..kernel import pn_check, site
from ..kernel.common import read_json, sha256, write_json
from ..kernel.runner import run_bounded, wrap_env
from ..kernel.simulator import PN_OFFSETS, parse_result, psf_values
from ..kernel.spec import validate

PATH_REF = re.compile(r'(?m)(^\s*(?:include|ahdl_include)\s+|\bnport\s+file\s*=\s*)"([^"]+)"')
INSTANCE = r'(?m)^%s\s*\(([^)]*)\)\s+\S+'
NAME = re.compile(r'[a-zA-Z_][\w.:!]*\Z')
CANCEL = threading.Event()        # set when the run is cancelled: running Spectre children stop, queued points never start


def read_deck(path):
    """Accept the native bare netlist or the configured, model-bearing input.scs."""
    path = Path(path).resolve()
    text = path.read_text().replace('\\\n', ' ')
    source = path
    if not re.search(r'(?m)^simulator lang=spectre\s*$', text):
        source = path.with_name('input.scs')
        configured = source.read_text().replace('\\\n', ' ')
        if text.strip() not in configured:
            raise ValueError('Bare netlist does not match its sibling input.scs')
        text = configured
    text = text.split('\nsimulatorOptions options ', 1)[0].rstrip() + '\n'
    # References are relative to the input, not the per-point solver directory.
    dependencies = {}

    def absolute(match):
        target = (source.parent / match[2]).resolve(strict=True)
        if str(target) not in dependencies:
            dependencies[str(target)] = sha256(target)
        return match[1] + '"' + str(target) + '"'

    text = PATH_REF.sub(absolute, text)
    return text, {'netlist': str(path), 'netlist_sha256': sha256(path),
                  'configured_input': str(source), 'configured_sha256': sha256(source),
                  'dependencies': dependencies}


def split_ports(deck):
    ports = set()
    for instance in ('Active_TOP', 'Passive_TOP'):
        match = re.search(INSTANCE % instance, deck)
        if not match:
            raise ValueError('Missing split instance ' + instance)
        ports.update(match[1].split())
    if not re.search(r'\bnport\s+file\s*=', deck):
        raise ValueError('The netlist has no S-parameter model (nport) of the Passive: export the design with the EM result (--snp), then write the post-layout netlist again')
    return ports


def register_bits(ports, register):
    """{bit: deck spelling} of a control word's top-level nets: the Studio's ``MAIN_B0`` form or the native bus
    member forms ``MAIN<0>`` / ``MAIN\\<0\\>`` (docs/NAMING.md)."""
    reg = re.escape(register.upper())
    out = {}
    for pin in ports:
        m = re.fullmatch(reg + r'_B(\d+)', pin) or re.fullmatch(reg + r'\\?<(\d+)\\?>', pin)
        if m:
            out[int(m[1])] = pin
    return out


def register_width(ports, register, optional=False):
    bits = sorted(register_bits(ports, register))
    if bits != list(range(len(bits))) or (not bits and not optional):
        raise ValueError('Missing or noncontiguous ' + register + ' bits')
    return len(bits)


def aux_codes(baseline, bits, radius):
    if not 0 <= baseline < 2**bits:
        raise ValueError('Pre-layout aux code does not fit the netlist')
    if radius is None:
        return range(2**bits)
    return range(max(0, baseline - radius), min(2**bits - 1, baseline + radius) + 1)


def bias_fixture(project):
    p = project['parameters']
    vdd, vdc, temp = (p[key] for key in ('vdd', 'vdc', 'temp_c'))
    lines = [f'VDD_SRC (VDD 0) vsource dc={vdd:.12g}', 'VSS_SRC (VSS 0) vsource dc=0',
             f'opts options temp={temp:.12g} tnom={temp:.12g} reltol=0.0001 save=selected '
             'nportirfiledir="." nportbbsfittedfiledir="." nportcompressfiledir="."']
    saves = ['VDD_SRC:p']
    vdd_bank = p.get('vdd_bank')
    if vdd_bank is not None:
        lines.append(f'VDDB_SRC (VDDB 0) vsource dc={vdd_bank:.12g}')
        saves.append('VDDB_SRC:p')
    if vdc is not None:
        lines.insert(1, f'VBIAS_SRC (VDC 0) vsource dc={vdc:.12g}')
        saves.append('VBIAS_SRC:p')
    for register, entry in project['registers'].items():
        for bit in range(entry['bits']):
            name = f'V_{register}_{bit}'
            voltage = (vdd if vdd_bank is None else vdd_bank) * ((entry['value'] >> bit) & 1)
            net = project.get('bit_nets', {}).get(register, {}).get(bit, f'{register.upper()}_B{bit}')
            lines.append(f'{name} ({net} 0) vsource dc={voltage:.12g}')
            saves.append(name + ':p')
    return lines, saves


def hb_fixture(project, tail, drains, guess_hz, tstab_ns, noise=True):
    lines, saves = bias_fixture(project)
    vdd = project['parameters']['vdd']
    lines += [f'ic OUTP={vdd + 0.0005:.12g} OUTN={vdd - 0.0005:.12g}', 'dcOp dc',
              'hb (OUTP OUTN) hb oscic=lin tstab=%.12gn saveinit=no autosteady=yes '
              'fundfreqs=[%.12g] maxharms=[7] errpreset=conservative oscmethod=twotier '
              'restart=yes annotate=status tstabmethod=gear2only pinnode=OUTP pinnodeminus=OUTN pinnoderank=1'
              % (tstab_ns, guess_hz)]
    if noise:
        lines.append('hbnoise (OUTP OUTN) hbnoise sweeptype=relative relharmvec=[1] '
                     'start=10k stop=10M dec=1 maxsideband=7 noiseout=[pm] annotate=status')
    lines.append('save ' + ' '.join(['OUTP', 'OUTN', *([tail] if tail else []), *drains, *saves]))
    return '\n'.join(lines) + '\n'


def solve(dest, deck, fixture, timeout, kind='hb_pn'):
    if shutil.disk_usage(dest.parent).free < 1.5 * 1024**3:
        raise ValueError('Free disk below 1.5 GiB')
    dest.mkdir()
    (dest / 'dut.scs').write_text(deck)
    (dest / 'tb.scs').write_text('simulator lang=spectre\ninclude "dut.scs"\n' + fixture)
    solver, lock = site.spectre(), site.load().get('sim_lock_command')
    if not solver:
        raise ValueError('Spectre must be available in the site profile')
    argv = [solver, '-64', 'tb.scs', '+mt=1', '-format', 'psfascii', '-raw', 'psf', '+log', 'spectre.log']
    cmd = list(lock or []) + wrap_env(argv, site.cadence_env(), 'postcal')
    outcome = run_bounded(cmd, dest, timeout, dest / 'stdout.log', solver_kind=kind, cancel_event=CANCEL)
    if outcome['exit_code'] or outcome['stop_reason']:
        raise ValueError('Spectre: ' + str(outcome['stop_reason'] or outcome['exit_code']))
    log = (dest / 'spectre.log').read_text(errors='replace')
    if not re.search(r'(?m)^spectre completes with 0 errors', log):
        raise ValueError('Missing zero-error Spectre completion')
    if kind == 'hb_pn':
        residuals = re.findall(r'Resd Norm=([0-9.eE+-]+)', log)
        if ('SPCRTRF-15311' in log or 'Fundamental frequency is' not in log
                or not residuals or float(residuals[-1]) >= 1):
            raise ValueError('Oscillator HB did not reach qualified convergence')
    return outcome


def tail_metrics(second, tail, drains):
    voltage = (second['OUTP'] + second['OUTN']) / 2 - second[tail]
    current = sum(second[d] for d in drains)
    if abs(current) <= 1e-15:
        raise ValueError('Tail impedance is undefined for zero core drain-current sum')
    impedance = -voltage / current  # Spectre device currents are referenced into the device.
    return {'tail_2f_peak_v': abs(second[tail]), 'z2_ohm': abs(impedance),
            'z2_phase_deg': math.degrees(math.atan2(impedance.imag, impedance.real))}


def measure(dest, deck, project, tail, drains, guess, tstab, timeout, keep_raw=False, noise=True):
    record = {'status': 'failed', 'frequency_guess_hz': guess, 'tstab_ns': tstab,
              'conditions': project['parameters'], 'registers': project['registers']}
    try:
        record.update(solve(dest, deck, hb_fixture(project, tail, drains, guess, tstab, noise), timeout))
        result = parse_result(dest, dict(project, simulation={'noise': noise}))
        metrics = result['metrics']
        f0 = metrics['frequency_hz']
        if tail:
            second = min(psf_values(dest / 'psf/hb.fd.pss_hb'), key=lambda p: abs(p['freq'] - 2*f0))
            if abs(second['freq'] / (2*f0) - 1) > 1e-5:
                raise ValueError('Missing 2f Fourier sample')
            metrics.update(tail_metrics(second, tail, drains))
        record.update(metrics=metrics, warnings=result['warnings'])
        if noise:
            check = pn_check.check(pn_check.from_metrics(metrics), f0, metrics['power_mw'])
            if not check['ok']:
                record['pn_anomalies'] = check['anomalies']
                return record
            metrics['mean_fom_db'] = sum(metrics[f'fom_{o}_db'] for o in PN_OFFSETS) / len(PN_OFFSETS)
        record['status'] = 'measured'
    except (ValueError, OSError, KeyError, IndexError, ArithmeticError) as exc:
        record['error'] = str(exc)
    finally:
        if dest.exists():
            evidence = [dest / 'dut.scs', dest / 'tb.scs', dest / 'spectre.log', *(dest / 'psf').glob('*')]
            record['sha256'] = {str(p.relative_to(dest)): sha256(p) for p in evidence if p.is_file()}
            log = dest / 'spectre.log'
            if log.is_file():
                content = log.read_text(errors='replace')
                norms = re.findall(r'Resd Norm=([0-9.eE+-]+)', content)
                record['last_hb_residual'] = float(norms[-1]) if norms else None
                record['warning_codes'] = sorted(set(re.findall(r'\b(?:SPCRTRF|CMI|SPECTRE)-\d+\b', content)))
            write_json(dest / 'point.json', record)
            if not keep_raw:
                shutil.rmtree(dest / 'psf', ignore_errors=True)
                shutil.rmtree(dest / 'tb.ahdlSimDB', ignore_errors=True)
                # The input is shared with the sweep and recorded by digest.
                if (dest / 'dut.scs').is_file():
                    (dest / 'dut.scs').unlink()
    return record


def select_point(rows, power_max_mw=None):
    qualified = [row for row in rows if row['status'] == 'measured'
                 and (power_max_mw is None or row['power_mw'] <= power_max_mw)]
    return max(qualified, key=lambda row: (row['mean_fom_db'], row['aux'] == row['aux_pre'], -row['aux']),
               default=None)


def project_for(vdd, vdc, temp, main, aux, widths):
    return {'parameters': {'vdd': vdd, 'vdc': vdc, 'temp_c': temp},
            'registers': {reg: {'bits': widths[reg], 'value': code}
                          for reg, code in (('main', main), ('aux', aux)) if widths[reg]}}


def joint_selection(rows, widths, spec):
    by_main = {main: [] for main in range(2**widths['main'])}
    for row in rows:
        registers = {reg: {'bits': width, 'value': row[reg]} for reg, width in widths.items()}
        by_main[row['main']].append({'status': row['status'], 'metrics': row, 'registers': registers})
    joint = calibration.select_lut(by_main, spec)
    joint['scope'] = 'measured RF candidates; independent gain, convergence and layout signoff required'
    return joint


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--netlist', type=Path, required=True)
    cli.add_argument('--lut', type=Path, help='JSON object mapping main codes to baseline aux codes (required with independent AUX)')
    cli.add_argument('--project', type=Path, help='Generated project.json for control metadata when replaying a standalone netlist')
    cli.add_argument('--frequency-guesses', type=Path, required=True, help='JSON object mapping main codes to guesses in GHz')
    cli.add_argument('--main', type=int, nargs='+', required=True)
    cli.add_argument('--radius', type=int, help='Search baseline ±radius. Default: all aux codes.')
    cli.add_argument('--vdd', type=float, required=True)
    cli.add_argument('--vdd-bank', type=float, help='Override the recorded VDDB level. Uses VDD if the level is unavailable.')
    bias = cli.add_mutually_exclusive_group()
    bias.add_argument('--vdc', type=float)
    bias.add_argument('--bias-table', type=Path, help='JSON object mapping main codes to bias voltages')
    cli.add_argument('--temp', type=float, default=27)
    cli.add_argument('--tail', help='Optional tail node for second-harmonic impedance')
    cli.add_argument('--core-drains', nargs='+', default=[], help='Spectre currents for the optional tail measurement')
    cli.add_argument('--center-code', type=int, help='Center main code for the power limit')
    cli.add_argument('--power-max-mw', type=float, help='Center-power filter for local FoM selection')
    cli.add_argument('--spec', type=Path, help='Also try joint RF spec selection across all main codes')
    cli.add_argument('--tstab-ns', type=float, default=20)
    cli.add_argument('--timeout', type=float, default=1200)
    cli.add_argument('--workers', type=int, default=1)
    cli.add_argument('--keep-raw', action='store_true')
    cli.add_argument('--dry-run', action='store_true', help='Validate inputs and report the scheduled control points')
    cli.add_argument('--output', type=Path, required=True)
    args = cli.parse_args(argv)
    try:
        if args.workers < 1 or (args.radius is not None and args.radius < 0):
            raise ValueError('workers must be positive and radius nonnegative')
        if any(not math.isfinite(v) or v <= 0 for v in (args.vdd, args.tstab_ns, args.timeout)):
            raise ValueError('vdd, tstab and timeout must be finite and positive')
        if not math.isfinite(args.temp) or (args.vdc is not None and not math.isfinite(args.vdc)):
            raise ValueError('vdc and temperature must be finite')
        if args.power_max_mw is not None and (not math.isfinite(args.power_max_mw)
                or args.power_max_mw <= 0 or args.center_code not in args.main):
            raise ValueError('A power cap requires a positive limit and a requested center code')
        deck, source = read_deck(args.netlist)
        ports = split_ports(deck)
        widths = {'main': register_width(ports, 'main'), 'aux': register_width(ports, 'aux', optional=True)}
        register_source = args.project or next(
            (p / 'native-request.json' for p in args.netlist.resolve().parents
             if (p / 'native-request.json').is_file()), None)
        controls = read_json(register_source) if register_source else {}
        registers = controls.get('registers', {})
        aux = registers.get('aux') or {}
        tracked = widths['aux'] and aux.get('track') == 'main' and not aux.get('split')
        if register_source:
            source['register_source_sha256'] = sha256(register_source)
        if not widths['aux'] or tracked:
            reason = 'AUX tracks MAIN' if tracked else 'No independent AUX control'
            source['aux_calibration'] = {'status': 'skipped', 'reason': reason}
        if args.vdd_bank is not None and ('VDDB' not in ports or not math.isfinite(args.vdd_bank) or args.vdd_bank <= 0):
            raise ValueError('--vdd-bank requires a VDDB port and a positive voltage')
        bank_level = controls.get('vdd_bank') or controls.get('parameters', {}).get('vdd_bank')
        vdd_bank = float(args.vdd_bank or bank_level or args.vdd) if 'VDDB' in ports else None
        if vdd_bank is not None and (not math.isfinite(vdd_bank) or vdd_bank <= 0):
            raise ValueError('VDDB voltage must be finite and positive')
        if vdd_bank is not None:
            source['vdd_bank_v'] = vdd_bank
        source_contacts = {'SN__GM', 'SN__GM_N', 'SP__GM_P'} & ports
        tail = args.tail
        if tail is None and args.core_drains and len(source_contacts) == 1:
            tail = next(iter(source_contacts))
        drains = args.core_drains
        if tail and not drains:
            raise ValueError('Tail measurement requires one or more core drain currents')
        if not tail and drains:
            source['tail_measurement'] = {'status': 'skipped', 'reason': 'No unique source contact; use --tail'}
            drains = []
        if not all(NAME.fullmatch(n) for n in [*([tail] if tail else []), *drains]):
            raise ValueError('Invalid Spectre node or branch name')
        missing = {'OUTP', 'OUTN', 'VDD', 'VSS', *([tail] if tail else [])} - ports
        if missing:
            raise ValueError('Missing fixture ports: ' + ', '.join(sorted(missing)))
        if 'VDC' in ports and args.vdc is None and args.bias_table is None:
            raise ValueError('Provide --vdc or --bias-table for the VDC port')
        if widths['aux'] and not tracked and not args.lut:
            raise ValueError('Provide --lut for the aux register')
        raw_lut = read_json(args.lut) if args.lut else {}
        guesses = read_json(args.frequency_guesses)
        bias_table = read_json(args.bias_table) if args.bias_table else None
        spec = validate(read_json(args.spec))[0] if args.spec else None
        if spec and set(args.main) != set(range(2**widths['main'])):
            raise ValueError('--spec requires all main codes; use local results for a subset')
        baselines = {}
        jobs = []
        for main_code in dict.fromkeys(args.main):
            if not 0 <= main_code < 2**widths['main']:
                raise ValueError(f'Main code {main_code} does not fit the netlist')
            if tracked:
                from ..kernel.generator import _tracked_value
                pre = _tracked_value({'main': {'bits': widths['main'], 'value': main_code}},
                                     dict(aux, bits=widths['aux']))
            else:
                pre = raw_lut[str(main_code)] if widths['aux'] else 0
            guess = float(guesses[str(main_code)]) * 1e9
            vdc = (float(bias_table[str(main_code)]) if bias_table is not None else args.vdc) if 'VDC' in ports else None
            if vdc is not None and not math.isfinite(vdc):
                raise ValueError(f'Nonfinite bias at main code {main_code}')
            if type(pre) is not int or not math.isfinite(guess) or guess <= 0:
                raise ValueError(f'Invalid LUT or guess at main code {main_code}')
            baselines[main_code] = pre
            candidates = [pre] if tracked else aux_codes(pre, widths['aux'], args.radius)
            jobs.extend((main_code, candidate, pre, guess, vdc) for candidate in candidates)
        # Establish matching controls first across all requested main codes.
        jobs.sort(key=lambda job: (job[1] != job[2], abs(job[1] - job[2])))
        if args.dry_run:
            import json
            print(json.dumps({'status': 'planned', 'widths': widths, 'source': source,
                              'jobs': [{'main': main, 'aux': aux, 'aux_pre': pre, 'frequency_hz': guess, 'vdc': vdc}
                                       for main, aux, pre, guess, vdc in jobs]}, indent=2))
            return 0
        args.output.mkdir(parents=True)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        cli.error(str(exc))
    from ..kernel.toolstatus import Run
    CANCEL.clear()
    with Run(args.output, 'postcal', stages=[('measure', 'Measure aux-code candidates', 'sim', 'measure'),
                                             ('select', 'Select codes', 'sim', 'tune')]) as run:
        return _measure_all(args, deck, source, jobs, baselines, widths, ports, tail, drains, vdd_bank, spec, run)


def _measure_all(args, deck, source, jobs, baselines, widths, ports, tail, drains, vdd_bank, spec, run):
    source['guesses_sha256'] = sha256(args.frequency_guesses)
    if args.lut:
        source['lut_sha256'] = sha256(args.lut)
    for path, label in ((args.spec, 'spec'), (args.bias_table, 'bias_table')):
        if path:
            source[label + '_sha256'] = sha256(path)
    write_json(args.output / 'source.json', source)
    done = [0]
    run.stage('measure', 'running', total=len(jobs))

    def execute(job):
        main_code, aux, pre, guess, vdc = job
        name = f'm{main_code:02d}-a{aux:02d}'
        project = project_for(args.vdd, vdc, args.temp, main_code, aux, widths)
        project['bit_nets'] = {reg: register_bits(ports, reg) for reg in widths if widths[reg]}
        if vdd_bank is not None:
            project['parameters']['vdd_bank'] = vdd_bank
        dest = args.output / name
        record = measure(dest, deck, project, tail, drains, guess, args.tstab_ns,
                         args.timeout, args.keep_raw)
        if 'pn_anomalies' in record:
            retry = dest / 'pn-recheck'
            record = measure(retry, deck, project, tail, drains,
                             record['metrics']['frequency_hz'], args.tstab_ns, args.timeout, args.keep_raw)
        print(name, record['status'], record.get('error', ''), flush=True)
        done[0] += 1
        run.update(message='%d of %d candidates measured' % (done[0], len(jobs)),
                   progress=round(0.9 * done[0] / len(jobs), 3))
        return {'main': main_code, 'aux': aux, 'aux_pre': pre, 'status': record['status'],
                **(record['metrics'] if record['status'] == 'measured' else {}),
                'error': record.get('error') or ('pn_anomaly' if 'pn_anomalies' in record else '')}

    pool = ThreadPoolExecutor(max_workers=args.workers)
    try:
        rows = sorted(pool.map(execute, jobs), key=lambda row: (row['main'], row['aux']))
    except BaseException:
        CANCEL.set()                      # cancelled or failed: stop the running points, drop the queued ones
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown(wait=True)
    run.stage('measure', 'done')
    run.stage('select', 'running')
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with (args.output / 'evidence.csv').open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    delta = {}
    for main_code, pre in baselines.items():
        group = [row for row in rows if row['main'] == main_code]
        baseline = next(row for row in group if row['aux'] == pre)
        selected = select_point(group, args.power_max_mw if main_code == args.center_code else None)
        delta[main_code] = {'aux_pre': pre, 'aux_post': selected['aux'] if selected else None,
                            'baseline': baseline, 'selected': selected,
                            'measured_candidates': sum(row['status'] == 'measured' for row in group),
                            'attempted_candidates': len(group)}
    write_json(args.output / 'lut-delta.json', delta)
    run.stage('select', 'done')
    incomplete = any(value['selected'] is None or value['baseline']['status'] != 'measured'
                     for value in delta.values())
    if spec:
        joint = joint_selection(rows, widths, spec)
        write_json(args.output / 'joint-rf-selection.json', joint)
        incomplete |= not joint['spec_pass']
    if incomplete:
        run.finish('failed', 'Some main codes have no measured baseline or selection', 'Incomplete calibration')
    run.output(evidence=args.output / 'evidence.csv', lut_delta=args.output / 'lut-delta.json')
    return 1 if incomplete else 0          # contract v1.5: 1 = failed (3 is reserved for cancelled)


if __name__ == '__main__':
    raise SystemExit(main())
