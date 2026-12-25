"""Judgement of measured results (measurement layer), independent of any task: the per-point and band checks, the
audit of one stored result against its receipts and raw evidence, and the comparison of an independent solver run.
The delivery chain (flow.py, stages.py) and automatic design (advisor.py, evidence.py) use these; flow and stages keep
their names.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

from ..kernel.common import evaluate_expression, read_json, sha256
from ..kernel.identities import matches_physical

CENTER_TOLERANCE = 0.02        # of the band center, when the spec gives none
GAIN_MIN_H1 = 2.5              # loop gain of the lowest code at H1 (docs/RULES.md PVT design points)


def band_limits(spec):
    """The band rule of a spec as numbers, for the freeze, the PVT judgement and the exported acceptance checks: a center_tr spec
    {'mode', 'center_hz', 'tolerance', 'tr'} (tolerance and tuning range as fractions), else {'mode': 'cover', 'low_hz', 'high_hz'}."""
    if spec.get('band_mode') == 'center_tr':
        return {'mode': 'center_tr', 'center_hz': float(spec['center_hz']), 'tolerance': float(spec.get('center_tolerance', CENTER_TOLERANCE)),
                'tr': float(spec['tr_min_pct']) / 100}
    low, high = spec['frequency_band_hz']
    return {'mode': 'cover', 'low_hz': float(low), 'high_hz': float(high)}


def band_ok(fs, spec):
    """Same band qualification as flow-freeze: center+TR for center_tr specs, edge coverage otherwise."""
    fs = sorted(fs)
    if len(fs) < 2:
        return False
    rule = band_limits(spec)
    if rule['mode'] == 'center_tr':
        center = (fs[0] + fs[-1]) / 2
        return (abs(center / rule['center_hz'] - 1) <= rule['tolerance']
                and (fs[-1] - fs[0]) / center * 100 >= spec['tr_min_pct'])
    return fs[0] <= rule['low_hz'] and fs[-1] >= rule['high_hz']


def band_center_hz(spec):
    if spec.get('center_hz') and (spec.get('band_mode')=='center_tr' or not spec.get('frequency_band_hz')):return spec['center_hz']
    return sum(spec['frequency_band_hz'])/2 if spec.get('frequency_band_hz') else None


def center_point(rows,spec,metrics=lambda r:r):
    """The adopted point nearest the band center: where the power spec applies (docs/RULES.md Power; spec power_scope every_code checks every point instead)."""
    ok=[r for r in rows if isinstance(metrics(r).get('frequency_hz'),(int,float))]
    if not ok:return None
    fc=band_center_hz(spec)
    if fc is None:fc=(min(metrics(r)['frequency_hz'] for r in ok)+max(metrics(r)['frequency_hz'] for r in ok))/2   # no band in the spec: the measured band center
    return min(ok,key=lambda r:abs(metrics(r)['frequency_hz']-fc))


def center_power_violation(rows,spec,metrics=lambda r:r):
    c=center_point(rows,spec,metrics)
    return c is not None and isinstance(metrics(c).get('power_mw'),(int,float)) and metrics(c)['power_mw']>spec['power_max_mw']


def assess_metrics(metrics,spec):
    """Per-point checks: finite f/P and PN targets; power per point only with spec power_scope every_code (by default
    the power spec is checked at the band-center point, center_power_violation)."""
    violations=[]
    for key in ('frequency_hz','power_mw'):
        value=metrics.get(key)
        if not isinstance(value,(int,float)) or not math.isfinite(value) or value<=0:violations.append('invalid_'+key)
    if spec.get('power_scope')=='every_code' and 'invalid_power_mw' not in violations and metrics['power_mw']>spec['power_max_mw']:violations.append('power')
    for ofs,limit in spec.get('pn_targets_dbc_hz',{}).items():
        key='pn_'+str(int(ofs))+'_dbc_hz';value=metrics.get(key)
        if not isinstance(value,(int,float)) or not math.isfinite(value):violations.append('missing_or_invalid_'+key)
        elif value>limit:violations.append(key)
    return violations


CONVERGENCE_DEFAULTS={'frequency_rel':0.001,'power_rel':0.01,'pn_abs_db':0.5}


def _code_identity(registers):
    if not isinstance(registers,dict) or not registers:raise ValueError('Missing explicit register identity')
    normalized={}
    for name,config in registers.items():
        bits,value=int(config['bits']),int(config['value'])
        if bits!=config['bits'] or value!=config['value'] or bits<1 or not 0<=value<2**bits:raise ValueError('Invalid register identity')
        normalized[name]={'bits':bits,'value':value}
    return json.dumps(normalized,sort_keys=True,separators=(',',':'))


def _solver_settings(tb):
    """Only actual numerical HB/PN settings count, not comments or code changes.  A setting given as a testbench
    parameter (the netlist of the measure layer: ``maxharms=[VCO_HB_HARMS]`` with ``parameters VCO_HB_HARMS=21``) counts
    with the value of the parameter; the options statement may be named ``opts`` or ``simulatorOptions``.  An hb line
    without ``oversample`` counts as 1, the default of Spectre."""
    settings={}
    keys='reltol|vabstol|iabstol|tstab|maxharms|oversample|maxsideband|errpreset|oscmethod|autosteady|fundfreqs'
    variables={}
    for line in tb.splitlines():
        if line.startswith('parameters '):
            variables.update(re.findall(r'(\w+)=(\S+)',line))
    for line in tb.splitlines():
        line=line.split('//',1)[0].strip()
        if not line or not re.match(r'^(?:hb|hbnoise|opts|simulatorOptions)\s',line):continue
        analysis=line.split()[0]
        if analysis=='simulatorOptions':analysis='opts'
        if analysis=='hb':settings.setdefault('hb.oversample',1.0)
        for key,value in re.findall(r'\b('+keys+r')\s*=\s*(\[[^\]]*\]|[^\s]+)',line):
            text=value.strip('[]')
            text=variables.get(text,text)
            try:normalized=float(evaluate_expression(text))
            except (ValueError,TypeError,SyntaxError):normalized=text
            settings[analysis+'.'+key]=normalized
    if not settings:raise ValueError('No auditable HB/PN numerical settings in testbench')
    return settings


ENTRY_RECORD='vco.measure.run.v1'      # receipt of a result measured through the measure layer (measure.osc.write_record)


def _verify_entry_result(file,r,run,receipt,physical,circuit_hash,checked_hash):
    """The audit of a result of the measure layer (measure.osc: receipt schema vco.measure.run.v1), with the
    same guarantees as for a result of `launch simulate`; never runs a solver.

    What is checked, and so where a change after the measurement is found:
    * the result file is in its record directory and its receipt is the receipt.json beside it;
    * the generated directory of the state (project, manifest, netlists, model files and their include closure) has
      the hashes of its manifest, the identity of the candidate (``physical``) and the register codes of the result;
    * the design directory the solver ran on has the circuit and model netlists of its manifest, and they are the
      candidate's (``circuit_hash``): a circuit or model edited after the measurement fails here;
    * the point directory of the entry: its receipt, the run file with the outputs of the TB Generator, the Spectre
      log and the netlist have the hashes recorded in the result (``evidence``; the receipt of the entry also names
      the hash of the run file), the receipt says the point was measured, for this key, on this design;
    * the netlist the solver read states the point of the record (its codes, bias, supplies and frequency guess are
      the parameters of the netlist);
    * the metrics of the result are read again from the run file (``measure.tb.load_point`` +
      ``flow_records.osc_result``) and must equal the recorded ones: a number edited in result.json fails here (and its
      file hash no longer matches the one a freeze recorded)."""
    from . import flow_records as FR, tb as MT
    generated=Path(receipt['generated_dir']);manifest=read_json(generated/'manifest.json');project=read_json(generated/'project.json')
    if Path(receipt.get('cwd') or '').resolve()!=run:raise ValueError('Run directory differs from receipt')
    if r.get('physical_identity')!=manifest.get('physical_identity') or r.get('graph_hash')!=manifest['graph_hash'] or receipt.get('graph_hash')!=manifest['graph_hash']:
        raise ValueError('Result does not match generated input identity')
    if not matches_physical(generated, manifest, physical):
        raise ValueError('Different geometry, binding, supply, temperature or register width')
    if _code_identity(r.get('registers'))!=_code_identity(project['registers']):raise ValueError('Result register code differs from generated project')
    for name,expected in manifest.get('files',{}).items():
        if checked_hash(generated/name)!=expected:raise ValueError('Generated file hash changed: '+name)
    for name,expected in manifest.get('model_files',{}).items():
        if checked_hash(name)!=expected:raise ValueError('Model evidence hash changed: '+name)
    from ..kernel.modeldeps import changed as _closure_changed
    moved=_closure_changed(manifest.get('model_closure'),project.get('binding'))
    if moved:raise ValueError('Model evidence include changed: '+', '.join(moved))
    if manifest.get('passive_nport'):
        from ..kernel.nport_presim import check_files
        check_files(manifest['passive_nport'], checked_hash)
    if manifest.get('passive_model'):
        from ..kernel.passive_model import check_files as check_model_files
        check_model_files(manifest['passive_model'], checked_hash)
    # the design directory the solver ran on
    design=Path(receipt['design_dir']);dmanifest=read_json(design/'manifest.json')
    inputs={}
    for name in ('circuit.scs','models.scs'):
        inputs[name]=checked_hash(design/name)
        if inputs[name]!=dmanifest['files'].get(name) or inputs[name]!=manifest['files'].get(name):raise ValueError('Run input hash differs: '+name)
    if inputs['circuit.scs']!=circuit_hash:raise ValueError('Different circuit in result grid')
    # the point directory of the entry
    entry=r.get('entry') or {};evidence=r.get('evidence') or {}
    folder=Path(entry.get('run_dir') or '').resolve()
    own=read_json(folder/'receipt.json') if (folder/'receipt.json').is_file() else None
    if own is None or not own.get('run'):raise ValueError('Missing receipt of the measure layer')
    names=[n for n in evidence if n.endswith('input.scs')];logs=[n for n in evidence if n.endswith('spectre.out')]
    if 'receipt.json' not in evidence or own['run'] not in evidence or len(names)!=1 or len(logs)!=1:raise ValueError('Missing raw HB/PN evidence hashes')
    for name,expected in evidence.items():
        path=(folder/name).resolve()
        if not path.is_relative_to(folder) or not path.is_file() or checked_hash(path)!=expected:raise ValueError('Raw evidence hash changed: '+name)
    if evidence['receipt.json']!=entry.get('receipt_sha256') or evidence['receipt.json']!=receipt.get('entry_receipt_sha256'):
        raise ValueError('Result receipt differs from the receipt of the measure layer')
    if own.get('run_sha256')!=evidence[own['run']]:raise ValueError('Raw evidence hash changed: '+own['run'])
    if own.get('status')!='measured' or own.get('failure_class') or own.get('key')!=entry.get('key'):
        raise ValueError('Missing successful completed solver receipt')
    if (own.get('design') or {}).get('graph_hash')!=dmanifest['graph_hash'] or Path((own.get('design') or {}).get('design_dir') or '').resolve()!=design.resolve():
        raise ValueError('Result does not match generated input identity')
    netlist=(folder/names[0]).read_text()
    inputs['input.scs']=evidence[names[0]]
    # the netlist the solver read is at the point of the record
    from .points import tb_parameters
    have=tb_parameters(netlist);point=receipt.get('point') or {}
    want={}
    for reg,code in (point.get('state') or {}).items():
        if reg=='bias':want.update(code or {})
        else:want[reg.upper()+'_CODE']=code
    want.update((point.get('condition') or {}).get('supplies') or {})
    for name,value in want.items():
        if name in have and isinstance(have[name],(int,float)) and not math.isclose(float(have[name]),float(value),rel_tol=1e-9,abs_tol=1e-12):
            raise ValueError('Run input differs from the recorded point: '+name)
    for reg,config in project['registers'].items():
        name=reg.upper()+'_CODE'
        if name in have and int(have[name])!=int(config['value']):raise ValueError('Result register code differs from generated project')
    # the numbers, read again from the run file of the entry
    try:
        again=FR.osc_result(MT.load_point(folder,design),generated,noise='pn_1000000_dbc_hz' in (r.get('metrics') or {}),qualify_steady=True)
    except MT.MeasureError as exc:
        raise ValueError('Raw evidence hash changed: '+str(exc)) from exc
    if again.get('status')!='measured':raise ValueError('Recorded metric does not match raw evidence: the run file holds no measured point')
    skip=set()
    check=r.get('pn_check') or {}
    if check.get('resolution')=='merged':
        # single offsets of the curve come from the recheck (measure.osc.pn_recheck): read from its own point directory
        try:
            other=FR.osc_result(MT.load_point(check['recheck']['path'],design),generated,noise=True,qualify_steady=True)['metrics']
        except (MT.MeasureError,KeyError,TypeError,OSError) as exc:
            raise ValueError('Recorded metric does not match raw evidence: no recheck run ('+str(exc)[:120]+')') from exc
        for ofs in check.get('replaced_offsets') or []:
            key='pn_%d_dbc_hz'%int(ofs);skip.update((key,'fom_%d_db'%int(ofs)))
            if not math.isclose(float(r['metrics'].get(key,math.nan)),float(other.get(key,math.inf)),rel_tol=1e-10,abs_tol=1e-10):
                raise ValueError('Recorded metric does not match raw evidence: '+key)
    for key,value in again['metrics'].items():
        if key in skip or isinstance(value,bool):continue
        recorded=r.get('metrics',{}).get(key)
        if not isinstance(recorded,(int,float)) or not math.isfinite(recorded) or not math.isclose(recorded,value,rel_tol=1e-10,abs_tol=1e-10):
            raise ValueError('Recorded metric does not match raw evidence: '+key)
    if set(k for k in r.get('metrics',{}) if not isinstance(r['metrics'][k],bool))-set(again['metrics']):
        raise ValueError('Recorded metric does not match raw evidence: '+', '.join(sorted(set(r['metrics'])-set(again['metrics']))))
    return {'result':r,'file':str(file),'result_sha256':sha256(file),'receipt_sha256':sha256(run/'receipt.json'),
            'code':_code_identity(r['registers']),'settings':_solver_settings(netlist),
            'input_sha256':inputs,'raw_evidence_sha256':dict(evidence)}


def _verify_result(file,physical,circuit_hash,hash_cache=None):
    """Verify existing receipts/raw hashes and re-read metrics; never run a solver."""
    def checked_hash(path):
        path=Path(path).resolve();st=path.stat();key=(str(path),st.st_mtime_ns,st.st_size)
        if hash_cache is None:return sha256(path)
        if key not in hash_cache:hash_cache[key]=sha256(path)
        return hash_cache[key]
    file=Path(file).resolve();r=read_json(file)
    if r.get('status')!='measured':raise ValueError('Unmeasured result '+str(file))
    run=Path(r['path']).resolve()
    if file.parent!=run:raise ValueError('Result is not in its recorded run directory')
    receipt=read_json(run/'receipt.json')
    if receipt!=r.get('receipt'):raise ValueError('Result receipt differs from original run receipt')
    if receipt.get('schema')==ENTRY_RECORD:return _verify_entry_result(file,r,run,receipt,physical,circuit_hash,checked_hash)
    if receipt.get('schema')!='vco.run.v1' or receipt.get('exit_code')!=0 or not receipt.get('stopped') or receipt.get('stop_reason'):
        raise ValueError('Missing successful completed solver receipt')
    if Path(receipt['cwd']).resolve()!=run:raise ValueError('Run directory differs from receipt')
    generated=Path(receipt['generated_dir']);manifest=read_json(generated/'manifest.json');project=read_json(generated/'project.json')
    if r.get('physical_identity')!=manifest.get('physical_identity') or r.get('graph_hash')!=manifest['graph_hash'] or receipt.get('graph_hash')!=manifest['graph_hash']:
        raise ValueError('Result does not match generated input identity')
    if not matches_physical(generated, manifest, physical):
        raise ValueError('Different geometry, binding, supply, temperature or register width')
    if _code_identity(r.get('registers'))!=_code_identity(project['registers']):raise ValueError('Result register code differs from generated project')
    for name,expected in manifest.get('files',{}).items():
        if checked_hash(generated/name)!=expected:raise ValueError('Generated file hash changed: '+name)
    for name,expected in manifest.get('model_files',{}).items():
        if checked_hash(name)!=expected:raise ValueError('Model evidence hash changed: '+name)
    from ..kernel.modeldeps import changed as _closure_changed
    moved=_closure_changed(manifest.get('model_closure'),project.get('binding'))
    if moved:raise ValueError('Model evidence include changed: '+', '.join(moved))
    if manifest.get('passive_nport'):
        from ..kernel.nport_presim import check_files
        check_files(manifest['passive_nport'], checked_hash)
    if manifest.get('passive_model'):
        from ..kernel.passive_model import check_files as check_model_files
        check_model_files(manifest['passive_model'], checked_hash)
    inputs=receipt.get('input_sha256',{})
    if not {'circuit.scs','tb.scs','models.scs'}.issubset(inputs):raise ValueError('Incomplete solver input hash receipt')
    for name,expected in inputs.items():
        if checked_hash(run/name)!=expected or (name in manifest['files'] and expected!=manifest['files'][name]):raise ValueError('Run input hash differs: '+name)
    if inputs['circuit.scs']!=circuit_hash:raise ValueError('Different circuit in result grid')
    evidence=r.get('evidence',{})
    required={'circuit.scs','tb.scs','spectre.log','psf/hb.fd.pss_hb','psf/hbnoise.pm.pnoise_hbnoise'}
    if not required.issubset(evidence):raise ValueError('Missing raw HB/PN evidence hashes')
    from ..kernel.simulator import parse_result, psf_purged
    for name,expected in evidence.items():
        path=(run/name).resolve()
        if not path.is_relative_to(run):raise ValueError('Raw evidence hash changed: '+name)
        if not path.exists() and psf_purged(r,name):continue   # psf deleted after extraction: the recorded hash stands, the file is not evidence of its own
        if checked_hash(path)!=expected:raise ValueError('Raw evidence hash changed: '+name)
    if all(psf_purged(r,n) and not (run/n).exists() for n in ('psf/hb.fd.pss_hb','psf/hbnoise.pm.pnoise_hbnoise')):
        measured={'metrics':r.get('metrics',{})}   # metrics were parsed from the psf before it was purged; nothing left to re-read
    else:measured=parse_result(run,project)
    for key,value in measured['metrics'].items():
        recorded=r.get('metrics',{}).get(key)
        if not isinstance(recorded,(int,float)) or not math.isfinite(recorded) or not math.isclose(recorded,value,rel_tol=1e-10,abs_tol=1e-10):
            raise ValueError('Recorded metric does not match raw evidence: '+key)
    return {'result':r,'file':str(file),'result_sha256':sha256(file),'receipt_sha256':sha256(run/'receipt.json'),
            'code':_code_identity(r['registers']),'settings':_solver_settings((run/'tb.scs').read_text()),
            'input_sha256':inputs,'raw_evidence_sha256':evidence}


def _compare_convergence(baseline,independent,tolerances,spec):
    if baseline['code']!=independent['code']:raise ValueError('Convergence point has no matching adopted control state')
    if baseline['file']==independent['file']:raise ValueError('Convergence evidence reuses the adopted run')
    if baseline['settings']==independent['settings']:raise ValueError('Convergence requires different actual numerical solver settings')
    a,b=baseline['result']['metrics'],independent['result']['metrics']
    errors={'frequency_rel':abs(b['frequency_hz']-a['frequency_hz'])/abs(a['frequency_hz']),
            'power_rel':abs(b['power_mw']-a['power_mw'])/abs(a['power_mw'])}
    pn={key for key in a if key.startswith('pn_') and key.endswith('_dbc_hz')} | {'pn_'+str(int(ofs))+'_dbc_hz' for ofs in spec.get('pn_targets_dbc_hz',{})}
    if not pn:raise ValueError('No PN metric for convergence comparison')
    differences={}
    for key in sorted(pn):
        if key not in a or key not in b or not all(math.isfinite(x) for x in (a[key],b[key])):raise ValueError('Missing convergence PN '+key)
        differences[key]=abs(b[key]-a[key])
    errors['pn_abs_db']=max(differences.values())
    failed=[key for key,value in errors.items() if value>tolerances[key]]
    if failed:raise ValueError('Independent convergence tolerance exceeded: '+', '.join(failed))
    return {'code':json.loads(baseline['code']),'adopted_result':baseline['file'],'independent_result':independent['file'],
            'baseline_settings':baseline['settings'],'independent_settings':independent['settings'],'errors':errors,'pn_errors_db':differences}
