"""Bounded private Spectre execution and independent PSF measurement."""
from pathlib import Path
import datetime,json,math,os,re,shutil,time
from .common import read_json,write_json,sha256

def psf_values(path,axis='freq'):
    body=Path(path).read_text(errors='strict').split('\nVALUE\n',1)[1];pts=[];current=None
    for line in body.splitlines():
        z=re.fullmatch(r'"([^"]+)"\s+(.*)',line)
        if not z:continue
        key,val=z.groups()
        if key==axis:current={axis:float(val)};pts.append(current);continue
        if current is None or val=='(':continue
        if val.startswith('('):
            vals=val.strip('()').split()
            if len(vals)==2:current[key]=complex(*map(float,vals))
        else:
            try:current[key]=float(val)
            except ValueError:pass
    return pts

def _bit_level(p,currents):
    """Voltage of the register bit sources: the bank logic supply VDDB when the testbench has it (generator.emit_tb), else
    VDD."""
    if 'VDDB_SRC:p' in currents and p.get('vdd_bank') is not None:
        return float(p['vdd_bank'])
    return float(p['vdd'])

def fom_db(pn_dbc_hz,f0_hz,offset_hz,power_mw):
    """Oscillator figure of merit, positive convention (docs/METHODS.md): -PN + 20 log10(f0/offset) - 10 log10(P/1 mW).
    The same expression as the TB Generator's Maestro output."""
    return -float(pn_dbc_hz)+20*math.log10(float(f0_hz)/float(offset_hz))-10*math.log10(float(power_mw))

def summary_line(result):
    """One line of a measured HB / PN result for the Studio log and status: f0, power, PN and the positive FoM."""
    m=(result or {}).get('metrics') or {}
    if 'frequency_hz' not in m:return None
    parts=['f0 %.4f GHz'%(m['frequency_hz']/1e9),'P %.3g mW'%m['power_mw'],'swing %.3g V'%m['amplitude_diff_peak_v']]
    for ofs,label in ((1000000,'1 MHz'),(10000000,'10 MHz')):
        if 'pn_%d_dbc_hz'%ofs in m:
            parts.append('PN@%s %.1f dBc/Hz, FoM %.1f dB'%(label,m['pn_%d_dbc_hz'%ofs],m['fom_%d_db'%ofs]))
    return 'HB: '+'; '.join(parts)+' (FoM = -PN + 20log10(f0/offset) - 10log10(P/1 mW), positive)'

NOISE_TOP_INSTANCES=20
_PSF_NAME=re.compile(r'(?:^|/)psf/')

def keep_psf(project=None):
    """True when the raw psf of a measured point must stay on disk: $VCO_KEEP_PSF=1, site key keep_psf, the cell option
    simulation.keep_psf, or a saved startup waveform (the startup_check script reads it)."""
    if os.environ.get('VCO_KEEP_PSF')=='1':return True
    sim=(project or {}).get('simulation') or {}
    if sim.get('keep_psf') or sim.get('save_startup_waveform'):return True
    from . import site
    return bool(site.load().get('keep_psf'))

def psf_purged(result,name=None):
    """The result records that its raw psf files were deleted after extraction (hashes stay as recorded). With name: that
    file is one of them."""
    rec=(result or {}).get('evidence_purged')
    if not isinstance(rec,dict) or rec.get('purged') is not True:return False
    return True if name is None else name in (rec.get('files') or [])

def purged_message(what='raw psf'):
    return what+' was purged after extraction (evidence_purged in result.json); re-run the point with keep_psf (VCO_KEEP_PSF=1 or simulation.keep_psf) to read it'

def mark_purged(result,dest):
    """Record the psf evidence of a measured result as purged (hashes stay in result['evidence']); the caller writes
    result.json and then calls remove_psf."""
    names=sorted(n for n in result.get('evidence',{}) if _PSF_NAME.search(n))
    if names:result['evidence_purged']={'purged':True,'at':datetime.datetime.now().isoformat(timespec='seconds'),'files':names}
    return names

def remove_psf(dest):
    for d in (Path(dest)/'psf',Path(dest)/'pn-recheck'/'psf'):shutil.rmtree(d,ignore_errors=True)

def parse_result(run_dir,project):
    run=Path(run_dir);fd=psf_values(run/'psf/hb.fd.pss_hb');dc=min(fd,key=lambda x:abs(x['freq']));fund=min((x for x in fd if x['freq']>0),key=lambda x:x['freq']);f=fund['freq'];amp=abs(fund['OUTP']-fund['OUTN'])
    p=project['parameters'];sources={'VDD_SRC:p':float(p['vdd'])}
    if 'VBIAS_SRC:p' in dc:sources['VBIAS_SRC:p']=float(p['vdc'])     # absent: the DUT has no VDC pin
    level=_bit_level(p,dc)
    for reg,c in project['registers'].items():
        for b in range(c['bits']):sources['V_'+reg+'_'+str(b)+':p']=level*((c['value']>>b)&1)
    missing=set(sources)-set(dc)
    if missing:raise ValueError('Missing actual supply current '+str(missing))
    powers={k:-voltage*dc[k].real*1000 for k,voltage in sources.items()};power=sum(powers.values())
    if amp<.05 or power<=0:raise ValueError('No qualified nonzero oscillation or positive total power')
    metrics={'frequency_hz':f,'power_mw':power,'amplitude_diff_peak_v':amp}
    if 'VDDB_SRC:p' in dc and p.get('vdd_bank') is not None:
        # the separate bank logic supply (VDDB, docs/RULES.md Supply): reported, not part of power_mw (the bank drivers and
        # register bits draw no static current; the rule counts VDD, bias and the control sources)
        metrics['power_bank_logic_mw']=-float(p['vdd_bank'])*dc['VDDB_SRC:p'].real*1000
    with_noise=(project.get('simulation') or {}).get('noise') is not False
    if not with_noise:metrics['noise_simulated']=False
    noise=psf_values(run/'psf/hbnoise.pm.pnoise_hbnoise','relative frequency') if with_noise else []
    for ofs in ([10000,100000,1000000,10000000] if with_noise else []):
        n=min(noise,key=lambda x:abs(x['relative frequency']-ofs))
        if abs(n['relative frequency']-ofs)/ofs>1e-5:raise ValueError('Missing required PN offset '+str(ofs))
        pn=20*math.log10(math.sqrt(2)*n['out']/amp);metrics['pn_'+str(ofs)+'_dbc_hz']=pn;metrics['fom_'+str(ofs)+'_db']=fom_db(pn,f,ofs,power)
    log=(run/'spectre.log').read_text(errors='replace');warnings=[]
    if re.search(r'CMI-\d+',log):warnings.append('Model warning: inspect iterative recovery and final device stress')
    if 'SPCRTRF-15310' in log:warnings.append('Transient steady state not detected; HB alone does not prove startup')
    out={'status':'measured','qualification':'periodic_sample_not_full_band','metrics':metrics,'supply_power_mw':powers,'registers':project['registers'],'warnings':warnings}
    try:   # fundamental of each single-ended output (eda-vco-noise-isf pn_breakdown balance): kept in result.json for runs whose psf is purged
        vp,vn=fund['OUTP'],fund['OUTN'];out['balance_1f']={'v1_pos':abs(vp),'v1_neg':abs(vn),'imbalance_pct':200*(abs(vp)-abs(vn))/(abs(vp)+abs(vn)),'cm1_v':abs(vp+vn)/2}
    except (KeyError,ZeroDivisionError,TypeError):pass
    if not with_noise:
        return out
    try:
        from .noise import contributors
        c=contributors(run/'psf/hbnoise.pm.pnoise_hbnoise',1e6,top=NOISE_TOP_INSTANCES)
        # classes and the top-6 groups as before; the top-20 device entries stay in result.json because the psf is purged
        out['noise_contributors_1m']={'classes':c['classes'],'groups':c['groups'][:6],'top_instances':c['top_instances'],'offset_hz':c['offset_hz']}
    except Exception as exc:  # diagnostic only; never fails a measurement
        out['noise_contributors_1m']={'error':str(exc)[:200]}
    return out

def edited_inputs(generated,manifest):
    """Generated files whose SHA-256 differs from the manifest (hand edits), [] when none."""
    return sorted(fn for fn,sha in manifest['files'].items() if not (Path(generated)/fn).is_file() or sha256(Path(generated)/fn)!=sha)

def run(generated_dir,output_dir=None,timeout_s=180,solver=None,env_script=None,cancel_event=None,log=None):
    """Run one bounded HB/PN simulation of a generated design and parse it independently.

    Returns the result dict (status measured|failed); never raises for solver failure,
    raises SolverInterrupted (after killing the solver group) if the caller is interrupted.
    """
    from . import site
    from .runner import run_bounded, wrap_env, SolverInterrupted
    if timeout_s is None or not float(timeout_s) > 0:raise ValueError('timeout must be a positive number of seconds')
    generated=Path(generated_dir).resolve();manifest=read_json(generated/'manifest.json');project=read_json(generated/'project.json')
    # a generated file edited by hand (e.g. a model subckt swapped into circuit.scs) is simulated with a warning: the
    # result records the files whose hash differs from the manifest and is not a qualified result of the design
    edited=edited_inputs(generated,manifest)
    if edited and log:log('WARNING generated input changed after manifest (simulated as edited): '+', '.join(edited))
    for fn,sha in manifest.get('model_files',{}).items():
        if sha256(fn)!=sha:raise ValueError('PDK model changed after generation: '+fn)
    from .modeldeps import changed as _closure_changed
    moved=_closure_changed(manifest.get('model_closure'),project.get('binding'))
    if moved:raise ValueError('PDK model include changed after generation: '+', '.join(moved))
    if manifest.get('passive_nport'):
        from .nport_presim import check_files
        check_files(manifest['passive_nport'])
    if manifest.get('passive_model'):
        from .passive_model import check_files as check_model_files
        check_model_files(manifest['passive_model'])
    solver=solver or project.get('tools',{}).get('spectre') or site.spectre()
    env_script=env_script or project.get('tools',{}).get('native_env') or site.cadence_env()
    if not solver or not Path(solver).is_file():raise FileNotFoundError('Spectre not found; set "spectre" in config/site.json or $VCO_SPECTRE')
    if output_dir is None:output_dir=generated/('simulation-'+datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
    dest=Path(output_dir).resolve()
    if dest.exists() and any(dest.iterdir()):raise FileExistsError('Run output already exists: '+str(dest))
    dest.mkdir(parents=True,exist_ok=True)
    for fn in ['circuit.scs','tb.scs','models.scs']:shutil.copy2(generated/fn,dest/fn)
    argv=[str(solver),'-64','tb.scs','+mt=1','-format','psfascii','-raw','psf','+log','spectre.log']
    command=wrap_env(argv,env_script,'studio-env')
    receipt={'schema':'vco.run.v1','generated_dir':str(generated),'graph_hash':manifest['graph_hash'],'argv':argv,'cwd':str(dest),'start_epoch':time.time(),'timeout_s':float(timeout_s),'threads':1,
             'env_script':str(env_script) if env_script and Path(env_script).is_file() else None,
             'input_sha256':{f:sha256(dest/f) for f in ['circuit.scs','tb.scs','models.scs']}}
    if edited:receipt['edited_inputs']=edited
    if log:log('Spectre started in '+str(dest))
    def started(pid):
        receipt['pid']=pid;write_json(dest/'receipt.json',receipt)
    try:
        outcome=run_bounded(command,dest,timeout_s,dest/'stdout.log',cancel_event=cancel_event,on_start=started,solver_kind='hb_pn')
    except SolverInterrupted:
        receipt.update(exit_code=None,elapsed_s=None,stop_reason='interrupted',stopped=True);write_json(dest/'receipt.json',receipt)
        write_json(dest/'result.json',{'status':'failed','error':'interrupted by caller; solver process group terminated','failure_class':'interrupted','receipt':receipt,'path':str(dest)})
        raise
    receipt.update(exit_code=outcome['exit_code'],elapsed_s=outcome['elapsed_s'],stop_reason=outcome['stop_reason'],stopped=True);write_json(dest/'receipt.json',receipt)
    result={'status':'failed','receipt':receipt,'path':str(dest)}
    try:
        if outcome['stop_reason']=='timeout':
            result['failure_class']='timeout';result['timeout_info']=timeout_info(dest/'spectre.log',timeout_s);raise ValueError('Solver timeout after %.0f s (raise --timeout or simplify the analysis)'%float(timeout_s))
        if outcome['stop_reason']=='cancelled':
            result['failure_class']='cancelled';raise ValueError('Solver cancelled')
        if outcome['exit_code']:
            try:log_text=(dest/'spectre.log').read_text(errors='replace')
            except OSError:log_text=''
            if 'CMI-2440' in log_text:
                result['failure_class']='model_range'
                raise ValueError('Device geometry outside the PDK model range (CMI-2440); see %s'%(dest/'spectre.log'))
            kind=no_startup(dest/'spectre.log')
            if kind=='no_oscillation':
                result['failure_class']='no_oscillation'
                raise ValueError('No oscillation: linear IC found no growing mode and tstab saw no onset (startup gain too low); see %s'%(dest/'spectre.log'))
            if kind=='no_growing_mode':
                result['failure_class']='no_growing_mode'
                raise ValueError('No growing mode at the DC point (linear IC) and HB failed: likely no oscillation (startup gain too low); see %s'%(dest/'spectre.log'))
            result['failure_class']='solver_error';raise ValueError('Solver exited %s; see %s'%(outcome['exit_code'],dest/'spectre.log'))
        result.update(parse_result(dest,project))
        if result.get('status')=='measured':_pn_plausible(result,dest,project,command,timeout_s,cancel_event,log)
    except (ValueError,FileNotFoundError,KeyError,IndexError) as exc:
        result['error']=str(exc)
        if 'failure_class' not in result:
            result['failure_class']='no_oscillation' if 'oscillation' in str(exc) else 'parse_error'
    result['graph_hash']=manifest['graph_hash'];result['physical_identity']=manifest.get('physical_identity');result['conditions']={'vdd':project['parameters']['vdd'],'vdc':project['parameters']['vdc'],'temp_c':project['parameters']['temp_c']};result['evidence']={str(f.relative_to(dest)):sha256(f) for f in [dest/'tb.scs',dest/'circuit.scs',dest/'spectre.log',dest/'psf/hb.fd.pss_hb',dest/'psf/hbnoise.pm.pnoise_hbnoise',
        dest/'pn-recheck/tb.scs',dest/'pn-recheck/spectre.log',dest/'pn-recheck/psf/hb.fd.pss_hb',dest/'pn-recheck/psf/hbnoise.pm.pnoise_hbnoise'] if f.exists()}
    if edited:
        result['edited_inputs']=edited;result['qualified']=False
        result.setdefault('warnings',[]).append('generated input changed after manifest: '+', '.join(edited)+' (hand-edited design: not a qualified result)')
    purge=result.get('status')=='measured' and not edited and not keep_psf(project) and bool(mark_purged(result,dest))
    write_json(dest/'result.json',result)
    if purge:remove_psf(dest)   # everything later steps need is in result.json (metrics, contributors, balance_1f); failed points keep psf
    shutil.rmtree(dest/'tb.ahdlSimDB',ignore_errors=True)   # per-run AHDL compile cache: regenerable, not evidence
    shutil.rmtree(dest/'pn-recheck'/'tb.ahdlSimDB',ignore_errors=True)
    if log:log(result['status']+': '+str(dest/'result.json'))
    return result

PN_OFFSETS=(10000,100000,1000000,10000000)


def _pn_plausible(result,dest,project,command,timeout_s,cancel_event=None,log=None):
    """Phase-noise plausibility (vco_studio/kernel/pn_check.py): an inconsistent curve is measured once more
    with the HB guess at the measured carrier (dest/pn-recheck, one more hb_pn process). A consistent recheck replaces the
    measurement; else, per offset, the consistent value of either run when the merged curve is consistent; else the
    result fails with failure_class 'pn_anomaly' (never judged or tabled). The first curve is kept in result['pn_check']."""
    from . import pn_check
    m=result['metrics'];pn=pn_check.from_metrics(m)
    if len(pn)<len(PN_OFFSETS):return
    first=pn_check.check(pn,m.get('frequency_hz'),m.get('power_mw'))
    if first['ok']:return
    info={'first':{'pn':{str(o):round(v,3) for o,v in pn.items()},'anomalies':first['anomalies']}}
    result['pn_check']=info
    if log:log('PN anomaly %s: rechecking'%[a['offset'] for a in first['anomalies']])
    rec=dest/'pn-recheck'
    second=None
    try:
        rec.mkdir(exist_ok=True)
        for fn in ('circuit.scs','models.scs'):shutil.copy2(dest/fn,rec/fn)
        tb=(dest/'tb.scs').read_text()
        tb=re.sub(r'fundfreqs=\[[^\]]*\]','fundfreqs=[%.6gG]'%(float(m['frequency_hz'])/1e9),tb,count=1)
        (rec/'tb.scs').write_text(tb)
        from .runner import run_bounded
        out=run_bounded(command,rec,timeout_s,rec/'stdout.log',cancel_event=cancel_event,solver_kind='hb_pn')
        info['recheck']={'path':str(rec),'stop_reason':out['stop_reason'],'exit_code':out['exit_code']}
        if out['stop_reason'] is None and not out['exit_code']:
            second=parse_result(rec,project)
    except Exception as exc:  # noqa: BLE001 - SolverInterrupted propagates (BaseException subclasses only)
        from .runner import SolverInterrupted
        if isinstance(exc,SolverInterrupted):raise
        info['recheck']=dict(info.get('recheck') or {},error=str(exc)[:200])
    if second is not None:
        m2=second['metrics'];pn2=pn_check.from_metrics(m2)
        c2=pn_check.check(pn2,m2.get('frequency_hz'),m2.get('power_mw'))
        info['recheck'].update(pn={str(o):round(v,3) for o,v in pn2.items()},anomalies=c2['anomalies'])
        if c2['ok']:
            # a complete consistent measurement of the same circuit: it replaces the first
            result.update({k:v for k,v in second.items() if k!='status'})
            info['resolution']='recheck'
            result['warnings']=list(result.get('warnings') or [])+['PN anomaly in the first run at %s Hz; recheck used'%[a['offset'] for a in first['anomalies']]]
            return
        bad1={a['offset'] for a in first['anomalies']};bad2={a['offset'] for a in c2['anomalies']}
        if not bad1&bad2 and len(bad1)<len(PN_OFFSETS) and len(bad2)<len(PN_OFFSETS):
            merged={o:(pn2[o] if o in bad1 else pn[o]) for o in PN_OFFSETS}
            if pn_check.check(merged,m.get('frequency_hz'),m.get('power_mw'))['ok']:
                for o in bad1:
                    m['pn_%d_dbc_hz'%o]=m2['pn_%d_dbc_hz'%o]
                    m['fom_%d_db'%o]=fom_db(m2['pn_%d_dbc_hz'%o],m['frequency_hz'],o,m['power_mw'])
                info['resolution']='merged';info['replaced_offsets']=sorted(bad1)
                result['warnings']=list(result.get('warnings') or [])+['PN anomaly at %s Hz replaced by the recheck'%sorted(bad1)]
                return
    info['resolution']='failed'
    result['metrics_suspect']={k:m.pop(k) for k in list(m) if k.startswith('pn_') or k.startswith('fom_')}
    result['failure_class']='pn_anomaly';result['status']='failed'
    raise ValueError('PN anomaly at %s Hz in the measurement and its recheck (pn_check); not used'%sorted(a['offset'] for a in first['anomalies']))


def timeout_info(log_path,timeout_s=None):
    """Where a timed-out HB run stopped: phase (dc / tstab / hb), the tstab time reached and its stop
    time, seconds of wall time per simulated ns in tstab, whether steady state or the oscillation was detected."""
    try:text=Path(log_path).read_text(errors='replace')
    except OSError:return {'phase':'unknown','timeout_s':timeout_s}
    out={'timeout_s':float(timeout_s) if timeout_s else None}
    stop=re.search(r'Important parameter values in tstab integration:.*?stop = ([0-9.]+) ([munpf]?)s',text,re.S)
    scale={'':1e9,'m':1e6,'u':1e3,'n':1.0,'p':1e-3,'f':1e-6}
    if stop:out['tstab_ns']=round(float(stop.group(1))*scale[stop.group(2)],3)
    times=re.findall(r'hb: time = ([0-9.]+) ([munpf]?)s\s+\(([0-9.]+) ([mu]?)%\)',text)
    tst=text.split('Tstab: runs at least')[0] if 'Tstab: runs at least' in text else text
    in_hb='Total time required for tstab analysis' in text
    out['phase']='hb' if in_hb else ('tstab' if times else ('dc' if 'dcOp' in text else 'setup'))
    ttimes=re.findall(r'hb: time = ([0-9.]+) ([munpf]?)s',tst)
    if ttimes:
        out['tstab_ns_reached']=round(float(ttimes[-1][0])*scale[ttimes[-1][1]],3)
        if timeout_s and out['tstab_ns_reached']>0 and out['phase']=='tstab':
            out['s_per_ns']=round(float(timeout_s)/out['tstab_ns_reached'],1)
    m=re.search(r'steady-state after ([0-9.]+) ([munpf]?)s',text)
    out['steady_state_ns']=round(float(m.group(1))*scale[m.group(2)],3) if m else None
    f=re.search(r'Linear IC: estimated frequency is ([0-9.eE+-]+)',text)
    out['linear_ic_hz']=float(f.group(1)) if f else None
    return out


def evaluate_candidate(candidate_project,candidate_dir,cancel_event=None,log=None,power_check=True):
    result=run(candidate_dir,timeout_s=candidate_project.get('simulation',{}).get('timeout_s',180),cancel_event=cancel_event,log=log)
    if result['status']!='measured':return {'status':'failed','merit':1e6,'objectives':[1e6,1e6],'total_violation':1e6,'evidence':result,'feasible':False}
    m=result['metrics'];objectives=[-m['fom_100000_db'],-m['fom_1000000_db']];spec=candidate_project.get('spec',{})
    violations=[]
    # single sample: its power is checked; a multi-code caller checks the band-center point instead (power_check=False)
    if power_check and spec.get('power_max_mw') is not None and m['power_mw']>spec['power_max_mw']:violations.append('power')
    if spec.get('frequency_band_hz') and not spec['frequency_band_hz'][0]<=m['frequency_hz']<=spec['frequency_band_hz'][1]:violations.append('frequency')
    for ofs,limit in spec.get('pn_targets_dbc_hz',{}).items():
        if m.get('pn_'+str(int(ofs))+'_dbc_hz',float('inf'))>limit:violations.append('pn_'+str(ofs))
    return {'status':'completed','merit':sum(objectives)/2+1000*len(violations),'objectives':objectives,'total_violation':float(len(violations)),'evidence':result,'feasible':not violations,'violations':violations,'scope':'single current main/aux sample; not full-band optimization'}


def _probe_tb(tb_text,stop_ns,maxstep_ps):
    """Testbench for a short startup transient: same circuit/sources/ic, HB and HB-noise removed."""
    keep=[]
    for line in tb_text.splitlines():
        head=line.split()[0] if line.split() else ''
        if head in ('hb','hbnoise','dcOpInfo') or line.startswith('save '):continue
        keep.append(line)
    keep.append('probe tran stop=%gn maxstep=%gp errpreset=liberal annotate=no'%(stop_ns,maxstep_ps))
    keep.append('save OUTP OUTN')
    return '\n'.join(keep)+'\n'


def probe_frequency(generated_dir,output_dir,stop_ns=30,timeout_s=120,guess_hz=None,solver=None,env_script=None):
    """Bounded short transient: estimate the free-running frequency from zero crossings of OUTP-OUTN
    in the last 40 % of the window. Returns {'frequency_hz','amplitude_v','status',...}."""
    from . import site
    from .runner import run_bounded,wrap_env
    generated=Path(generated_dir).resolve();project=read_json(generated/'project.json')
    guess=guess_hz or float(project['parameters'].get('frequency_guess_ghz',10))*1e9
    dest=Path(output_dir).resolve();dest.mkdir(parents=True,exist_ok=False)
    for fn in ['circuit.scs','models.scs']:shutil.copy2(generated/fn,dest/fn)
    maxstep_ps=max(0.2,1e12/(guess*25))
    (dest/'tb.scs').write_text(_probe_tb((generated/'tb.scs').read_text(),stop_ns,maxstep_ps))
    solver=solver or site.spectre();env_script=env_script or site.cadence_env()
    argv=[str(solver),'-64','tb.scs','+mt=1','-format','psfascii','-raw','psf','+log','spectre.log']
    out=run_bounded(wrap_env(argv,env_script,'studio-probe'),dest,timeout_s,dest/'stdout.log',solver_kind='probe')
    receipt={'schema':'vco.probe.v1','generated_dir':str(generated),'argv':argv,'cwd':str(dest),'stop_ns':stop_ns,'maxstep_ps':maxstep_ps,**out}
    write_json(dest/'receipt.json',receipt)
    shutil.rmtree(dest/'tb.ahdlSimDB',ignore_errors=True)
    res={'status':'failed','receipt':receipt}
    try:
        if out['stop_reason'] or out['exit_code']:raise ValueError('probe transient failed (%s)'%(out['stop_reason'] or 'exit %s'%out['exit_code']))
        pts=psf_values(dest/'psf/probe.tran.tran','time')
        t=[p['time'] for p in pts if 'OUTP' in p and 'OUTN' in p];v=[p['OUTP']-p['OUTN'] for p in pts if 'OUTP' in p and 'OUTN' in p]
        if len(t)<50:raise ValueError('too few transient points')
        start=t[0]+0.6*(t[-1]-t[0]);idx=[i for i in range(len(t)) if t[i]>=start]
        seg=[v[i] for i in idx];mean=sum(seg)/len(seg)
        cross=[]
        for a,b in zip(idx,idx[1:]):
            va,vb=v[a]-mean,v[b]-mean
            if va<0<=vb:cross.append(t[a]+(t[b]-t[a])*(-va)/(vb-va))
        amp=(max(seg)-min(seg))/2
        if len(cross)<3 or amp<0.02:raise ValueError('no sustained oscillation in the probe window (amp %.3g V)'%amp)
        period=(cross[-1]-cross[0])/(len(cross)-1)
        res.update(status='measured',frequency_hz=1/period,amplitude_v=amp,cycles=len(cross)-1)
    except (ValueError,FileNotFoundError,KeyError,IndexError,ZeroDivisionError) as exc:
        res['error']=str(exc)
    write_json(dest/'probe.json',res)
    return res


def no_startup(log_path):
    """'no_oscillation' when the HB log shows no linear-IC frequency and no onset in tstab; 'no_growing_mode' when
    only the linear IC found no growing mode (a self-biased CMOS multi-core can still start from the IC kick, so
    this is weaker evidence); None otherwise."""
    try:
        log=Path(log_path).read_text(errors='replace')
    except OSError:
        return None
    lin='Linear IC: Fail to find out initial frequency' in log
    if lin and 'onset of oscillations has not been detected' in log:
        return 'no_oscillation'
    return 'no_growing_mode' if lin else None


def is_guess_failure(result):
    err=(result.get('error') or '')+' '
    if 'Solver exited' in err:
        try:
            log=(Path(result['path'])/'spectre.log').read_text(errors='replace')
            return 'initial frequency is not close to osc frequency' in log
        except OSError:
            return False
    return False


def dc_power_mw(run_dir,project):
    """Supply power from the DC operating point (available even when HB fails)."""
    path=Path(run_dir)/'psf'/'dcOp.dc'
    if not path.is_file():return None
    vals={}
    for line in path.read_text(errors='replace').splitlines():
        m=re.match(r'^"([^"]+)"\s+"I"\s+([-+0-9.eE]+)$',line.strip())
        if m:vals[m.group(1)]=float(m.group(2))
    p=project['parameters'];sources={'VDD_SRC:p':float(p['vdd']),'VBIAS_SRC:p':float(p['vdc'])}
    level=_bit_level(p,vals)
    for reg,c in project['registers'].items():
        for b in range(c['bits']):sources['V_'+reg+'_'+str(b)+':p']=level*((c['value']>>b)&1)
    if 'VDD_SRC:p' not in vals:return None
    return sum(-v*vals.get(k,0.0)*1000 for k,v in sources.items())
